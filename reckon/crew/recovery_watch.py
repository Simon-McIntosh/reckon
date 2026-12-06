# ruff: noqa: UP035
from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import math
import os
import socket
import subprocess
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from reckon import file_memo
from reckon._worker_fence import BackendError
from reckon._timestamps import parse_utc
from reckon.crew import metering, obligation_snapshot, quota_weight, runs
from reckon.crew.host_lease import LEASE_RENEW_SECONDS
from reckon.crew.node import (
    _TERMINAL_RUN_PHASES,
    DEFAULT_WATCH_STALL_WINDOW,
    INTERRUPTED_RUN_PHASE,
    CrewError,
    parse_duration,
)
from reckon.crew.reports import (
    NON_TERMINAL_MANIFEST_STATUSES,
    TERMINAL_MANIFEST_STATUSES,
)
from reckon.crew.routing import _signal_process_group
from reckon.crew.runs import (
    _mutate_pointer,
    _project_watch_claim,
    _read_watch_record,
    _utc_now,
    _write_watch_record,
    list_live,
    producer_lease_seconds,
    update_watch_registration,
    watch_lock_path,
    watch_stream_path,
)
from reckon.crew.ticker import (
    _HELP_CELL,
    _WAIT_CELL,
    NEEDS_ACTION,
    Ticker,
    _agent_label,
    _bucket_of,
)
from reckon.crew.watch_unit import (
    release_seat_when_misplaced,
    seat_names_a_live_foreign_producer,
    watch_state,
)
from reckon.node_exclusive_lock import exclusive_lock

# The waiting family is the stop that lifts itself, an overdue wait included:
# a run whose declared external wait has aged past its expectation has not
# failed and nothing about it lifts by inspection, so it is still waiting — the
# fleet counts it here, never in the blocked tally. Its age is the news, and
# the news is carried by the action marker on its row, so the wait-aged state
# also sits in the action set while remaining a member of this family.
#
# The family also holds the four states that lift on other work rather than on
# the coordinator: a request held on an upstream section, one held on a refusal
# already accepted, one interrupted mid-work and one ready to start. Each moves
# itself once what it waits for arrives, so the fleet counts it here and the
# pane draws it ``waiting``; reading either differently would make a counter and
# a row's word disagree about the same run.
WAITING_STATES = frozenset(
    {
        "waiting",
        "wait-aged",
        "paused",
        "queued",
        "blocked-upstream",
        "held",
        "interrupted",
        "ready",
    }
)


# Commits-beyond-base per (worktree, base), keyed against the worktree head it
# was taken at. A tree that has not moved answers from here, so an unchanged
# poll spawns no git; a moved head is recounted. Placeholder head identities
# (no tree, no git dir, no head) are never cached, because they name a state
# that will change once the tree or its git directory appears.
_COMMITS_BEYOND_BASE_CACHE: dict[tuple[str, str], tuple[str, int]] = {}

# A live producer classifies the whole fleet on every poll, so this cache gains
# an entry per (worktree, base) it has ever classified. A worktree that has been
# reclaimed leaves its entries behind, and without a bound a long-lived producer
# accumulates one per run's worktree for as long as it runs. Past this many
# entries the cache drops the counts whose worktree is no longer on disk, then
# the oldest of what remains, so it stays bounded by the live fleet rather than
# by every run the producer has ever seen.
_COMMITS_BEYOND_BASE_CACHE_LIMIT = 256


def _evict_gone_worktrees() -> None:
    """Drop cached commit counts whose worktree is no longer on disk.

    A reclaimed worktree cannot move its head again, so its count can never be
    answered from the cache; the entry is dead weight the moment the directory
    goes. Removing it is the cheapest half of keeping the cache bounded, done
    only when the cache is at its ceiling so an ordinary poll pays nothing for
    it.
    """
    cache = _COMMITS_BEYOND_BASE_CACHE
    for key in [key for key in cache if not Path(key[0]).is_dir()]:
        cache.pop(key, None)


def _remember_commits(key: tuple[str, str], head: str, count: int) -> None:
    """Store one commit count, keeping the cache bounded first."""
    cache = _COMMITS_BEYOND_BASE_CACHE
    if len(cache) >= _COMMITS_BEYOND_BASE_CACHE_LIMIT and key not in cache:
        _evict_gone_worktrees()
        # Still full of live worktrees: drop the oldest so a fleet larger than
        # the ceiling evicts rather than growing without bound.
        while len(cache) >= _COMMITS_BEYOND_BASE_CACHE_LIMIT:
            cache.pop(next(iter(cache)), None)
    cache[key] = (head, count)


# A fresh process asks git again about answers it cannot change, so the answers
# that are functions of immutable object ids are kept under the crew home. The
# count between two revisions never changes, a full revision resolves to the
# same commit forever, and the reachability of one commit from three others
# never changes with time, so an entry keyed on those ids cannot go stale.
#
# The answers are kept one file per tree rather than in one file for the home.
# A single file made every new answer rewrite every other tree's answers, and a
# per-tree cap on its entries made one tree's next answer evict an answer the
# same tick would need again: each eviction cost a git call, a lock and a
# rewrite that gave the file a new identity, so every reader in every process
# parsed the whole store again. An answer keyed by an abbreviation in a tree is
# immutable while the tree exists, so a tree's file holds them with no
# per-candidate cap, and a reader holds each tree's file under that file's own
# stat identity, so a write to one tree leaves every other tree's held copy
# valid.
_GIT_ANSWER_STORE_DIRNAME = "git-object-answers"
_GIT_ANSWER_LEGACY_FILENAME = "git-object-answers.json"
_GIT_ANSWER_TREE_VERSION = 1
_GIT_ANSWER_LEGACY_VERSION = 1
_GIT_ANSWER_STORE_WORKTREES = 256
_GIT_ANSWER_TREE_KIND = "git_answer_tree"
# The legacy single-file stores this process has already moved onto the
# per-tree layout, so the one-time migration costs no read after it has run.
_LEGACY_GIT_ANSWER_MIGRATED: set[str] = set()


def _git_answer_store_dir() -> Path:
    """The directory holding one answer file per tree."""
    return runs.crew_home() / _GIT_ANSWER_STORE_DIRNAME


def _git_answer_tree_path(tree: Path) -> Path:
    """The answer file for ``tree``, named from a digest of the tree's path."""
    digest = hashlib.sha256(str(tree).encode("utf-8")).hexdigest()
    return _git_answer_store_dir() / f"{digest[:32]}.json"


def _git_answer_legacy_path() -> Path:
    """The single-file store an earlier layout kept every tree's answers in."""
    return runs.crew_home() / _GIT_ANSWER_LEGACY_FILENAME


def _empty_git_answer_tree(tree: Path) -> dict[str, Any]:
    """One tree's answers, empty, in the shape its file carries them in."""
    return {
        "version": _GIT_ANSWER_TREE_VERSION,
        "tree": str(tree),
        "commits": {},
        "counts": {},
        "unreachable": {},
    }


# The store's buckets all hold one answer per (worktree, question) pair, so the
# readers below share one shape. A bucket added to the store must be named here
# rather than read by hand, so a corrupt or absent bucket is emptied in one
# place and cannot be mistaken for an answer.
_GIT_ANSWER_BUCKETS = ("commits", "counts", "unreachable")


def _git_answer_pairs(bucket: str, answers: Mapping[str, Any]) -> dict[str, Any]:
    """The entries of one bucket that are shaped like an answer."""
    if bucket == "counts":
        return {
            str(key): value
            for key, value in answers.items()
            if isinstance(key, str)
            and isinstance(value, int)
            and not isinstance(value, bool)
        }
    return {
        str(key): value
        for key, value in answers.items()
        if isinstance(key, str)
        and isinstance(value, str)
        and (bucket == "unreachable" or value)
    }


def _read_git_answer_tree(tree: Path) -> dict[str, Any]:
    """One tree's stored git answers, or an empty store when none can be read.

    A store that is absent, half-written or corrupt yields no answer at all,
    which costs one git call and rewrites the entry; it can never offer a wrong
    one, because the only answers offered are ones a previous git run gave for
    these exact object ids. Anything the reader does not recognise is treated
    as corrupt rather than guessed at.

    The parsed copy lives in the shared file memo under the file's own identity.
    One sweep asks this store for nearly every citation it composes, and a fresh
    read of the file per question is the read the census named: a steady station
    opened the same file hundreds of times in one tick to learn that no other
    process had written it. The identity is the stat identity, so a write by
    another process — which rewrites that tree's file through a rename — misses
    the held copy on the parsed read that follows, and a write to another tree's
    file leaves this tree's held copy matching.
    """
    _migrate_legacy_git_answer_store()
    path = _git_answer_tree_path(tree)
    return file_memo.memoized(
        _GIT_ANSWER_TREE_KIND,
        path,
        functools.partial(_parse_git_answer_tree, path, tree),
    )


def _parse_git_answer_tree(path: Path, tree: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return _empty_git_answer_tree(tree)
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _GIT_ANSWER_TREE_VERSION
        or payload.get("tree") != str(tree)
    ):
        return _empty_git_answer_tree(tree)
    store = _empty_git_answer_tree(tree)
    for bucket in _GIT_ANSWER_BUCKETS:
        answers = payload.get(bucket)
        if not isinstance(answers, dict):
            if bucket in ("commits", "counts"):
                return _empty_git_answer_tree(tree)
            continue
        kept = _git_answer_pairs(bucket, answers)
        if kept:
            store[bucket] = kept
    return store


