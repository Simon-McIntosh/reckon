# ruff: noqa: I001, UP035
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from collections import OrderedDict
from contextvars import ContextVar
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from reckon import file_memo
from reckon._timestamps import parse_utc
from reckon.crew import runs
from reckon.crew import review as review_module
from reckon.crew.node import (
    INTERRUPTED_RUN_PHASE,
    LOG_STALE_AFTER_SECONDS,
)
from .recovery_liveness import (
    ATTEMPT_RECORD_NAME,
    EXIT_RECORD_NAME,
    WORKER_RECORD_NAME,
    _run_home_holds_records,
)


# A burst is anchored to its first end, so a chain of nearby endings cannot
# silently join events whose first and last runs ended minutes apart.
LANE_EVENT_WINDOW_SECONDS = 30


@contextlib.contextmanager
def _memo_published(record: Mapping[str, Any], memo: dict[str, Any]) -> Iterator[None]:
    """Make a classification's memo reachable to the stream readers it calls.

    The readers that consult this run's stream take the record and nothing else,
    because callers replace them wholesale in tests that need to shape a row.
    Widening their signature to carry a cache would break every such caller, so
    the memo is published here for the duration of the calls that need it and
    read back by run id. A memo left published by an interrupted call answers
    for the same run only, and the stream entry is guarded by the identity of
    the file it was read from, so a stale in-flight memo can serve nothing the
    file itself does not still say.
    """
    global _CLASSIFICATION_MEMO_IN_FLIGHT
    previous = _CLASSIFICATION_MEMO_IN_FLIGHT
    _CLASSIFICATION_MEMO_IN_FLIGHT = (str(record.get("run_id") or ""), memo)
    try:
        yield
    finally:
        _CLASSIFICATION_MEMO_IN_FLIGHT = previous