def _legacy_git_answer_trees(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """The answers a single-file store holds, grouped by the tree they are about."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    if (
        not isinstance(payload, dict)
        or payload.get("version") != _GIT_ANSWER_LEGACY_VERSION
    ):
        return {}
    trees: dict[str, dict[str, dict[str, Any]]] = {}
    for bucket in _GIT_ANSWER_BUCKETS:
        answers = payload.get(bucket)
        if not isinstance(answers, dict):
            continue
        for tree, entries in answers.items():
            if not isinstance(tree, str) or not isinstance(entries, dict):
                continue
            kept = _git_answer_pairs(bucket, entries)
            if kept:
                trees.setdefault(tree, {})[bucket] = kept
    return trees


def _legacy_answer_merge(
    buckets: Mapping[str, Mapping[str, Any]],
) -> Callable[[dict[str, Any]], None]:
    """A change that lays one tree's legacy answers over its per-tree file."""

    def merge(store: dict[str, Any]) -> None:
        for bucket, entries in buckets.items():
            store[bucket].update(entries)

    return merge


def _migrate_legacy_git_answer_store() -> None:
    """Move a single-file store's answers onto the per-tree layout, once.

    The single file is read as a migration source and removed: an answer it
    holds is immutable, so writing it into its own tree's file loses nothing,
    and leaving the file behind would make every process read 22 MB of answers
    it has already placed. A migration that cannot write an answer's file is
    not an error — the answer is one git call away — but the source is kept in
    that case, so the next process tries again rather than losing the answers.
    """
    legacy = _git_answer_legacy_path()
    if str(legacy) in _LEGACY_GIT_ANSWER_MIGRATED:
        return
    if not legacy.is_file():
        return
    _LEGACY_GIT_ANSWER_MIGRATED.add(str(legacy))
    for tree_value, buckets in _legacy_git_answer_trees(legacy).items():
        _update_git_answer_store(Path(tree_value), _legacy_answer_merge(buckets))
    with suppress(OSError):
        legacy.unlink()


def _live_pointer_worktrees() -> set[str] | None:
    """The worktrees this crew home's live pointers name, or None if unread."""
    try:
        records = runs.list_live()
    except (OSError, ValueError, KeyError, CrewError):
        return None
    named = {str(record.get("worktree") or "").strip() for record in records}
    named.discard("")
    return named


def _git_answer_file_tree(path: Path) -> str:
    """The tree one answer file says it belongs to, or empty if unreadable."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    tree = payload.get("tree")
    return tree if isinstance(tree, str) else ""


def _drop_git_answer_file(path: Path) -> bool:
    """Remove one answer file; False when it is already gone or unreadable."""
    try:
        path.unlink()
    except OSError:
        return False
    return True


def _bound_git_answer_store() -> None:
    """Keep the store bounded by the fleet it describes, removing whole files.

    An answer is never evicted on its own: a tree's file holds every answer
    about that tree, because an answer keyed by an abbreviation is immutable
    while the tree exists, and evicting one answer while keeping the rest is
    what made a steady tick ask git for an answer it had already been given. So
    the bound removes whole files, in the order that costs the least: a file
    whose tree is gone can never be read again; then the files of trees no live
    pointer cites; and only then the oldest files. The sweep runs only past the
    ceiling, so a fleet under it never pays for the walk.
    """
    try:
        files = [
            entry
            for entry in _git_answer_store_dir().iterdir()
            if entry.suffix == ".json"
        ]
    except OSError:
        return
    if len(files) <= _GIT_ANSWER_STORE_WORKTREES:
        return
    named: dict[Path, tuple[str, int]] = {}
    for path in files:
        try:
            named[path] = (_git_answer_file_tree(path), path.stat().st_mtime_ns)
        except OSError:
            named[path] = ("", 0)
    for path, (tree, _) in list(named.items()):
        if len(named) <= _GIT_ANSWER_STORE_WORKTREES:
            return
        if (not tree or not Path(tree).is_dir()) and _drop_git_answer_file(path):
            del named[path]
    if len(named) > _GIT_ANSWER_STORE_WORKTREES:
        live = _live_pointer_worktrees()
        if live is not None:
            for path, (tree, _) in list(named.items()):
                if len(named) <= _GIT_ANSWER_STORE_WORKTREES:
                    return
                if tree not in live and _drop_git_answer_file(path):
                    del named[path]
    for path, _ in sorted(named.items(), key=lambda item: item[1][1]):
        if len(named) <= _GIT_ANSWER_STORE_WORKTREES:
            return
        if _drop_git_answer_file(path):
            del named[path]


def _update_git_answer_store(
    tree: Path, mutate: Callable[[dict[str, Any]], None]
) -> None:
    """Apply one change to ``tree``'s answer file, under that file's own lock.

    One tree's answers live in one file, so a new answer rewrites that tree's
    file and nothing else, and the lock it takes excludes only a write to the
    same tree. The read, the change and the write happen under that lock: a
    lost update would cost a git call, but a torn file would cost one on every
    read. A home that cannot be written is not an error — the answer is still
    returned to the caller.
    """
    path = _git_answer_tree_path(tree)
    lock_path = path.with_name(f"{path.name}.lock")
    try:
        with exclusive_lock(lock_path):
            # Parsed fresh under the lock: the held copy may predate another
            # process's write, and a change applied to it would drop that write.
            store = _parse_git_answer_tree(path, tree)
            mutate(store)
            payload = json.dumps(store, sort_keys=True)
            temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, path)
            # The write is this process's own, so the copy it just persisted is
            # the one a later read should hold rather than re-parsing it. A path
            # that cannot be stat'd after the rename holds nothing to key on, and
            # is left for the next read to parse.
            file_memo.memoized(_GIT_ANSWER_TREE_KIND, path, lambda: store)
    except OSError:
        return
    _bound_git_answer_store()


def _stored_commit_answer(tree: Path, candidate: str) -> str:
    """The commit a stored answer resolves ``candidate`` to, or empty."""
    return str(_read_git_answer_tree(tree)["commits"].get(candidate, ""))


def _remember_commit_answer(tree: Path, candidate: str, sha: str) -> None:
    """Record that ``candidate`` resolved to ``sha`` in ``tree``.

    An unresolved candidate is never stored: an object the repository does not
    hold yet it may hold later, so "names no commit" is not an immutable fact.

    An answer the store already holds is not written again. A tree's file is
    shared by every process reading this home, and its write is a lock plus a
    whole-file rewrite, so rewriting it to store the value it already carries
    costs the lock every tick and hands the file a new identity — which is what
    stops a reader's held copy from matching. Only a new or different answer
    changes the file.
    """
    if not sha:
        return
    if _stored_commit_answer(tree, candidate) == sha:
        return

    def mutate(store: dict[str, Any]) -> None:
        store["commits"][candidate] = sha

    _update_git_answer_store(tree, mutate)


def _stored_count_answer(tree: Path, head: str, base: str) -> int | None:
    """The stored count for this worktree head and base, or None."""
    key = _count_answer_key(head, base)
    answer = _read_git_answer_tree(tree)["counts"].get(key)
    return answer if isinstance(answer, int) else None


def _remember_count_answer(tree: Path, head: str, base: str, count: int) -> None:
    """Record the commit count for this worktree head and base.

    A count already stored for these two object ids is not written again, for
    the reason ``_remember_commit_answer`` gives: the answer cannot move, so the
    rewrite would cost the store's lock and a new file identity to change
    nothing.
    """
    if _stored_count_answer(tree, head, base) == count:
        return
    key = _count_answer_key(head, base)

    def mutate(store: dict[str, Any]) -> None:
        store["counts"][key] = count

    _update_git_answer_store(tree, mutate)


def _count_answer_key(head: str, base: str) -> str:
    """One store key for the pair of object ids the count is a function of."""
    return f"{head}\x00{base}"


def _stored_unreachable_answer(
    tree: Path, head: str, merged: str, base: str
) -> str | None:
    """The stored reachability answer for these three object ids, or None.

    ``None`` means no answer is stored, which is different from a stored empty
    answer: the empty string says git ran and found no commit the two refs
    cannot reach, and that answer is as reusable as any other.
    """
    key = _unreachable_answer_key(head, merged, base)
    answer = _read_git_answer_tree(tree)["unreachable"].get(key)
    return answer if isinstance(answer, str) else None


def _remember_unreachable_answer(
    tree: Path, head: str, merged: str, base: str, answer: str
) -> None:
    """Record which commits in this worktree the two other ids cannot reach."""
    key = _unreachable_answer_key(head, merged, base)

    def mutate(store: dict[str, Any]) -> None:
        store["unreachable"][key] = answer

    _update_git_answer_store(tree, mutate)


def _unreachable_answer_key(head: str, merged: str, base: str) -> str:
    """One store key for the three object ids the answer is a function of."""
    return f"{head}\x00{merged}\x00{base}"


def _commits_beyond_base(record: Mapping[str, Any]) -> int:
    """Count commits in the worktree past the pointer's recorded base.

    The count lives in git, so it survives any manifest format: a worktree
    whose history carries commits after the base the run launched from
    delivered work, whatever the manifest says, and that fact is never erased
    by a missing or unreported manifest. Zero when the worktree or base is
    absent or the count cannot be read — an unreadable tree proves nothing, so
    it must not fabricate a rescue.

    The count is a function of the worktree's revision, which is read from the
    git directory as files rather than by a subprocess, so it is cached against
    that revision. A run whose tree has not moved is answered without spawning
    git again; when the head moves the count is taken afresh. The same answer
    is stored under the crew home against the head and base revisions, so a
    fresh process is answered without git at all.
    """
    worktree_value = str(record.get("worktree") or "").strip()
    base = str(record.get("base_sha") or record.get("base") or "").strip()
    if not worktree_value or not base:
        return 0
    worktree = Path(worktree_value)
    if not worktree.is_dir():
        return 0
    head = _worktree_head_identity(worktree)
    cacheable = head not in {"no-tree", "no-git", "no-head"}
    key = (str(worktree), base)
    if cacheable:
        cached = _COMMITS_BEYOND_BASE_CACHE.get(key)
        if cached is not None and cached[0] == head:
            return cached[1]
        stored = _stored_count_answer(worktree, head, f"first-parent:{base}")
        if stored is not None:
            _remember_commits(key, head, stored)
            return stored
    count = subprocess.run(
        ["git", "rev-list", "--first-parent", "--count", f"{base}..HEAD"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    if count.returncode != 0:
        return 0
    try:
        resolved = max(0, int(count.stdout.decode().strip()))
    except (ValueError, UnicodeDecodeError):
        return 0
    if cacheable:
        _remember_commits(key, head, resolved)
        _remember_count_answer(worktree, head, f"first-parent:{base}", resolved)
    return resolved


def _worktree_diff_paths(record: Mapping[str, Any]) -> list[str]:
    """Return the base-to-worktree path census used for recovery evidence."""
    worktree_value = str(record.get("worktree") or "").strip()
    base = str(record.get("base_sha") or record.get("base") or "").strip()
    if not worktree_value or not base:
        return []
    worktree = Path(worktree_value)
    if not worktree.is_dir():
        return []
    tracked = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "--"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    if tracked.returncode or untracked.returncode:
        return []
    paths = {
        os.fsdecode(raw)
        for raw in (*tracked.stdout.split(b"\0"), *untracked.stdout.split(b"\0"))
        if raw
    }
    return sorted(paths)


def _derived_manifest_text(record: Mapping[str, Any], paths: list[str]) -> str:
    """Render evidence that recovery found without claiming worker delivery."""
    node = str((record.get("node") or {}).get("id") or record.get("run_id") or "")
    final_message = " ".join(str(record.get("final_message") or "").split())
    changed = ", ".join(paths) or "none"
    evidence = (
        f"final message: {final_message}" if final_message else "final message: none"
    )
    return (
        f"node: {node}\n"
        "status: derived\n"
        "derived: true\n"
        "derived_reason: terminal run omitted its worker manifest\n"
        "commits: none\n"
        f"changed_paths: {changed}\n"
        "tests: not verified — worker manifest missing\n"
        "test_logs: none\n"
        "baseline_suite: none\n"
        "after_suite: none\n"
        "artifacts: none\n"
        f"evidence_inputs: {evidence}\n"
        "outside_scope: none\n"
        "blockers: replace this derived artifact with a worker-written manifest\n"
    )


def _derive_missing_manifest(
    record: Mapping[str, Any], *, config: Mapping[str, Any] | None
) -> Mapping[str, Any]:
    """Preserve terminal evidence without turning it into delivered work."""
    fences = (config or {}).get("fences") or {}
    if fences.get("manifest_required", True) is False:
        return record
    if str(record.get("phase") or "") not in {"complete", "failed"}:
        return record
    manifest_value = str(record.get("manifest_path") or "")
    if not manifest_value:
        return record
    manifest = Path(manifest_value)
    if manifest.exists():
        return record
    if _commits_beyond_base(record):
        # The work is already committed past the recorded base: git is the
        # evidence, and no recovery artifact should be fabricated over it with
        # a "commits: none" that the history contradicts.
        return record
    paths = _worktree_diff_paths(record)
    final_message = str(record.get("final_message") or "").strip()
    if not paths and not final_message:
        return record
    manifest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with manifest.open("x", encoding="utf-8") as handle:
            handle.write(_derived_manifest_text(record, paths))
    except FileExistsError:
        # Worker delivery won the race and remains authoritative.
        return record

    run_id = str(record.get("run_id") or "")

    def record_gap(pointer: dict[str, Any]) -> dict[str, Any]:
        pointer["delivery_gap"] = {
            "kind": "missing-worker-manifest",
            "derived_manifest_path": str(manifest),
            "derived_at": _utc_now(),
            "final_message_present": bool(final_message),
            "changed_paths": paths,
        }
        return pointer

    return _mutate_pointer(run_id, record_gap) if run_id else record


def closure_disposition_valid(disposition: str, classification: str) -> bool:
    """Whether a recorded closure disposition excuses a pointer from the fences.

    This is the single definition of ``reconciled`` shared by the closure drain
    and the dispatch fence, so a pointer the drain counts as reconciled is never
    refused by dispatch, and a pointer either surface still calls unreconciled
    is refused on both. A ``handed-off`` disposition remains valid until the
    receiving session reconciles the pointer; ``still-working`` excuses only a
    pointer whose current classification is still ``running``. Any missing,
    malformed or unknown disposition, or a disposition outlived by its run, is
    not valid.
    """
    return disposition == "handed-off" or (
        disposition == "still-working" and classification == "running"
    )


def _partition_session_rows(
    rows: Iterable[Mapping[str, Any]], session: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate one coordinator's rows from visible peer-session rows.

    Omitting a session preserves the project-wide interpretation: every row is
    counted and there is no peer partition. Supplying one uses the dispatching
    session already persisted on each pointer, so aiming the fence adds no
    ownership state of its own. A legacy row with no recorded owner remains in
    the counted set: absence cannot prove that a live pointer belongs to a peer.
    """
    copied = [dict(row) for row in rows]
    if session is None:
        return copied, []
    own: list[dict[str, Any]] = []
    peers: list[dict[str, Any]] = []
    for row in copied:
        owner = str(row.get("session") or "")
        (own if not owner or owner == session else peers).append(row)
    return own, peers


def overdue_unreconciled_runs(
    *,
    project: str,
    grace: str,
    now_seconds: float | None = None,
    session: str | None = None,
) -> list[dict[str, Any]]:
    """Return actionable terminal pointers older than the configured grace.

    A pointer is listed only when it is terminal past the grace AND not excused
    by a recorded closure disposition: the same predicate the closure drain
    uses, so a past-grace pointer that carries no valid disposition is still
    refused here (the forgotten-work case) while one the drain counts as
    reconciled is never refused. A scoring run inside its armed reflex's review
    window awaits that reflex rather than coordinator reconciliation.

    ``session`` scopes the answer to one coordinator's own rows. Classification
    is the costly part — each read opens the run's manifest, stream and stored
    review — so a pointer another session owns is skipped before it is read.
    The owner is the ``session`` the pointer was dispatched under.

    Omitting ``session`` keeps the project-wide reading the drain asks for. A
    pointer with no recorded owner stays in scope either way: absence cannot
    prove that a live pointer belongs to a peer.
    """
    if not grace:
        return []
    from reckon.crew import obligations

    grace_seconds = parse_duration(grace)
    rows = []
    for pointer in list_live(project=project):
        if session is not None:
            owner = str(pointer.get("session") or "")
            if owner and owner != session:
                continue
        row = classify_pointer(pointer, now_seconds=now_seconds)
        age = row.get("terminal_age_seconds")
        if (
            row["classification"]
            in {"scoring", "promotable", "completed_unpromoted", "blocked", "paused"}
            and isinstance(age, int)
            and age > grace_seconds
        ):
            # A review inside the armed reflex's sweep window is its work;
            # an expired wait or a run without an owner remains actionable.
            if (
                row["classification"] == "scoring"
                and age <= obligations._reflex_review_window_seconds()
                and obligations._reflex_owns_review(project, pointer)
            ):
                continue
            recorded = pointer.get("closure_disposition")
            disposition = (
                str(recorded.get("kind") or "") if isinstance(recorded, Mapping) else ""
            )
            if not closure_disposition_valid(disposition, row["classification"]):
                rows.append(row)
    return rows


def _utc_seconds() -> float:
    """Current time as epoch seconds, matching a file mtime's clock."""
    return datetime.now(tz=UTC).timestamp()


# A producer that finds its project's seat held by a live producer on another
# host waits rather than exiting into its supervisor's restart, re-reading the
# seat at this bounded interval and taking it once the foreign producer's stream
# goes stale. Exiting here is what made a login-node unit restart every few
# seconds beside a producer healthy on a compute node: each restart took the
# seat for an instant, saw a foreign holder, and gave up.
FOREIGN_SEAT_REREAD_SECONDS = 5.0


@contextmanager
def _watch_registration(
    project: str, stall_window: str, *, sleeper: Callable[[float], None] = time.sleep
):
    """Register a watcher, waiting out a live producer seated on another host.

    A producer that finds the seat held on another host has no local evidence
    the holder is still alive: the holder's process table is on another node, so
    this host sees only the seat record and the holder's transition stream. While
    ``seat_names_a_live_foreign_producer`` reports that a foreign producer is
    still producing, this waits on a bounded interval and re-reads the seat,
    taking it the moment the claim succeeds — the foreign producer's stream
    having gone stale, or its seat released. Any other held seat is yielded as
    before, so a caller's existing handling of a watcher-live seat is unchanged.

    Before any seat is claimed, the seat owner's start-up verdict is taken: a
    producer on a host that is not the fleet record's node, whose project has a
    run launched on that node, gives the seat up and exits rather than keeping
    it warm while every liveness reading it publishes for that run is unknown.
    """
    release_seat_when_misplaced(project)
    while True:
        with _project_watch_claim(project, stall_window) as (acquired, watcher):
            if acquired:
                yield acquired, watcher
                return
        # The seat is held. Wait and re-read it only while a live producer on
        # another host owns it; any other held seat is one the caller already
        # knows how to report.
        if not seat_names_a_live_foreign_producer(project):
            yield False, watcher
            return
        sleeper(FOREIGN_SEAT_REREAD_SECONDS)


UNWATCH_SEAT_WAIT_SECONDS = 2.0


def _reconciled_seat_record(project: str) -> dict[str, Any]:
    """The seat record as the one shared reconciliation reports it.

    A seat record that names no project is one caught in an in-place rewrite:
    the write truncates before it rewrites, so a reader in that window sees an
    emptied record, and a caller that read the record alone takes the absent
    name for a stop of someone else. The reconciled identity is not re-derived
    here — it is read from :func:`watch_state`, the one place a seat is
    reconciled against the live holder this project's lease names, so the shape
    of a reconciled record is defined once and cannot drift between the reading
    that reports a seat and the one that stops it.

    The holder's lease names its host and pid but not the pid's start time, so
    the identity a signal guard needs is taken from the producer's own
    registration — the record written atomically beside the seat — and only when
    it names the same pid the reconciled record does.
    """
    reconciled = dict(watch_state(project)["watcher"])
    pid = reconciled.get("pid")
    if pid is not None and not reconciled.get("pid_start_time"):
        registration = runs.read_watch_registration(project)
        if str(registration.get("pid") or "") == str(pid):
            start_time = str(registration.get("pid_start_time") or "")
            if start_time:
                reconciled["pid_start_time"] = start_time
    return reconciled


def unwatch(project: str) -> dict[str, Any]:
    """Stop the local watcher, refusing remote and unresponsive seat holders."""
    path = watch_lock_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    lease = runs.watch_host_lease(project)
    holder = lease.holder()
    if holder is not None and holder.host != socket.gethostname():
        raise CrewError(
            f"refusing to unwatch {project!r}: producer seat held by "
            f"{holder.host} pid {holder.pid} job {holder.job or 'unknown'}"
        )
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            watcher = _read_watch_record(handle)
            if runs._seat_names_a_foreign_host(watcher):
                raise CrewError(
                    f"refusing to unwatch {project!r}: producer seat names "
                    f"{watcher['host']} pid {watcher.get('pid')}"
                ) from None
            registered_project = str(watcher.get("project") or "")
            if registered_project and registered_project != project:
                raise CrewError(
                    f"refusing to stop watcher for project {project!r}: "
                    f"the locked registration names {registered_project!r}"
                )
            if not registered_project:
                # The record names no project, which is what a seat caught
                # mid-write looks like: its rewrite truncates before it writes,
                # so a reader in that window reads an emptied record and would
                # otherwise take the absent name for a foreign registration. The
                # reconciled reading then decides the seat's project — and
                # supplies the pid the stop needs, which the emptied record
                # cannot — from the live holder this project's lease names.
                watcher = _reconciled_seat_record(project)
            try:
                pid = int(watcher.get("pid"))
            except (TypeError, ValueError) as exc:
                raise CrewError(
                    f"refusing to stop watcher for project {project!r}: "
                    "the locked registration has no valid pid"
                ) from exc

            # A watcher has no run directory, so the watch directory the seat
            # registration sits in is the sender file's home. The shared writer
            # owns the attribution and outcome records, so unwatch names that
            # directory and the project the watcher serves rather than writing
            # an attribution of its own: the project rides its own field, which
            # a reader of the shared directory can act on without parsing a
            # message.
            try:
                _signal_process_group(
                    pid,
                    watcher.get("pid_start_time"),
                    run_dir=path.parent,
                    reason="unwatch",
                    project=project,
                )
            except ProcessLookupError:
                stopped = False
                reason = "watcher-exited"
                detail = (
                    f"watcher pid {pid} exited before it could be signalled; "
                    "its registration was released"
                )
            else:
                stopped = True
                reason = "stopped"
                detail = f"stopped registered watcher pid {pid}"

            # The watcher owns this lock until its process exits. Taking it
            # before clearing the record makes registration release observable
            # to a subsequent arming command, without replacing the lock inode.
            deadline = time.monotonic() + UNWATCH_SEAT_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CrewError(
                            f"refusing to unwatch {project!r}: producer seat held "
                            f"by {watcher.get('host') or socket.gethostname()} "
                            f"pid {pid} beyond {UNWATCH_SEAT_WAIT_SECONDS:g}s"
                        ) from None
                    time.sleep(0.05)
            _write_watch_record(handle, {})
            if holder is not None:
                lease.release_holder(holder)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return {
                "project": project,
                "stopped": stopped,
                "registration_released": True,
                "reason": reason,
                "detail": detail,
                "watcher": watcher,
            }

        watcher = _read_watch_record(handle)
        _write_watch_record(handle, {})
        if holder is not None:
            lease.release_holder(holder)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return {
            "project": project,
            "stopped": False,
            "registration_released": True,
            "reason": "nothing-to-stop",
            "detail": f"project {project!r} has no registered watcher to stop",
            "watcher": watcher,
        }


def agent_label(pointer: Mapping[str, Any]) -> str:
    """Compact `model/effort` — or `alias·effort` — for the ticker.

    Read from the configuration persisted at dispatch rather than from current
    flight config, because a later config change must not silently restate what
    ran. The alias and its effort spelling are display decisions frozen at
    dispatch, so an aliased run renders the alias in place of the model it
    shortens; the composition is the renderer's so the two cannot drift. A run
    dispatched before aliases existed carries no alias and keeps the
    precomposed `model/effort` form it rendered then. Absent fields are simply
    omitted: a partial label is still useful and an invented one is not.
    """
    agent = pointer.get("agent")
    if not isinstance(agent, Mapping):
        return ""
    alias = str(agent.get("alias") or "").strip()
    if not alias:
        model = str(agent.get("model") or "").strip()
        effort = str(agent.get("effort") or "").strip()
        if model and effort:
            return f"{model}/{effort}"
        return model or effort
    return _agent_label(agent)


def _pointer_role(pointer: Mapping[str, Any]) -> str:
    """The dispatch role a run carried, from its own record.

    Read from the persisted pointer rather than current config for the same
    reason :func:`agent_label` reads its agent block from the record: a later
    role change must not restate what actually ran. Dispatch writes the role on
    the record root and on the node, so either spelling is accepted. The display
    narrowing (``documentation`` to ``docs``, unknown to the marker) happens in
    the renderer where the column lives; the snapshot threads the raw spelling.
    """
    role = str(pointer.get("role") or "").strip()
    if not role:
        role = str(((pointer.get("node") or {}) or {}).get("role") or "").strip()
    return role


# A state that needs action always may explain itself, and so may a member of
# the waiting family: the clause on a waiting row names what lifts it and on a
# blocked row names what a reader can do, so the explained set is the action
# set plus the self-lifting family — an overdue wait is explained by both
# routes at once. An unreadable manifest is one of the actionable states,
# because the refusal text naming the rejected format is the one sentence a
# reader needs before repairing the file.
EXPLAINED_STATES = frozenset(
    NEEDS_ACTION
    | WAITING_STATES
    | {"unreadable", "unwritten", "ended-without-manifest"}
)


def _promote_record_holds(record: Mapping[str, Any]) -> bool:
    """Whether this live pointer's completed run has durable promotion evidence.

    Promotion appends the run's ledger row and then removes the live pointer,
    so for the length of that window the pointer still exists while the work
    has already landed. A classifier that reads only the pointer sees a
    completed manifest whose review no longer matches the moved head and calls
    the run unpromoted — a settled completion reported as unfinished work. The
    ledger row settles the run even when it declares no repository change, so
    row presence, rather than its commit list, answers this question.

    The authoritative run store is read before the legacy file in the run's
    own repository, using the same evidence reader as pointer retirement.
    An unreadable or absent row answers False — the run then takes the word its
    pointer earns, which is the safe direction because the alternative promises
    a landing nothing recorded.
    """
    from reckon.crew.pending_landing import _promoted_row

    run_id = str(record.get("run_id") or "")
    project = str(record.get("project") or "")
    # The row is read from the run's own repository, so a pointer that records
    # none cannot say where the row would be. Resolving a default root instead
    # would answer a promotion from a directory the run does not own — a row
    # another run or a fixture left there would read as this run's landing.
    repo = str(record.get("repo") or "")
    if not run_id or not project or not repo:
        return False
    return _promoted_row(project, run_id, root=repo) is not None


def _recorded_pointer_word(record: Mapping[str, Any]) -> str:
    """Name a settled pointer's promoted work or recorded completion.

    The row existence check already established settlement. A row that cannot
    be decoded cannot establish a code landing, so its safe word is recorded.
    """
    from reckon.crew.pending_landing import _promoted_row

    row = _promoted_row(
        str(record.get("project") or ""),
        str(record.get("run_id") or ""),
        root=str(record.get("repo") or ""),
    )
    return (
        "promoted"
        if isinstance(row, Mapping)
        and row.get("run_id") == record.get("run_id")
        and row.get("commits")
        else "recorded"
    )


def _stall_window_seconds(row: Mapping[str, Any], stall_seconds: int) -> int:
    """The window a quiet run is judged against before it reads stalled.

    A run whose worker process is alive with a live process under it is not
    idle: the child is the job the worker is waiting on — a build, a scheduler
    reservation, a probe — and the worker's own stream stays silent for as long
    as the child takes, so the silence says nothing about whether the worker is
    hung. For that shape the window extends to the run's own time budget, the
    allowance the run declared for exactly this work; past it the run's own
    fence speaks. The extension is never a narrowing, so a budget shorter than
    the window leaves the window where it was.

    A run whose worker has no live process under it keeps the window, and that
    is the deliberate narrowing: a live worker with nothing running beneath it
    is the case a stall most often means is hung.
    """
    if (
        row.get("process_alive") is not True
        or row.get("process_descendant_alive") is not True
    ):
        return stall_seconds
    budget_seconds = _int_or_none(row.get("budget_seconds"))
    if budget_seconds is None:
        return stall_seconds
    return max(stall_seconds, budget_seconds)


def _stall_reading(
    state: str,
    detail: str,
    *,
    quiet: int | None,
    window: int,
    pause_reason: str | None,
    process_state: str | None,
) -> tuple[str, str]:
    """Apply the stream-silence reading to a non-terminal state.

    The only part of a verdict that moves with the clock rather than with a
    file: a run that was working and has gone quiet past its window is paused
    when something explains the silence and stalled when nothing does. It is a
    pure function of the state, the silence and the window so a producer that
    reuses a snapshot can re-derive exactly this decision from stored inputs,
    without reading a stream or a manifest again: the silence is recomputed from
    the stream's own stat and the rest is carried on the verdict.
    """
    if state not in ("dispatched", "working"):
        return state, detail
    if quiet is None or quiet <= window:
        return state, detail
    if pause_reason is not None:
        return (
            WAITING_STATUS,
            f"paused: sitting in {pause_reason} for {quiet}s; it lifts itself",
        )
    return "stalled", f"{process_state}, quiet {quiet // 60}m"


# ── Whose move a hold is ─────────────────────────────────────────────────────
#
# A hold's word says who lifts it, and every surface that draws or counts a held
# run reads the answer here rather than deciding it again. The pane's word set
# files `held` under "needs you" because a coordinator's hold is the
# coordinator's own move, but the fleet's counter counted every held
# classification as waiting, so five sessions read "needs you" for a request the
# queue was already going to launch — parked on a live run's claim, on the
# session's lane allowance, or on a failed attempt's retry back-off — with
# nothing to do. Two populations share the classifier's one `held` word and they
# are lifted by different moves:
#
#   queue         the admission pass parks the request on a condition it watches
#                 and releases it when that condition clears, or the lane's own
#                 window turns over. Nothing a coordinator does lifts it, so the
#                 row belongs in the waiting pane.
#   coordinator   `crew hold` parks the request until someone releases it, and
#                 the automatic plan-review hold lifts only when a review of
#                 that plan is composed and stored. Both rows are the
#                 coordinator's move and name the command that makes it.
#
# A launched run the classifier reads as held — stopped on a spent window, a
# refusal or a back-off — was already drawn the word its state earns (a pause is
# waiting, a stop is needs you). It is lifted by time or by the lane, so it is
# the queue's move here, and only the counter had to be taught to agree with the
# word rather than filing all of them under waiting.
HOLD_LIFTED_BY_QUEUE = "queue"
HOLD_LIFTED_BY_COORDINATOR = "coordinator"


def hold_owner(record: Mapping[str, Any]) -> str:
    """The move that lifts the hold this record is under.

    Read from the hold's own record. A request the admission pass parked carries
    ``queue_hold.automatic``, which marks the hold as the pass's to release; a
    hold written by ``crew hold`` carries no such mark, so only a coordinator
    releases it. The one automatic hold whose lifting condition is itself a
    coordinator act is the owed plan review: the pass releases it when the
    review is stored, and composing that review is work only the coordinator
    dispatches. A held phase with no readable hold record keeps the
    coordinator's reading, because the release command is the only thing that
    moves such a pointer, and offering nothing would strand it.

    Anything else is a launched run whose classifier's block — a spent window, a
    refusal, a retry back-off — lifts on time or on the lane's next publication,
    never by a coordinator's act.
    """
    from reckon.crew.queue_admission import HELD_PHASE, PLAN_REVIEW_HELD_REASON

    if str(record.get("phase") or "") != HELD_PHASE:
        return HOLD_LIFTED_BY_QUEUE
    hold = record.get("queue_hold")
    written = hold if isinstance(hold, Mapping) else {}
    if not written.get("automatic"):
        return HOLD_LIFTED_BY_COORDINATOR
    if str(written.get("reason") or "") == PLAN_REVIEW_HELD_REASON:
        return HOLD_LIFTED_BY_COORDINATOR
    return HOLD_LIFTED_BY_QUEUE


def _coordinator_hold_next_action(
    record: Mapping[str, Any], row: Mapping[str, Any]
) -> str:
    """The command that lifts a coordinator's own hold on this request.

    A park for an owed plan review is lifted by composing that review, never by
    releasing the request: a release launches work over plan text no stored
    review covers, which is the gate the hold exists to apply. Every other
    coordinator hold is lifted by ``crew queue release``, which restores the
    phase the request was parked from. That command is not composed again here:
    it is the classifier's own ``next_action`` for a held pointer, read off the
    row, so the pane and the classifier name one command and neither can drift
    from the other.
    """
    from reckon.crew.plan_review import review_invocation
    from reckon.crew.queue_admission import PLAN_REVIEW_HELD_REASON

    hold = record.get("queue_hold")
    written = hold if isinstance(hold, Mapping) else {}
    if str(written.get("reason") or "") == PLAN_REVIEW_HELD_REASON:
        node = record.get("node")
        node_fields = node if isinstance(node, Mapping) else {}
        return review_invocation(
            str(record.get("project") or ""),
            str(node_fields.get("plan") or ""),
            session=str(record.get("session") or ""),
        )
    return str(row.get("next_action") or "")


def _coordinator_hold_clause(record: Mapping[str, Any], next_action: str) -> str:
    """What the row says to a reader: what holds it, and the act that lifts it."""
    from reckon.crew.queue_admission import PLAN_REVIEW_HELD_REASON

    hold = record.get("queue_hold")
    written = hold if isinstance(hold, Mapping) else {}
    recorded = str(written.get("detail") or written.get("reason") or "").strip()
    prefix = f"{recorded}; " if recorded else ""
    command = f": `{next_action}`" if next_action else ""
    if str(written.get("reason") or "") == PLAN_REVIEW_HELD_REASON:
        return (
            f"{prefix}a plan review of this request's plan must be composed and "
            f"stored before it launches{command}"
        )
    return f"{prefix}a coordinator's hold: lift it with the queue's release{command}"


def _watch_verdict(
    pointer: Mapping[str, Any],
    row: Mapping[str, Any],
    *,
    moment: float,
    stall_seconds: int,
) -> dict[str, Any]:
    """Complete individual and grouped verdicts with the fleet vocabulary.

    Producers carry this result without probing processes, streams or manifests
    for a second judgement.
    """
    if row.get("lane_event"):
        state = "lane-event"
        previous = row.get("fleet_verdict")
        return {
            **(previous if isinstance(previous, Mapping) else {}),
            "state": state,
            "detail": str(row.get("detail") or ""),
            "recovery_classification": state,
            "recovery": str(row.get("recovery") or "inspect"),
            "lifting_condition": None,
            # Every verdict answers the command question, so a caller reads one
            # key rather than testing membership first.
            "next_action": row.get("next_action"),
        }
    stored_phase = str(pointer.get("phase") or "")
    # The stored phase is the launcher's label; the row carries the phase the
    # run's own evidence supports, so a pointer that never advanced past
    # starting does not pin the run in a pre-spawn bucket while it works.
    phase = str(row.get("effective_phase") or stored_phase)
    classification = str(row.get("classification") or "")
    alive = row.get("process_alive")

    if _promote_record_holds(pointer):
        # A committed row outranks every reading of the pointer, including a
        # report-only completion with no code commit. The pointer remains for
        # a short window after that row lands; both outcomes are settled there.
        state = _recorded_pointer_word(pointer)
        return {
            "state": state,
            "detail": "",
            "recovery_classification": state,
            "recovery": "",
            "lifting_condition": None,
            "next_action": row.get("next_action"),
            # The authority the word was read under, carried beside it: the
            # word itself is whatever the row earns today, which is the
            # delivered one while a promotion's head is on no branch yet.
            "promotion_recorded": True,
        }

    # The working bucket is keyed on a process that is genuinely still alive,
    # never on the record phase alone: a run whose process died at any phase it
    # held — the starting phase included — has stopped working regardless of the
    # label the last writer left behind. classify_pointer has already checked
    # the process table, so a dead process falls through to the abandoned state
    # a coordinator must act on instead of the stale working label. A manifest
    # that has reached a verdict likewise cannot keep a run in working, so the
    # terminal readings are arbitrated before any working state is chosen. The
    # classifier also defers complete and failed reports while the pointer says
    # their process is alive, so this reducer consumes that decision instead of
    # deriving a second verdict from the manifest.
    if classification == "scoring":
        state = "completed_unpromoted"
    elif classification in {"promotable", "completed_unpromoted"}:
        state = "complete"
    elif classification == WAITING_STATUS:
        # A declared external wait stays in the waiting family even when it has
        # aged past its expectation — the run has not failed, so the fleet keeps
        # counting it as waiting rather than blocked. The age is the news, and
        # the news is carried by the action marker on the row a reader sees.
        state = "wait-aged" if row.get("wait_overdue") else WAITING_STATUS
    elif classification == "paused":
        # A paused run is a member of the waiting family: nothing needs a
        # person, so it renders under the same calm verb as a declared external
        # wait and its classifier detail names what lifts it. Rendering it as
        # its own grid word would need a second routing route with no reader
        # benefit — the distinction that matters is that it is not blocked.
        state = WAITING_STATUS
    elif classification == INTERRUPTED_RUN_PHASE:
        # The compatibility watch vocabulary does not yet expose interruptions
        # as their own column, so the run keeps the blocked word while the row's
        # recovery classification and action retain the precise cause.
        state = "blocked"
    elif classification == "cut-off":
        # A run a worker's own exit ended before a verdict is a state a reader
        # has to add up: its recovery class is in the vocabulary the four fleet
        # buckets partition, so it is rendered as that word rather than hidden
        # inside blocked, where the counter could not tell it from a halt that
        # needs a decision.
        state = "cut-off"
    elif classification in {"blocked", "failed"}:
        # A provider refusal blocks even though no manifest reached a verdict:
        # the process is gone, but the stop is triageable and resumable once
        # the limit lifts, so it reads as a block rather than an abandonment.
        state = classification
    elif classification == "unreadable":
        # A manifest that is present but unreadable is neither a delivery nor
        # an absence, so the run reads as unreadable rather than falling into
        # the abandoned bucket the liveness checks below would assign it.
        state = "unreadable"
    elif classification == "exited-unfinished":
        # The worker's recorded exit ended the run with its work committed
        # while the manifest still reads a working status. Nothing about the
        # stop is unresolved, so the row is neither a block nor an abortion:
        # it reads as its own state and the clause names the verdict word the
        # record still needs.
        state = "exited-unfinished"
    elif str(row.get("recovery_classification") or "") == "unwritten":
        # The compatibility state stays non-terminal while the typed surface
        # names that the worker never replaced its template. This keeps a
        # placeholder from satisfying a terminal fence without inventing a
        # second attention vocabulary in the run registry.
        state = "running"
    elif phase == "stopped":
        state = "stopped"
    elif alive is False:
        # Abandoned means the worker died with nothing of the run surviving it.
        # A dead process whose manifest reported it was still working, or whose
        # worktree carries commits past its base, left work that outlived the
        # process: the classifier reads it running, and this reducer must not
        # paint the same run dead or the pane would disagree with the reader.
        if classification == "running" and (
            (row.get("manifest_status") or "") in NON_TERMINAL_MANIFEST_STATUSES
            or row.get("commits_beyond_base")
        ):
            state = "working"
        else:
            state = "abandoned"
    elif classification == "running" or phase in {"working", "running"}:
        state = "dispatched" if phase == "starting" else "working"
    else:
        state = classification or phase or "unknown"

    # A held row is drawn by whose move lifts its hold, and the counter reads
    # the same fact rather than a second reading of the classification. A
    # request the queue parked sits in the waiting pane; only a coordinator's
    # hold is drawn "needs you", and its row carries the act that lifts it.
    held_clause = ""
    # The command a row hands a reader is the classifier's own, carried through
    # untouched for every row a coordinator acts on. Only the two held readings
    # below change it, because only they answer whose move lifts the hold.
    next_action = row.get("next_action")
    written_hold = pointer.get("queue_hold")
    held_row = str(row.get("recovery_classification") or "") == "held"
    if held_row and isinstance(written_hold, Mapping):
        if hold_owner(pointer) == HOLD_LIFTED_BY_COORDINATOR:
            next_action = _coordinator_hold_next_action(pointer, row)
            held_clause = _coordinator_hold_clause(pointer, next_action)
            state = "blocked"
        else:
            # The queue or the clock lifts it, so nothing in the row is the
            # coordinator's to do and the row hands no command: the release the
            # classifier names for a held pointer would launch over the
            # admission pass's own release path, and the wait ends without it.
            #
            # A request parked before launch is back in the lane's queue, which
            # is the word and the cell a reader already reads a queued request
            # in; a run the lane's window stopped once it had launched reads as
            # the wait it is rather than claiming a slot it already held.
            next_action = None
            state = "queued" if stored_phase == "held" else WAITING_STATUS
    elif held_row:
        # A held phase with no readable hold record keeps the pane's own held
        # word, which the vocabulary already files as a wait, and hands no
        # command: the release the classifier names would launch over the
        # admission pass's release path, and nothing on the row says a
        # coordinator's move is what ends the wait.
        #
        # A block the worker's own manifest reports keeps the word that block
        # already earned. The lane's refusal gates *when* the blocker can be
        # worked and never lifts it, so painting such a row as a wait would
        # hide the reader's work behind a clock that answers a different
        # question — the same reason the classification keeps the manifest's
        # reason beside the refusal rather than in place of it.
        next_action = None
        manifest_blocked = str(row.get("manifest_status") or "") == "blocked"
        if stored_phase != "held" and not manifest_blocked:
            state = WAITING_STATUS

    # A dead worker is a row on the snapshot that observes the death, never one
    # held behind the stall window. The deferrals above read a non-terminal
    # manifest or retained commits as the worker's own last word, and that word
    # was written before the process ended; the process table has now falsified
    # it, so the deferral stops here. Which end this was is the stream's to say:
    # a last record of result is a turn that ran to its own conclusion, whose
    # remedy is to continue it, while any other last record is a death
    # mid-turn, whose cause a reader has to see before choosing a recovery.
    # The row then reads as the classifier's interrupted run — the reading it
    # already owns for a worker that died — rather than as a second vocabulary
    # this reducer would have to keep in step.
    death_reason = None
    ended_without_manifest = False
    stranded_attempt = False
    if alive is False and state in ("dispatched", "working"):
        if _attempt_awaits_its_worker(pointer):
            # The pointer's dead pid is an earlier attempt's process: a resume
            # has published the current attempt's identity and retired the
            # record of the attempt that ran it, while the attempt now starting
            # has registered no worker yet. Nothing about that pid's absence
            # speaks for this attempt, so the run holds the state a launch with
            # no worker record is already given, on that launch's own bound,
            # instead of reading as a turn that ended.
            stranded_attempt = _resumed_launch_is_stranded(pointer, now_seconds=moment)
            state = "launch-failed" if stranded_attempt else "starting"
        else:
            last_record_type = _newest_stream_last_record_type(pointer)
            if last_record_type == STREAM_RESULT_RECORD_TYPE:
                # The worker's process ended after a successful result record and
                # before a terminal manifest: its turn concluded and the record
                # that says so is on disk. Nothing was lost, the session is
                # resumable, and the reading names that rather than the mid-turn
                # death a stalled row would report — a resumable turn has no
                # session to conclude rather than one whose turn was cut off.
                ended_without_manifest = True
                state = "blocked"
            elif last_record_type is not None:
                death_reason = _process_exit_reason(pointer, last_record_type)
                state = "blocked"

    detail = str(row.get("detail") or "")
    for prefix in (
        "the worker manifest reports blocked: ",
        "the worker manifest reports failed: ",
    ):
        if detail.startswith(prefix):
            detail = detail[len(prefix) :]
            break

    # The stream-silence reading is the only part of a verdict that moves with
    # the clock rather than with a file, so it is isolated behind a pure
    # helper and its inputs are exposed on the verdict below. A producer that
    # reuses a snapshot recomputes the silence from the stream's own stat and
    # re-derives exactly this decision without reading anything again.
    stall_base_state = state
    stall_base_detail = detail
    quiet_seconds = None
    stall_window = _stall_window_seconds(row, stall_seconds)
    stall_pause_reason = None
    stall_process_state = None
    if death_reason is not None:
        # The classifier's clause for this record says the run was still
        # working when the process ended, which is the reading this branch
        # exists to replace; the death row states the end it observed instead.
        detail = death_reason
    elif stranded_attempt:
        # The run held a claim its attempt's own launch never backed, so the
        # clause names what is missing and the reason the pointer is read that
        # way, rather than leaving the classifier's clause about the finished
        # process that preceded it.
        detail = _stranded_attempt_clause(pointer)
    elif state in ("dispatched", "working"):
        # A run stops progressing whether it dies during dispatch or mid-work,
        # so the stall check has to reach every non-terminal state a pointer
        # can sit in — gating it on "working" alone left a run killed before
        # its phase ever advanced past "starting" permanently exempt.
        quiet_seconds = _run_stream_quiet_seconds(pointer, now_seconds=moment)
        # A quiet stream is a hang only when nothing is waiting. An alive
        # worker sitting in a bounded wait — a sleep, a peer read, a task
        # wait, a rejected window, or a rate-limit retry loop — wakes itself,
        # so it pauses rather than stalling; a genuinely hung process with none
        # of those still stalls and is not weakened here. The stall word covers
        # three situations whose remedies differ: a live worker in a long quiet
        # step needs nothing, a dead one needs a resume, and one whose liveness
        # nothing established needs the check a reader would otherwise run by
        # hand. Death is claimed only where something observed it, and two
        # things can: a pid checked on this host and found dead, or the
        # supervisor's exit record.
        stall_pause_reason = _stall_wait_reason(pointer)
        stall_process_state = _process_reading(
            alive,
            liveness_proven=row.get("liveness_proven") is True,
            exit_record=row.get("exit_record"),
        )
        state, detail = _stall_reading(
            state,
            "",
            quiet=quiet_seconds,
            window=stall_window,
            pause_reason=stall_pause_reason,
            process_state=stall_process_state,
        )
        stall_base_detail = ""
    elif state not in EXPLAINED_STATES:
        # Named as the states that MAY explain themselves rather than the ones
        # that may not. An allow-list of states to clear leaves every state
        # added later carrying whatever the classifier attached, which makes
        # routine progress read as a warning.
        detail = ""

    recovery_classification = str(row.get("recovery_classification") or state)
    recovery_verb = str(row.get("recovery") or "")
    lifting_condition = row.get("lifting_condition")
    if death_reason is not None:
        # A death row carries the classifier's own word for a worker that died,
        # so the cause and remedy a reader sees match what every other surface
        # already calls it rather than a second vocabulary composed here.
        recovery_classification = INTERRUPTED_RUN_PHASE
        recovery_verb = RECOVERY_VERBS[INTERRUPTED_RUN_PHASE]
    elif ended_without_manifest:
        # The classifier's clause for this pointer is about the commits that
        # survived the process; this state is about the end itself, so the
        # reading names the result record that says the turn ended. The end is
        # the clause's own first words because the row is cut to its head: a
        # reader who sees only that much still learns which end this was, and
        # the remedy that follows from it.
        recovery_classification = "ended-without-manifest"
        recovery_verb = RECOVERY_VERBS["ended-without-manifest"]
        lifting_condition = None
        detail = (
            "turn ended: the worker's process exited after a successful result "
            "record and no terminal manifest followed; the run is resumable "
            "rather than stalled"
        )
    elif stranded_attempt:
        # A launch that spawned nothing is the launch-failed reading rather
        # than a death of the attempt that ran before it, so the reason and the
        # remedy a reader sees are the ones this vocabulary already carries for
        # a launch that reached no worker.
        recovery_classification = "launch-failed"
        recovery_verb = RECOVERY_VERBS["launch-failed"]
        lifting_condition = None
    elif state == "stalled":
        recovery_classification = "stalled"
        recovery_verb = RECOVERY_VERBS["stalled"]
        lifting_condition = None
    elif state == "wait-aged":
        recovery_classification = "wait-aged"
        recovery_verb = RECOVERY_VERBS["wait-aged"]
    elif state == WAITING_STATUS and classification == "running":
        recovery_classification = "paused"
        recovery_verb = RECOVERY_VERBS["paused"]
        lifting_condition = detail
    if held_clause:
        # A coordinator's hold names the act that lifts it, on the row a reader
        # acts from rather than in a separate command surface.
        detail = held_clause
        lifting_condition = held_clause

    return {
        "state": state,
        "detail": detail,
        "recovery_classification": recovery_classification,
        "recovery": recovery_verb,
        "lifting_condition": lifting_condition,
        # The command this row hands a reader, decided once here: the
        # classifier's own for every row, the coordinator's act for a hold of
        # its own, and none for a hold the queue or the clock lifts.
        "next_action": next_action,
        # The stream-silence inputs, carried so a producer that reuses a
        # snapshot can re-derive the same reading from the stream's stat alone.
        # ``stall_base_state`` is None for a verdict the silence reading never
        # touched, which is what marks a snapshot whose state needs no refresh.
        "stall_base_state": stall_base_state if quiet_seconds is not None else None,
        "stall_base_detail": "" if quiet_seconds is not None else None,
        "stall_window_seconds": stall_window,
        "stall_pause_reason": stall_pause_reason,
        "stall_process_state": stall_process_state,
        "stall_quiet_seconds": quiet_seconds,
        # The pointer's own word, taken without a committed ledger row behind
        # it. The fold reads this to tell a reading worded by the run's own row
        # from one the pointer alone supports.
        "promotion_recorded": False,
    }


def _quiet_clock_latest(record: Mapping[str, Any], *, moment: float) -> float:
    """The latest write instant a run's stream evidence offers, by stat alone.

    The same clock ``runs._stream_quiet_seconds`` falls back to: the pointer's
    own log, then the pointer's mtime, then the run's creation. Read here as an
    absolute instant rather than a delta so a producer reusing a snapshot can
    recompute the silence at a later moment without reading the file again.
    """
    stream = Path(str(record.get("log_path") or ""))
    try:
        if stream.is_file():
            return stream.stat().st_mtime
    except OSError:
        pass
    run_id = str(record.get("run_id") or "")
    if run_id:
        pointer = runs.pointer_path(run_id)
        try:
            if pointer.is_file():
                return pointer.stat().st_mtime
        except OSError:
            pass
    created = parse_utc(str(record.get("created_at") or ""))
    return moment if created is None else created.timestamp()


def _snapshot_reuse_key(record: Mapping[str, Any]) -> str | None:
    """The identity of every input a run's classification is a function of.

    The classification's own composition, as :func:`_classification_inputs`
    resolves it: the pointer, manifest, stream, the run's exit, worker and
    attempt records, the review store's candidates for this run, and the
    worktree's git head. A review landing on a reviewer's target, or its head
    moving, drops the snapshot exactly as it moves the classification. The
    promotion ledger row joins the composition because a promotion writes it
    while the pointer still exists and no other input moves with it. Liveness
    is deliberately not here: it is not a file, so the reuse path reads it
    fresh through the shared host-gated reader.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    log = Path(str(record.get("log_path") or ""))
    parts = [_classification_key(_classification_inputs(record, log))]
    # The newest stream a run has may differ from the pointer's own log once a
    # resume or a lane change writes beside it; its identity joins the key so a
    # record appended to a resumed stream drops the snapshot.
    found = _record_newest_stream(record)
    parts.append(
        f"stream={_file_identity(found[0]) if found is not None else 'absent'}"
    )
    project = str(record.get("project") or "")
    repo = str(record.get("repo") or "")
    if project and repo:
        from reckon import ledger as ledger_module

        try:
            promote = ledger_module.run_path(project, run_id, repo)
        except (OSError, ValueError):
            promote = None
        parts.append(
            f"promote={_file_identity(promote) if promote is not None else 'absent'}"
        )
    from .promotion_requests import _receipt_path, _request_path

    parts.append(f"promotion-request={_file_identity(_request_path(run_id))}")
    parts.append(f"promotion-receipt={_file_identity(_receipt_path(run_id))}")
    return "|".join(parts)


_SNAPSHOT_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}
# The cache has to hold every live run of the project at once, or a poll
# recomputes the runs it just evicted: each recomputation classifies a run from
# its streams, so a fleet one run over the bound re-reads streams every poll.
# A snapshot is a small mapping, so the bound sits well above any fleet this
# process watches and exists only to stop a leak.
_SNAPSHOT_CACHE_LIMIT = 4096
# A trim removes this share of the bound, so the directory checks it costs are
# paid once per that many stores rather than on every store past the bound.
_SNAPSHOT_CACHE_TRIM = 8


def _remember_snapshot(
    run_id: str,
    key: str,
    snapshot: dict[str, Any],
    *,
    cache: dict[str, tuple[str, dict[str, Any]]] | None = None,
) -> None:
    """Store one run's snapshot, keeping the cache bounded.

    Re-storing a run moves it to the most-recent position: a plain assignment
    keeps a key at its original insertion place, so a run stored early and
    updated every poll would sit at the front and be the first evicted by a
    busy process once the cache filled — the entry the poll just wrote.
    """
    store = _SNAPSHOT_CACHE if cache is None else cache
    store.pop(run_id, None)
    store[run_id] = (key, snapshot)
    if len(store) <= _SNAPSHOT_CACHE_LIMIT:
        return
    # Past the bound, runs whose directory has gone are dropped first, then the
    # oldest entries down to a margin below the bound. The margin is what keeps
    # this from running on every store: without it each store past the bound
    # checked every cached run's directory, which on a fleet larger than the
    # bound was one directory check per pair of runs per poll.
    for rid in list(store):
        if rid != run_id and not runs.run_dir(rid).is_dir():
            del store[rid]
    target = _SNAPSHOT_CACHE_LIMIT - _SNAPSHOT_CACHE_LIMIT // _SNAPSHOT_CACHE_TRIM
    while len(store) > target:
        oldest = next(iter(store))
        if oldest == run_id:
            break
        store.pop(oldest)


# The whole classification row behind each run's snapshot, under the reuse key
# it was taken at. A snapshot keeps only what a ticker compares, while a reader
# of the same pass that needs the full row -- the live-work reading of a
# terminal run's own duties -- would otherwise classify every run again. The
# row is valid exactly while its snapshot is, so it is held under the same key
# and served only on a poll that also confirmed the liveness reading.
_CLASSIFICATION_ROWS: dict[str, tuple[str, dict[str, Any]]] = {}


def hold_classification_row(run_id: str, key: str, row: Mapping[str, Any]) -> None:
    """Keep one run's full classification row under the reuse key it was taken at."""
    if not run_id or not key:
        return
    _CLASSIFICATION_ROWS.pop(run_id, None)
    _CLASSIFICATION_ROWS[run_id] = (key, dict(row))
    while len(_CLASSIFICATION_ROWS) > _SNAPSHOT_CACHE_LIMIT:
        _CLASSIFICATION_ROWS.pop(next(iter(_CLASSIFICATION_ROWS)))


def _held_classification_row(run_id: str, key: str) -> dict[str, Any] | None:
    held = _CLASSIFICATION_ROWS.get(run_id)
    if held is None or held[0] != key:
        return None
    return held[1]


def _fresh_liveness(pointer: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """The process readings a snapshot reports, taken fresh from the process table.

    The same host-gated reading classify_pointer composes: liveness through
    ``local_liveness``, and — only where this host issued the pid — whether
    anything still runs beneath the worker. A signal-0 probe, not a storage
    read, so a poll over a run whose files have not moved takes it rather than
    trusting the reading the previous poll happened to observe.
    """
    alive, proven = local_liveness(pointer)
    descendant: Any = None
    if proven and alive is True:
        worker_pid = (
            _worker_record_pid(pointer)
            if _worker_record_liveness(pointer) is True
            else None
        )
        if worker_pid is None:
            worker_pid = _int_or_none(pointer.get("pid"))
        descendant = _live_descendant(worker_pid) if worker_pid is not None else None
    return (alive, proven, descendant)


def _refresh_snapshot(
    snapshot: Mapping[str, Any], *, moment: float, stall_seconds: int
) -> dict[str, Any]:
    """Re-derive a reused snapshot's clock-derived fields from its stats.

    Everything a snapshot carries was read from files that have not moved, so
    only the silence — the one reading that grows with the clock — is
    recomputed, from the stream instant and the attempt clock already recorded
    on the snapshot and the moment this poll reports. The state and detail are
    then re-derived through the same helper the full recompute uses, so a
    reused snapshot can never disagree with one classified afresh at the same
    moment.

    The window the silence is judged against is recomputed from the calling
    producer's own ``stall_seconds`` rather than read from the frozen snapshot.
    A snapshot is served under a reuse key that does not carry the window, so
    two producers watching one unchanged run with different windows reach the
    same entry; each must judge the run against its own window or one caller's
    verdict leaks into the other's. Everything :func:`_stall_window_seconds`
    reads travels on the snapshot — the liveness pair and the declared budget —
    so the recomputation sees exactly the inputs the full classification saw,
    and the reuse key is left unchanged.
    """
    refreshed = dict(snapshot)
    window = _stall_window_seconds(snapshot, stall_seconds)
    refreshed["stall_window_seconds"] = window
    stream_seconds = snapshot.get("stall_stream_seconds")
    launch_seconds = snapshot.get("stall_launch_seconds")
    quiet: int | None = None
    if stream_seconds is not None or launch_seconds is not None:
        candidates = [
            moment - seconds
            for seconds in (stream_seconds, launch_seconds)
            if seconds is not None
        ]
        quiet = max(0, int(min(candidates)))
    refreshed["quiet_seconds"] = quiet
    base_state = snapshot.get("stall_base_state")
    if base_state is not None:
        state, detail = _stall_reading(
            str(base_state),
            str(snapshot.get("stall_base_detail") or ""),
            quiet=quiet,
            window=window,
            pause_reason=snapshot.get("stall_pause_reason"),
            process_state=snapshot.get("stall_process_state"),
        )
        refreshed["state"] = state
        refreshed["detail"] = detail
    return refreshed


def _admitted_from(pointer: Mapping[str, Any]) -> str:
    """The queued request a launched run continues, or an empty string."""
    named = str(pointer.get("admitted_from") or "")
    if named:
        return named
    request = runs.dispatch_field(pointer, "admit_request")
    if isinstance(request, Mapping):
        return str(request.get("run_id") or "")
    return ""


def _compute_watch_snapshot(
    pointer: Mapping[str, Any],
    *,
    moment: float,
    stall_seconds: int,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    rows: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reduce one pointer to the state and reason a ticker compares.

    ``pointers`` is the sweep's own read of the live pointers, handed on to
    :func:`classify_pointer` so a row that recognises a review in flight reads
    the population the sweep already holds instead of listing the directory
    once per row. A sweep that passes none classifies exactly as before.
    ``rows``, when given, receives the full classification row by run id.
    """
    row = classify_pointer(
        pointer,
        now_seconds=moment,
        stale_after_seconds=stall_seconds,
        **({"pointers": pointers} if pointers is not None else {}),
    )
    if rows is not None:
        rows[str(row.get("run_id") or pointer.get("run_id") or "")] = row
    from reckon.crew.stage_receipts import observe_review_delivery

    observe_review_delivery(pointer, pointers=pointers)
    # Which repair records count as open is the reflex's own question, so it is
    # asked of the owner of that reading rather than answered here. The import
    # is deferred because this module is reachable from the reflex's own import
    # chain, and only the call needs the answer.
    from reckon.crew import obligations

    repair_round = obligations._repair_round_in_flight(
        pointer, process_alive=row.get("process_alive")
    )
    verdict = row["fleet_verdict"]

    # The absolute instants the silence is measured between, resolved once
    # here so a reused snapshot can recompute it from the stream's stat at a
    # later moment without re-listing the run directory.
    found = _record_newest_stream(pointer)
    if found is not None:
        stream_seconds: float | None = found[1]
        stall_stream_path: str | None = str(found[0])
    else:
        stream_seconds = _quiet_clock_latest(pointer, moment=moment)
        stall_stream_path = None
    attempt_started = _attempt_started_seconds(pointer)
    launch_seconds = (
        attempt_started
        if attempt_started is not None
        else _quiet_clock_latest(pointer, moment=moment)
    )

    # What ran it, as facts rather than a display string. The alias and effort
    # spelling were decided at dispatch and frozen onto the pointer; a later
    # configuration edit must not restate what ran, so the facts are read from
    # the record. Composition is the renderer's, so the model and effort travel
    # separately and the monitor decides how they read.
    agent_map = (
        pointer.get("agent") if isinstance(pointer.get("agent"), Mapping) else {}
    )
    repair_at, repair_reason = _status_repair_facts(pointer)
    return {
        "run_id": str(row.get("run_id") or ""),
        "node": str(row.get("node") or row.get("run_id") or "unknown"),
        # The project the run belongs to, carried on the snapshot so the
        # departure fold can resolve the ledger that decides its word when its
        # caller supplies no reader. A snapshot written before this field existed
        # carries none, which leaves a departure's record unknown and therefore
        # departed rather than promised as promoted.
        "project": str(pointer.get("project") or ""),
        # The dispatching session, so a reader can tell its own fleet from a
        # peer's on a stream that is necessarily project-wide.
        "session": str(pointer.get("session") or ""),
        # The queued request this run was admitted from, so the fold reads that
        # request's disappearance as this run continuing it. A run launched by
        # an admission pass that predates the field names it through the
        # request the pass stamps on it afterwards.
        "admitted_from": _admitted_from(pointer),
        "lane": row.get("lane"),
        "model_key": row.get("model_key"),
        "backend": str(agent_map.get("backend") or "").strip(),
        "model": str(agent_map.get("model") or "").strip(),
        "effort": str(agent_map.get("effort") or "").strip(),
        "alias": str(agent_map.get("alias") or "").strip(),
        # What kind of work it is, on the record the same way. Read beside the
        # agent because the two describe the same run and are reduced the same
        # way — the snapshot carries the raw spelling and the renderer narrows
        # it to fit its column.
        "role": _pointer_role(pointer),
        # Whether a repair round for this run has a worker answering it, so the
        # counter can read a run that the review sent back to work as working
        # while its manifest still carries the verdict it delivered. Which
        # records count as open is the reflex's own question, so it is asked of
        # the owner of that reading rather than answered a second time here.
        "repair_in_flight": repair_round is not None,
        # Whether this run is a shadow of a committed primary. Dispatch decides
        # shadowship at launch and writes the lineage onto the pointer; the
        # renderer dims a shadow row end to end from that fact, so the snapshot
        # carries it under its own name rather than as a flattened display flag.
        "lineage": pointer.get("lineage"),
        "state": verdict["state"],
        # Whether that word came from the run's own committed ledger row rather
        # than from the pointer. The two are not the same fact: a promotion
        # whose head is on no branch yet reads as delivered, so the fold cannot
        # recognise a settled run from its word alone. Carried beside the word
        # so a departure or a stale pointer reading can be judged against the
        # authority that worded it.
        "promotion_recorded": bool(verdict.get("promotion_recorded")),
        "delivery": row.get("delivery"),
        "classification": row["classification"],
        "process_alive": row["process_alive"],
        "liveness_proven": row["liveness_proven"],
        # The descendant reading the stall window is widened by, carried so a
        # producer that reuses a snapshot can compare the reading it was built
        # from with a fresh one and drop the entry when the child ends.
        "process_descendant_alive": row.get("process_descendant_alive"),
        # The declared allowance the stall window widens by when a child is
        # live under the worker, carried so a producer that reuses this
        # snapshot recomputes the same window the full classification did
        # rather than reading the one frozen onto the entry.
        "budget_seconds": row.get("budget_seconds"),
        # The declared allowance in the fleet's own spelling, beside the
        # resolved seconds above. The two answer different readers: the stall
        # window compares a span numerically, while a row that names the
        # allowance a run was dispatched under must read as it was declared
        # ("30m"), which a bare second count does not.
        "time_budget": str((pointer.get("node") or {}).get("time_budget") or ""),
        "recovery_classification": verdict["recovery_classification"],
        "recovery": verdict["recovery"],
        "lifting_condition": verdict.get("lifting_condition"),
        "resets_at": row.get("resets_at"),
        "next_action": verdict.get("next_action"),
        # The full, untruncated reason. The bounded clause a reader can act on
        # is derived from it at render time, so nothing here is shaped for the
        # grid before it is stored.
        "detail": verdict["detail"],
        # The fact a block's glyph is derived from. Only a "blocked" state
        # carries a marker; a run entering any other state has nothing for the
        # reader to answer or read a manifest for.
        "needs_help_complete": row.get("needs_help_complete"),
        "wait_overdue": row.get("wait_overdue"),
        # The rest of a declared wait travels beside its probe's verdict:
        # whether the condition probe has run at all and what it last observed,
        # the horizon the wait was declared against, and the brief a resumed
        # worker reads. A run that declares no wait has taken no measurement, so
        # None is the explicit unmeasured state and a zero never stands in for
        # one.
        "wait_condition_state": row.get("wait_condition_state"),
        "wait_observed": row.get("wait_observed"),
        "expected_horizon_seconds": (row.get("external_wait") or {}).get(
            "expected_horizon_seconds"
        ),
        "resume_brief": (row.get("external_wait") or {}).get("resume_brief"),
        # The manifest facts the fold needs to detect a rewrite: the effective
        # status (empty while a live process defers a terminal report, so a
        # deferred report never reads like a verdict), the commit list, and the
        # content digest that distinguishes a changed rewrite from a touch.
        "manifest_status": str(row.get("manifest_status") or ""),
        "manifest_commits": list(row.get("manifest_commits") or []),
        "manifest_digest": row.get("manifest_digest"),
        # The coordinator's own status repair, when one is recorded for this
        # run: the instant it was written and the reason it named. Carried so
        # the fold can tell the transition the repair caused, stamp it, and
        # let the stream withhold a row that coordinator already made.
        "status_repair_at": repair_at,
        "status_repair_reason": repair_reason,
        # The clock-derived inputs, carried so a producer that reuses this
        # snapshot recomputes the silence from the stream's stat alone rather
        # than re-reading or re-listing anything.
        "quiet_seconds": verdict.get("stall_quiet_seconds"),
        "stall_base_state": verdict.get("stall_base_state"),
        "stall_base_detail": verdict.get("stall_base_detail"),
        "stall_window_seconds": verdict.get("stall_window_seconds"),
        "stall_pause_reason": verdict.get("stall_pause_reason"),
        "stall_process_state": verdict.get("stall_process_state"),
        "stall_stream_seconds": stream_seconds,
        "stall_launch_seconds": launch_seconds,
        "stall_stream_path": stall_stream_path,
    }


def _with_stuck_verdict(
    snapshot: Mapping[str, Any],
    pointer: Mapping[str, Any],
    *,
    passes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach the one stuck verdict to a snapshot, read from its live pointer.

    The verdict is recomputed on every observation rather than frozen into the
    reusable snapshot. A snapshot is reused while every file it was classified
    from is untouched, and neither input to this verdict is a file: a phase's
    age crosses the stuck phase's bound on the clock, and the admission pass log
    appends between polls. A stuck cell reading either of those an hour stale
    would report an alarm that has cleared, or miss one that has just started.
    ``passes`` is the caller's own read of the pass history, taken once for the
    whole beat and handed to every row. Left unset, each call reads the log
    itself, which suits a single-row caller and not a sweep: the reader's own
    contract is one reading per view, so a sweep that omitted it would read the
    log once per row per beat.
    """
    verdict = dict(snapshot)
    verdict["stuck"] = runs.stuck_verdict(pointer, passes=passes)
    return verdict


def _watch_snapshot(
    pointer: Mapping[str, Any],
    *,
    moment: float,
    stall_seconds: int,
    cache: dict[str, tuple[str, dict[str, Any]]] | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    passes: Sequence[Mapping[str, Any]] | None = None,
    rows: dict[str, tuple[str, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Reduce one pointer to the state and reason a ticker compares.

    ``rows``, when given, receives this run's reuse key and its full
    classification row as this poll validated them, or the key alone when the
    snapshot was served and no row is held for it. A later reader of the same
    pass classifies from that entry instead of from scratch.

    ``pointers`` is the population this snapshot is one row of, when the
    caller took its own read of the live pointers for the whole sweep; it
    travels to :func:`_compute_watch_snapshot` so no row re-lists the
    directory. A caller with one pointer passes none.

    A run whose classification inputs are all unchanged since the last poll
    serves its previous snapshot: only the silence is recomputed, from the
    stream's stat and the poll's own moment. Any change to an input, or a
    liveness change the snapshot reports, drops the entry and a full
    classification is taken again. ``cache`` is the producer's own store, so a
    cache never carries an answer across two independently armed watchers; the
    module-level cache serves callers that pass none.
    """
    store = _SNAPSHOT_CACHE if cache is None else cache
    run_id = str(pointer.get("run_id") or "")
    served = store.get(run_id)
    key = _snapshot_reuse_key(pointer)
    if run_id and served is not None and key is not None and served[0] == key:
        stored = served[1]
        # A snapshot is reused only while the process reading it was built from
        # still holds. Liveness is not a file: a worker can die, or a child it
        # was waiting on can end, with every file untouched, and the row must
        # change on the poll that observes it. The probe is taken every poll,
        # through the same host-gated reader classify_pointer uses.
        if _fresh_liveness(pointer) == (
            stored.get("process_alive"),
            stored.get("liveness_proven"),
            stored.get("process_descendant_alive"),
        ):
            if rows is not None:
                rows[run_id] = (key, _held_classification_row(run_id, key))
            return _with_stuck_verdict(
                _refresh_snapshot(stored, moment=moment, stall_seconds=stall_seconds),
                pointer,
                passes=passes,
            )
    taken: dict[str, dict[str, Any]] = {}
    snapshot = _compute_watch_snapshot(
        pointer,
        moment=moment,
        stall_seconds=stall_seconds,
        pointers=pointers,
        rows=taken,
    )
    refreshed = _refresh_snapshot(snapshot, moment=moment, stall_seconds=stall_seconds)
    if run_id and key is not None:
        _remember_snapshot(run_id, key, refreshed, cache=store)
        row = taken.get(run_id)
        if row is not None:
            hold_classification_row(run_id, key, row)
        if rows is not None:
            rows[run_id] = (key, _held_classification_row(run_id, key))
    return _with_stuck_verdict(refreshed, pointer, passes=passes)


#: How far past its declared allowance a still-running worker is before it is
#: told. The runaway threshold is twice the budget, which sits at the p95 of the
#: agent-time population and is late enough that most runs have finished or died
#: by then; the soft limit is the message a worker can still act on.
SOFT_BUDGET_MULTIPLE = 1.5

#: The message a run over its soft limit finds in its own directory. It lives
#: beside the run's prompt and manifest because that directory is the one
#: durable place a worker and a coordinator both resolve; a headless worker is
#: never interrupted, so the message is delivered at its next checkpoint rather
#: than pushed into a process that cannot receive one.
BUDGET_NOTICE_NAME = "budget-notice.md"


def budget_notice_path(run_id: str) -> Path:
    """The path a run's budget message is written to, whether or not it exists."""
    return runs.run_dir(run_id) / BUDGET_NOTICE_NAME


def _soft_budget_overrun(
    record: Mapping[str, Any], *, now_seconds: float | None = None
) -> dict[str, Any] | None:
    """Measure a run against its soft limit, or return None while it is inside it.

    The verdict is denominated the way the run's allowance is: a run carrying a
    token budget is charged for the work it generated, so a slow lane inside its
    token allowance is not an overrun however long it took. The wall-clock
    ceiling is read only when the run declares no token budget, where it is the
    one verdict there is.
    """
    from reckon.crew import recovery_stream

    timing = recovery_stream._budget_timing(record, now_seconds=now_seconds)
    budget = timing.get("budget_seconds")
    elapsed = timing.get("elapsed_seconds")
    if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget <= 0:
        return None
    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool):
        return None
    token_budget = timing.get("budget_tokens")
    if token_budget is not None:
        if not timing.get("budget_overrun"):
            return None
        overrun_tokens = int(timing.get("budget_overrun_tokens") or 0)
        generated = timing.get("generated_tokens")
        return {
            "budget_kind": "tokens",
            "budget_tokens": int(token_budget),
            "generated_tokens": generated,
            "budget_overrun_tokens": overrun_tokens,
            "budget_seconds": int(budget),
            "elapsed_seconds": int(elapsed),
        }
    if elapsed <= budget * SOFT_BUDGET_MULTIPLE:
        return None
    return {
        "budget_kind": "seconds",
        "budget_seconds": int(budget),
        "elapsed_seconds": int(elapsed),
        "budget_overrun_seconds": int(elapsed - budget),
        "soft_limit_seconds": int(budget * SOFT_BUDGET_MULTIPLE),
    }


def _budget_notice_text(
    record: Mapping[str, Any], overrun_note: Mapping[str, Any]
) -> str:
    """The message a worker reads at its next checkpoint."""
    node = record.get("node") or {}
    node_id = str(node.get("id") or record.get("run_id") or "this run")
    if overrun_note.get("budget_kind") == "tokens":
        allowance = (
            f"a token budget of {overrun_note['budget_tokens']} generated tokens "
            f"and a {overrun_note['budget_seconds']}s hang ceiling"
        )
        measured = (
            f"{overrun_note.get('generated_tokens')} generated tokens — "
            f"{overrun_note['budget_overrun_tokens']} past the allowance — "
            f"after {overrun_note['elapsed_seconds']}s"
        )
    else:
        allowance = f"a time budget of {overrun_note['budget_seconds']}s"
        measured = (
            f"{overrun_note['elapsed_seconds']}s elapsed, "
            f"{overrun_note['budget_overrun_seconds']}s past the {allowance}"
        )
    lines = [
        f"# Budget overrun — {node_id}",
        "",
        f"This run was dispatched with {allowance} and has {measured}.",
        "",
        "Write the manifest you already hold now, rather than the one you wanted:",
        "set its status, checkpoint and remaining work to what is true at this",
        "moment, so a coordinator can act on it. The run is not being stopped —",
        "its process, session and worktree stay — so land what is complete and",
        "record what is not.",
    ]
    cause = overrun_note.get("budget_overrun_cause")
    if cause:
        rate = overrun_note.get("budget_overrun_rate")
        reference = overrun_note.get("budget_overrun_reference_rate")
        detail = (
            f": {rate} vs {reference} tokens/s on recent same-model runs"
            if rate is not None and reference is not None
            else ""
        )
        lines += ["", f"Measured cause: {cause}{detail}."]
    return "\n".join(lines) + "\n"


def notify_budget_overrun(
    pointer: Mapping[str, Any], *, now_seconds: float | None = None
) -> Path | None:
    """Message one live run that has passed its soft budget.

    Returns the path written, or None when the run is not running, is inside
    its allowance, or was already messaged. The message is written exactly
    once per run: an exclusive create is what makes a second producer pass, a
    re-armed seat and a concurrent reader all agree that the run was told.
    Nothing here signals a process — the soft limit exists to inform a worker
    that can still land what it holds, and terminating it is the outcome the
    directive forbids.
    """
    run_id = str(pointer.get("run_id") or "")
    if not run_id:
        return None
    if pointer.get("process_alive") is not True:
        return None
    if str(pointer.get("phase") or "") in _TERMINAL_RUN_PHASES:
        return None
    overrun = _soft_budget_overrun(pointer, now_seconds=now_seconds)
    if overrun is None:
        return None
    # The cause is best-effort: an unreadable reference population leaves the
    # message unnamed in that one respect, and must never stop the message.
    with suppress(Exception):
        from reckon.crew import recovery_stream

        timing = recovery_stream._budget_timing(pointer, now_seconds=now_seconds)
        cause = recovery_stream._budget_overrun_cause(
            pointer, timing, now_seconds=now_seconds
        )
        overrun.update(cause)
    path = budget_notice_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = _budget_notice_text(pointer, overrun)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    stamped = {
        "budget_notice_path": str(path),
        "budget_notice_at": runs._utc_now(),
        **overrun,
    }

    def _stamp(record: dict[str, Any]) -> dict[str, Any]:
        return {**record, **stamped}

    _mutate_pointer(run_id, _stamp)
    return path


# The ordinary three buckets remain unchanged when no external wait exists. A
# waiting bucket appears while at least one declared condition is outstanding,
# keeping healthy waits out of both work-in-progress and needs-action figures.
# Every snapshot belongs to exactly one bucket, so the figures still add up.
FLEET_WORKING_STATES = ("dispatched", "starting", "working", "running")
# Both words say that the ledger settled the run. One records landed commits;
# the other records a completed run with no repository commit to claim.
FLEET_SETTLED_STATES = frozenset({"promoted", "recorded"})
# ``departed`` is the word a departure with no resolvable ledger carries: the
# run has gone and no record says whether it landed. It sits with the delivered
# family here so the state vocabulary names every word the fold can emit, while
# a departing run is still dropped from the counted fleet before the counts are
# taken — the word is known, not counted.
FLEET_UNPROMOTED_STATES = ("complete", "completed_unpromoted", "departed")
FLEET_WAITING_STATES = tuple(sorted(WAITING_STATES))
# The blocked bucket is the action set minus the waiting family. The action set
# is the marker set — every state whose row a reader should look at, an overdue
# wait included — but the counter says what kind of run this is, and an overdue
# wait is still waiting. Count and marker therefore separate on that one
# member: what the number reports as blocked is what a reader must act on
# excluding a run that is legitimately still in the waiting column.
FLEET_BLOCKED_STATES = tuple(sorted(NEEDS_ACTION - WAITING_STATES))

# The phases a request is parked in before launch: the queue owns it, so no
# worker is running and no lane slot will free it on its own. Its wait is the
# fleet's waiting figure rather than an action tally, which is what the pane's
# `q` cell counts. `blocked-upstream` sits here beside `awaiting-upstream`
# because the request is still parked; it asks for a decision, and the stuck
# count is the cell that raises that alarm.
FLEET_PARKED_STATES = frozenset({"awaiting-upstream", "blocked-upstream"})


def _stuck_count(rows: Iterable[Mapping[str, Any]]) -> int:
    """How many of these rows the one stuck verdict calls stuck.

    The verdict is already on each snapshot, written from the live pointer by
    the one function every surface reads, so this counts the alarm rather than
    deriving a second answer. A stuck request keeps the cell its phase belongs
    to, so this figure overlaps the bucket counts by design and never joins
    their sum.
    """
    return sum(1 for row in rows if row.get("stuck"))


def _fleet_counts(
    snapshots: Mapping[str, Mapping[str, Any]],
    *,
    session: str | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Partition the fleet into working, reviewing, blocked, delivered and waiting.

    ``working`` is what a reader means by a live implementation worker, and
    ``reviewing`` is the review work running beside it: a run launched to review
    counts here rather than in ``working``, so a session whose only live run is
    a review does not read as idle. ``blocked`` is everything that has stopped
    progressing and needs the coordinator, a stall or a failure included.
    ``unpromoted`` is delivered work waiting on a gate. ``waiting`` is a run
    whose declared external condition remains outstanding. A run that leaves the
    fleet is in none of them.

    A delivered run whose repair round holds a live attempt counts as working,
    not delivered: the review sent it back to work, and its manifest keeps the
    verdict it delivered until it delivers again.

    ``reviewing`` joins the result only when some run is reviewing, the same way
    ``waiting`` does, so a fleet with no review carries no zero for a reader to
    misinterpret and the figure's presence itself says reviews are running.

    ``session`` narrows the counted population to the runs that session owns,
    using the ownership already persisted on each snapshot; omitted, the
    partition covers the whole fleet, preserving the project-wide reading. A
    legacy snapshot with no recorded owner stays in the counted set: absence
    cannot prove that a live pointer belongs to a peer.
    """
    rows, _peers = _partition_session_rows(snapshots.values(), session)
    states = [str(snapshot.get("state") or "") for snapshot in rows]
    reviewing = sum(
        str(snapshot.get("state") or "") in FLEET_WORKING_STATES
        and str(snapshot.get("role") or "") == REVIEW_ROLE
        for snapshot in rows
    )
    # A delivered run under a live repair attempt is at work again. Only an
    # opening repair record says the round has a worker; the record's own
    # meaning, including which statuses are openings, belongs to the reflex's
    # writer and is read from it here rather than restated.
    repairing = sum(
        str(snapshot.get("state") or "") in FLEET_UNPROMOTED_STATES
        and bool(snapshot.get("repair_in_flight"))
        for snapshot in rows
    )
    buckets = [_bucket_of(state) for state in states]
    # A row is delivered when its own row word says delivered, and the
    # classifier's promotion debt reads only the promotable ones. Counting the
    # fold alone would drop a run whose review is still owed — drawn delivered
    # while it is classified ``scoring`` — out of every cell, so the state the
    # pane draws it with counts here, one row once, and the fold adds the
    # promotable rows the delivered states do not name.
    delivered_rows = sum(
        state in FLEET_UNPROMOTED_STATES
        or str((snapshot.get("delivery") or {}).get("status") or "") == "delivered"
        for snapshot, state in zip(rows, states, strict=True)
    )
    counts = {
        "working": sum(state in FLEET_WORKING_STATES for state in states)
        - reviewing
        + repairing,
        # The two cells a reader acts from are the bucket the row is drawn in,
        # read from the renderer's own partition rather than restated here: the
        # word and the figure cannot disagree if there is one statement of
        # which bucket a state belongs to.
        "blocked": sum(bucket == _HELP_CELL for bucket in buckets),
        "unpromoted": delivered_rows - repairing,
    }
    # The promotion figures join the counts only when some row carries a
    # delivery reading. An empty one is the classifier's "nothing delivered
    # here" rather than a zero to publish, the same way ``reviewing`` and
    # ``waiting`` join the result only when a run is in them: metadata with no
    # reading behind it would sit in a dict of counts as a value that is not a
    # count, and the fleet's figures are read as a partition that adds up to
    # the rows it summarises.
    if any(row.get("delivery") for row in rows):
        from .recovery_classification import delivery_summary

        delivery = delivery_summary(rows, pointers=pointers)
        counts["promotion_queued"] = delivery["promotion_queued"]
        counts["oldest_promotion_position"] = delivery["oldest_promotion_position"]
        counts["oldest_promotion_requested_at"] = delivery[
            "oldest_promotion_requested_at"
        ]
    if reviewing:
        counts["reviewing"] = reviewing
    # A row's bucket is the word it is drawn with, read from the state this
    # module already decided, so the counters and the pane cannot disagree about
    # a held run. A hold whose lifting move is the coordinator's is drawn in the
    # pane's help cell and counted there; one the queue or the clock lifts is
    # drawn waiting and counted here.
    waiting = sum(
        1
        for state, bucket in zip(states, buckets, strict=True)
        if bucket == _WAIT_CELL or state in FLEET_PARKED_STATES
    )
    if waiting:
        counts["waiting"] = waiting
    return counts


def _status_repair_facts(
    record: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """The coordinator's recorded status repair for a run, as (instant, reason).

    A ``crew repair --status`` is a coordinator's own act: it moves a run into a
    halted word the coordinator just chose, so the transition it causes carries
    nothing that coordinator does not already know, and the stream withholds the
    row. The record's instant and reason are read here, onto the snapshot, so
    the fold can stamp the transition the repair caused. Both are None for a run
    with no recorded repair — a repair nothing corroborates stamps nothing.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None, None
    repair = runs.status_repair_record(run_id)
    if not repair:
        return None, None
    stamp = str(repair.get("repaired_at") or "")
    return stamp or None, str(repair.get("reason") or "")


def _status_repaired(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Whether a status repair was written since the previous observation.

    The stamp rides the one transition the repair caused and no later one: the
    repaired instant moves from absent to the record's value, or from one
    repair's instant to the next, and the remembered snapshot then holds the
    same value, so the comparison is false on every observation after. The
    signal is the record's own instant rather than the transition's shape,
    because a repair is a coordinator's act and the fleet cannot otherwise tell
    its transition from the worker's own stop word.
    """
    current_stamp = current.get("status_repair_at")
    return bool(current_stamp) and current_stamp != previous.get("status_repair_at")


def _manifest_rewritten(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> bool:
    """Whether the report beneath an unchanged verdict was replaced.

    A terminal manifest is the worker's own report and the fold emits one
    state change per verdict, so a worker that replaces that report — the
    measured case: an empty-commit failed placeholder overwritten eighteen
    minutes later by the real failed manifest — must still surface, or the
    coordinator holds the first reading forever. The signal is the content
    digest, not the mtime: a digest fires only when the rewrite changed
    something, while mtime alone fires on a touch of identical content, and a
    transition without news is the noise this display exists to avoid. The
    accepted cost is the opposite hole, a legitimate rewrite to byte-identical
    content goes unseen — it carries no news to deliver, so there is nothing
    a reader should be woken for.

    Both readings must be an effective terminal verdict: a live process's
    terminal report is deferred, so its rewrites stay silent until the process
    dies, and an in-progress manifest is progress, not a verdict.
    """
    if str(previous.get("manifest_status") or "") not in TERMINAL_MANIFEST_STATUSES:
        return False
    if str(current.get("manifest_status") or "") not in TERMINAL_MANIFEST_STATUSES:
        return False
    previous_digest = previous.get("manifest_digest")
    current_digest = current.get("manifest_digest")
    return bool(
        previous_digest and current_digest and previous_digest != current_digest
    )


def _ledger_landing_word(project: str, row: Mapping[str, Any]) -> str:
    """A promotion only announces landing once its head reaches primary.

    A ledger row names its project and never its checkout, so the ancestry
    question is asked against the project's registered mount: that is the tree
    the landing puts the row's head on, and asking it nowhere would word every
    landed promotion as still awaiting its merge.
    """
    if not row.get("commits"):
        return "recorded"
    from reckon.crew.dispatch_sections import project_mount_repository
    from reckon.crew.recovery_classification import _promoted_awaiting_merge

    record = {**row, "project": project}
    checkout = project_mount_repository(project)
    if checkout is not None:
        record["repo"] = str(checkout)
    if _promoted_awaiting_merge(record, moment=time.time(), row=row):
        return "complete"
    return "promoted"


class _LedgerRunWordReader:
    """Resolve settled words for departures without decoding the whole ledger."""

    def __init__(self, project: str) -> None:
        self.project = project

    def for_runs(self, departures: Iterable[str] | None = None) -> Mapping[str, str]:
        from reckon import ledger as ledger_module
        from reckon.crew.open_run_index import row_for_run

        if departures is not None:
            words = {}
            for run_id in departures:
                try:
                    row = row_for_run(self.project, run_id)
                except (OSError, ValueError, ledger_module.LedgerError):
                    continue
                if row is not None:
                    words[run_id] = _ledger_landing_word(self.project, row)
            return words
        try:
            recorded = ledger_module.run_ids(self.project)
        except (OSError, ValueError, ledger_module.LedgerError):
            return {}
        targets = recorded if departures is None else recorded.intersection(departures)
        words: dict[str, str] = {}
        aggregate_only: set[str] = set()
        for run_id in targets:
            try:
                path = ledger_module.run_path(self.project, run_id)
                row = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                aggregate_only.add(run_id)
                continue
            except (OSError, ValueError, ledger_module.LedgerError):
                words[run_id] = "recorded"
                continue
            words[run_id] = (
                _ledger_landing_word(self.project, row)
                if isinstance(row, Mapping) and row.get("run_id") == run_id
                else "recorded"
            )
        if aggregate_only:
            try:
                rows, _version = ledger_module.read_records(
                    self.project, with_figures=False
                )
                words.update(
                    {
                        str(row["run_id"]): (_ledger_landing_word(self.project, row))
                        for row in rows
                        if row.get("run_id") in aggregate_only
                    }
                )
            except (OSError, ValueError, ledger_module.LedgerError):
                pass
            words.update(dict.fromkeys(aggregate_only - words.keys(), "recorded"))
        return words

    def __call__(self) -> Mapping[str, str]:
        return self.for_runs()


def _ledger_run_id_reader(project: str) -> _LedgerRunWordReader:
    """Read the ledger only when a departure needs its committed word."""
    return _LedgerRunWordReader(project)


def _departure_recorded_run_ids(
    known: Mapping[str, Mapping[str, Any]],
    departures: Sequence[str],
    ledger_run_ids: Callable[[], Iterable[str] | Mapping[str, str]] | None,
) -> dict[str, str] | None:
    """The recorded departure words a fold resolves against.

    An id-only reader means its ids are promotions, preserving the existing
    direct-call contract. When no reader is supplied, one is resolved from the
    departing run's own project, because a caller holding no
    reader — the published fleet stream builds its transitions without one — has
    no way to tell a promotion from a pointer that vanished, and a word chosen
    without that fact promises a landing nobody recorded. Resolving it here
    rather than at the call site keeps the word's authority: whatever supplied
    the reader, promotion still requires a recorded row.

    A departure whose snapshot names no project leaves the record unknown rather
    than empty, and unknown is answered by the ``departed`` word, never by a
    promotion: the alternative asserts a fact no reader established.
    """
    reader = ledger_run_ids
    if reader is None:
        for run_id in departures:
            project = str(known[run_id].get("project") or "")
            if project:
                reader = _ledger_run_id_reader(project)
                break
    if reader is None:
        return None
    recorded = (
        reader.for_runs(departures)
        if isinstance(reader, _LedgerRunWordReader)
        else reader()
    )
    if isinstance(recorded, Mapping):
        return {str(run_id): str(word) for run_id, word in recorded.items()}
    return {str(run_id): "promoted" for run_id in recorded}


def _departure_word(run_id: str, recorded: Mapping[str, str] | None) -> str:
    """The word a departing run's absence carries.

    A recorded ledger row has first claim, because it settles the run whether
    it carries landed commits or a declared commitless completion. Failing
    that, a marker the run's directory holds from a deliberate discard names the
    departure discarded whatever else is known: the discard is a fact the run's
    own home records, so it outranks a ledger that cannot be resolved. Only when
    no such marker exists does an unresolvable ledger decide the word — the
    caller supplies no reader and the run names no project to resolve one from —
    and then the departure reads ``departed``, which promises neither a landing
    nor a withdrawal. A ledger that resolves and records no row leaves the run
    the bare withdrawal a reaped or hand-removed pointer earns.
    """
    if recorded is not None and run_id in recorded:
        return recorded[run_id]
    if _discard_recorded(run_id):
        return "discarded"
    if recorded is None:
        return "departed"
    return "withdrawn"


def _discard_recorded(run_id: str) -> bool:
    """Whether a deliberate discard has left a marker for this run.

    The marker is read only for a departure and only for a run the ledger does
    not record, so an ordinary observation touches no run directory. Both the
    run's own directory and the shared discards spool are read, so a request
    discarded before it ever launched is corroborated too. An unreadable or
    absent marker answers False: a departure the fleet cannot corroborate takes
    the word that promises nothing.
    """
    from reckon.crew.promotion import discard_recorded

    return discard_recorded(run_id)


def fleet_transitions(
    known: Mapping[str, Mapping[str, Any]],
    current: Mapping[str, Mapping[str, Any]],
    *,
    ledger_run_ids: Callable[[], Iterable[str] | Mapping[str, str]] | None = None,
    handovers: Iterable[str] = (),
    critical_path_coverage: int | None = None,
) -> tuple[
    list[tuple[dict[str, Any], str | None, str, dict[str, Any]]],
    dict[str, dict[str, Any]],
]:
    """Fold one fleet observation into ordered transitions and the next state.

    The counts travel per transition, recomputed after each one is applied,
    because a line's numbers are read as the fleet *at that line*. Stamping one
    batch-wide count on every line of a multi-transition poll describes the end
    of the batch instead: a promotion would report the fleet it had already
    left, and three simultaneous landings would all claim the third one's
    totals.

    Departures first, then arrivals, then state changes — a run removed only by
    its own departure leaves the fleet before the next dispatch is counted into
    its slot, which is the order a reader infers from the numbers. A manifest
    rewrite that leaves the state unchanged is folded after the state changes of
    the same observation: its classification word did not move, so nothing else
    about the fold could have either. A run worded from its terminal ledger row
    settles there: the completion is announced once, a later pointer
    reading cannot move it back to ``dispatched``, and the pointer's own
    disappearance — a gc reap included — emits nothing further for the run.
    Settlement is read from the row, not from the word: a promotion whose
    delivered head no branch carries yet is worded delivered and held exactly
    the same way, moving only to the landed word the row itself earns once a
    branch carries the head.

    An admission pass launches a queued request by releasing its pointer and
    publishing the launch under a new run id, so the request is absent for the
    length of a launch. That absence is not a departure. While a handover
    record names the request — ``handovers`` holds their run ids — the request
    keeps its remembered state. Once any live run names it in
    ``admitted_from`` — whether that run arrived in this observation or an
    earlier one — the request leaves silently and the new run stays in its place.
    A queued request that vanishes with neither is held one observation more
    before it is worded, which covers a handover cleared between this
    observation's two reads.

    Each transition's counts carry ``sessions``: the same partition taken per
    owning session, with the unowned rows under the empty key, so a follower
    scoped to one session reads the figures the fold held at that transition
    rather than re-reading the fleet when it renders.
    """
    if ledger_run_ids is None:
        # The published-stream fold supplies no ledger reader: it is the tick
        # the producer runs to append its transitions to the stream, and the
        # guard in ``_publish_watch_stream`` defers the whole tick when the
        # resolved configuration will not load, so a following reader gets the
        # previous image rather than a transition priced against a layer nobody
        # could read. This read is what lets that guard fire. The reader is
        # strict here only; every other caller of the fold either supplies a
        # ledger reader (the seat's own ticker, which pre-reads the rates and
        # keeps its degradation) or is a direct test of the fold.
        quota_weight.backend_rate_statuses(strict=True)

    running = {run_id: dict(snapshot) for run_id, snapshot in known.items()}
    changes: list[tuple[Mapping[str, Any], str | None, str]] = []

    held_by_admission = {str(run_id) for run_id in handovers}
    # Any live run naming the request counts, whether it arrived in this
    # observation or an earlier one. Admission does not keep the order the
    # launch implies: the launched run's pointer is frequently observed first
    # without ``admitted_from``, gains the field a moment later, and the
    # request's own pointer is released last — so by the time the request
    # vanishes the run that continues it is already known. Reading the field
    # only from arrivals misses that link and words the request withdrawn
    # beside the run that replaced it.
    continued = {
        str(snapshot.get("admitted_from") or "") for snapshot in current.values()
    } - {""}
    departures = []
    for run_id in (item for item in known if item not in current):
        if run_id in continued:
            # The run an admission pass launched from this request arrives
            # below in its place, so the request leaves without a row.
            running.pop(run_id, None)
        elif run_id in held_by_admission:
            # An admission pass holds the request mid-launch: it keeps the
            # state it was remembered in until its launch or its restore.
            pass
        elif _awaits_its_admission(run_id, known[run_id]):
            running[run_id] = {**known[run_id], "departure_deferred": True}
        else:
            departures.append(run_id)
    # A run leaves the fleet for reasons a pointer cannot tell apart on its own:
    # a completion that wrote its ledger row, a deliberate discard that left its
    # marker in the run directory, and a pointer that vanished with nothing
    # recorded behind it — a reaped pointer, a file removed by hand. A reader
    # acts on the word, and each of the three asks for a different response, so
    # the fold resolves all three. A settled word is read from the ledger alone:
    # promoted for recorded commits, recorded for a commitless completion. A discard marker
    # in the run directory names the departure discarded. With neither, a ledger
    # that resolves and records no row leaves the word withdrawn, while a ledger
    # that cannot be resolved leaves it departed — the honest unknown, which
    # promises neither a landing nor a withdrawal. A promotion is never inferred
    # from a missing row's absence, so an unrecorded departure cannot read as
    # work that landed. The ledger is read at most once per observation and only
    # when something departed; a reader the caller cannot supply is resolved
    # from the departing run's own project, and a departure whose snapshot names
    # no project at all still reads departed, because the alternative asserts a
    # fact no reader established.
    if departures:
        recorded = _departure_recorded_run_ids(known, departures, ledger_run_ids)
    else:
        recorded = {}
    for run_id in departures:
        if str(known[run_id].get("state") or "") in FLEET_SETTLED_STATES or (
            _settled_by_ledger(known[run_id])
        ):
            # The run already settled on its terminal ledger row: the landing
            # was announced once, so the pointer's later disappearance — a gc
            # reap included — is not news and emits nothing for the run. The
            # slot is still given up, so a genuine re-dispatch of the same id
            # is read as an arrival rather than suppressed by a stale memory.
            # A promotion whose head no branch carries yet is settled the same
            # way while its row exists: its word is the delivered one, so the
            # row alone says the run is the ledger's to word and not the
            # pointer's to withdraw.
            running.pop(run_id, None)
            continue
        # A departure is its own fact and inherits no clause or marker from the
        # state it left. Carrying one forward reports a block on the line
        # announcing that the block is over.
        departed = {**known[run_id], "detail": "", "needs_help_complete": None}
        changes.append(
            (departed, str(known[run_id]["state"]), _departure_word(run_id, recorded))
        )
    for run_id in (item for item in current if item not in known):
        # A launched run still opens as a dispatch, so the pane's arrival and
        # start rows keep the pair they were built around. A request that has
        # not launched opens in the state its own pointer supports instead:
        # painting every arrival as dispatched drew held and parked work as a
        # worker that had started.
        observed = str(current[run_id].get("state") or "")
        arrival_state = "dispatched" if observed in FLEET_WORKING_STATES else observed
        arrival_state = arrival_state or "dispatched"
        changes.append(
            (
                {
                    **current[run_id],
                    "state": arrival_state,
                    "detail": "",
                    "needs_help_complete": None,
                },
                None,
                arrival_state,
            )
        )
    for run_id in (item for item in current if item in known):
        previous = str(known[run_id]["state"])
        state = str(current[run_id]["state"])
        if previous in FLEET_SETTLED_STATES:
            # A terminal ledger row settles the run: once worded promoted, the
            # run stays promoted whatever the live pointer later reads. The
            # landing was announced once, when the row was written, so a stale
            # or superseded pointer that reads ``dispatched`` is not news and
            # cannot drive the row back — holding the promoted word is what
            # stops the row flapping between the two.
            continue
        if _settled_by_ledger(known[run_id]) and not _is_ledger_word(state):
            # The row worded this run, and the word it drew is not one that row
            # can produce: the pointer a promotion left behind still reads its
            # own phase. A promotion whose head no branch carries yet is worded
            # delivered rather than promoted, so the flip it used to make was
            # delivered to dispatched and back on every poll. Only a word the
            # row itself earns — the landed one, once a branch carries the head
            # — may move the row.
            continue
        previous_recovery = str(
            known[run_id].get("recovery_classification") or previous
        )
        current_recovery = str(current[run_id].get("recovery_classification") or state)
        if state != previous or current_recovery != previous_recovery:
            if _status_repaired(known[run_id], current[run_id]):
                # The one transition a coordinator's own status repair caused.
                # The emitted snapshot is marked so the event builder stamps it,
                # while the run's memory keeps the clean copy: the repair's
                # instant is on that copy too, so a later observation reads the
                # repair as already stamped and emits nothing for it.
                changes.append(
                    ({**current[run_id], "status_repaired": True}, previous, state)
                )
                running[run_id] = dict(current[run_id])
            else:
                changes.append((current[run_id], previous, state))
        elif _manifest_rewritten(known[run_id], current[run_id]):
            # The classification word did not move but the report it sits on
            # did. The emitted snapshot is marked so the event builder records
            # the rewrite as its own kind; the run's memory keeps the clean
            # copy so the marker never leaks into a later departure.
            rewritten = dict(current[run_id])
            rewritten["manifest_rewritten"] = True
            changes.append((rewritten, previous, state))
            running[run_id] = dict(current[run_id])

    events: list[tuple[dict[str, Any], str | None, str, dict[str, int]]] = []
    for snapshot, previous, state in changes:
        run_id = str(snapshot.get("run_id") or "")
        # A run present in the fleet is remembered, so the next observation
        # compares it against itself rather than reading it as an arrival. A
        # run absent from the fleet has departed and gives up its slot. A run
        # whose terminal ledger row has worded it promoted keeps that word in
        # the memory too: the landing was announced once, and a later pointer
        # reading must not replace it, so the row cannot flap back to
        # ``dispatched`` while the pointer lingers.
        if run_id not in current:
            running.pop(run_id, None)
        elif run_id in running and (
            str(running[run_id].get("state") or "") in FLEET_SETTLED_STATES
        ):
            # Settled on its terminal ledger row: hold the promoted memory
            # rather than adopting a later pointer reading. A delivered-but-
            # unmerged promotion needs no hold of its own here: no transition
            # of its word is folded at all unless the row itself earned it.
            pass
        elif not snapshot.get("manifest_rewritten") and not snapshot.get(
            "status_repaired"
        ):
            running[run_id] = dict(snapshot)
        events.append(
            (
                dict(snapshot),
                previous,
                state,
                _transition_counts(
                    running, critical_path_coverage=critical_path_coverage
                ),
            )
        )
    return events, running


def _settled_by_ledger(snapshot: Mapping[str, Any]) -> bool:
    """Whether a snapshot's word came from the run's own committed ledger row.

    Promotion writes that row while the live pointer may still exist, and the
    classifier words the run from the row rather than from the pointer. The word
    is not always a settled one: a promotion whose delivered head no branch
    carries yet reads as delivered, with the owed merge named in its detail, so
    the word ``complete`` names a run that has landed and one that has not.
    For the fold the row is still the run's settled memory — a later pointer
    reading cannot re-word it, and its pointer's disappearance is not news. The
    authority therefore has to travel beside the word; reading it off the word
    would leave every delivered-but-unmerged promotion flapping against the
    stale pointer it left behind.
    """
    return snapshot.get("promotion_recorded") is True


def _is_ledger_word(state: str) -> bool:
    """Whether a word is one a run holding a committed ledger row can read as.

    The classifier words such a run from its row: landed as ``promoted`` or
    ``recorded``, or delivered as ``complete`` while the promotion's head is on
    no branch yet. A word outside that set is the pointer's own reading, which
    the row outranks; the import is deferred because the classification module
    is the one that imports this one.
    """
    from reckon.crew.recovery_classification import PROMOTED_UNMERGED_STATE

    return state in FLEET_SETTLED_STATES or state == PROMOTED_UNMERGED_STATE


def _awaits_its_admission(run_id: str, snapshot: Mapping[str, Any]) -> bool:
    """Whether a vanished queued request is held one observation before wording.

    The admission pass clears its handover record once the launched run's
    pointer exists, so an observation that read the live pointers just before
    that write and the handovers just after it sees neither. One more
    observation reads the launched run. A request already held once, or one a
    deliberate discard removed, is worded now.
    """
    if str(snapshot.get("state") or "") != "queued":
        return False
    if snapshot.get("departure_deferred"):
        return False
    return not _discard_recorded(run_id)


def handover_run_ids(project: str) -> set[str]:
    """The queued requests an admission pass is launching for ``project`` now."""
    return {
        str(record.get("run_id") or "") for record in runs.list_handovers(project)
    } - {""}


def _critical_path_coverage(project: str) -> int | None:
    """The roadmap's own coverage figure for the project's critical path.

    The follower's pane renders this figure; it does not derive it. The
    derivation lives in :func:`reckon.roadmap.path_coverage`, and composing a
    roadmap on every transition pass would cost the whole plan graph each tick,
    so the figure is read from the roadmap's published snapshot. No snapshot, or
    a snapshot whose shape predates the coverage field, answers ``None`` — the
    pane draws a dash for a figure nobody derived rather than a zero it would be
    asserting.

    A project with no critical path has nothing to cover, and that is a measured
    absence rather than an unknown: the roadmap reports an empty path as
    ``coverage`` with no plans, so the figure reads a true zero here.
    """
    from reckon._store import _docs_dir_for_project
    from reckon.roadmap_snapshot import roadmap_snapshot_coverage

    try:
        docs_dir = _docs_dir_for_project(project)
    except Exception:  # noqa: BLE001 — an unmounted project names no figure
        return None
    if docs_dir is None:
        # The snapshot is filed under the project's docs root, so a project this
        # host cannot locate has no composition to read.
        return None
    return roadmap_snapshot_coverage(project, docs_dir)


def _session_fleet_counts(
    snapshots: Mapping[str, Mapping[str, Any]],
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """The fleet partition per owning session, unowned rows under ``""``.

    Each figure is the partition ``_fleet_counts`` takes for that session, so a
    follower that picks its own session's entry reads exactly what a scoped
    count over the same rows would. A session that owns no row reads the
    ``""`` entry, which counts only the rows no session owns.
    """
    owners = {str(snapshot.get("session") or "") for snapshot in snapshots.values()}
    counts: dict[str, dict[str, Any]] = {}
    for owner in owners | {""}:
        rows, _peers = _partition_session_rows(snapshots.values(), owner)
        counts[owner] = {
            **_fleet_counts(snapshots, session=owner, pointers=pointers),
            "stuck": _stuck_count(rows),
        }
    return counts


def _transition_counts(
    snapshots: Mapping[str, Mapping[str, Any]],
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
    critical_path_coverage: int | None = None,
) -> dict[str, Any]:
    """The fleet's counts at one transition, with the per-session partition.

    ``critical_path_coverage`` is the roadmap's own figure for the path this
    pane reports, handed in by the caller rather than derived here: the
    derivation reads the plan graph, which a transition pass must not compose.
    It rides the counts only when it was measured, so an absent reading stays
    the explicit unknown a renderer draws as a dash rather than a zero it would
    be asserting nobody took.
    """
    counts = {
        **_fleet_counts(snapshots, pointers=pointers),
        "stuck": _stuck_count(snapshots.values()),
        "sessions": _session_fleet_counts(snapshots, pointers=pointers),
    }
    if critical_path_coverage is not None:
        counts["critical_path_coverage"] = int(critical_path_coverage)
    return counts


def _reviewed_run_facts(
    project: str,
    snapshot: Mapping[str, Any],
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The run a review run's event reviews, or nothing for any other run.

    A review node id carries the run it reads: ``review-of-<run>-<head>``. The
    id resolved back through its own writer's inverse names the run, and the
    run's pointer names the node the pane draws it under, so a review's launch
    can be drawn as the reviewed run's ``in review`` row instead of under the
    review run's own id. A node id that names no run — a plan review, whose
    source is a plan — carries nothing.
    """
    node_id = str(snapshot.get("node") or "")
    from reckon.crew.recovery_vocabulary import REVIEW_NODE_PREFIX
    from reckon.crew.repair import round_node_source

    if not node_id.startswith(REVIEW_NODE_PREFIX):
        return {}
    source = round_node_source(node_id, REVIEW_NODE_PREFIX)
    if not source:
        return {}
    reviewed = _resolved_reviewed_run(project, node_id, pointers=pointers)
    return {
        "reviewed_run_id": reviewed,
        "reviewed_node": _reviewed_run_node(reviewed, source),
    }


def _resolved_reviewed_run(
    project: str,
    node_id: str,
    *,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """The run a review node id names, through the resolver that already owns it.

    The shared resolver matches a source against the live fleet and falls back
    to the durable review rows, so a review whose run has left the fleet still
    names it. Its fleet read publishes watcher transitions, and this resolution
    runs inside the transition publisher, so the read is taken with that
    publication held off: otherwise the publisher re-enters the transition it
    is resolving for.
    """
    from reckon.crew import recovery_review_delivery as delivery

    previous = getattr(runs._SWEEP_LOCAL, "in_sweep", False)
    runs._SWEEP_LOCAL.in_sweep = True
    try:
        return delivery._resolved_reviewed_run_id(
            {"node": {"id": node_id}}, project, pointers=pointers
        )
    finally:
        runs._SWEEP_LOCAL.in_sweep = previous


def _reviewed_run_node(run_id: str, fallback: str) -> str:
    """The node the reviewed run is drawn under, or the id its reviewer named.

    The reviewed run's pointer is the only place its node id lives; a run the
    fleet has already let go has no pointer, and its reviewer's own spelling of
    the source is then the best name the row can carry.
    """
    try:
        pointer = runs.read_pointer(run_id)
    except Exception:  # noqa: BLE001 — an unreadable pointer names no other node
        return fallback
    return str(
        (pointer.get("node") or {}).get("id") or pointer.get("run_id") or fallback
    )


def _watch_transition(
    project: str,
    *,
    kind: str,
    snapshot: Mapping[str, Any],
    previous: str | None,
    current: str,
    counts: Mapping[str, Any],
    spend_runs: Sequence[Mapping[str, Any]] | None = None,
    rate_statuses: Mapping[str, Any] | None = None,
    streams_root: str | Path | None = None,
    pointers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build one lossless transition object for text or JSON rendering.

    This is the surface the events log persists, so it carries facts only: the
    model, effort, alias and backend separately, the full untruncated detail,
    the structured fact a block's glyph is derived from, and the run's
    cumulative spend — wall seconds, model seconds, charged tokens, generation
    rate and notional cost as separate numeric facts. No composed label, no
    pre-claused reason and no display glyph are written here — the monitor
    derives those from these facts, so the log stays re-renderable.

    ``spend_runs`` is the record set the accumulator folds (the live fleet, or
    rows already settled); omitted, the project's own live pointers are read.
    ``rate_statuses`` maps a backend to its dated rate standing for the notional
    cost figure; omitted, the resolved configuration is read.
    """
    event = {
        "project": project,
        "event": kind,
        "observed_at": _utc_now(),
        "run_id": snapshot.get("run_id"),
        "node": snapshot.get("node"),
        "session": snapshot.get("session") or "",
        "role": snapshot.get("role") or "",
        # The shadow lineage the snapshot carried from the pointer, threaded
        # through the field-by-field rebuild so the events log records the same
        # fact the renderer reads to dim the row.
        "lineage": snapshot.get("lineage"),
        "backend": str(snapshot.get("backend") or ""),
        # The lane the run was dispatched through and the allowance it was
        # launched under, so a row naming a run's start reads which lane took
        # it and how long it was given. Both travel as facts; the lane is the
        # resolved lane name and the allowance the fleet's own declaration, so
        # a renderer needs no second read to place the run.
        "lane": str(snapshot.get("lane") or ""),
        "time_budget": str(snapshot.get("time_budget") or ""),
        "model": str(snapshot.get("model") or ""),
        "effort": str(snapshot.get("effort") or ""),
        "alias": str(snapshot.get("alias") or ""),
        "from_state": previous,
        "to_state": current,
        "classification": snapshot.get("classification"),
        "process_alive": snapshot.get("process_alive"),
        "liveness_proven": snapshot.get("liveness_proven"),
        "working": counts["working"],
        # Review work running beside the implementation workers. It rides the
        # event even at zero so every row renders the same five counter cells
        # and the columns after them never move.
        "reviewing": counts.get("reviewing", 0),
        "blocked": counts["blocked"],
        "promotion_queued": counts.get("promotion_queued", 0),
        "oldest_promotion_position": counts.get("oldest_promotion_position"),
        "oldest_promotion_requested_at": counts.get("oldest_promotion_requested_at"),
        "unpromoted": counts["unpromoted"],
        # The stuck count sits beside the bucket counters rather than inside
        # them: a stuck request keeps the cell its phase belongs to, so this
        # figure recounts rows the buckets already hold. It is always present so
        # the pane's `s` cell renders a dimmed zero rather than vanishing and
        # leaving the block ragged.
        "stuck": int(counts.get("stuck") or 0),
        # The critical path's coverage for this project, from the roadmap's own
        # derivation. It rides as a fact and never as a zero: an unmeasured
        # reading stays None so the renderer draws a dash rather than claiming
        # nobody stands on the path. The cell exists because a fleet can read
        # ``7w`` all day while the plans on the critical path carry no worker.
        "critical_path_coverage": counts.get("critical_path_coverage"),
        # The same partition per owning session, taken by the fold at this
        # transition. A follower scoped to one session reads its own entry, so
        # the row's figures describe the fleet the transition left rather than
        # whatever the pointers say when the row is drawn.
        "session_counts": counts.get("sessions"),
        # The queued request this run continues, so a pane that drew the
        # request reads the launch as the same job rather than a second one.
        "admitted_from": snapshot.get("admitted_from") or None,
        "detail": str(snapshot.get("detail") or ""),
        "recovery_classification": str(
            snapshot.get("recovery_classification") or current
        ),
        "recovery": str(snapshot.get("recovery") or ""),
        "lifting_condition": snapshot.get("lifting_condition"),
        "resets_at": snapshot.get("resets_at"),
        "next_action": snapshot.get("next_action"),
        # The declared wait's own facts, beside the condition that lifts it: the
        # probe's verdict and last observation, the horizon the wait was
        # declared against, and the brief a resumed worker reads. Carried whole
        # so a renderer can tell a probe that never ran from one still pending,
        # and can hold the wait's age against its horizon without re-deriving
        # either. None is the explicit unmeasured state — a run that declares no
        # wait has taken no measurement, so no zero stands in for one.
        "wait_condition_state": snapshot.get("wait_condition_state"),
        "wait_observed": snapshot.get("wait_observed"),
        "wait_overdue": snapshot.get("wait_overdue"),
        "expected_horizon_seconds": snapshot.get("expected_horizon_seconds"),
        "resume_brief": snapshot.get("resume_brief"),
        "needs_help_complete": snapshot.get("needs_help_complete"),
    }
    # A review run's event names the run it reviews and the node that run is
    # drawn under, so the pane can show the review starting on the reviewed
    # run rather than only on the reviewer. Every other run adds nothing.
    event.update(_reviewed_run_facts(project, snapshot, pointers=pointers))
    if snapshot.get("status_repaired"):
        # The transition a coordinator's own ``crew repair --status`` caused.
        # The stamp names the repair's instant and reason, so the stream can
        # withhold a row the coordinator already knows it made while ``crew
        # view`` and the pane history still carry it.
        event["status_repair"] = {
            "repaired_at": snapshot.get("status_repair_at"),
            "reason": str(snapshot.get("status_repair_reason") or ""),
        }
    if snapshot.get("manifest_rewritten"):
        # A rewrite of the report beneath an unchanged verdict: from_state and
        # to_state are the same word, so the distinct kind is what separates
        # this event from one where the classification moved. The new report's
        # facts ride along, so a reader sees what changed rather than only that
        # something changed.
        event["event"] = "manifest-rewritten"
        event["manifest_status"] = str(snapshot.get("manifest_status") or "")
        event["manifest_commits"] = list(snapshot.get("manifest_commits") or [])
        event["commit_count"] = len(event["manifest_commits"])
    if "waiting" in counts or previous in WAITING_STATES or current in WAITING_STATES:
        event["waiting"] = counts.get("waiting", 0)
    recorded = (
        _recorded_transition_spend(project, str(snapshot.get("run_id") or ""))
        if kind == "transition" and current in FLEET_SETTLED_STATES
        else None
    )
    event.update(
        recorded
        if recorded is not None
        else _spend_facts(
            project,
            snapshot,
            spend_runs=spend_runs,
            rate_statuses=rate_statuses,
            streams_root=streams_root,
        )
    )
    from reckon.crew.stage_receipts import note_delivery

    note_delivery(event)
    return event


def _recorded_transition_spend(project: str, run_id: str) -> dict[str, Any] | None:
    """Read a settled run's spend from the row committed before pointer unlink.

    The live-pointer fold is empty by the time this transition is published.
    The ledger's throughput block is the measurement promotion already
    resolved, so the transition copies its numeric facts without another fold.
    A missing block stays unknown; a measured zero remains numeric zero.
    """
    if not run_id:
        return None
    from reckon import ledger as ledger_module
    from reckon import run_store

    try:
        path = ledger_module.run_path(project, run_id)
        if path.is_file():
            row = json.loads(path.read_text(encoding="utf-8"))
        else:
            # The store answers one identity by key, decoding that row alone,
            # so a transition pays for its own run rather than for the
            # project's history. A project with no store is read from its
            # ledger, narrowed to the same identity.
            rows = run_store.stored_run_rows(project, run_ids=(run_id,))
            if rows is None:
                rows, _version = ledger_module.read_records(
                    project, with_figures=False, run_ids=(run_id,)
                )
            row = rows[0] if rows else None
    except (OSError, ValueError, ledger_module.LedgerError):
        return None
    if not isinstance(row, Mapping) or row.get("run_id") != run_id:
        return None
    throughput = row.get("throughput")
    throughput = throughput if isinstance(throughput, Mapping) else {}
    budget = row.get("budget")
    budget = budget if isinstance(budget, Mapping) else {}

    def measured(value: Any) -> int | float | None:
        return (
            value
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            else None
        )

    input_tokens = measured(throughput.get("cumulative_input_tokens"))
    output_tokens = measured(throughput.get("generated_tokens"))
    return {
        "spend_folded_run_count": 1,
        "spend_measured_stream_count": None,
        "spend_unmeasured_stream_count": None,
        "spend_wall_seconds": measured(throughput.get("elapsed_seconds")),
        "spend_model_seconds": measured(throughput.get("generation_seconds")),
        "spend_machine_seconds": measured(throughput.get("machine_seconds")),
        "spend_charged_tokens": (
            input_tokens + output_tokens
            if input_tokens is not None and output_tokens is not None
            else None
        ),
        "spend_generation_rate": measured(throughput.get("tokens_per_second")),
        "spend_notional_cost_usd": measured(budget.get("cost_usd_cumulative")),
    }


def _spend_facts(
    project: str,
    snapshot: Mapping[str, Any],
    *,
    spend_runs: Sequence[Mapping[str, Any]] | None = None,
    rate_statuses: Mapping[str, Any] | None = None,
    streams_root: str | Path | None = None,
) -> dict[str, Any]:
    """The transition's cumulative spend as separate, re-renderable facts.

    Every figure is written numerically — never as a pre-formatted string — and
    ``None`` is the explicit unmeasured state for each derived figure, because a
    zero would assert a measurement that was never taken. Tokens are the total a
    meter charges (input including cache reads, plus output); the rate is
    generated output over model seconds.
    """
    run_id = str(snapshot.get("run_id") or "")
    facts: dict[str, Any] = {
        "spend_wall_seconds": None,
        "spend_model_seconds": None,
        "spend_machine_seconds": None,
        "spend_charged_tokens": None,
        "spend_generation_rate": None,
        "spend_notional_cost_usd": None,
        "spend_folded_run_count": 0,
        "spend_measured_stream_count": 0,
        "spend_unmeasured_stream_count": 0,
    }
    if not run_id:
        return facts
    rows = spend_runs
    if rows is None:
        rows = runs._list_live_records(project=project)
    spend = metering.accumulate_run_spend(rows, run_id, streams_root=streams_root)
    if not isinstance(spend, metering.AccumulatedRunSpend):
        return facts
    measured = spend.measured_stream_count > 0
    facts.update(
        {
            "spend_folded_run_count": spend.folded_run_count,
            "spend_measured_stream_count": spend.measured_stream_count,
            "spend_unmeasured_stream_count": spend.unmeasured_stream_count,
            "spend_wall_seconds": spend.elapsed_seconds,
            "spend_model_seconds": spend.generation_seconds,
            "spend_machine_seconds": spend.machine_seconds,
            "spend_charged_tokens": spend.total_charged_tokens if measured else None,
            "spend_generation_rate": _generation_rate(spend, measured),
            "spend_notional_cost_usd": _notional_cost(snapshot, spend, rate_statuses),
        }
    )
    return facts


def _generation_rate(
    spend: metering.AccumulatedRunSpend, measured: bool
) -> float | None:
    """Generated tokens over model seconds, or None when either is unknown.

    A measured zero model span is still a span a rate could be divided from, so
    only a strictly positive span rates a denominator; an unmeasured chain never
    fabricates a rate from a zero it did not observe.
    """
    if (
        not measured
        or spend.generation_seconds is None
        or spend.generation_seconds <= 0
    ):
        return None
    return spend.cumulative_output_tokens / spend.generation_seconds


def _notional_cost(
    snapshot: Mapping[str, Any],
    spend: metering.AccumulatedRunSpend,
    rate_statuses: Mapping[str, Any] | None,
) -> float | None:
    """The run's notional dollar figure from declared rates, or None unpriced.

    The figure is computed from public rates and measured tokens, never read
    from the harness — which prices whatever model name it was told to speak and
    therefore ranks the free local lane as the most expensive backend. A lane
    with no dated rate pair stays explicitly unpriced, and a chain with no
    measured stream stays unmeasured.
    """
    if spend.measured_stream_count == 0:
        return None
    if rate_statuses is None:
        rate_statuses = quota_weight.backend_rate_statuses()
    status = rate_statuses.get(str(snapshot.get("backend") or ""))
    priced = bool(getattr(status, "priced", False))
    rate = getattr(status, "rate", None) if priced else None
    if rate is None:
        return None
    return round(
        spend.cumulative_input_tokens / 1_000_000 * rate.input_per_million
        + spend.cumulative_output_tokens / 1_000_000 * rate.output_per_million,
        2,
    )


# This process's own code identity, read once. The read shells out to Git over
# the whole checkout, and a running image does not change under itself, so a
# follower that judged every row's peers afresh would pay that cost per row.
@functools.lru_cache(maxsize=1)
def _running_code_stamp() -> str:
    """The code identity this process is running, read once and kept."""
    return obligation_snapshot.source_code_stamp()


#: Per events file: the byte size last read and the newest partition-carrying
#: transition found up to that size. A file grows by appends, so a later read
#: only has to look at the bytes added since, rather than walking back from the
#: tail through a history that may hold no partition-carrying record at all.
_NEWEST_SESSION_EVENT_CACHE: dict[str, tuple[int, int, Mapping[str, Any] | None]] = {}


def _newest_session_event(path: Path) -> Mapping[str, Any] | None:
    """The newest partition-carrying transition in one events file, read once.

    The first read of a file walks it from the tail through
    ``_newest_session_event_walk``. Later reads of the same file read only the bytes appended since
    the last one, forwards, and keep the cached record when none of the new
    lines carries the partition. A file that shrank or was replaced (a new
    inode) is walked again from the tail. Every pane row consults every other
    project's events file, so without this the row cost grew with each file's
    history and starved the follower's review reflex of its sweep.
    """
    key = str(path)
    try:
        status = path.stat()
    except OSError:
        _NEWEST_SESSION_EVENT_CACHE.pop(key, None)
        return None
    cached = _NEWEST_SESSION_EVENT_CACHE.get(key)
    if cached is not None and cached[0] == status.st_ino:
        size, event = cached[1], cached[2]
        if status.st_size == size:
            return event
        if status.st_size > size:
            newest = event
            try:
                with path.open("rb", buffering=0) as handle:
                    handle.seek(size)
                    appended = handle.read(status.st_size - size)
            except OSError:
                return event
            complete = appended[: appended.rfind(b"\n") + 1]
            for raw in complete.splitlines():
                parsed = runs.parse_stream_line(raw.decode("utf-8", "replace"))
                if parsed is not None and isinstance(
                    parsed.get("session_counts"), Mapping
                ):
                    newest = parsed
            _NEWEST_SESSION_EVENT_CACHE[key] = (
                status.st_ino,
                size + len(complete),
                newest,
            )
            return newest
    event = _newest_session_event_walk(path)
    _NEWEST_SESSION_EVENT_CACHE[key] = (status.st_ino, status.st_size, event)
    return event


def _newest_session_event_walk(path: Path) -> Mapping[str, Any] | None:
    """The newest transition in one events file that carries the partition.

    The file is walked from its tail by the owner of that read,
    ``runs._iter_stream_lines_backwards``, so a row's cost does not grow with the
    file's history and the backwards walk has one implementation. A half-written
    last record is not valid JSON and is skipped, as ``parse_stream_line`` reads
    such a line as legacy and it carries no partition. Returns ``None`` when no
    readable record carries the partition.
    """
    for line in runs._iter_stream_lines_backwards(path):
        event = runs.parse_stream_line(line)
        if event is None:
            continue
        if isinstance(event.get("session_counts"), Mapping):
            return event
    return None


def _other_project_producer_is_live(project: str, session: str, stamp: str) -> bool:
    """Whether another project's producer is live enough to contribute a figure.

    A stopped watcher leaves its last transition behind in its events file, so
    reading that file alone would keep adding that project's stale figure to
    every row forever. The reading is the obligation snapshot's own, reused
    rather than re-derived: an absent producer -- no live local process and no
    live seat on another host -- contributes nothing, while a producer holding
    the seat on another host, one running code other than this checkout, and a
    quiet but live one all still count. Only the ``no-producer`` verdict
    excludes, so no time bound is added here.
    """
    document = obligation_snapshot.read_snapshot(project, session)
    reading, _host = obligation_snapshot.freshness_reading(
        document, project=project, current_stamp=stamp
    )
    return reading != obligation_snapshot.NO_PRODUCER


def _oldest_promotion_fields(readings: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Carry the position of the earliest dated request across project totals."""
    dated = [
        (parse_utc(row.get("oldest_promotion_requested_at")), row) for row in readings
    ]
    if any(row.get("promotion_queued") and stamp is None for stamp, row in dated):
        return {
            "oldest_promotion_requested_at": None,
            "oldest_promotion_position": None,
        }
    dated = [(stamp, row) for stamp, row in dated if stamp is not None]
    if not dated:
        return {}
    _stamp, oldest = min(dated, key=lambda item: item[0])
    return {
        "oldest_promotion_requested_at": oldest["oldest_promotion_requested_at"],
        "oldest_promotion_position": oldest.get("oldest_promotion_position"),
    }


def _session_counts_in_other_projects(project: str, session: str) -> dict[str, Any]:
    """The session's totals in every watched project but this row's own.

    A follower scoped to one session relays one project's stream, but the
    session may work in several projects at once, each with its own watcher and
    its own events file beside this one under the watch directory. Counting the
    session's work across all of them is what stops the pane's figures from
    jumping whenever consecutive rows come from different projects.

    Sums the session's entry from the newest transition carrying the partition
    in each other project's events file under the watch directory, counted only
    while that project's producer is live. A project whose newest such
    transition carries no entry for the session adds nothing, as does one whose
    file cannot be read or whose watcher has stopped. ``waiting`` joins the
    total only when some project actually reported a waiting run, so a zero
    never stands in for an unmeasured figure.
    """
    if not project or not session:
        return {}
    own = watch_stream_path(project)
    total = {
        "working": 0,
        "reviewing": 0,
        "blocked": 0,
        "promotion_queued": 0,
        "unpromoted": 0,
        "stuck": 0,
    }
    promotion_readings = []
    waiting_seen = False
    waiting = 0
    stamp: str | None = None
    # Imported here: reckon/crew/query.py reaches this module through
    # reckon/crew/recovery.py, so a top-level import would close a cycle.
    from reckon.crew.query import watch_event_paths

    try:
        candidates = watch_event_paths()
    except OSError:
        return {}
    for path in candidates:
        if path == own:
            continue
        event = _newest_session_event(path)
        if event is None:
            continue
        sessions = event.get("session_counts")
        entry = sessions.get(session) if isinstance(sessions, Mapping) else None
        if not isinstance(entry, Mapping):
            continue
        # The project a record names is what the liveness reading is taken
        # against, so a record that cannot name its project is not counted.
        other = str(event.get("project") or "")
        if not other:
            continue
        if stamp is None:
            stamp = _running_code_stamp()
        if not _other_project_producer_is_live(other, session, stamp):
            continue
        promotion_readings.append(entry)
        for key in total:
            total[key] += int(entry.get(key) or 0)
        if "waiting" in entry:
            waiting_seen = True
            waiting += int(entry.get("waiting") or 0)
    if waiting_seen:
        total["waiting"] = waiting
    total.update(_oldest_promotion_fields(promotion_readings))
    return total


def _live_project_session_counts(project: str, session: str) -> dict[str, Any]:
    """Re-select one project's live fleet for a session, for a legacy event.

    An event written before the per-session figures existed carries none, so the
    population is rebuilt from the live pointers at render time using the
    ownership persisted on each pointer. A legacy pointer with no recorded owner
    stays counted, matching the dispatch fence.
    """
    if not project:
        return {}
    stall_seconds = parse_duration(DEFAULT_WATCH_STALL_WINDOW)
    moment = _utc_seconds()
    pointers = runs._list_live_records(project=project)
    passes = runs.admission_pass_history()
    current = {
        str(pointer.get("run_id") or ""): _watch_snapshot(
            pointer,
            moment=moment,
            stall_seconds=stall_seconds,
            pointers=pointers,
            passes=passes,
        )
        for pointer in pointers
        if pointer.get("run_id")
    }
    rows, _peers = _partition_session_rows(current.values(), session)
    return {**_fleet_counts(current, session=session), "stuck": _stuck_count(rows)}


def _scoped_watch_event(event: Mapping[str, Any], session: str) -> dict[str, Any]:
    """A transition's figures over the runs one session owns, in every project.

    The watcher seat is project-global, so every transition carries the whole
    fleet's totals beside ``session_counts``, the same partition the fold took
    per owning session at that transition. The row's own project's figures are
    its session's entry, or the unowned entry for a session that owns no run in
    it, so the row describes the fleet the transition left.

    A session may work in several projects at once, each watched by its own
    events file. The session's entry from the newest transition carrying the
    partition in each other project's file is added -- while that project's
    producer is live -- so the rendered figures describe the session's work
    everywhere rather than whichever project the row happens to come from. A
    project whose newest such transition carries no entry for the session adds
    nothing, and neither does a project whose watcher has stopped. A follower
    with no session is one project's pane and keeps that project's counts.

    ``working``/``reviewing``/``blocked``/``unpromoted`` (and ``waiting``)
    carry the session-wide figures the pane renders; the same row's own-project
    figures travel beside them under ``project_*``, so a consumer of either
    reading loses nothing.
    """
    sessions = event.get("session_counts")
    if isinstance(sessions, Mapping):
        own = sessions.get(session)
        if not isinstance(own, Mapping):
            own = sessions.get("")
        if not isinstance(own, Mapping):
            own = {}
    else:
        project = str(event.get("project") or "")
        own = _live_project_session_counts(project, session) if project else {}

    project_counts = {
        "working": int(own.get("working") or 0),
        "reviewing": int(own.get("reviewing") or 0),
        "blocked": int(own.get("blocked") or 0),
        "promotion_queued": int(own.get("promotion_queued") or 0),
        "unpromoted": int(own.get("unpromoted") or 0),
        "stuck": int(own.get("stuck") or 0),
    }
    if "waiting" in own:
        project_counts["waiting"] = int(own.get("waiting") or 0)

    total = dict(project_counts)
    oldest_promotion = _oldest_promotion_fields([own])
    if session:
        elsewhere = _session_counts_in_other_projects(
            str(event.get("project") or ""), session
        )
        for key in (
            "working",
            "reviewing",
            "blocked",
            "promotion_queued",
            "unpromoted",
            "stuck",
        ):
            total[key] = total.get(key, 0) + elsewhere.get(key, 0)
        oldest_promotion = _oldest_promotion_fields([own, elsewhere])
        if "waiting" in elsewhere:
            total["waiting"] = total.get("waiting", 0) + elsewhere["waiting"]

    scoped = dict(event)
    scoped["working"] = total.get("working", 0)
    scoped["reviewing"] = total.get("reviewing", 0)
    scoped["blocked"] = total.get("blocked", 0)
    scoped["promotion_queued"] = total.get("promotion_queued", 0)
    scoped["oldest_promotion_position"] = oldest_promotion.get(
        "oldest_promotion_position"
    )
    scoped["oldest_promotion_requested_at"] = oldest_promotion.get(
        "oldest_promotion_requested_at"
    )
    scoped["unpromoted"] = total.get("unpromoted", 0)
    scoped["project_working"] = project_counts.get("working", 0)
    scoped["project_reviewing"] = project_counts.get("reviewing", 0)
    scoped["project_blocked"] = project_counts.get("blocked", 0)
    scoped["project_unpromoted"] = project_counts.get("unpromoted", 0)
    # The stuck figure overlaps the buckets rather than joining them, so it is
    # copied whole instead of being summed out of them: a session's stuck
    # requests are already counted under their own phases.
    scoped["stuck"] = int(total.get("stuck") or 0)
    scoped["project_stuck"] = project_counts.get("stuck", 0)
    if "waiting" in project_counts:
        scoped["project_waiting"] = project_counts["waiting"]
    previous = scoped.get("from_state")
    state = scoped.get("to_state")
    if "waiting" in total or previous in WAITING_STATES or state in WAITING_STATES:
        scoped["waiting"] = int(total.get("waiting") or 0)
    elif "waiting" in scoped:
        del scoped["waiting"]
    return scoped


def format_watch_transition(
    event: Mapping[str, Any],
    *,
    with_session: bool = False,
    ticker: Ticker | None = None,
    session: str | None = None,
) -> str:
    """Render one transition as the compact human-facing watch line.

    ``ticker`` supplies a caller's own grid — the CLI passes one carrying the
    reader's width, theme and colour choice. Omitted, a fresh plain grid renders
    for this call alone, because there is no terminal to detect: the pane is a
    pipe, so colour is a decision a caller makes rather than one this module can
    infer. A grid holds per-run state, so a fresh one keeps a row's text a
    function of the row, not of which rows a shared instance rendered before it;
    a caller that wants the age of a bucket's oldest member across a stream
    passes its own grid for the whole stream.

    ``session`` re-scopes the line's figures to the runs that session owns. A
    session-scoped follower relays a project-wide stream whose every event
    carries the fleet's totals; re-selecting the population before rendering is
    what makes its trailing figures describe the runs it is following. Omitted,
    the line shows the figures the event arrived with, unchanged.
    """
    if event.get("legacy"):
        return str(event.get("rendered") or "")
    if session is not None:
        event = _scoped_watch_event(event, session)
    return (ticker or Ticker()).render(event, with_session=with_session)


def _refuse_unresolvable_watch(project: str) -> None:
    """Refuse to arm a watcher whose project routes to a missing backend.

    A watcher that cannot resolve a backend it may be asked to lift reads as
    armed and loses every park it lifts, leaving a 0-byte stream per tick while
    the pointer stays working. The check runs before the registration is taken,
    so the seat is never held by a watcher that cannot do its job.
    """
    from reckon.crew.dispatch import assert_routable_backends_resolvable

    assert_routable_backends_resolvable(project, _resolved_review_config(project, None))


def _recreate_unlinked_registration(project: str, watcher: Mapping[str, Any]) -> bool:
    """Restore the seat record when an unlink took its path out from under us.

    The seat record is the file ``crew watch --stop`` opens to find the producer it
    must stop. Its record holds the advisory lock the process table reads
    liveness from and carries the pid unwatch signals. A record unlinked under a
    live producer leaves nothing at the path,
    so a later ``unwatch`` opens a fresh inode, takes the lock the producer
    believes it still holds, and reports there is nothing to stop while the
    producer runs on unwatched — it can only be reached by pid. Writing the
    record back to its own path on the producer's next wake-up restores what the
    path is for, so unwatch finds the producer again.

    A path that a replacement producer has meanwhile taken is left alone and
    this returns False, so a superseded producer ends rather than overwrite a
    seat that is no longer its own.
    """
    path = watch_lock_path(project)
    handle = runs._WATCH_SEAT_HANDLES.get(project)
    if handle is None:
        return True
    try:
        held = os.fstat(handle.fileno())
    except OSError:
        return False
    try:
        current = os.stat(path)
    except FileNotFoundError:
        current = None
    if current is not None:
        return (current.st_dev, current.st_ino) == (held.st_dev, held.st_ino)

    try:
        replacement = path.open("a+b")
    except OSError:
        return False
    try:
        fcntl.flock(replacement.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # Another producer holds this path: the seat is no longer ours.
        replacement.close()
        return False
    _write_watch_record(replacement, dict(watcher))
    runs._WATCH_SEAT_HANDLES[project] = replacement
    return True


# An idle producer — one whose project has no live run pointer — doubles its
# poll interval on each wake-up, from the base it was armed with to this
# ceiling, so a project nobody is watching costs one wake a minute rather than
# one a second. A wake that sees a live run returns the interval to the base in
# the same pass. The value is written into the registration as
# ``poll_interval_seconds``, which is what a reader sees.
IDLE_POLL_INTERVAL_CAP_SECONDS = 30.0


# A tick is a second and the orphan sweep walks every live pointer in the
# project, so the producer gives the sweep its own cadence rather than running
# it on every pass: at most one sweep per this many seconds. The grace window a
# session must be unattended for is minutes long, so a sweep this often finds a
# lapsed session within half a minute of its grace expiring while a quiet
# project pays for a handful of sweeps a minute at most.
WATCHER_SWEEP_INTERVAL_SECONDS = 30.0


def _crew_home_change_token(
    project: str, pointers: Sequence[Mapping[str, Any]]
) -> tuple[Any, ...]:
    """A fingerprint of every document a producer's gated sweep reads.

    The producer runs its fleet listing, its run-directory walk and its git
    sweeps only when this moves; the per-live-run liveness probe stays on the
    fixed beat, because a process can die with every file untouched and no
    stamp would move. The fingerprint covers the directories a sweep reads --
    ``live/``, ``runs/`` and the handover directory -- the lift document the
    lift fold reads, and, per run this producer lists, the whole composition
    its classification is a function of, taken from :func:`_snapshot_reuse_key`.

    It carries the classification's own composition rather than a cheaper
    subset of it, and that is the point: a quiet beat serves each run's stored
    snapshot without re-deriving the reuse key, so a document outside this
    fingerprint could move unread -- a lift folded, a review record landed, an
    exit record written -- and the beat would report a state the run no longer
    holds. What the gate vouches for and what the reuse path assumes are one
    claim, and the two cannot drift apart.

    Only the pointers this producer listed are stamped. Another project's run
    is not what this producer classifies, and stamping the whole fleet would
    let every other project's writes fire this gate while costing a stat per
    pointer per beat; a run joining or leaving this project moves the live
    directory, which is stamped.

    The watch directory is deliberately absent. The producer's own seat record
    and transition stream live there and the seat record is rewritten by an
    atomic rename on every poll, so that directory's mtime carries the
    producer's own heartbeat rather than any change in the fleet -- stamping it
    would fire the gate every beat and undo the whole saving.
    """
    from reckon.capabilities import file_stamp

    parts: list[Any] = [
        file_stamp(runs.live_dir()),
        file_stamp(runs.runs_dir()),
        file_stamp(runs.handover_dir()),
        file_stamp(_lifts_path()),
    ]
    for pointer in runs._tick_pointers(
        sorted(pointers, key=lambda item: str(item.get("run_id") or ""))
    ):
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        parts.append(("run", run_id, _snapshot_reuse_key(pointer)))
    parts.append(project)
    return tuple(parts)


def _lifts_path() -> Path:
    """The workstation's lift document, resolved where the fold resolves it."""
    from reckon.crew import budget_lift

    return budget_lift.lifts_path()


def _quiet_beat_snapshots(
    pointers: Sequence[Mapping[str, Any]],
    cache: dict[str, tuple[str, dict[str, Any]]],
    *,
    moment: float,
    stall_seconds: int,
) -> dict[str, dict[str, Any]]:
    """The fleet's snapshots on a beat the crew home did not change.

    Every snapshot input is a file the change token has already proved still,
    so only the one reading that is not a file is taken again -- the liveness of
    each live run -- together with the silence derived from the recorded stream
    instant and the poll's own clock. A run whose liveness moved drops its
    entry and is classified afresh, so a death with no file touched is reported
    on the beat it happens. This is the reuse path of :func:`_watch_snapshot`
    without its input-stamp fan-out, which is exactly the cost the change gate
    exists to leave unread.
    """
    current: dict[str, dict[str, Any]] = {}
    passes = runs.admission_pass_history()
    for pointer in runs._tick_pointers(pointers):
        run_id = str(pointer.get("run_id") or "")
        if not run_id:
            continue
        served = cache.get(run_id)
        stored = served[1] if served is not None else None
        if stored is None:
            current[run_id] = _watch_snapshot(
                pointer,
                moment=moment,
                stall_seconds=stall_seconds,
                cache=cache,
                pointers=pointers,
                passes=passes,
            )
            continue
        if _fresh_liveness(pointer) != (
            stored.get("process_alive"),
            stored.get("liveness_proven"),
            stored.get("process_descendant_alive"),
        ):
            current[run_id] = _watch_snapshot(
                pointer,
                moment=moment,
                stall_seconds=stall_seconds,
                cache=cache,
                pointers=pointers,
                passes=passes,
            )
        else:
            current[run_id] = _with_stuck_verdict(
                _refresh_snapshot(stored, moment=moment, stall_seconds=stall_seconds),
                pointer,
                passes=passes,
            )
    return current


def _sweep_lift_rows(
    project: str, seen: dict[str, dict[str, Any]] | None
) -> dict[str, dict[str, Any]] | None:
    """Fold the workstation's lifts into the project's stream, or keep memory.

    A lift is workstation-wide and the stream is per project, so the same lift
    is announced once for each project's producer. The sweep is skipped by any
    process that is not this project's registered producer — the follower reads
    the stream and must not write it — and one unreadable lift document is the
    un-lifted state: the poll is skipped and the memory kept, so a lift is not
    announced as new when a later poll reads the document again.
    """
    from reckon.crew import lift_watch

    if project not in runs._WATCH_STREAM_PRODUCERS:
        return seen
    try:
        return lift_watch.sweep(project, seen=seen)
    except Exception as exc:  # noqa: BLE001 - one bad read must not end the seat
        print(f"lift-sweep-failure: {project}: {exc}", flush=True)
        return seen


def _sweep_reset_rows(project: str, seen: set[str] | None) -> set[str] | None:
    """Fold the workstation's recent limit resets into the project's stream.

    A reset is workstation-wide and the stream is per project, so the same reset
    is announced once for each project's producer. The sweep is skipped by any
    process that is not this project's registered producer — the follower reads
    the stream and must not write it — and one unreadable reset store is the
    un-announced state: the pass is skipped and the memory kept, so an event is
    not dropped from the memory and re-announced later as new.
    """
    from reckon.crew import lift_watch

    if project not in runs._WATCH_STREAM_PRODUCERS:
        return seen
    try:
        return lift_watch.sweep_resets(project, seen=seen)
    except Exception as exc:  # noqa: BLE001 - one bad read must not end the seat
        print(f"reset-sweep-failure: {project}: {exc}", flush=True)
        return seen


def _sweep_gate_rows(
    project: str, seen: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Fold the workstation's coordinator gate runs into the project's stream.

    A gate record is workstation-wide and the stream is per project, so the same
    gate is announced once for each project's producer, each row naming the
    session that ran it. The sweep is skipped by any process that is not this
    project's registered producer — the follower reads the stream and must not
    write it — and one unreadable document is the no-gate state: the poll is
    skipped and the memory kept, so a gate is not announced as new when a later
    poll reads the document again.
    """
    from reckon.crew import gate_watch

    if project not in runs._WATCH_STREAM_PRODUCERS:
        return seen
    try:
        return gate_watch.sweep(project, seen=seen)
    except Exception as exc:  # noqa: BLE001 - one bad read must not end the seat
        print(f"gate-sweep-failure: {project}: {exc}", flush=True)
        return seen


def watch_ticker(
    project: str,
    *,
    stall_window: str = DEFAULT_WATCH_STALL_WINDOW,
    poll_interval: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    signal_run: Callable[..., None] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield a baseline and then every observed fleet state transition.

    Each tick also ends any review that has already delivered and kept
    streaming past its grace, so a reviewer whose record is stored and whose
    manifest is a verdict does not go on holding a lane the fleet needs. The
    stop is the tick's own concern rather than a yielded event: it changes run
    state, and a caller reading transitions is watching for a different thing.
    """
    # A producer that replaced its own image in place still owns the children
    # the old image left. Registering them here, once, lets the shared reaper
    # collect them; nothing in this image refers to them otherwise.
    from reckon.crew.dispatch_launch import _adopt_launched_workers_from_reexec

    _adopt_launched_workers_from_reexec()
    _refuse_unresolvable_watch(project)
    stall_seconds = parse_duration(stall_window)
    known: dict[str, dict[str, Any]] = {}
    fleet_seen = False
    # Rate standings move on their own cadence, so one resolution serves the
    # whole watch session rather than a config read per transition.
    rate_statuses = quota_weight.backend_rate_statuses()

    # The producer holds a lease, not a lifetime: every live follower renews it
    # on its wait pass. A lease whose instant is absent is not a lapsed one — the
    # registration may simply have gone missing, which a later wake-up recreates
    # — so only a recorded instant that has fallen a full interval behind ends
    # the seat. The sleep is bounded by the lease's remaining time so an exit
    # lands within a second of the lapse however far the interval has backed off.
    lease_seconds = producer_lease_seconds()

    def _lease_remaining() -> float | None:
        return runs.watch_lease_remaining(project, lease_seconds=lease_seconds)

    def _wait(interval: float) -> bool:
        """Sleep, bounded by the lease; report whether the seat has ended."""
        watch_record["last_stage"] = "waiting"
        if runs.end_lapsed_watch_seat(project):
            return True
        remaining = _lease_remaining()
        if sleeper is not time.sleep:
            # A supplied sleeper may advance a simulated clock or return
            # immediately. Give it one bounded call per poll interval so a
            # simulated long sleep cannot skip the lease renewal entirely.
            sleeper(
                max(
                    0.0,
                    min(interval, remaining, LEASE_RENEW_SECONDS)
                    if remaining is not None
                    else min(interval, LEASE_RENEW_SECONDS),
                )
            )
            if not runs.renew_watch_host_lease(project):
                return True
            return runs.end_lapsed_watch_seat(project)
        left = interval
        while True:
            if runs.end_lapsed_watch_seat(project):
                return True
            remaining = _lease_remaining()
            step = min(left, LEASE_RENEW_SECONDS)
            if remaining is not None:
                step = min(step, remaining)
            sleeper(max(0.0, step))
            if not runs.renew_watch_host_lease(project):
                return True
            left -= step
            if left <= 0:
                break
        return runs.end_lapsed_watch_seat(project)

    with _watch_registration(project, stall_window, sleeper=sleeper) as (
        acquired,
        watcher,
    ):
        if not acquired:
            yield {
                "project": project,
                "event": "watcher-live",
                "run_id": None,
                "classification": "watcher_live",
                "next_action": "wait for the live project watcher to report",
                "watcher_live": True,
                "watcher": watcher,
            }
            return

        # A registration provider may expose an opaque handle; only a mutable
        # producer record can carry stage annotations back to its exit writer.
        watch_record = watcher if isinstance(watcher, dict) else {}
        # The state each live run's predecessor last published. Taking the seat
        # runs this producer's first stream sweep, which reads the seed before it
        # appends and keeps it on the producer record; the ticker takes that one
        # read rather than making its own, because by now the sweep has written
        # this producer's own row for every live run and a second read would find
        # those rows instead of the predecessor's and announce every run as
        # unchanged. One read, taken after any wait for a foreign holder and
        # before the first append, therefore seeds both writers alike.
        producer = runs._WATCH_STREAM_PRODUCERS[project]
        published_states = dict(producer.seeded_states)
        # The interval actually slept grows while the project has no live run
        # pointer and returns to the base on the first wake that sees one. The
        # producer records it each pass so a reader sees how far it has backed
        # off without asking the process.
        poll_interval_current = poll_interval
        # The snapshots one armed watcher carries between its polls. It lives
        # only as long as this watcher, so an independently armed producer
        # starting later can never be served an earlier watcher's reading.
        snapshot_cache: dict[str, tuple[str, dict[str, Any]]] = {}
        # The lifts this producer has already announced. None on the first poll
        # after a (re)arm, so every lift already in force is written as baseline
        # inventory rather than announced as new, exactly as pointer rows read
        # on a re-arm. A reload replaces this process image in place, so the
        # memory resets with the seat and the baseline is re-emitted.
        lift_seen: dict[str, dict[str, Any]] | None = None
        # The limit resets this producer has already announced. Unlike a lift,
        # a reset becomes due on the clock rather than on a document moving, so
        # this memory is a set of event ids and the sweep that reads it rides
        # the clock-driven block below rather than the change gate. None on the
        # first pass after a (re)arm, and empty rather than populated, because
        # the sweep's own horizon is what keeps a restart from replaying old
        # news to the fleet.
        reset_seen: set[str] | None = None
        # The coordinator gate runs this producer has already announced. A gate
        # ends when its process goes, which moves no file, so this memory rides
        # the clock-driven block beside the reset sweep. None on the first pass
        # after a (re)arm, so a gate already running is drawn as baseline
        # inventory rather than announced as new.
        gate_seen: dict[str, Any] | None = None
        # The instant of this producer's last orphan sweep, so the pass that
        # walks the whole fleet runs on its own cadence rather than on every
        # tick. Zero rather than the armed instant, so the first pass sweeps:
        # a producer taking a seat for a project already holding a session
        # nobody follows sweeps it without waiting out one interval.
        swept_at = 0.0
        # The crew home's last fingerprint and the fleet it last listed. The
        # listing, the run-directory walk and the git sweeps run only when the
        # fingerprint moves; between moves the pointer set and its snapshots
        # are reused and only the per-run liveness probe is taken again. None
        # on the first pass, so the seat's opening sweep always runs, and the
        # empty pointer set it is compared against carries the fleet-wide
        # documents alone.
        home_token: tuple[Any, ...] | None = None
        pointers: list[dict[str, Any]] = []
        handed: set[str] = set()
        while True:
            try:
                with runs._producer_tick(), _classification_input_tick():
                    watch_record["last_stage"] = "lease-check"
                    if not runs.renew_watch_host_lease(project):
                        return
                    # An unlinked seat record is rewritten before anything else, so a
                    # producer whose file was removed is findable by unwatch again, and
                    # one superseded by a replacement producer ends here.
                    if not _recreate_unlinked_registration(project, watcher):
                        return
                    if runs.end_lapsed_watch_seat(project):
                        return
                    watch_record["last_stage"] = "polling"
                    # Every stream the tick reads is counted, so the registration
                    # carries what this poll actually parsed. An unchanged fleet
                    # resumes from every cursor and parses nothing, which is the value
                    # a reader uses to see the poll is stat-only rather than re-reading
                    # the whole of every transcript. The stream counter is taken and
                    # reset by the registration below rather than here, because the
                    # transition pass that follows it in the same loop reads streams
                    # too: a reset at the top of the tick would drop those bytes, and a
                    # poll would report less than it parsed. The admission check's own
                    # counter is reset here, so each of its reads lands in exactly one
                    # poll.
                    from reckon import _backends

                    take_admission_stream_bytes()
                    # The crew home's fingerprint. The listing, the run-directory
                    # walk and the git sweeps fire only when it moves; between moves the
                    # producer reuses the pointer set it last listed and takes only the
                    # per-run liveness probe, because a process can die with every file
                    # untouched and no stamp would move.
                    token = _crew_home_change_token(project, pointers)
                    sweep = home_token is None or token != home_token
                    if sweep:
                        handed = handover_run_ids(project)
                        pointers = list_live(project=project)
                        home_token = _crew_home_change_token(project, pointers)
                        # The lift document is folded on the same poll as the fleet, so
                        # a coordinator watching this project's stream sees a peer lift
                        # a group and sees the lift end on its own. The sweep writes
                        # only when a lift moved, and it never ends the seat: an
                        # unreadable document is the un-lifted state and is skipped
                        # with the memory kept.
                        lift_seen = _sweep_lift_rows(project, lift_seen)
                    # Two sweeps act on the clock rather than on a document, so they
                    # ride their own cadence instead of the change gate: a session left
                    # unattended past its grace and a review outliving its delivery both
                    # become due with every file still, and a gate waiting on a document
                    # would never fire. The orphan sweep's pass reaches the sessions no
                    # follower serves -- the watcher names the session explicitly and
                    # records itself as the writer -- and both are best-effort, because
                    # a sweep that raises must not end a seat whose whole job is to go on
                    # reporting the fleet.
                    passed_at = _utc_seconds()
                    if passed_at - swept_at >= WATCHER_SWEEP_INTERVAL_SECONDS:
                        swept_at = passed_at
                        try:
                            runs.sweep_unfollowed_sessions(project, pointers=pointers)
                        except Exception as exc:  # noqa: BLE001 - one bad pass ends nothing
                            print(f"orphan-sweep-failure: {project}: {exc}", flush=True)
                        try:
                            _stop_delivered_reviews(pointers, signal_run=signal_run)
                        except Exception as exc:  # noqa: BLE001 - one bad pass ends nothing
                            print(f"review-stop-failure: {project}: {exc}", flush=True)
                        # The model catalogue check rides the same cadence. It refreshes
                        # only when its snapshot is older than the configured refresh
                        # age, so a sweep inside the age fetches nothing; a refresh that
                        # raises is printed and never ends the seat.
                        try:
                            from reckon.crew import model_catalogue

                            model_catalogue.check_model_catalogue(project)
                        except Exception as exc:  # noqa: BLE001 - one bad pass ends nothing
                            print(
                                f"model-catalogue-refresh-failure: {project}: {exc}",
                                flush=True,
                            )
                        # A limit reset becomes due on the clock rather than on a
                        # document moving: an announced instant passes, and a store the
                        # change gate's fingerprint does not cover is written, with every
                        # file the gate reads still. So its sweep rides this cadence
                        # beside the neighbours rather than the gate above, and it is
                        # best-effort on the same terms.
                        reset_seen = _sweep_reset_rows(project, reset_seen)
                        # A coordinator's own gate run is the third record that becomes
                        # due on the clock: its end is its process going away, with no
                        # file written, so a gate waiting on a document would read as
                        # running until the next unrelated change. Best-effort on the
                        # same terms as its neighbours.
                        gate_seen = _sweep_gate_rows(project, gate_seen)
                    # A session's snapshot ages whether or not a document
                    # moves, so keeping it fresh is a duty of every beat rather
                    # than of the cadence above. The change gate is the sweep's
                    # other producer-side trigger, and a quiet fleet never opens
                    # it: the seat holder stays healthy and goes on drawing rows
                    # while its sessions' snapshots age out of the freshness
                    # window. Reaching the sweep on every beat costs a thread
                    # start and a stat identity; the sweep's own floor interval
                    # is what decides whether the beat publishes, so a fleet
                    # that is moving writes no more than it did. Best-effort on
                    # the same terms as its neighbours, and skipped by any
                    # process that is not this project's producer.
                    try:
                        runs.publish_obligations_on_beat(project)
                    except Exception as exc:  # noqa: BLE001 - one bad pass ends nothing
                        print(
                            f"obligation-beat-failure: {project}: {exc}",
                            flush=True,
                        )
                    moment = _utc_seconds()
                    watch_record["last_stage"] = "classifying"
                    if sweep:
                        beat_passes = runs.admission_pass_history()
                        current = {
                            str(pointer.get("run_id") or ""): _watch_snapshot(
                                pointer,
                                moment=moment,
                                stall_seconds=stall_seconds,
                                cache=snapshot_cache,
                                pointers=pointers,
                                passes=beat_passes,
                            )
                            for pointer in runs._tick_pointers(pointers)
                            if pointer.get("run_id")
                        }
                    else:
                        current = _quiet_beat_snapshots(
                            pointers,
                            snapshot_cache,
                            moment=moment,
                            stall_seconds=stall_seconds,
                        )
                    # An overrun becomes due on the clock, not on a document moving, so
                    # it is checked every pass rather than behind the change gate. The
                    # write happens at most once per run — the message's own exclusive
                    # create is what makes that true — so a quiet fleet costs one
                    # existence test per live pointer.
                    for pointer in runs._tick_pointers(pointers):
                        try:
                            notify_budget_overrun(pointer, now_seconds=moment)
                        except Exception as exc:  # noqa: BLE001 - one bad pass ends nothing
                            print(
                                f"budget-notice-failure: {project}: {exc}", flush=True
                            )
                    if current:
                        # A wake that sees a live run ends any back-off: the producer's
                        # interval is its base again from this pass.
                        poll_interval_current = poll_interval
                    update_watch_registration(
                        project,
                        last_stage=watch_record["last_stage"],
                        poll_interval_seconds=poll_interval_current,
                        bytes_parsed_last_poll=_backends.take_parsed_stream_bytes(),
                    )
                    if not current and not fleet_seen:
                        if _wait(poll_interval_current):
                            return
                        poll_interval_current = min(
                            poll_interval_current * 2.0, IDLE_POLL_INTERVAL_CAP_SECONDS
                        )
                        continue

                    path_coverage_figure = _critical_path_coverage(project)
                    counts = _transition_counts(
                        current,
                        pointers=pointers,
                        critical_path_coverage=path_coverage_figure,
                    )
                    watch_record["last_stage"] = "publishing"
                    if not fleet_seen:
                        fleet_seen = True
                        known = {
                            run_id: dict(snapshot)
                            for run_id, snapshot in current.items()
                        }
                        for snapshot in current.values():
                            run_id = str(snapshot.get("run_id") or "")
                            state = str(snapshot["state"])
                            published = published_states.get(run_id)
                            # A run the stream named at another state moved while the
                            # seat was down, so the row is the news a session wakes on;
                            # a run the stream never named, or that stands where it last
                            # did, is inventory and reads as a baseline, exactly as it
                            # did before the replacement learned the stream's memory.
                            yield _watch_transition(
                                project,
                                kind=(
                                    "transition"
                                    if published is not None and published != state
                                    else "baseline"
                                ),
                                snapshot=snapshot,
                                previous=published if published != state else None,
                                current=state,
                                counts=counts,
                                spend_runs=pointers,
                                rate_statuses=rate_statuses,
                                pointers=pointers,
                            )
                        continue

                    # The handovers are read on both sides of the pointer listing, so a
                    # request an admission pass takes during the listing is named by
                    # one read or the other.
                    folded, next_known = fleet_transitions(
                        known,
                        current,
                        ledger_run_ids=_ledger_run_id_reader(project),
                        handovers=handed | handover_run_ids(project),
                        critical_path_coverage=path_coverage_figure,
                    )
                    events = [
                        _watch_transition(
                            project,
                            kind="transition",
                            snapshot=snapshot,
                            previous=previous,
                            current=state,
                            counts=event_counts,
                            spend_runs=pointers,
                            rate_statuses=rate_statuses,
                            pointers=pointers,
                        )
                        for snapshot, previous, state, event_counts in folded
                    ]
                    known = next_known
                    if events:
                        yield from events
                        if not current:
                            return
                        continue
                    if _wait(poll_interval_current):
                        return
                    if not current:
                        poll_interval_current = min(
                            poll_interval_current * 2.0, IDLE_POLL_INTERVAL_CAP_SECONDS
                        )
            except runs._ProducerTickExpired:
                # Keep the previous complete fleet; a partial read cannot
                # establish that an unvisited run departed. Retry after yielding
                # to the producer's reload and lease checks.
                home_token = None
                if _wait(poll_interval):
                    return


def watch_follow(
    project: str,
    *,
    stall_window: str = DEFAULT_WATCH_STALL_WINDOW,
    poll_interval: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    transitions: bool = False,
) -> Iterator[dict[str, Any]]:
    """Yield each newly terminal run, or the full transition stream on request.

    An empty project remains armed until its first pointer appears. Once a
    fleet has appeared, removing its last pointer ends the stream. Terminal
    and stalled run ids are remembered so an unreconciled pointer cannot
    repeatedly wake the watcher or hide a later run.
    """
    if transitions:
        yield from watch_ticker(
            project,
            stall_window=stall_window,
            poll_interval=poll_interval,
            sleeper=sleeper,
        )
        return

    stall_seconds = parse_duration(stall_window)
    reported_runs: set[str] = set()
    fleet_seen = False

    with _watch_registration(project, stall_window) as (acquired, watcher):
        if not acquired:
            yield {
                "project": project,
                "event": "watcher-live",
                "run_id": None,
                "classification": "watcher_live",
                "next_action": "wait for the live project watcher to report",
                "watcher_live": True,
                "watcher": watcher,
            }
            return

        watch_record = watcher if isinstance(watcher, dict) else {}
        while True:
            watch_record["last_stage"] = "polling"
            pointers = list_live(project=project)
            if not pointers:
                if fleet_seen:
                    return
                watch_record["last_stage"] = "waiting"
                sleeper(poll_interval)
                continue
            fleet_seen = True

            moment = _utc_seconds()
            watch_record["last_stage"] = "classifying"
            classified = [
                (pointer, classify_pointer(pointer, now_seconds=moment))
                for pointer in pointers
            ]
            for _pointer, row in classified:
                run_id = str(row.get("run_id") or "")
                if run_id not in reported_runs and row.get("manifest_status") in {
                    "complete",
                    "blocked",
                    "failed",
                }:
                    reported_runs.add(run_id)
                    yield {"project": project, "event": "terminal", **row}
                    break
            else:
                for pointer, row in classified:
                    run_id = str(row.get("run_id") or "")
                    if run_id not in reported_runs and row.get(
                        "manifest_status"
                    ) not in {"complete", "blocked", "failed"}:
                        quiet = _run_stream_quiet_seconds(pointer, now_seconds=moment)
                        # A quiet stream sleeping in a bounded wait is paused,
                        # not stalled, so it must not wake the follower the way
                        # a hang does — the same correction the ticker applies.
                        # Only a live process can be sitting in the wait: a dead
                        # one followed a bounded call no further and is a lost
                        # run the follower must still report.
                        live = row.get("process_alive") is True
                        if quiet > _stall_window_seconds(row, stall_seconds) and (
                            not live or _stall_wait_reason(pointer) is None
                        ):
                            reported_runs.add(run_id)
                            yield {
                                "project": project,
                                "event": "stalled",
                                **row,
                                "stalled_for_seconds": quiet,
                            }
                            break
                else:
                    watch_record["last_stage"] = "waiting"
                    sleeper(poll_interval)


def recover(
    *,
    project: str | None = None,
    config: Mapping[str, Any] | None = None,
    launcher: Callable[..., Any] | None = None,
    dispatch_reviews: bool = False,
    any_session: bool = False,
) -> dict[str, Any]:
    """Classify live pointers; launch reviews only with --dispatch-reviews and --project.

    Each pointer is re-observed first, so the classification rests on the
    current stream and process table rather than on whatever the last writer
    believed. What gets repaired is the *record*: no worktree is removed, no
    process is reaped, and no run is promoted on this command's initiative — a
    completed-but-unpromoted run is reported with its manifest path so the
    orchestrator can promote it deliberately.

    Review dispatch requires ``dispatch_reviews`` and a named project. It
    reaches only runs whose dispatching session still has a live follower;
    otherwise the review remains with its coordinator. The sweep prefers the
    local lane unless the reviewed node explicitly declared another backend.

    ``any_session`` drops the live-follower condition. The admit service sweeps
    with it, because a delivered run whose coordinator has stopped still owes a
    review before it can land, and nothing else would dispatch it.
    """
    from reckon.crew.dispatch import observe

    if dispatch_reviews and not project:
        raise CrewError("review dispatch requires --project with --dispatch-reviews")

    reports = []
    scoring: list[dict[str, Any]] = []
    listed = list(list_live())
    for pointer in listed:
        if project and str(pointer.get("project") or "") != project:
            continue
        run_id = str(pointer.get("run_id") or "")
        observed: Mapping[str, Any] = pointer
        unreadable = ""
        if run_id:
            try:
                observed = observe(run_id, config=config)
            except (CrewError, BackendError) as exc:
                # A stream a backend's dialect refuses is one run's fault. A
                # pointer moved to another harness keeps the stream its first
                # harness wrote, and left uncaught that refusal ended the pass
                # for every other run of the project, so none of them was
                # classified and no review they owed was composed.
                unreadable = str(exc)
        observed = _derive_missing_manifest(observed, config=config)
        report = classify_pointer(observed)
        if unreadable:
            report["detail"] = f"{report['detail']} (stream unreadable — {unreadable})"
        reports.append(report)
        if (
            report["classification"] == "scoring"
            or delivered_under_blocked_reading(report)
            or (
                report["classification"] == "promotable"
                and figure_review_retry_owed(observed)
            )
        ):
            scoring.append(observed)
    reports = group_terminal_lane_events(reports)
    counts = {
        name: sum(1 for item in reports if item["classification"] == name)
        for name in (
            "running",
            "scoring",
            "promotable",
            "completed_unpromoted",
            INTERRUPTED_RUN_PHASE,
            "abandoned",
            "lane-event",
        )
    }
    for name in ("waiting", "paused", "stopped", "blocked", "failed", "unreadable"):
        count = sum(1 for item in reports if item["classification"] == name)
        if count:
            counts[name] = count
    reflex = []
    awaiting_coordinator = []
    awaiting_lost_session = []
    if dispatch_reviews:
        # A run whose owning session is lost owes a review nobody is left to
        # read. Composing one creates a request that can only be refused, so it
        # is not composed at all -- not by this sweep's ``any_session`` path and
        # not by a coordinator's own. The duty is not dropped: the run is carried
        # into the decision raised for its session, and it is reported here
        # rather than left to reappear as a refusal every pass.
        from reckon.crew import lost_sessions as _lost_sessions

        # Every live pointer dates its session, not only the run that owes the
        # review: a session with no lease or process is dated from its oldest
        # record, and reading only the scoring run would date it younger than
        # the admit pass does. A younger answer under-detects lostness, which
        # is the behaviour this suppression exists to stop.
        lost_reads = _lost_sessions.LostSessionReads(pointers=listed)
        for record in scoring:
            session = str(record.get("session") or "")
            if session and lost_reads.answer(
                session, str(record.get("project") or project or "")
            ).get("lost"):
                awaiting_lost_session.append(
                    {
                        "run_id": str(record.get("run_id") or ""),
                        "status": "awaiting-lost-session",
                        "reason": (
                            f"session {session!r} is lost, so no review is "
                            "composed under it"
                        ),
                    }
                )
                continue
            if not any_session and (
                not session or not runs.follower_state(project, session).get("live")
            ):
                awaiting_coordinator.append(
                    {
                        "run_id": str(record.get("run_id") or ""),
                        "status": "awaiting-coordinator",
                        "reason": f"dispatching session {session or '<missing>'!r} is not live",
                    }
                )
                continue
            reflex.append(
                dispatch_review_for_run(
                    record, config=config, launcher=launcher, prefer_local=True
                )
            )
    return {
        "runs": reports,
        "counts": counts,
        "classes": list(RECOVERY_CLASSES),
        "reviews_dispatched": [
            r["review_run_id"] for r in reflex if r.get("dispatched")
        ],
        "reviews_awaiting_lane": [
            r["run_id"] for r in reflex if r.get("awaiting_lane")
        ],
        "reviews_refused": [r for r in reflex if r.get("refused")],
        "reviews_awaiting_coordinator": awaiting_coordinator,
        "reviews_awaiting_lost_session": awaiting_lost_session,
    }


from .recovery_classification import (  # noqa: E402
    classify_pointer,
)
from .recovery_liveness import (  # noqa: E402
    _attempt_awaits_its_worker,
    _attempt_started_seconds,
    _int_or_none,
    _live_descendant,
    _process_reading,
    _record_newest_stream,
    _resumed_launch_is_stranded,
    _run_stream_quiet_seconds,
    _stranded_attempt_clause,
    _worker_record_liveness,
    _worker_record_pid,
    local_liveness,
)
from .recovery_memo import (  # noqa: E402
    _classification_input_tick,
    _classification_inputs,
    _classification_key,
    _file_identity,
    _worktree_head_identity,
    group_terminal_lane_events,
    take_admission_stream_bytes,
)
from .recovery_review_delivery import (  # noqa: E402
    _stop_delivered_reviews,
)
from .recovery_review_dispatch import (  # noqa: E402
    _resolved_review_config,
    delivered_under_blocked_reading,
    dispatch_review_for_run,
    figure_review_retry_owed,
)
from .recovery_vocabulary import (  # noqa: E402
    RECOVERY_CLASSES,
    RECOVERY_VERBS,
    REVIEW_ROLE,
    WAITING_STATUS,
)
from .recovery_wait import (  # noqa: E402
    STREAM_RESULT_RECORD_TYPE,
    _newest_stream_last_record_type,
    _process_exit_reason,
    _stall_wait_reason,
)