def _memo_for(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The memo a running classification published for this run, if any."""
    active = _CLASSIFICATION_MEMO_IN_FLIGHT
    if active is None or active[0] != str(record.get("run_id") or ""):
        return None
    return active[1]


# ── The classification memo ─────────────────────────────────────────────────
# A classification reads the pointer, the assertion a run's manifest makes, the
# worker's own stream and the review stored against it. Over a fleet that is
# several hundred files, and the stream is the expensive one: a worker's log is
# megabytes by the end of a turn and every reader that re-derives a row pays to
# parse it again. The memo below keeps what those reads produced beside the
# pointer, keyed by file identities and the gate captures acceptance records, so
# a second reader of an unchanged run answers from the memo instead of the
# files. Nothing about the run's liveness is memoised: a process table is not a
# file, and the row must still be built from a reading taken now.
CLASSIFICATION_MEMO_NAME = "classification.json"
CLASSIFICATION_MEMO_VERSION = 1

# The memo a classification in progress is reading through, published for the
# calls that consult this run's stream and withdrawn when they return.
_CLASSIFICATION_MEMO_IN_FLIGHT: tuple[str, dict[str, Any]] | None = None

# Bytes represented by records the admission check examined since the count
# was last taken. The parsed cache can supply those records without disk I/O;
# this counts logical scan work rather than physical reads. A one-element cell
# keeps the counter mutable without a module-level global statement.
_ADMISSION_STREAM_BYTES = [0]


def take_admission_stream_bytes() -> int:
    """Logical stream bytes the admission check examined since last taken."""
    value = _ADMISSION_STREAM_BYTES[0]
    _ADMISSION_STREAM_BYTES[0] = 0
    return value


def _count_admission_bytes(count: int) -> None:
    if count > 0:
        _ADMISSION_STREAM_BYTES[0] += count


# The run directory's records the classification consults, named here so the
# memo's key covers them: each is a file whose content moves the row.
_CLASSIFICATION_RUN_RECORDS = (
    EXIT_RECORD_NAME,
    WORKER_RECORD_NAME,
    ATTEMPT_RECORD_NAME,
)


def _file_identity(path: str | Path) -> str:
    """The stat identity of one input, or ``absent`` when there is no file.

    Absence is an identity rather than a null: a record that appears where the
    last classification found none changes the answer, and a key that could not
    tell the two apart would serve the reading taken before it existed.
    """
    try:
        stat = Path(path).stat()
    except OSError:
        return "absent"
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


def _file_inode(path: str | Path) -> str:
    """A file's device and inode, the identity that moves when it is replaced.

    A stream that has only grown keeps its inode and may be resumed; a stream
    written anew at the same path is a different file, and an offset into a
    predecessor's bytes means nothing in a file that never held them.
    """
    try:
        info = Path(path).stat()
    except OSError:
        return "absent"
    return f"{info.st_dev}:{info.st_ino}"


def _classification_memo_path(record: Mapping[str, Any]) -> Path | None:
    """One run's classification memo, or None for a record without a run id.

    The memo lives in the run's own directory rather than beside its pointer.
    The pointer directory is enumerated as pointers — several readers list it
    and take every ``*.json`` in it for a run, and one of them asserts the list
    holds nothing else — so a cache written there would be read as a run that
    does not exist. Nothing enumerates a run directory for pointers, and the
    memo is the run's own business besides: what it caches is what the run's
    manifest, stream and review said.
    """
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return None
    return runs.run_dir(run_id) / CLASSIFICATION_MEMO_NAME


def _read_classification_memo(record: Mapping[str, Any]) -> dict[str, Any]:
    """The memo persisted for one run, or an empty one.

    Read verbatim and defensively: a file another writer caught mid-rewrite, or
    one written by an older layout, is an empty memo rather than an error, so a
    damaged cache costs a recomputation and never a wrong row.
    """
    path = _classification_memo_path(record)
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    if payload.get("version") != CLASSIFICATION_MEMO_VERSION:
        return {}
    return dict(payload)


def _write_classification_memo(
    record: Mapping[str, Any], memo: Mapping[str, Any]
) -> None:
    """Persist one run's memo in its directory, atomically and best-effort.

    The memo is a cache written by a read, so it never brings a run's home into
    being: :func:`_run_home_holds_records` is the one rule for that, shared
    with the launcher observation the same read may write. A directory that
    already holds the run's records is left to keep its memo.

    Every reader of the live fleet shares these files, so the write lands
    through a rename: a reader either sees the previous memo or this one, never
    half of either. A memo that cannot be written is not an error — it costs
    the next reader a recomputation.
    """
    path = _classification_memo_path(record)
    if path is None:
        return
    if not _run_home_holds_records(path.parent):
        return
    payload = dict(memo)
    payload["version"] = CLASSIFICATION_MEMO_VERSION
    serialised = json.dumps(payload, sort_keys=True)
    try:
        if path.read_text(encoding="utf-8") == serialised:
            # A steady tick classifies each live run to the same memo it wrote
            # last time; rewriting it would open a temporary file and rename it
            # every tick for bytes already on disk.
            return
    except OSError:
        pass
    from reckon._store import write_atomically

    try:
        write_atomically(
            path,
            lambda handle: handle.write(serialised),
            fsync=False,
            mode=0o600,
        )
    except (OSError, TypeError, ValueError):
        return


def _git_directory(tree: Path) -> Path | None:
    """A checkout's own git directory, following the pointer a worktree writes.

    A linked worktree keeps a file where a checkout keeps a directory, and that
    file names the git directory the worktree's refs and head live in. Both
    shapes resolve here, so the identity below reads the same two files whether
    the run sits in the repository or in a worktree of it.
    """
    marker = tree / ".git"
    try:
        if marker.is_dir():
            return marker
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    written = Path(text.split(":", 1)[1].strip())
    if not written.is_absolute():
        written = tree / written
    return written


def _named_ref(head: str) -> str:
    """The ref ``head`` names, or empty when it carries a revision itself."""
    return head.split(":", 1)[1].strip() if head.startswith("ref:") else ""


def _ref_roots(git_dir: Path) -> tuple[Path, Path]:
    """The directories a ref named by HEAD may live in, worktree first.

    A linked worktree's git directory holds a ``commondir`` pointer to the
    repository that keeps its refs, so the worktree's own directory is searched
    first and the shared one second. A checkout without the pointer is its own
    common directory, and both entries are then that same path.
    """
    try:
        pointer = (git_dir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        pointer = ""
    if not pointer:
        return git_dir, git_dir
    written = Path(pointer)
    common = written if written.is_absolute() else git_dir / written
    return git_dir, common


def _is_full_revision(value: str) -> bool:
    """Whether ``value`` is a full object id a caller may trust unresolved.

    A branch name, an abbreviation or a ref name all spell a revision, but any
    of them may move or name nothing, so only a full object id written down is
    safe to return without asking git what it currently resolves to.
    """
    return bool(re.fullmatch(r"[0-9A-Fa-f]{40,64}", value))


def _worktree_head_revision(tree: Path | None) -> str:
    """The full revision a checkout currently names, read from git's files.

    A detached worktree's ``HEAD`` carries the revision itself, and an attached
    checkout names a ref whose loose file carries it, so an ordinary row's head
    is two small file reads rather than a subprocess. The revision is returned
    only when a file holds one: a ref kept solely in ``packed-refs``, an
    unreadable git directory, or anything else unresolved returns empty, and the
    caller asks git as it does today.
    """
    if tree is None:
        return ""
    git_dir = _git_directory(tree)
    if git_dir is None:
        return ""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if _is_full_revision(head):
        return head
    ref = _named_ref(head)
    if not ref:
        return ""
    for base in _ref_roots(git_dir):
        try:
            resolved = (base / ref).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        return resolved if _is_full_revision(resolved) else ""
    return ""


def _worktree_head_identity(tree: Path | None) -> str:
    """The revision a checkout currently names, read as files rather than by git.

    A stored review is selected against the head of the tree it describes, so
    that head is an input of the classification exactly as the manifest and the
    stream are. Reading it through a subprocess would cost a process per
    pointer per sweep, and the answer is two small files: the git directory's
    ``HEAD``, which either carries a revision or names a ref, and the ref it
    names. A ref held only in ``packed-refs`` is identified by that file's stat
    instead, which moves when a pack is rewritten.
    """
    if tree is None:
        return "no-tree"
    git_dir = _git_directory(tree)
    if git_dir is None:
        return "no-git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "no-head"
    parts = [head]
    ref = _named_ref(head)
    if ref:
        _, common = _ref_roots(git_dir)
        loose = None
        for base in (git_dir, common):
            candidate = base / ref
            try:
                loose = candidate.read_text(encoding="utf-8").strip()
                break
            except OSError:
                continue
        parts.append(
            loose if loose is not None else _file_identity(common / "packed-refs")
        )
    return "|".join(parts)


def _own_staging_records(names: Sequence[str], run_id: str) -> tuple[bool, list[str]]:
    """Whether one of ``names`` is this run's own record, and its revision copies.

    The names come from the store index's per-run map, so the pass costs the
    run's record count and never the store's. ``{run_id}.json`` is the run's one
    record and ``{run_id}.at-<sha>.json`` its revision-keyed copies.
    """
    exact = f"{run_id}.json"
    revision_pattern = f"{run_id}.at-*.json"
    present = False
    revisions: list[str] = []
    for name in names:
        if name == exact:
            present = True
        elif fnmatchcase(name, revision_pattern):
            present = True
            revisions.append(name)
    return present, revisions


def _own_review_record_exists(
    record: Mapping[str, Any], *, names: list[str] | None = None
) -> bool:
    """Whether the store holds a record at one of this run's own paths.

    The distinction decides what a memo may serve: a run with its own file is
    answered from that file alone, while a run without one is answered by a
    listing of the whole store for a record filed under another run's id. Only
    the first of those is keyed on the run's own paths, so only the first may be
    served from a memo without a store-wide identity behind it.

    A staging store answers from its index's per-run map, so the check costs the
    run's own records and not the store's size. A directory that keeps no index
    is listed, and that listing is the one the paragraph above describes.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if not project or not run_id:
        return False
    directory = review_module.review_store_root() / project
    if names is None:
        names = review_run_record_names(directory, run_id)
    if names is not None:
        return _own_staging_records(names, run_id)[0]
    if _record_exists(directory / f"{run_id}.json"):
        return True
    try:
        return bool(_store_paths(directory, f"{run_id}.at-*.json"))
    except OSError:
        return False


def _misfiled_review_candidates(record: Mapping[str, Any]) -> list[Path]:
    """The store's files that can answer this run from another run's id.

    A run with no record of its own is answered by searching the store for a
    record whose content names it, and that search resolves through the store
    index rather than opening every file. The index is the same enumeration
    read here, so the candidates named are the ones such a lookup can return
    and the two cannot drift.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if not project or not run_id:
        return []
    directory = review_module.review_store_root() / project
    entries = review_module._store_index(directory).get(run_id) or []
    return [Path(entry["path"]) for entry in entries if entry.get("path") is not None]


def _review_input_identities(record: Mapping[str, Any]) -> dict[str, str]:
    """The identity of every review-store file this run's review is read from.

    The store is read by run id and by revision, so the candidates are the
    run's own path and any revision-keyed copy of it. The project directory
    joins them because a record filed under another run id is found by listing
    the directory, and the listing moves when an entry is added or removed. A
    record filed under another run id is itself among the inputs whenever this
    run has none of its own, because it is then the record the selection reads:
    the directory's identity does not move when such a file is rewritten in
    place, so the file's own identity is what carries that rewrite into the key.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    identities: dict[str, str] = {}
    if not project or not run_id:
        return identities
    # The committed reviews tree is read before the staging store, so a promoted
    # run's classification reads it: its run directory and every record filed
    # under the run id are inputs beside the staging candidates. A committed
    # record appears where the staging store holds none, and committing one adds
    # a file and moves the directory, so a key that skipped that tree would
    # serve the classification taken before the record was committed over the
    # record the reader now returns.
    committed = review_module.committed_review_root(project)
    committed_record_exists = False
    if committed is not None:
        run_directory = committed / review_module.COMMITTED_RUN_DIRNAME / run_id
        identities[str(run_directory)] = _directory_identity(run_directory)
        with contextlib.suppress(OSError):
            for path in sorted(run_directory.glob("*.json")):
                identities[str(path)] = _file_identity(path)
                committed_record_exists = True
    directory = review_module.review_store_root() / project
    # A staging store's index answers this run's own record names without a
    # listing, so one pointer costs its own records and never the store's size.
    # A directory that keeps no index is read through its listing, as before.
    run_names = review_run_record_names(directory, run_id)
    if run_names is not None:
        snapshot = None
        own_record_present, revision_names = _own_staging_records(run_names, run_id)
        staging_candidates = [directory / name for name in revision_names]
        # The index already names this run's candidates, so the shared
        # directory's identity stands in as a snapshot: another run's write
        # moves the document, and this run's own candidates carry its change.
        identities[str(directory)] = "tick-snapshot"
    else:
        snapshot = _tick_store(directory)
        own_record_present = _own_review_record_exists(record)
        staging_candidates = []
        with contextlib.suppress(OSError):
            staging_candidates.extend(
                sorted(_store_paths(directory, f"{run_id}.at-*.json"))
            )
        # A tick knows every candidate's identity. Another run's atomic write
        # therefore cannot invalidate this run merely by moving the shared
        # directory.
        identities[str(directory)] = (
            "tick-snapshot" if snapshot is not None else _directory_identity(directory)
        )
    # A run whose record is committed is answered from the committed tree before
    # any staging file is consulted, so its own record exists and no store-wide
    # staging search runs — the same settling the staging check makes alone.
    own_record_exists = committed_record_exists or own_record_present
    # Whether the run has a record at one of its own paths is part of the key
    # rather than a note beside it: a run with none is answered by listing the
    # whole store, so the appearance of its own file is what moves that answer
    # from a listing to a read, and a key that could not see the difference
    # would serve the listing's verdict over the record a reviewer just wrote.
    identities[f"own-review-record:{run_id}"] = (
        "present" if own_record_exists else "absent"
    )
    candidates = [directory / f"{run_id}.json", *staging_candidates]
    if snapshot is not None or not own_record_exists:
        candidates.extend(_misfiled_review_candidates(record))
    for path in candidates:
        identities[str(path)] = _record_identity(path)
    return identities


def _review_annotation_identities(record: Mapping[str, Any]) -> dict[str, str]:
    """The manifest and gate logs used to annotate this run's stored review."""
    run_id = str(record.get("run_id") or "")
    if not run_id:
        return {}
    directory = runs.run_dir(run_id)
    manifest = directory / review_module._MANIFEST_FILE_NAME
    signature = _file_identity(manifest)
    identities = {str(manifest): signature}
    if signature == "absent":
        # A run with no manifest yet has nothing to annotate a review from, and
        # the read would raise rather than answer: the memo stores only what a
        # computation returned, so every poll would open the missing file again
        # and an unchanged run would cost an open instead of a stat.
        return identities
    try:
        text = file_memo.memoized_key(
            "review_annotation_manifest",
            (str(manifest), signature),
            lambda: manifest.read_text(encoding="utf-8", errors="replace"),
        )
    except OSError:
        return identities
    for field in (review_module._BASE_LOG_FIELD, review_module._HEAD_LOG_FIELD):
        named = review_module._gate_log_path(text, field)
        if not named:
            continue
        path = Path(named)
        if not path.is_absolute():
            path = directory / path
        identities[str(path)] = _gate_log_verdict_identity(
            path, review_module._arm_directory(text, field), run_id=run_id
        )
    return identities


def _gate_log_verdict_identity(
    path: str | Path, arm_directory: str | Path | None = None, *, run_id: str = ""
) -> str:
    """The capture and result, preserving only a recorded acceptance replay."""
    return json.dumps(
        [
            _gate_log_capture_identity(run_id, path),
            _gate_log_verdict(path, arm_directory),
        ]
    )


def _gate_log_capture_identity(run_id: str, path: str | Path) -> str:
    """An external rewrite moves the input even when its verdict is unchanged."""
    signature = _file_identity(path)
    if not run_id:
        return signature
    receipt = runs.run_dir(run_id) / "gate-replay-input.json"
    try:
        recorded = file_memo.memoized_key(
            "gate_replay_input",
            (str(receipt), _file_identity(receipt)),
            lambda: json.loads(receipt.read_text()),
        )
    except (OSError, ValueError):
        return signature
    if (
        isinstance(recorded, Mapping)
        and recorded.get("path") == str(Path(path).resolve())
        and recorded.get("output_identity") == signature
        and isinstance(recorded.get("input_identity"), str)
    ):
        return recorded["input_identity"]
    return signature


def _gate_log_replay_snapshot(run_id: str, path: str) -> dict[str, str] | None:
    """Read a stable capture immediately beside acceptance's gate execution."""
    if not path:
        return None
    signature = _file_identity(path)
    verdict = _gate_log_verdict(path)
    if not verdict.startswith("{") or json.loads(verdict).get("exit_status") is None:
        return None
    identity = _gate_log_capture_identity(run_id, path)
    if signature != _file_identity(path):
        return None
    return {
        "path": str(Path(path).resolve()),
        "file_identity": signature,
        "input_identity": identity,
        "verdict": verdict,
    }


def _record_gate_log_replay(run_id: str, before: Mapping[str, str] | None) -> None:
    """Keep the input identity only for the unchanged result this replay wrote.

    The receipt names the precise post-replay capture. Any later write stops
    matching it, so a coordinator's repaired evidence forces another judgement.
    A missing receipt fails closed by leaving the capture as a moved input.
    """
    if before is None:
        return
    after = _gate_log_replay_snapshot(run_id, before["path"])
    if (
        after is None
        or before["verdict"] != after["verdict"]
        or before["file_identity"] == after["file_identity"]
    ):
        return
    with contextlib.suppress(OSError):
        runs._write_json(
            runs.run_dir(run_id) / "gate-replay-input.json",
            {
                "path": after["path"],
                "input_identity": before["input_identity"],
                "output_identity": after["file_identity"],
            },
        )


def _gate_log_verdict(path: str | Path, arm_directory: str | Path | None = None) -> str:
    """The result a log records, independent of timing and capture rewrites.

    A gate can overwrite its cited log when acceptance replays it. File stats
    detect when to read those bytes again; only the measured verdict, failures
    and revision decide whether that replay may preserve its input identity.
    """
    signature = _file_identity(path)
    if signature == "absent":
        return signature

    def read() -> str:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        result = review_module.arm_log_observation(text, arm_directory)
        result["failure_count"] = review_module.pytest_summary_failure_total(text)
        result["revision"] = review_module.recorded_log_revision(text)
        # A log without a readable verdict must still invalidate its readers
        # when its bytes change, rather than flatten every unknown into a pass.
        if result["exit_status"] is None:
            result["unmeasured"] = hashlib.sha256(text.encode()).hexdigest()
        return json.dumps(result, sort_keys=True)

    try:
        return file_memo.memoized_key(
            "gate_log_verdict_identity",
            (str(path), signature, str(arm_directory)),
            read,
        )
    except OSError:
        return f"unreadable:{signature}"


def _directory_identity(path: Path) -> str:
    """The stat identity of a directory, including when its entries last moved.

    A directory's own mtime and ctime change when an entry is added, removed or
    replaced, which is what makes an index over its entries current or stale.
    That is a different question from a file's identity — a file rewritten in
    place keeps its own name — so the two are read by different readers.
    """
    try:
        info = path.stat()
    except OSError:
        return "absent"
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


_TICK_CLASSIFICATION_INPUTS: ContextVar[dict[str, dict[str, str]] | None] = ContextVar(
    "tick_classification_inputs", default=None
)
# The review answer's own inputs, memoised per run beside the classification's:
# a caller that reads the review and one that reads the whole classification
# share one computation of them within a tick.
_TICK_REVIEW_READ_INPUTS: ContextVar[dict[tuple[str, str], dict[str, str]] | None] = (
    ContextVar("tick_review_read_inputs", default=None)
)


@contextlib.contextmanager
def _classification_input_tick() -> Iterator[None]:
    """Share each run's file identities only for the duration of one tick."""
    token = _TICK_CLASSIFICATION_INPUTS.set({})
    review_token = _TICK_REVIEW_READ_INPUTS.set({})
    try:
        with review_store_tick():
            yield
    finally:
        _TICK_REVIEW_READ_INPUTS.reset(review_token)
        _TICK_CLASSIFICATION_INPUTS.reset(token)


def _review_read_inputs(
    record: Mapping[str, Any], *, tree: Path | None = None
) -> dict[str, str]:
    """The identity of every input of this run's stored-review answer.

    Only the review is described here, unlike :func:`_classification_inputs`:
    the review is read from the store's files for this run and annotated from
    the reviewed run's manifest and the gate logs it names, and nothing else.
    A live worker's stream is an input of its liveness reading and not of its
    review, so a tick whose only move is the stream answers the review from the
    previous read rather than opening the store again.

    ``tree`` is the checkout the review is selected against, which the legacy
    reconstruction reads; it defaults to the one the record names.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if tree is None:
        tree = _review_tree(record)
    key = (run_id, str(tree))
    tick_inputs = _TICK_REVIEW_READ_INPUTS.get()
    if run_id and tick_inputs is not None and key in tick_inputs:
        return tick_inputs[key]
    identities: dict[str, str] = {}
    if project and run_id:
        identities.update(_review_input_identities(record))
        identities.update(_review_annotation_identities(record))
    identities[f"git-head:{tree}"] = _worktree_head_identity(tree)
    if run_id and tick_inputs is not None:
        tick_inputs[key] = identities
    return identities


def _classification_inputs(record: Mapping[str, Any], log: Path) -> dict[str, str]:
    """Every file one classification reads, with its identity.

    The set is the pointer, the manifest, the stream the observation reads, the
    run directory's own records, and the review store's candidates for this
    run. It is computed from the same paths the classification itself resolves,
    so the key describes the reads that were actually made rather than a
    separately maintained list of them.
    """
    run_id = str(record.get("run_id") or "")
    tick_inputs = _TICK_CLASSIFICATION_INPUTS.get()
    if run_id and tick_inputs is not None and run_id in tick_inputs:
        return tick_inputs[run_id]
    identities: dict[str, str] = {}
    if run_id:
        pointer = runs.pointer_path(run_id)
        identities[str(pointer)] = _file_identity(pointer)
    manifest = str(record.get("manifest_path") or "")
    if manifest:
        identities[manifest] = _file_identity(manifest)
    identities[str(log)] = _file_identity(log)
    directory = _run_directory(record)
    for name in _CLASSIFICATION_RUN_RECORDS:
        record_path = directory / name
        identities[str(record_path)] = _file_identity(record_path)
    # The review's own inputs include the revision the run's tree carries now,
    # which no reader of the review calls a file: a tree that gained a commit
    # between two classifications moves the record that describes it, and
    # serving the earlier one would report a review of code the run no longer
    # holds. The same set keys the review answer, so it is computed once here
    # and reused there.
    identities.update(_review_read_inputs(record, tree=_review_tree(record)))
    if run_id and tick_inputs is not None:
        tick_inputs[run_id] = identities
    return identities


def _classification_key(identities: Mapping[str, str]) -> str:
    """One key from a set of input identities, order-independent and stable."""
    rendered = "\n".join(f"{path}={identities[path]}" for path in sorted(identities))
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _read_review_once(
    record: Mapping[str, Any],
    selector: tuple[str, ...],
    reader: Callable[[], Any],
    *,
    tree: Path | None = None,
) -> Any:
    """Answer one stored-review selection, re-reading only when an input moved.

    ``reader`` performs the selection and its return value is the answer. The
    key is the run, the selection asked for -- the record describing a named
    head, or the newest record -- and the digest of the inputs that answer
    depends on, never the classification's wider input set, so a run whose
    stream or pointer moved still answers its review from the last read. A
    record rewritten in place, a new copy of it, a reviewed manifest rewritten
    or an external rewrite of a gate log it names move the digest and force the read.

    The holding is :func:`reckon.file_memo.memoized_key`, the store's own
    bounded LRU behind its lock: it copies in and out, so a caller that
    annotates or normalises the record it was given cannot alter what the store
    reports to the next reader, and two readers that miss at once -- the review
    reflex on its own thread beside the tick -- cannot race on the cache's own
    structure.

    The files the answer was read past travel with it. A reader meets a record
    mid-write by skipping it, and a held answer serves the next reader without
    that read: the file is still unreadable, so the findings the read collected
    are noted again wherever the answer is served, into whatever region is open
    then. Without them a later derivation of the same fleet reports no finding
    at all and its duties disagree with the ones a sweep of the same files
    publishes.

    This key is the run's classification inputs rather than the store's current
    entries, so an answer held here outlives a record being deleted. The replay
    is what keeps that honest: a finding is noted only while the file it names
    is still there. :func:`reckon.crew.review_records.memoised_read` is the
    holder, shared with the callers whose keys do name the store's entries.
    """
    project = str(record.get("project") or "")
    run_id = str(record.get("run_id") or "")
    if not project or not run_id:
        return reader()
    digest = _classification_key(_review_read_inputs(record, tree=tree))
    return memoised_read(
        "stored_review_answer", (project, run_id, *selector, digest), reader
    )


# Tokens a terminal message carries that belong to the run rather than to the
# cause: the run's own id, a named process id, and any timestamp the message
# quotes. They are removed before the message is hashed into a lane-cause
# signature, so two runs one cause stopped correlate, while everything else the
# message says and the cause kind beside it stay in the hash and keep two
# different causes apart.
_LANE_CAUSE_RUN_ID = re.compile(r"\br-\d{8}t\d{6,}[a-z0-9-]*")
_LANE_CAUSE_PID = re.compile(r"\bpid[=: ]+\d+\b")
_LANE_CAUSE_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b"
)
_LANE_CAUSE_CLOCK_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:[ap]\.?m\.?)?\b")


def _lane_cause_signature_text(lowered: str) -> str:
    """A terminal message with the tokens that vary per run removed."""
    text = lowered
    for pattern in (
        _LANE_CAUSE_RUN_ID,
        _LANE_CAUSE_PID,
        _LANE_CAUSE_TIMESTAMP,
        _LANE_CAUSE_CLOCK_TIME,
    ):
        text = pattern.sub(" ", text)
    return " ".join(text.split())


# The newest terminal result of a stream, kept per process by the stream's
# path, together with the cursor the scan reached. Every producer pass asks it
# of every run whose worker is doing anything, and a live worker appends to its
# stream continuously, so the ask is paid per pass per run for as long as the
# run lasts. The cursor is what keeps that affordable: a stream that has only
# grown since the last ask is read from the byte after its last complete record
# rather than from its first, so a pass pays for the bytes appended since it
# last looked instead of the whole stream.
#
# The cursor carries the identity of the file it was reached in (device, inode,
# size, mtime), the offset after the last complete record, and the opening's
# fingerprint at that offset -- the same sample `_backends` records and re-reads
# for its parsed-stream cache, so one sample size governs every rewrite check.
# A file whose identity is unchanged is answered without opening it; one that
# grew at the same inode and still opens with the recorded bytes resumes at the
# cursor; one that was replaced or rewritten is read from its first record,
# because an offset into a predecessor's bytes means nothing in a file that never
# held them. The store is bounded per process and evicts its oldest cursor, so a
# long-lived station does not carry every stream it has ever read.
_NEWEST_RESULTS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_NEWEST_RESULTS_LIMIT = 4096


def _fold_result_lines(
    lines: Sequence[str], result: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """The newest ``result`` record among ``lines``, or ``result`` when none is."""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, Mapping) and event.get("type") == "result":
            result = event
    return result


def _newest_result_event(path: Path) -> Mapping[str, Any] | None:
    """The stream's last ``result`` record, reading only what changed.

    A stream whose identity has not moved since the last ask is answered from
    the held cursor without opening it; one that has only grown is read from
    the record boundary the cursor reached; one that was replaced or rewritten
    is read from its first record. The caller's answer is the same record a
    whole-stream scan finds, which is what the cursor buys: a pass that looks
    at a live stream pays for the bytes its worker appended, not for its size.

    Raises ``OSError`` when the stream cannot be read, as a direct read would.
    """
    from reckon import _backends

    info = path.stat()
    key = str(path)
    identity = (info.st_ino, info.st_size, info.st_mtime_ns)
    cursor = _NEWEST_RESULTS.get(key)
    if cursor is not None and cursor["identity"] == identity:
        _NEWEST_RESULTS.move_to_end(key)
        return cursor["result"]
    result: Mapping[str, Any] | None = None
    offset = 0
    resumable = (
        cursor is not None
        and cursor["inode"] == info.st_ino
        and info.st_size >= int(cursor["offset"])
        and _backends._stream_head_intact(path, cursor["head"])
    )
    if resumable:
        result = cursor["result"]
        offset = int(cursor["offset"])
    # The scan answers its own question about the stream rather than standing in
    # for the producer's fold of a poll, so its bytes are not the fleet traffic
    # the producer's registration reports: counting them would report a poll
    # that parsed twice the growth it owed.
    lines, reached = _backends._stream_lines_from(path, offset, count=False)
    result = _fold_result_lines(lines, result)
    entry = {
        "identity": identity,
        "inode": info.st_ino,
        "offset": reached,
        "head": _backends.stream_head_fingerprint(path, offset=reached),
        "result": result,
    }
    _NEWEST_RESULTS[key] = entry
    _NEWEST_RESULTS.move_to_end(key)
    while len(_NEWEST_RESULTS) > _NEWEST_RESULTS_LIMIT:
        _NEWEST_RESULTS.popitem(last=False)
    return result


def _terminal_lane_signal(
    record: Mapping[str, Any],
) -> tuple[dict[str, str] | None, str | None]:
    """Read cause and end time from the latest terminal result, never stderr."""
    found = _record_newest_stream(record)
    if found is None:
        return None, None
    try:
        result = _newest_result_event(found[0])
    except OSError:
        return None, None
    if result is None:
        return None, None
    stamp = str(result.get("timestamp") or "") or None
    if not result.get("is_error"):
        return None, stamp
    raw = result.get("result") or result.get("error") or result.get("message")
    if isinstance(raw, Mapping):
        raw = raw.get("message") or raw.get("detail")
    terminal_text = " ".join(str(raw or "").split())
    reason = terminal_text[:240]
    lowered = terminal_text.casefold()
    kind = ""
    if (
        "issue with the selected model" in lowered
        or "unknown model" in lowered
        or "unserved model" in lowered
        or "model not found" in lowered
        or "model does not exist" in lowered
        or "model unavailable" in lowered
    ):
        kind = "backend-catalog-change"
    elif "rate limit" in lowered or "rate-limit" in lowered:
        kind = "rate-limit"
    elif "connection refused" in lowered or "transport" in lowered:
        kind = "transport-outage"
    if not kind:
        return None, stamp
    agent = record.get("agent")
    model = (
        str(agent.get("model") or "").strip() if isinstance(agent, Mapping) else ""
    ) or str(record.get("model") or "").strip()
    # A generic catalog error cannot identify which model was unserved without
    # the configured model. Keep its per-run cause, but do not correlate it.
    identity = (
        f"{kind}\0{model if kind == 'backend-catalog-change' else ''}\0"
        f"{_lane_cause_signature_text(lowered)}"
    )
    signature = (
        hashlib.sha256(identity.encode("utf-8")).hexdigest()
        if kind != "backend-catalog-change" or model
        else ""
    )
    return {
        "kind": kind,
        "reason": reason,
        "model": model if kind == "backend-catalog-change" else "",
        "signature": signature,
    }, stamp


def group_terminal_lane_events(
    rows: Sequence[Mapping[str, Any]],
    *,
    window_seconds: int = LANE_EVENT_WINDOW_SECONDS,
) -> list[dict[str, Any]]:
    """Replace terminals sharing a recorded cause and end window with one row."""
    grouped: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for index, row in enumerate(rows):
        terminal_failure = row.get("classification") in {
            "abandoned",
            "blocked",
            "failed",
            "exited-unfinished",
            "stopped",
            "refused-at-admission",
            INTERRUPTED_RUN_PHASE,
        } or (row.get("classification") == "paused" and row.get("lane_cause"))
        if row.get("process_alive") is not False or not terminal_failure:
            continue
        backend = str(row.get("backend") or "").strip()
        cause = row.get("lane_cause")
        signature = (
            str(cause.get("signature") or "") if isinstance(cause, Mapping) else ""
        )
        ended = parse_utc(str(row.get("lane_ended_at") or ""))
        if not backend or not signature or ended is None:
            continue
        grouped.setdefault((backend, signature), []).append((ended.timestamp(), index))

    events: dict[int, dict[str, Any]] = {}
    suppressed: set[int] = set()
    for (backend, _signature), endings in grouped.items():
        endings.sort()
        clusters: list[list[tuple[float, int]]] = []
        for ending in endings:
            if not clusters or ending[0] - clusters[-1][0][0] > window_seconds:
                clusters.append([ending])
            else:
                clusters[-1].append(ending)
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            members = [rows[index] for _stamp, index in cluster]
            cause = members[0]["lane_cause"]
            run_ids = [str(row.get("run_id") or "") for row in members]
            member_actions = []
            for member in members:
                remedy = member.get("resume_remedy")
                session = member.get("session_resolution")
                worktree = str(member.get("worktree") or "")
                resumable = bool(
                    isinstance(remedy, Mapping)
                    and remedy.get("session_id")
                    and isinstance(session, Mapping)
                    and session.get("resolved")
                    and worktree
                    and Path(worktree).is_dir()
                )
                recovery = (
                    "resume" if resumable else str(member.get("recovery") or "inspect")
                )
                next_action = str(member.get("next_action") or "")
                if not resumable and recovery == "resume":
                    recovery = "inspect"
                    next_action = f"inspect run {member.get('run_id')}; no usable resume session was resolved"
                member_actions.append(
                    {
                        "run_id": member.get("run_id"),
                        "classification": member.get("classification"),
                        "recovery": recovery,
                        "next_action": (
                            str(remedy["command"]) if resumable else next_action
                        ),
                        "resumable": resumable,
                        "session_id": str(remedy["session_id"]) if resumable else None,
                        "worktree": worktree or None,
                    }
                )
            recoveries = {member["recovery"] for member in member_actions}
            event = {
                "backend": backend,
                "run_ids": run_ids,
                "cause": str(cause.get("kind") or ""),
                "reason": str(cause.get("reason") or ""),
                "model": str(cause.get("model") or "") or None,
                "members": member_actions,
                "started_at": members[0].get("lane_ended_at"),
                "ended_at": members[-1].get("lane_ended_at"),
                "window_seconds": window_seconds,
            }
            leader = cluster[0][1]
            report = dict(rows[leader])
            report.pop("resume_remedy", None)
            report.pop("session_resolution", None)
            report.update(
                classification="lane-event",
                recovery_classification="lane-event",
                recovery=next(iter(recoveries)) if len(recoveries) == 1 else "inspect",
                lane_event=event,
                detail=f"backend {backend!r} ended {len(run_ids)} runs together: {event['reason']}",
                next_action=(
                    f"read each member's recovery and next_action in lane_event.members "
                    f"when backend {backend!r} returns"
                ),
            )
            if isinstance(report.get("fleet_verdict"), Mapping):
                report["fleet_verdict"] = _watch_verdict(
                    report,
                    report,
                    moment=time.time(),
                    stall_seconds=LOG_STALE_AFTER_SECONDS,
                )
            events[leader] = report
            suppressed.update(index for _stamp, index in cluster[1:])
    return [
        events.get(index, dict(row))
        for index, row in enumerate(rows)
        if index not in suppressed
    ]


from .recovery_liveness import (  # noqa: E402
    _record_newest_stream,
)
from .recovery_review_subject import (  # noqa: E402
    _review_tree,
)
from .recovery_wait import (  # noqa: E402
    _run_directory,
)
from .recovery_watch import (  # noqa: E402
    _watch_verdict,
)

from .review_records import (  # noqa: E402
    _record_exists,
    _record_identity,
    _store_paths,
    _tick_store,
    memoised_read,
    review_run_record_names,
    review_store_tick,
)
