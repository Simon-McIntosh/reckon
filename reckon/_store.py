"""State IO for reckon MCP server — semantic-HTML-backed plan store.

Architecture
------------
The plan HTML file is the sole store for plan state.  Each plan page
embeds a <script type="application/json" id="reckon-owned sections in that
holds all mutable data (status, decisions, followups, comments, …).

Two slugs are special and remain JSON-backed:

  - "index"   — project-level config: sprints, milestones, active_sprint_id,
                 plus the auto-discovered inventory array (owned by serve.py)
  - "project" — legacy project config (kept for back-compat)

All other slugs are PLAN slugs.  For plan slugs:
  - read_plan reads semantic state directly from the plan HTML file
  - write_plan rewrites the semantic HTML state atomically
  - version field is "version" (not "_version") inside the state

Version-write contract mirrors POST /plan/<project>/<slug> in
reckon/serve.py._handle_plan_write:
  - Read the current state → cur_version = state.get("version", 0)
  - Raise VersionConflict if expected_version != cur_version
  - Set state["version"] = cur_version + 1
  - Set state["modified"] to today's date
  - Write atomically: .html.tmp → .html

JSON slugs (index/project) keep the old _version counter inside the envelope
unchanged — they are used by sprint/milestone tooling.

Slug routing uses mounts.json to find the project docs dir, then
_resolve_plan_file to locate the HTML file by stem.  RECKON_MOUNTS_PATH
env var overrides the default mounts path (mirrors RECKON_STATE_ROOT).

Multi-worktree resolution (``root`` parameter)
----------------------------------------------
A stdio MCP server has NO access to the caller's working directory — it
resolves every project to the single FIXED path registered in mounts.json
(the canonical/main checkout).  When a sub-agent runs inside a git worktree
(a separate checkout of the same repo, e.g. ``.claude/worktrees/agent-XXX``),
a write made via the MCP lands in the MAIN checkout, not the agent's worktree.

To fix this, every read/write entry point accepts an OPTIONAL ``root`` — the
absolute path to the desired checkout's repo root (the directory that
contains ``docs/``).  When given:

  - HTML plan slugs resolve under ``<root>/docs``
  - JSON config slugs (index/project) resolve under
    ``<root>/docs/state/<project>/<slug>.json``

Resolution precedence (per resolver):
  1. explicit ``root`` argument (always wins — the multi-worktree caller)
  2. RECKON_* env vars (RECKON_STATE_ROOT / RECKON_MOUNTS_PATH)
  3. mounts.json / config-home (the registered main checkout — default)

``root`` defaults to ``None`` everywhere, so existing callers (the granular
mutators, serve.py, single-checkout agents) are completely unaffected.
"""

from __future__ import annotations

import functools
import hashlib
import html
import json
import os
import re
import secrets
import warnings
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from threading import local
from typing import IO, Any, TextIO

from reckon._schema import PlanRef, is_section_identity
from reckon.lifecycle import TERMINAL_STATUSES
from reckon.node_exclusive_lock import exclusive_lock

PLAN_SUMMARY_MAX_LENGTH = 160


def shares_one_parse(fn):
    """Run a store entry point inside the plan-parse scope.

    ``reckon._plan_html`` is imported here, at call time, because this module
    sits on the obligations hook's import path and that hook must load no
    derivation module. Importing it at module scope would load the parser into
    a prompt process that answers from a published snapshot.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from reckon import _plan_html

        with _plan_html.one_parse_per_document():
            return fn(*args, **kwargs)

    return wrapper


def plan_summary_length(value: Any) -> int:
    """Measure the authored summary value used by writes and audits."""
    return len(str(value or ""))


def _validate_plan_summary(value: Any) -> str:
    """Return a summary within the authored display bound or refuse it."""
    summary = str(value or "")
    measured = plan_summary_length(summary)
    if measured > PLAN_SUMMARY_MAX_LENGTH:
        raise OpError(
            f"plan summary is {measured} characters; "
            f"the maximum is {PLAN_SUMMARY_MAX_LENGTH}"
        )
    return summary


if "VersionConflict" not in globals():
    # The class object stays the same across a reload of this module: callers
    # bind it by name and match it in ``except`` clauses, so a reload that
    # minted a fresh class would leave their handlers missing the conflict
    # raised below.
    class VersionConflict(Exception):
        """Raised when expected_version doesn't match the file's current version."""

        def __init__(self, expected: int, current: int, current_data: dict) -> None:
            self.expected = expected
            self.current = current
            self.current_data = current_data
            super().__init__(f"version conflict: expected {expected}, got {current}")


class CorruptEnvelopeError(Exception):
    """Raised when an existing JSON envelope cannot be read safely."""

    def __init__(self, path: Path, failure: str) -> None:
        self.path = path
        self.failure = failure
        super().__init__(
            f"cannot read JSON envelope {path}: {failure}; fix any conflict markers "
            "or restore the file from git before retrying"
        )


# ── Path helpers ───────────────────────────────────────────────────────────


_HOME_READINGS: ContextVar[list[Path] | None] = ContextVar(
    "reckon_config_home_reading", default=None
)


@contextmanager
def one_home_reading() -> Iterator[None]:
    """Answer every config-home resolution in this block from one reading.

    Resolving the home stats the XDG candidate on the shared filesystem, and a
    station pass asks for it once per run per call, and every run-scoped path
    below it asks again: a per-project refresh of a large fleet paid thousands
    of stats on one directory that does not move while the pass runs. The first
    resolution of the block is kept and the rest are answered from it.

    The pin belongs to the calling thread's context and is never shared between
    two passes running at once; a nested block joins the one already open. A
    caller resolving a foreign environment keeps its own answer, because that
    reading is about another process's home rather than this pass's.
    """
    enclosing = _HOME_READINGS.get()
    if enclosing is not None:
        yield None
        return
    pin: list[Path] = []
    token = _HOME_READINGS.set(pin)
    try:
        yield None
    finally:
        _HOME_READINGS.reset(token)


def _config_home(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the reckon config home directory (mounts.json + state/).

    Resolution order (the shared precedence used across reckon):
    1. RECKON_HOME env var (explicit override — always wins)
    2. ~/.config/reckon  (XDG location — preferred when it exists)
    3. ~/docs-server     (legacy fallback — keeps existing installs working)

    ``env`` names the environment to resolve from: this process's own
    (``os.environ``) when omitted, or a given mapping — a scanned process's
    environment — when supplied. Resolving a foreign mapping through this same
    function is what makes two processes' homes comparable as one resolver
    reads them, rather than as raw ``RECKON_HOME`` strings: a trailing slash or
    a symlinked spelling normalises identically on both sides. The two
    fallbacks (XDG and legacy) are keyed to the running user's home, so a
    caller resolving a foreign mapping still reads this process's home there.

    The fallback is deliberate: until the on-disk directory is migrated to
    ~/.config/reckon, every caller keeps reading ~/docs-server unchanged.
    """
    source = os.environ if env is None else env
    pin = _HOME_READINGS.get() if env is None else None
    if pin:
        return pin[0]
    value = source.get("RECKON_HOME")
    if value:
        path = Path(value).expanduser().resolve()
    else:
        xdg = Path.home() / ".config" / "reckon"
        path = xdg if xdg.exists() else Path.home() / "docs-server"
    if pin is not None:
        pin.append(path)
    return path


def cache_root(kind: str, override: str | Path | None = None) -> Path:
    """Resolve a cache kind's directory without creating it.

    A caller override wins over the kind's environment variable. The table
    keeps each kind's leaf and home precedence together; only an explicitly
    configured reckon home participates, read through the config-home owner.
    """
    kinds = {
        "velocity": ("RECKON_VELOCITY_CACHE", "velocity", "after"),
        "clones": ("RECKON_CLONE_CACHE", "clones", "after"),
        # Child stderr for a live session host: shared-home like the other
        # fleet caches, with no isolation home of its own.
        "session-host": ("RECKON_SESSION_HOST_CACHE", "session-host", "after"),
        # An isolated configuration must not read or write the live user cache.
        "pick-input": ("RECKON_PICK_CACHE", "", "before"),
        "run-time-profile": (
            "RECKON_RUN_TIME_PROFILE_CACHE",
            "run-time-profile",
            "before",
        ),
        # Client assets are shared independently of the configuration home.
        "client": ("RECKON_CLIENT_CACHE", "client", None),
    }
    if kind not in kinds:
        raise ValueError(f"unknown cache kind: {kind!r}")
    variable, leaf, home_order = kinds[kind]
    if override is not None:
        return Path(override)
    configured = os.environ.get(variable)
    if configured:
        root = Path(configured).expanduser()
        return root.resolve() if home_order is None else root
    has_reckon_home = home_order is not None and bool(os.environ.get("RECKON_HOME"))
    if home_order == "before" and has_reckon_home:
        return _config_home() / "cache" / leaf
    cache_home = os.environ.get("XDG_CACHE_HOME")
    # An explicitly empty client cache home denotes the current directory.
    if cache_home or (home_order is None and cache_home is not None):
        return Path(cache_home) / "reckon" / leaf
    if has_reckon_home:
        return _config_home() / "cache" / leaf
    return Path.home() / ".cache" / "reckon" / leaf


def _state_root() -> Path:
    """Resolve the state root directory for JSON-backed slugs (index/project).

    Priority:
    1. RECKON_STATE_ROOT env var
    2. <config-home>/state  (see _config_home: ~/.config/reckon then ~/docs-server)
    """
    env = os.environ.get("RECKON_STATE_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return _config_home() / "state"


def _mounts_path() -> Path:
    """Return the canonical path to mounts.json.

    Priority:
    1. RECKON_MOUNTS_PATH env var (always wins)
    2. <config-home>/mounts.json (see _config_home)
    """
    env = os.environ.get("RECKON_MOUNTS_PATH")
    if env:
        return Path(env).expanduser().resolve()
    return _config_home() / "mounts.json"


def state_path(project: str, slug: str, root: str | Path | None = None) -> Path:
    """Return the Path for a given project/slug JSON state file (index/project only).

    When ``root`` is given (a checkout's repo root), the JSON state file is
    resolved under ``<root>/docs/state/<project>/<slug>.json`` — this redirects
    index/project config writes into a specific worktree instead of the
    config-home state root (which is symlinked to the MAIN checkout).
    ``root=None`` keeps the default config-home behaviour unchanged.
    """
    if root is not None:
        return (
            Path(root).expanduser().resolve()
            / "docs"
            / "state"
            / project
            / f"{slug}.json"
        )
    return _state_root() / project / f"{slug}.json"


# ── Write receipts (idempotent retries) ─────────────────────────────────────

#: Receipt records keyed by an opaque request id, so a write that landed but
#: whose reply was lost can be answered with the version it reached instead of
#: reading as a fresh conflict.
_RECEIPTS_DIRNAME = "_receipts"


def _receipt_scope_key(
    project: str, slug: str, doc_type: str | None, root: str | Path | None
) -> str:
    """Opaque scope key for one write target, stable across processes.

    The scope is the addressed resource plus the checkout it resolves in, so a
    receipt written through one worktree is not read back for another's write
    to a same-named plan.
    """
    resolved_root = str(Path(root).expanduser().resolve()) if root is not None else ""
    material = "\x00".join([project, slug, doc_type or "", resolved_root])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _receipts_file(project: str, scope_key: str) -> Path:
    return _state_root() / _RECEIPTS_DIRNAME / project / f"{scope_key}.json"


def read_write_receipts(project: str, scope_key: str) -> dict[str, Any]:
    """The recorded receipts for one write scope, keyed by request id."""
    path = _receipts_file(project, scope_key)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def record_write_receipt(
    project: str,
    scope_key: str,
    request_id: str,
    *,
    version: int,
    digest: str,
    pending: list[dict[str, Any]] | None = None,
) -> None:
    """Record the version a request id reached, keyed by the ops it carried.

    ``pending`` names the plan sprint writes a partial write still owes, each
    entry carrying the plan's slug and the sprint the move sent it to. A retry
    reads them and finishes those writes against the index, instead of
    replaying a batch whose index move has already landed. An empty or absent
    list means the request left nothing outstanding.
    """
    path = _receipts_file(project, scope_key)
    receipts = read_write_receipts(project, scope_key)
    receipts[request_id] = {
        "version": version,
        "digest": digest,
        "pending": [dict(entry) for entry in pending or []],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(receipts, sort_keys=True)
    write_atomically(path, lambda handle: handle.write(payload))


# ── Slug routing ────────────────────────────────────────────────────────────

#: Slugs that remain JSON-backed (project-level config, not per-plan state)
_JSON_SLUGS = frozenset(["index", "project"])


def _is_json_slug(slug: str, artifact_type: str | None = None) -> bool:
    return slug in _JSON_SLUGS and artifact_type not in {
        "sprint",
        "milestone",
        "blocker",
        "timeline",
        "project",
    }


def _docs_dir_for_project(project: str, root: str | Path | None = None) -> Path | None:
    """Return the docs dir for a project, or None if unavailable.

    When ``root`` is given (a checkout's repo root), the docs dir is
    ``<root>/docs`` — bypassing mounts.json so a multi-worktree caller can
    target its own checkout.  ``root=None`` falls back to mounts.json (the
    registered MAIN checkout) — the default, unchanged behaviour.
    """
    if root is not None:
        p = Path(root).expanduser().resolve() / "docs"
        return p if p.is_dir() else None
    mp = _mounts_path()
    if not mp.exists():
        return None
    try:
        mounts = json.loads(mp.read_text())
        raw = mounts.get(project)
        if not raw:
            return None
        p = Path(raw).expanduser().resolve()
        return p if p.is_dir() else None
    except (OSError, json.JSONDecodeError):
        return None


def _resolve_html_file(
    project: str,
    slug: str,
    root: str | Path | None = None,
    artifact_type: str | None = None,
) -> Path | None:
    """Locate the HTML file for a plan slug, using mounts.json + _resolve_plan_file.

    ``root`` (a checkout repo root) targets ``<root>/docs`` instead of the
    mounts-registered docs dir; defaults to mounts.json.
    """
    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return None
    # Import lazily to avoid circular issues at module load time; serve.py has
    # no import side-effects and this call is cheap.
    from reckon.resources import resolve_resource

    resource = resolve_resource(docs_dir, project, slug, artifact_type)
    if resource is None:
        # Fall back to the archive, live copy first. Without this a retired
        # resource reads as absent rather than as archived, and a caller that
        # treats an empty read as "does not exist" then offers to create one --
        # producing a live duplicate that shadows the archived original. Live
        # precedence is preserved by only consulting the archive on a miss, and
        # a genuine live-plus-archived pair still raises a collision rather than
        # being silently resolved. serve._resolve_plan_file already does this;
        # the two resolvers disagreeing is what made an archived record
        # readable through one path and invisible through the other.
        resource = resolve_resource(
            docs_dir, project, slug, artifact_type, include_archived=True
        )
    return resource.path if resource else None


# ── JSON-backed helpers (index / project slugs) ────────────────────────────


_HELD_PATH_LOCKS = local()


@contextmanager
def _serialized_path_lock(path: Path, namespace: str):
    """Serialise a read-check-replace critical section for one store file.

    Two writers that both pass a version check before either replaces the file
    produce a lost update whose counter still advances: nothing raises a
    conflict, so nothing can be noticed. Holding this lock makes the check and
    the replacement one step, so the writer that arrives second is decided by
    the file rather than by scheduling. Nested entries by the owning process
    and thread reuse the hold; a copied context cannot lend it to another owner.
    """
    resolved = str(path.resolve())
    identity = hashlib.sha256(resolved.encode()).hexdigest()
    lock_path = _config_home() / "locks" / namespace / f"{identity}.lock"
    owner = (os.getpid(), str(lock_path.resolve()))
    held = getattr(_HELD_PATH_LOCKS, "paths", None)
    if held is None:
        held = set()
        _HELD_PATH_LOCKS.paths = held
    if owner in held:
        # Keep the outer descriptor open: closing another descriptor would
        # release this process's record lock before the transaction ends.
        yield
        return
    with exclusive_lock(lock_path):
        held.add(owner)
        try:
            yield
        finally:
            held.remove(owner)


@contextmanager
def _json_envelope_lock(path: Path):
    """Serialise the version check and replacement for one JSON envelope."""
    with _serialized_path_lock(path, "envelopes"):
        yield


def _load_json_envelope(path: Path) -> tuple[dict, int]:
    """Load the JSON envelope from disk.

    Returns:
        (data_dict, current_version) — data_dict is the "data" sub-object;
        current_version is data._version (0 only when the file is absent).

    Raises:
        CorruptEnvelopeError: The file exists but is not a valid envelope.
    """
    if not path.exists():
        return {}, 0
    try:
        envelope = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise CorruptEnvelopeError(path, str(exc)) from exc
    if not isinstance(envelope, dict):
        raise CorruptEnvelopeError(path, "top-level value is not an object")
    data = envelope.get("data", {})
    if not isinstance(data, dict):
        raise CorruptEnvelopeError(path, "data value is not an object")
    try:
        version = int(data.get("_version", 0))
    except (TypeError, ValueError) as exc:
        raise CorruptEnvelopeError(path, "data._version is not an integer") from exc
    return data, version


def _write_json_envelope(
    path: Path,
    project: str,
    slug: str,
    data: dict,
    expected_version: int,
) -> int:
    """Atomic write of a JSON envelope with optimistic-concurrency check.

    Returns the new _version.
    """
    from datetime import datetime

    path.parent.mkdir(parents=True, exist_ok=True)
    with _json_envelope_lock(path):
        cur_data, cur_version = _load_json_envelope(path)
        if expected_version != cur_version:
            raise VersionConflict(expected_version, cur_version, cur_data)

        new_data = dict(data)
        new_data.pop("_version", None)
        new_data["_version"] = cur_version + 1

        envelope = {
            "updated": datetime.now().isoformat(timespec="seconds"),
            "project": project,
            "doc": slug,
            "data": new_data,
        }

        def render(handle: TextIO) -> None:
            json.dump(envelope, handle, indent=2)
            handle.write("\n")

        write_atomically(path, render, mode=0o600)
        return new_data["_version"]


def _fsync_directory(directory: Path) -> None:
    """Flush a directory entry, so a rename into it survives a crash."""
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sibling_temporary_path(path: Path) -> Path:
    """A fresh sibling temporary path for ``path``.

    A file is published by writing a uniquely named sibling and renaming it over
    the destination, so this name is the one ``is_store_temporary`` recognises.
    The random suffix is regenerated on every call, so a caller retrying after a
    name collision gets a different candidate rather than the same one again.
    """
    return path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"


def is_store_temporary(name: str) -> bool:
    """Whether ``name`` is one of the store's in-flight sibling temporaries.

    A name this module's writer produces is built by ``_sibling_temporary_path``:
    a leading dot, the target's name, the writing process and a random token,
    ending in ``.tmp``. A reader scanning a directory a store write's destination
    lives in uses this to tell the publisher's own write caught in flight from a
    file left behind, so the form has one owner here rather than a copy at every
    call site that can drift out of step.
    """
    return name.startswith(".") and name.endswith(".tmp")


def _open_sibling_temporary(
    path: Path, create_mode: int, exact_mode: int | None, *, binary: bool = False
) -> tuple[IO[Any], Path]:
    """Open a fresh, uniquely named sibling of ``path`` at ``create_mode``.

    The creation mode is handed to the open rather than applied afterwards, so a
    caller that must hold its file private is private from the first byte rather
    than only after a chmod. ``O_EXCL`` refuses a name that already exists rather
    than reusing a sibling another writer is mid-way through, and the random
    suffix makes that refusal vanishingly rare. ``create_mode`` is filtered by
    the umask exactly as an ordinary file creation would be, which is how a
    caller asking for the process default gets it.

    ``exact_mode`` is the mode the caller asked for, applied with ``os.chmod``
    immediately after creation when it is not ``None``. The open's own mode is
    filtered by the umask, which can only narrow it, so a file the caller asked
    to be ``0o600`` would otherwise land ``0o400`` under a umask such as
    ``0o277``; the chmod restores exactly the requested bits without ever
    widening the file past them at any instant.

    ``binary`` opens the handle in binary mode so a caller whose payload is
    bytes rather than text writes them without a decode or encode round trip.
    """
    for _ in range(64):
        candidate = _sibling_temporary_path(path)
        try:
            descriptor = os.open(
                candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, create_mode
            )
        except FileExistsError:
            continue
        try:
            if exact_mode is not None:
                os.chmod(candidate, exact_mode)
            handle = (
                os.fdopen(descriptor, "wb")
                if binary
                else os.fdopen(descriptor, "w", encoding="utf-8")
            )
        except BaseException:
            with suppress(OSError):
                os.close(descriptor)
            candidate.unlink(missing_ok=True)
            raise
        return handle, candidate
    raise FileExistsError(f"could not create a temporary sibling for ``{path}``")


def write_atomically(
    path: Path,
    render: Callable[[IO[Any]], Any],
    *,
    fsync: bool = True,
    mode: int | None = None,
    fsync_directory: bool = False,
    binary: bool = False,
) -> None:
    """Write through a unique sibling temporary and rename it into place.

    The bytes go to a fresh temporary beside the destination, which is then
    renamed over it. Renaming within one directory is the atomic step, so a
    reader sees the file as it was or as it now is, never a half-written one.
    The temporary is removed on any failure, so a refused write leaves neither a
    partial destination nor a stray sibling. ``fsync`` decides whether the bytes
    are made durable before the rename: a caller whose file must survive a crash
    leaves it on, while a caller rewriting a disposable cache may turn it off.
    ``mode`` is the permission bits the final file must carry. The temporary is
    created at that mode and then set to it exactly with ``os.chmod``, because
    the open's own mode is filtered by the umask and a umask such as ``0o277``
    would otherwise leave a caller asking for ``0o600`` with ``0o400``. ``None``
    takes the process's default creation mode instead, umask and all, which is
    what an ordinary whole-file write would have left. ``fsync_directory``
    flushes the parent directory entry after the rename, which is what makes the
    rename itself durable across a crash. ``binary`` opens the temporary in
    binary mode and hands the render callback a binary handle, so a caller whose
    payload is bytes writes them without a decode or encode round trip.

    This is the one place a file is published through a sibling temporary: every
    writer that needs that guarantee renders through this callback rather than
    keeping a private temporary-and-rename beside it.
    """
    temporary: Path | None = None
    try:
        handle, temporary = _open_sibling_temporary(
            path, 0o666 if mode is None else mode, mode, binary=binary
        )
        with handle:
            render(handle)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        temporary.replace(path)
        if fsync_directory:
            _fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json_atomically(
    path: str | Path,
    payload: Any,
    *,
    fsync: bool = True,
    indent: int | None = 2,
    sort_keys: bool = True,
    mode: int | None = 0o600,
    fsync_directory: bool = False,
    create_parents: bool = True,
    ensure_ascii: bool = True,
) -> Path:
    """Write ``payload`` as JSON so a reader never observes a partial file.

    The serialised bytes go to a unique sibling temporary which is renamed over
    the destination, so the destination is only ever the whole previous file or
    the whole new one. A failure removes the temporary and leaves the
    destination untouched. ``fsync`` is on by default and makes the bytes
    durable before the rename; a caller rewriting a disposable cache may turn it
    off.

    The remaining keyword arguments exist so a caller keeps the behaviour it had
    before it moved onto this writer. ``indent`` and ``sort_keys`` are the
    serialisation, defaulting to this writer's own; ``ensure_ascii`` defaults on
    and escapes non-ASCII characters, so a caller whose file must hold a path or
    string literally passes ``False``. ``mode`` is the temporary's
    permission bits and defaults to ``0o600``, the private mode this writer has
    always produced; a caller whose file was an ordinary whole-file write passes
    ``None`` to take the process's default creation mode instead.
    ``fsync_directory`` flushes the parent directory entry after the rename, and
    ``create_parents`` is turned off by a caller for which materialising a
    missing parent would resurrect a directory something else deliberately
    removed.
    """
    target = Path(path)
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)

    def render(handle: TextIO) -> None:
        json.dump(
            payload,
            handle,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
        )
        handle.write("\n")

    write_atomically(
        target,
        render,
        fsync=fsync,
        mode=mode,
        fsync_directory=fsync_directory,
    )
    return target


# ── HTML-state helpers ────────────────────────────────────────────────────


class _AuthoredChildCounter(HTMLParser):
    """Count each section's authored direct children in one raw pass.

    The read-time diagnostic must answer "does this empty-parsed section hold
    authored children, and how many?" for every section id in the document.
    A soup build per section answers the same question at the price of a soup
    build per section, and a read whose state came from a persisted parse has
    already paid for the document once — this counter is the diagnostic's own
    read of the raw text, so that read answers without a second tree.

    The count is the same measure ``_plan_html._authored_child_count`` defines
    for the write-refusal path — the first ``section`` carrying a given
    ``data-reckon`` value, its direct element children, and none of the
    structural children the renderers regenerate. That function's soup is the
    definition; this one is its raw-text reader, sharing the owner's
    ``_STRUCTURAL_SECTION_CHILDREN`` and ``_VOID_TAGS`` so the two cannot drift
    on what counts as structural, and pinned against the owner over every live
    plan by the test beside it.
    """

    def __init__(
        self,
        wanted: Sequence[str],
        *,
        marker: str,
        structural: Sequence[str],
        void: Sequence[str],
    ) -> None:
        super().__init__(convert_charrefs=False)
        self._wanted = frozenset(wanted)
        self._marker = marker
        self._structural = frozenset(structural)
        self._void = frozenset(void)
        self._open: list[tuple[str, str | None]] = []
        self.counts: dict[str, int] = {}

    def _claim(self, tag: str, attrs) -> str | None:
        """Record the section id this element opens, when it opens a wanted one.

        Only a ``section`` element holds a section's authored children, which is
        the element ``_plan_html._authored_child_count`` selects on. A ``div``
        or ``article`` that merely carries a ``data-reckon`` value is not a
        section and holds none, so claiming it would count children the soup
        walk does not — and a document that spelled an id on some other element
        would warn about a section that has nothing in it.

        Only the first section carrying a given ``data-reckon`` value is the
        one the diagnostic names, so a repeat of the same value opens no second
        count.
        """

        if tag != "section":
            return None
        values = dict(attrs)
        reckon_id = values.get(self._marker)
        if reckon_id not in self._wanted or reckon_id in self.counts:
            return None
        self.counts[reckon_id] = 0
        return reckon_id

    def _count_child(self, tag: str) -> None:
        parent = self._open[-1][1] if self._open else None
        if parent is not None and tag not in self._structural:
            self.counts[parent] += 1

    def handle_starttag(self, tag: str, attrs) -> None:
        self._count_child(tag)
        claimed = self._claim(tag, attrs)
        if claimed is not None:
            self._open.append((tag, claimed))
        elif tag not in self._void:
            self._open.append((tag, None))

    def handle_startendtag(self, tag: str, attrs) -> None:
        self._count_child(tag)
        self._claim(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        # The innermost open element with this name closes, and everything it
        # encloses closes with it; a stray end tag opens nothing to close.
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                return


def _authored_child_counts(
    html_text: str, section_ids: Sequence[str]
) -> dict[str, int]:
    """Each section's authored direct-child count, from one raw pass."""
    from reckon import _plan_html

    counter = _AuthoredChildCounter(
        section_ids,
        marker=_plan_html.RECKON_ATTRIBUTE,
        structural=_plan_html._STRUCTURAL_SECTION_CHILDREN,
        void=_plan_html._VOID_TAGS,
    )
    counter.feed(html_text or "")
    counter.close()
    return counter.counts


def _unparsed_section_warnings(html_text: str, state: dict[str, Any]) -> list[str]:
    """Warn about data-reckon sections holding authored children the parser
    did not recognise.

    The parser reports such a section as an empty collection — written exactly
    like "nothing was authored" — and a read-modify-write then splices that
    empty collection over the section, silently deleting the authored items.
    The write path refuses the splice; this read-time warning is its partner,
    so a caller that reads the version before an edit sees the hazard in the
    state it already gets back instead of meeting it only as a write refusal.
    Sections absent from ``state`` are covered too: an absent section has no
    authored children either, so nothing is warned about.

    The counts come from one raw pass over the text, not from a soup per
    section: a read answered by the persisted parse has already paid to know
    the document, and this diagnostic only has to look at the bytes. The
    counts are computed on the first section that needs one, so a document
    whose every section parsed pays nothing.
    """
    from reckon import _plan_html

    out: list[str] = []
    counts: dict[str, int] | None = None
    for reckon_id in _plan_html.SECTION_IDS:
        if state.get(reckon_id):
            continue  # parsed content is present — nothing unrecognised
        if counts is None:
            counts = _authored_child_counts(html_text, _plan_html.SECTION_IDS)
        count = counts.get(reckon_id, 0)
        if count == 0:
            continue  # missing or genuinely empty section — nothing at risk
        spelling = _plan_html._SECTION_RECOGNISED_SPELLING.get(reckon_id)
        expected = f" Expected spelling: {spelling}" if spelling else ""
        out.append(
            f'plan read: section {_plan_html.RECKON_ATTRIBUTE}="{reckon_id}" holds {count} '
            "authored child element(s) the parser did not recognise — the "
            f"parsed collection is empty.{expected}"
        )
    return out


def _state_from_text(
    project: str,
    text: str,
    root: str | Path | None = None,
) -> dict:
    """Parse plan HTML into the state dict both readers and writers see.

    The writer re-reads through here rather than through a bare parse, so the
    dict it compares against the caller's is shaped exactly like the dict that
    caller read: a comparison of the two would otherwise always disagree on the
    derived diagnostics one side carries and the other does not.
    """
    from reckon import _plan_html

    return _state_with_diagnostics(project, text, _plan_html.read_state(text), root)


def _state_with_diagnostics(
    project: str,
    text: str,
    state: dict,
    root: str | Path | None = None,
) -> dict:
    """Add diagnostics that depend on more than one plan file."""
    _add_north_star_diagnostic(project, state, root)
    for warning in _unparsed_section_warnings(text, state):
        compat = list(state.get("compatibility_warnings") or [])
        if warning not in compat:
            compat.append(warning)
            state["compatibility_warnings"] = compat
    if state.get("type", "plan") == "plan" and state.get("status") == "blocked":
        warning = (
            "status: persisted 'blocked' is legacy compatibility input; "
            "effective status is derived from current blockers"
        )
        warnings = list(state.get("compatibility_warnings") or [])
        if warning not in warnings:
            warnings.append(warning)
        state["compatibility_warnings"] = warnings
    return state


def _seed_parsed_state(
    html_file: Path,
    project: str,
    root: str | Path | None,
) -> None:
    """Seed the shared parse from the persisted one before a plan is read.

    A fresh process re-parsed every plan file a read touched, because the parse
    it had already made and persisted in the metadata index was only ever read
    by the served discovery payload. The state read behind ``read_plan`` and
    ``edit_plan`` seeds from that same store through
    ``_plan_html.reuse_parsed_state``, so a process that has never parsed a file
    answers from the parse it recorded, and only a file whose bytes moved is
    parsed again. A store that cannot answer seeds nothing and the file is
    parsed as before, so a read never pays for a whole-tree build to seed one
    document.
    """

    from reckon import _plan_html, metadata_index

    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return
    relative = _docs_relative(html_file, docs_dir)
    if relative is None:
        return
    stored = metadata_index.discovery_state(docs_dir, project, build=False).get(
        relative
    )
    if not isinstance(stored, Mapping) or stored.get("state") is None:
        return
    _plan_html.reuse_parsed_state(html_file, stored["state"])


def _read_state(
    project: str,
    slug: str,
    root: str | Path | None = None,
    artifact_type: str | None = None,
) -> tuple[dict, int]:
    """Read the semantic HTML state for a plan slug.

    ``root`` (a checkout repo root) targets that checkout's ``docs`` dir;
    defaults to the mounts-registered (main) checkout.

    Returns:
        (state_dict, current_version) where version = state.get("version", 0).
        Returns ({}, 0) if the HTML file or state is absent.
    """
    html_file = _resolve_html_file(project, slug, root, artifact_type)
    if html_file is None or not html_file.is_file():
        return {}, 0
    from reckon import _plan_html

    _seed_parsed_state(html_file, project, root)
    state, text = _plan_html.read_state_and_text_file(html_file)
    _RECENT_PLAN_HTML.set(((project, slug), text))
    state = _state_with_diagnostics(project, text, state, root)
    state["todos"] = _plan_html.derive_section_todos(text, state)
    version = int(state.get("version", 0) or 0)
    return state, version


def _declared_north_stars(project: str, docs_dir: Path) -> set[str] | None:
    """Return the project's declared north-star ids, reused while they hold.

    The diagnostic needs only the north-star declarations, not the whole
    composed project state, so this reads the project's declaring record and
    never composes the project. The result is memoised against the stat identity
    of the directory that carries the declarations, so a read about one plan
    takes its answer from a result the store already holds rather than from a
    fresh read of the same record. ``None`` means the record could not be read,
    so the caller adds no diagnostic.
    """
    from reckon import file_memo

    state_dir = docs_dir / "state" / project
    key_path = state_dir if state_dir.is_dir() else docs_dir

    def compute() -> set[str] | None:
        from reckon.project_state import ProjectStateError, read_project_manifest

        try:
            manifest = read_project_manifest(docs_dir, project)
        except ProjectStateError:
            return None
        return {
            str(item.get("id") or "")
            for item in manifest.get("north_stars") or []
            if isinstance(item, dict)
        }

    return file_memo.memoized("north_stars", key_path, compute)


def _add_north_star_diagnostic(
    project: str,
    state: dict,
    root: str | Path | None = None,
) -> None:
    """Report a plan label that is absent from its project's directions."""
    north_star = str(state.get("north_star") or "").strip()
    if not north_star or state.get("type", "plan") != "plan":
        return
    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return
    declared = _declared_north_stars(project, docs_dir)
    if declared is None:
        return
    if north_star in declared:
        return
    state["validation_diagnostics"] = [
        *state.get("validation_diagnostics", []),
        {
            "code": "undeclared-north-star",
            "severity": "warning",
            "message": (
                f"plan north-star {north_star!r} is not declared by project {project!r}"
            ),
        },
    ]


#: Keys a plan write restates rather than authors, so two writers always agree
#: about them and they must not decide whether the stamps make two writers
#: comparable at all.
_STATE_STAMPS = frozenset(["version", "modified"])

#: Keys a read derives from the rest of the state and the authored HTML, and a
#: write drops. A comment append moves them (a closing comment ticks its
#: section's checklist row), and the writer's own re-parse does not derive
#: them, so they must not decide whether two writers disagree: the fields they
#: are derived from are compared already.
_DERIVED_STATE_FIELDS = frozenset(["todos"])

# Authored HTML insertions, evidence-record appends and authored section-field
# edits are write effects, not plan state: each is HTML the state writer leaves
# alone, produced by an op and applied by the write that follows it. ``apply_ops``
# and ``write_plan`` run in the same request context, while ContextVar keeps
# concurrent requests isolated. Holding the working dict by identity also means an
# effect can only be consumed by the exact validated object that produced it.
#
# Each kind keeps its own collection rather than sharing a list. An evidence
# append's destination is the plan's cumulative landing record rather than its own
# HTML, so an evidence beat must never force a plan-file write; an insertion and a
# section-field edit are both authored HTML, but one adds a section and the other
# rewrites a span inside one, so the write applies them differently.
_WRITE_EFFECT_KINDS = (
    "section_insertions",
    "evidence_appends",
    "section_field_edits",
    "section_dependency_edits",
    "descope_reason_edits",
    "plan_meta_removals",
    "declaration_removals",
    "section_moves",
)

_WRITE_EFFECTS: dict[
    str, ContextVar[tuple[dict[str, Any], list[dict[str, str]]] | None]
] = {kind: ContextVar(f"reckon_{kind}", default=None) for kind in _WRITE_EFFECT_KINDS}

# The most recently read plan's HTML, kept so an op batch applied to that plan
# can see the document it was applied to even when its project is not mounted.
_RECENT_PLAN_HTML: ContextVar[tuple[tuple[str, str], str] | None] = ContextVar(
    "reckon_recent_plan_html", default=None
)


def _begin_write_effects(working: dict[str, Any]) -> None:
    """Start empty out-of-band effect collections for one op batch."""
    for pending in _WRITE_EFFECTS.values():
        pending.set((working, []))


def _queue_write_effect(
    kind: str, working: dict[str, Any], request: dict[str, str]
) -> None:
    """Attach one effect of ``kind`` to the current batch."""
    pending = _WRITE_EFFECTS[kind].get()
    if pending is None or pending[0] is not working:
        raise OpError(f"{kind} has no active write-effect collection")
    pending[1].append(request)


def _consume_write_effects(kind: str, data: dict[str, Any]) -> list[dict[str, str]]:
    """Return effects of ``kind`` produced by this exact state object, then clear."""
    pending = _WRITE_EFFECTS[kind].get()
    if pending is None or pending[0] is not data:
        return []
    _WRITE_EFFECTS[kind].set(None)
    return list(pending[1])


def _pending_evidence_plans(working: dict[str, Any]) -> set[str]:
    """Plan slugs this batch's queued evidence appends will reach.

    Effects are collected out of band while the ops run and written after the
    batch is validated, so a later op's guard that reads the record from disk
    cannot see them yet. This is how that guard sees its own batch's evidence.
    """
    pending = _WRITE_EFFECTS["evidence_appends"].get()
    if pending is None or pending[0] is not working:
        return set()
    return {str(request.get("plan") or "") for request in pending[1]}


def _forged_plan_structure(body: str) -> str | None:
    """Name what a body would forge, or ``None`` when it is authored prose alone.

    Three sites write an authored body into plan HTML — inserting a section,
    appending evidence, and setting the body of a section that already exists —
    and all three must refuse the same fragments, because
    ``_plan_html.read_state`` reads any of them back as the plan's own
    structure: a heading adds a section, a ``section[data-reckon]`` element adds
    structured state, and a ``plan-*`` meta adds plan metadata. One predicate
    keeps the three from drifting apart.

    The deferred-work term is refused here too, in prose only: work found beyond
    a node is a plan section or an instruction in the dispatching prompt, so a
    body naming it is refused while a body citing it inside ``<code>`` — a
    symbol, not a bucket — is not.
    """
    from bs4 import BeautifulSoup

    from reckon import _plan_html

    if _plan_html.plan_headings(body):
        return "another h2"
    soup = BeautifulSoup(body, "html.parser")
    if soup.select_one(f"section[{_plan_html.RECKON_ATTRIBUTE}]") is not None:
        return "structured plan state"
    if soup.select_one('meta[name^="plan-"]') is not None:
        return "plan metadata"
    term = _prose_deferred_work_term(body)
    if term is not None:
        return _deferred_work_term_reason(term)
    return None


def _deferred_work_term_reason(term: str) -> str:
    """The refusal a body carrying the deferred-work term earns, naming the rule.

    The rule sentence is document-check's, which spells it for the audit warning
    as well, so a refusal and the warning that follows it cannot drift apart.
    """
    from reckon.doccheck import DEFERRED_WORK_RULE

    return f'the term "{term}" in prose; {DEFERRED_WORK_RULE}'


def _prose_deferred_work_term(body: str) -> str | None:
    """The deferred-work term an authored HTML fragment carries in prose, or ``None``.

    The reader is document-check's, which already leaves the ``<pre>`` and
    ``<code>`` subtrees out, so the store and the audit never disagree about
    what counts as prose.
    """
    from bs4 import BeautifulSoup

    from reckon.doccheck import deferred_work_term

    return deferred_work_term(BeautifulSoup(body, "html.parser"))


def _deferred_work_term_is_the_reason(body: str, forged: str) -> bool:
    """True when the term, rather than a heading or forged state, is the reason.

    The predicate reads structure before it reads prose, so a body that forges a
    heading and also carries the term is refused for the heading. The reason is
    the term's own only where it matches the refusal the term earns.
    """
    term = _prose_deferred_work_term(body)
    return term is not None and forged == _deferred_work_term_reason(term)


def _refuse_forged_body_structure(
    body: str, *, subject: str, term_hint: str | None = None
) -> None:
    """Refuse a body that forges plan structure, naming the ``subject`` it was written for.

    ``term_hint`` appends the route out of the refusal, and only where the
    refusal's reason is the deferred-work term. Text mode is the route out of
    that refusal alone, because it compares the fragment an edit adds against
    the text it replaces; a body refused for a heading is not edited by text
    mode, and naming it there would answer a refusal the caller did not get.
    """
    forged = _forged_plan_structure(body)
    if forged is None:
        return
    message = f"{subject} must not contain {forged}"
    if term_hint and _deferred_work_term_is_the_reason(body, forged):
        message = f"{message}; {term_hint}"
    raise OpError(message)


def _refuse_deferred_work_term(body: str, *, subject: str) -> None:
    """Refuse a comment or followup body that authors the deferred-work term.

    A comment and a followup body are authored prose with no heading and no
    structured state, so the term is the only fragment they can forge. Every
    site that writes one calls this, which is the same predicate the section
    bodies use, so the routes cannot disagree about what the rule covers.
    """
    term = _prose_deferred_work_term(body)
    if term is not None:
        raise OpError(f"{subject} must not contain {_deferred_work_term_reason(term)}")


def _deferred_work_term_a_text_edit_adds(old_html: str, new_html: str) -> str | None:
    """The deferred-work term a text replacement authors, or ``None``.

    Text mode supplies the fragment as it stood and as it will stand, so only
    the text the edit adds is new: a term the replaced fragment already carried
    is legacy prose the edit is leaving alone, and a term the new fragment
    carries and the old did not is one this edit wrote.
    """
    from bs4 import BeautifulSoup

    from reckon.doccheck import deferred_work_terms

    before = Counter(deferred_work_terms(BeautifulSoup(old_html, "html.parser")))
    for term in deferred_work_terms(BeautifulSoup(new_html, "html.parser")):
        if before[term]:
            before[term] -= 1
        else:
            return term
    return None


def _insert_authored_section(html_text: str, request: dict[str, str]) -> str:
    """Insert an h2 before structured plan state, or at the end of main prose."""
    from html import escape

    from bs4 import BeautifulSoup

    from reckon import _plan_html

    section_id = request["id"]
    title = request["title"]
    body = request["body"]
    soup = BeautifulSoup(html_text, "html.parser")
    if soup.find(id=section_id) is not None:
        raise OpError(f"section id {section_id!r} already exists")

    _refuse_forged_body_structure(body, subject="insert_section body")

    boundary = None
    for start, end in _plan_html.structured_section_spans(html_text):
        element = BeautifulSoup(html_text[start:end], "html.parser").find(True)
        if element is not None and _plan_html.machinery_kind(element.attrs) not in {
            None,
            "section",
        }:
            boundary = start
            break
    if boundary is None:
        closing = re.search(r"</main\s*>", html_text, re.IGNORECASE)
        boundary = closing.start() if closing else None
    if boundary is None:
        raise OpError(
            "insert_section requires a structured-state region or main element"
        )

    line_start = html_text.rfind("\n", 0, boundary) + 1
    indentation = html_text[line_start:boundary]
    if indentation.strip():
        indentation = ""
    fragment = f'<h2 id="{escape(section_id, quote=True)}">{escape(title)}</h2>\n'
    if body.strip():
        fragment += body.strip() + "\n"
    fragment += "\n" + indentation
    return html_text[:boundary] + fragment + html_text[boundary:]


def _landed_card_html(open_tag: str, inner_html: str, request: dict[str, str]) -> str:
    """The landed card: the shipped badge, the summary and the evidence link.

    The heading keeps its own open tag — and therefore its id — and is carried
    inside the card's ``<header>``. That header's direct parent is a
    ``<section class="section-landed">``, which is the shape the document
    structure audit exempts as summary-card chrome rather than a second shell
    header.
    """
    from html import escape

    from reckon import _plan_html

    anchor = escape(request["evidence_anchor"], quote=True)
    return (
        f'<section class="{_plan_html.LANDED_SECTION_CLASS}">\n'
        f'  <header><span class="badge badge-shipped">&#10003; landed '
        f"{datetime.now(UTC).date().isoformat()}</span>\n"
        f"    {open_tag}{inner_html}</h2></header>\n"
        f'  <p class="landed-summary">{request["summary"]} '
        f'<a href="{anchor}">full record</a></p>\n'
        "</section>"
    )


def _collapse_authored_section(html_text: str, request: dict[str, str]) -> str:
    """Replace one section's rendered extent with its landed card.

    An authored section runs from its h2 to the next heading, landed card or
    structured-state region, or ``</main>``. A section whose id sits on a
    wrapping ``<section>`` element runs from that wrapper's opening tag to its
    matching close, and the card keeps the identity by carrying it on the
    heading. A section already rendered as a landed card runs from that card's
    opening tag to its matching close, so a repeat collapse refreshes the card
    in place: the heading and its id are kept and there is exactly one card and
    one closing tag.
    """
    from reckon._plan_html import plan_headings, section_record_id

    wanted = section_record_id(request["section"])
    heading = next(
        (
            item
            for item in plan_headings(html_text)
            if item.level == 2 and item.identity == wanted and not item.machinery
        ),
        None,
    )
    if heading is None:
        raise OpError(
            f"collapse_section: no section with id {request['section']!r} in the plan"
        )
    if heading.error:
        raise OpError(f"collapse_section: {heading.error}")
    open_tag = heading.opening_html
    inner_html = html_text[slice(*heading.inner_span)]
    extent_start, extent_end = heading.span
    replaced = html_text[extent_start:extent_end]
    trailing = re.search(r"\s*\Z", replaced)
    card = _landed_card_html(open_tag, inner_html, request)
    return (
        html_text[:extent_start]
        + card
        + (trailing.group() if trailing is not None else "")
        + html_text[extent_end:]
    )


def _evidence_plan_title(project: str, plan_slug: str, root: str | Path | None) -> str:
    """The title an op-created landing record names, from the plan it documents."""
    state, _ = read_plan(project, plan_slug, root)
    title = str(state.get("title") or "").strip()
    return title or plan_slug


def _landed_record_shell(project: str, plan_slug: str, plan_title: str) -> str:
    """The document a missing landing record is created as.

    Delegates to the synthesis renderer with no runs or comments attached, so an
    op-created record and a synthesized one are the same document with the same
    frame — the anchored sections are what the two writers add afterwards. The
    shell has read nothing, so it asks the renderer to state no counts and no
    verdict.
    """
    from reckon import evidence

    plan = {"slug": plan_slug, "title": plan_title, "comments": {}}
    return evidence._render_document(
        project, plan, "", [], Path("."), created_by_append=True
    )


def _evidence_section_html(request: dict[str, str]) -> str:
    """One anchored section element carrying an append's authored content."""
    from html import escape

    from reckon import evidence

    body = request["body"]
    _refuse_forged_body_structure(body, subject="append_evidence body")

    anchor = escape(request["anchor"], quote=True)
    origin = f'{evidence.APPEND_ORIGIN_ATTRIBUTE}="{evidence.APPEND_ORIGIN_VALUE}"'
    parts = [
        f'  <section id="{anchor}" {origin}>',
        f"    <h2>{escape(request['title'])}</h2>",
    ]
    if body.strip():
        parts.append("    " + body.strip())
    parts.append("  </section>")
    return "\n".join(parts)


def _append_evidence_to_text(html_text: str, request: dict[str, str]) -> str:
    """Insert one anchored section before the record's closing main element."""
    from bs4 import BeautifulSoup

    anchor = request["anchor"]
    if BeautifulSoup(html_text, "html.parser").find(id=anchor) is not None:
        raise OpError(
            f"evidence anchor {anchor!r} already exists in the landing record"
        )
    boundary = re.search(r"</main\s*>", html_text, re.IGNORECASE)
    if boundary is None:
        raise OpError(
            "append_evidence requires a landing record with a closing main element"
        )
    fragment = _evidence_section_html(request) + "\n\n"
    return html_text[: boundary.start()] + fragment + html_text[boundary.start() :]


def _reserved_evidence_anchors(
    docs_dir: Path,
    project: str,
    plan_slug: str,
    plan_state: dict | None,
    plan_source: str | None,
) -> set[str]:
    """The section keys an evidence append may not take on one plan.

    A written record renders a section for every plan comment key and every
    ledger run's section, and may render one later for any id the plan
    declares. An appended anchor on any of them is written now and overwritten
    by the next synthesis, so it is refused before the append. The set itself
    is the record renderer's, read through the same function the synthesis
    reads, so the two cannot disagree about which ids the record owns.

    A caller that already holds the plan it is writing passes it, because the
    document being written is the one the anchors must be judged against; a
    caller passing neither falls back to the plan on disk.
    """
    from reckon import evidence, ledger

    if plan_state is None or plan_source is None:
        from reckon import _plan_html
        from reckon.resources import resolve_resource

        resource = resolve_resource(
            docs_dir,
            project,
            plan_slug,
            artifact_type="plan",
            include_archived=False,
        )
        if resource is None:
            return {evidence._OUTCOME_SECTION_ID, evidence._PLAN_LEVEL_KEY}
        plan_state = _plan_html.parse_plan(resource.path)
        plan_source = resource.path.read_text(encoding="utf-8")
    try:
        records = ledger.runs(project, root=docs_dir.parent, plan=plan_slug)
    except ledger.LedgerError as exc:
        raise OpError(
            f"append_evidence cannot read the run ledger for project {project!r}: {exc}"
        ) from exc
    _rendered, reserved = evidence._evidence_anchor_sets(
        plan_state, records, plan_source
    )
    return reserved


def _apply_evidence_appends(
    docs_dir: Path,
    project: str,
    requests: list[dict[str, str]],
    root: str | Path | None,
    *,
    plan_state: dict | None = None,
    plan_source: str | None = None,
) -> list[Path]:
    """Append each request to its own record, all records or none.

    Requests are grouped by record path and applied in order, each to the text
    the previous request produced, so a batch naming one record twice appends
    twice and the duplicate-anchor refusal sees the anchors an earlier request
    added. Every named record's lock is held while the whole batch is validated
    and replaced, so a refusal leaves every record as it was and a concurrent
    writer's append interleaves with this batch instead of being overwritten by
    it. The locks are taken in sorted path order so two overlapping batches
    cannot deadlock.

    An anchor the record renders, or may render once a comment or a run lands
    on its plan section, is refused before any record is written: the next
    synthesis would overwrite the section sitting there and the link to it
    would stop resolving.
    """
    from reckon import evidence

    working_slug = str((plan_state or {}).get("slug") or "")
    grouped: dict[Path, list[dict[str, str]]] = {}
    reserved: dict[str, set[str]] = {}
    for request in requests:
        plan_slug = request["plan"]
        if plan_slug not in reserved:
            owned = plan_slug == working_slug
            reserved[plan_slug] = _reserved_evidence_anchors(
                docs_dir,
                project,
                plan_slug,
                plan_state if owned else None,
                plan_source if owned else None,
            )
        anchor = request["anchor"]
        key = evidence._section_key(anchor)
        if key in reserved[plan_slug]:
            raise OpError(
                f"evidence anchor {anchor!r} addresses section {key!r}, which the "
                "landed record renders; an appended anchor cannot take a "
                "section's id"
            )
        grouped.setdefault(
            evidence._evidence_record_path(docs_dir, plan_slug), []
        ).append(request)

    planned: list[tuple[Path, str]] = []
    written: list[Path] = []
    with ExitStack() as locks:
        for path in sorted(grouped, key=str):
            locks.enter_context(_serialized_path_lock(path, "evidence"))
        for path, batch in grouped.items():
            plan_slug = batch[0]["plan"]
            if path.is_file():
                current = path.read_text(encoding="utf-8", errors="replace")
            else:
                current = _landed_record_shell(
                    project,
                    plan_slug,
                    _evidence_plan_title(project, plan_slug, root),
                )
            for request in batch:
                current = _append_evidence_to_text(current, request)
            planned.append((path, current))
        for path, new_text in planned:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomically(path, lambda handle, text=new_text: handle.write(text))
            written.append(path)
    return written


def _missing_fields_refusal(problems: list[str]) -> str:
    """One refusal naming every field a call is missing, not only the first.

    A single problem reads exactly as it did when each field raised on its own,
    so a caller that got one message still gets that message; a call with
    several learns all of them in one round trip.
    """
    return problems[0] if len(problems) == 1 else "; ".join(problems)


def _apply_append_evidence(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    """Queue one anchored append to a plan's cumulative landing record."""
    if is_index or str(working.get("type", "plan") or "plan") != "plan":
        raise OpError("append_evidence op is plan-only")
    plan = op.get("plan")
    anchor = op.get("anchor")
    title = op.get("title")
    body = op.get("body")
    problems: list[str] = []
    if not isinstance(plan, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", plan
    ):
        problems.append(
            "append_evidence op requires a 'plan' slug matching "
            "[A-Za-z0-9][A-Za-z0-9._-]*"
        )
    if not isinstance(anchor, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", anchor
    ):
        problems.append(
            "append_evidence op requires an 'anchor' id matching "
            "[A-Za-z0-9][A-Za-z0-9._-]*"
        )
    if not isinstance(title, str) or not title.strip():
        problems.append("append_evidence op requires a non-empty string 'title'")
    if not isinstance(body, str):
        problems.append("append_evidence op requires a string 'body'")
    if problems:
        raise OpError(_missing_fields_refusal(problems))
    request = {
        "plan": plan,
        "anchor": anchor,
        "title": title.strip(),
        "body": body,
    }
    _evidence_section_html(request)  # refuse a malformed body before any write
    _queue_write_effect("evidence_appends", working, request)


def _plan_write_target(
    project: str,
    slug: str,
    root: str | Path | None,
    artifact_type: str | None,
) -> Path:
    """The file a plan write will reach, whether or not it exists yet."""
    html_file = _resolve_html_file(project, slug, root, artifact_type)
    if html_file is not None:
        return html_file
    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return _config_home() / "locks" / "unresolved" / f"{project}-{slug}.html"
    return docs_dir / "plans" / f"{slug}.html"


def _comment_append_onto_current(data: dict, current: dict) -> dict | None:
    """Merge a comment append whose base revision moved under it.

    A comment append is the one write shape that is commutative: comments are
    append-only, and a write carrying entries the file does not hold has added
    them rather than replaced the collection. When the file's comments and the
    write's other fields agree, the two collections are merged so both writers
    survive the meeting. ``None`` means the writers disagree about the document
    itself — a real conflict, for the caller to report rather than resolve;
    merging it would silently revert the other writer's change.
    """
    from reckon import _plan_html

    ignored = _STATE_STAMPS | _DERIVED_STATE_FIELDS
    incoming = {k: v for k, v in dict(data).items() if k not in ignored}
    held = {k: v for k, v in dict(current).items() if k not in ignored}
    incoming_comments = incoming.pop("comments", None)
    held_comments = held.pop("comments", None)
    if incoming != held:
        return None
    if not isinstance(incoming_comments, dict) or not incoming_comments:
        return None
    merged = _plan_html.merge_comment_collections(held_comments, incoming_comments)
    if merged == held_comments:
        return None
    return merged


def _write_state(
    project: str,
    slug: str,
    data: dict,
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
    retire_preimages: list[str] | None = None,
    report_warnings: list[str] | None = None,
) -> int:
    """Atomically rewrite the semantic HTML state for a plan slug.

    ``root`` (a checkout repo root) targets that checkout's ``docs`` dir;
    defaults to the mounts-registered (main) checkout.

    Raises VersionConflict on mismatch.
    Returns the new version.
    """
    with _serialized_path_lock(
        _plan_write_target(project, slug, root, artifact_type), "plans"
    ):
        return _write_state_locked(
            project,
            slug,
            data,
            expected_version,
            root,
            artifact_type,
            retire_preimages,
            report_warnings,
        )


def _write_state_locked(
    project: str,
    slug: str,
    data: dict,
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
    retire_preimages: list[str] | None = None,
    report_warnings: list[str] | None = None,
) -> int:
    """The version check and the replacement of one plan HTML file.

    Runs with the plan's write lock held, so the file the check sees is the file
    the replacement overwrites.
    """
    from reckon import _plan_html

    from reckon._schema import TYPE_ENUM
    from reckon.resources import canonical_type, resolve_resource

    docs_dir = _docs_dir_for_project(project, root)
    selected_type = canonical_type(artifact_type) if artifact_type else None
    if docs_dir is None:
        html_file = None
        selected_resource_type = selected_type
    else:
        matches = []
        candidate_types = [selected_type] if selected_type is not None else TYPE_ENUM
        for candidate_type in candidate_types:
            resource = resolve_resource(
                docs_dir,
                project,
                slug,
                candidate_type,
                include_archived=True,
            )
            if resource is not None:
                matches.append(resource)
        if selected_type is None and len(matches) > 1:
            kinds = ", ".join(sorted(resource.type for resource in matches))
            raise ValueError(
                f"resource slug {slug!r} is ambiguous across types: {kinds}; "
                "supply artifact_type"
            )
        selected = matches[0] if matches else None
        if selected is not None:
            _refuse_immutable_snapshot(selected)
        html_file = selected.path if selected else None
        selected_resource_type = selected.type if selected else selected_type
    if html_file is None or not html_file.is_file():
        # Cannot write to a non-existent HTML file; create one only if the
        # docs dir exists and expected_version==0 (first write).
        if expected_version != 0:
            raise VersionConflict(expected_version, 0, {})
        if docs_dir is None:
            raise FileNotFoundError(
                f"No docs dir found for project {project!r} — "
                "check mounts.json or RECKON_MOUNTS_PATH"
            )
        if selected_type not in {None, "plan"}:
            raise FileNotFoundError(
                f"{selected_type} resource {slug!r} does not exist; "
                "typed creation is not supported"
            )
        selected_resource_type = "plan"
        html_file = docs_dir / "plans" / f"{slug}.html"
        html_file.parent.mkdir(parents=True, exist_ok=True)
        if not html_file.exists():
            # Stub HTML with minimal structure for the state to be injected.
            html_file.write_text(
                f'<!doctype html>\n<html lang="en">\n<head>'
                f'<meta charset="utf-8">'
                f'<meta name="docs-project" content="{project}">'
                f"<title>{slug}</title></head>\n"
                f'<body><main class="plan-doc"></main></body>\n</html>\n',
                encoding="utf-8",
            )
        cur_state: dict = {}
        cur_version = 0
        text = html_file.read_text(encoding="utf-8", errors="replace")
    else:
        text = html_file.read_text(encoding="utf-8", errors="replace")
        cur_state = _state_from_text(project, text, root)
        cur_version = int(cur_state.get("version", 0) or 0)

    # Consume against the exact op-working object before a commutative comment
    # merge can replace ``data`` with a fresh mapping.
    from reckon import _store_section_ops

    section_insertions = _consume_write_effects("section_insertions", data)
    evidence_appends = _consume_write_effects("evidence_appends", data)
    section_field_edits = _consume_write_effects("section_field_edits", data)
    section_dependency_edits = _consume_write_effects("section_dependency_edits", data)
    descope_reason_edits = _consume_write_effects("descope_reason_edits", data)
    meta_removals = _consume_write_effects("plan_meta_removals", data)
    declaration_removals = _consume_write_effects("declaration_removals", data)
    section_moves = _consume_write_effects("section_moves", data)
    # A move names a section of another plan, and that section must exist. Both
    # are judged here, before any file is written: the evidence append below
    # lands earlier than the carry that reads these moves, so a refusal raised
    # there would leave the evidence on disk behind a plan refused by its own
    # batch.
    resolved_moves = (
        _resolve_section_moves(section_moves, project, slug, root)
        if section_moves
        else []
    )

    if expected_version != cur_version:
        merged_comments = _comment_append_onto_current(data, cur_state)
        if merged_comments is None:
            raise VersionConflict(expected_version, cur_version, cur_state)
        data = {**dict(data), "comments": merged_comments}

    new_data = dict(data)
    # A read may carry the derived count and outcomes. Preserve only the
    # source attribute through a state write; no caller authors the count.
    if isinstance(new_data.get("sections"), list):
        source_attempts = {
            str(row["id"]): row["attempts"] for row in cur_state.get("sections", [])
        }
        new_data["sections"] = [
            {
                **{
                    key: value
                    for key, value in row.items()
                    if key != "attempt_outcomes"
                },
                "attempts": source_attempts.get(str(row.get("id") or ""), 0),
            }
            for row in new_data["sections"]
        ]
    state_type = canonical_type(new_data.get("type"))
    if selected_resource_type and state_type != selected_resource_type:
        raise ValueError(
            f"state type {state_type!r} does not match selected resource type "
            f"{selected_resource_type!r}"
        )
    current_status = str(cur_state.get("status") or "").strip().lower()
    requested_status = str(new_data.get("status") or "").strip().lower()
    current_summary = str(cur_state.get("summary") or "")
    requested_summary = str(new_data.get("summary") or "")
    if requested_summary != current_summary:
        _validate_plan_summary(requested_summary)
    if (
        state_type == "plan"
        and current_status not in TERMINAL_STATUSES
        and requested_status in TERMINAL_STATUSES
    ):
        _require_transition_verdict(new_data, "plan-terminal")
        if requested_status in _LANDED_STATUSES:
            _require_every_section_ticked(new_data, text)
        _require_terminal_evidence(
            project,
            slug,
            requested_status,
            root,
            {str(request.get("plan") or "") for request in evidence_appends},
        )
    if state_type == "plan":
        _validate_decision_transitions(new_data, cur_state)
    new_data.pop("_version", None)  # never allow the old JSON key in the state
    new_data["modified"] = date.today().isoformat()
    new_data["version"] = cur_version + 1

    source_text = text
    try:
        for preimage in retire_preimages or []:
            source_text = _replace_authored_html(
                source_text,
                preimage,
                "",
                selector_name="retire_prose preimage",
            )
        for request in section_insertions:
            source_text = _insert_authored_section(source_text, request)
        if section_field_edits:
            # A section's title and body are authored HTML the state writer
            # leaves alone, so a set of either arrives here as an edit to apply
            # through the one replacement path rather than as a state change.
            # The span is located from the section's own heading, so the edit
            # addresses it by position rather than by matching text a
            # prose-less section does not yet contain.
            source_text = _store_section_ops.apply_section_field_edits(
                source_text, section_field_edits, replace_span=_replace_authored_span
            )
        if section_dependency_edits:
            # The section-scoped dependency mapping is a head meta the state
            # writer leaves untouched, so it is rewritten here from the mapping
            # already on the page rather than through the state dict.
            source_text = _store_section_ops.apply_section_dependency_edits(
                source_text, section_dependency_edits
            )
        if descope_reason_edits:
            # The reasons map is a head meta too, rewritten from the mapping
            # already on the page so a write lands its own sections and leaves
            # its siblings' reasons alone.
            source_text = _apply_descope_reason_edits(source_text, descope_reason_edits)
        if meta_removals:
            source_text = _store_section_ops.apply_meta_removals(
                source_text, meta_removals
            )
        if declaration_removals:
            # Judged against the document the write is about: a declaration
            # removed while its heading survives would leave an undeclared one.
            _store_section_ops.apply_declaration_removals(
                source_text, declaration_removals
            )
    except ValueError as exc:
        raise OpError(str(exc)) from exc
    if evidence_appends:
        if docs_dir is None:
            raise OpError(f"append_evidence: no docs dir for project {project!r}")
        _apply_evidence_appends(
            docs_dir,
            project,
            evidence_appends,
            root,
            plan_state=dict(new_data, slug=slug),
            plan_source=source_text,
        )
    successor_moves = (
        _carry_section_moves(new_data, source_text, resolved_moves, slug)
        if resolved_moves
        else []
    )
    authored_text_changed = source_text != text
    # ``write_state`` can also change the authored stream without an op editing
    # it: rendering a section record marks its heading as the store's own
    # region, which moves that heading out of the authored projection. The
    # receipt below must cover that transition too, or a write made after a
    # section append leaves a jump in the recorded graph that no later landing
    # can follow.
    if state_type == "plan":
        _require_heading_for_section_records(source_text, new_data.get("sections"))
    new_text = _plan_html.write_state(
        source_text, new_data, drop_authored_impl_meta=True
    )
    if state_type == "plan":
        # The coverage half reads the declarations the write produces, carried by
        # the rendered HTML, and compares them against the stored plan as it
        # stood when the write began: a heading and its declaration added in one
        # call hold the new declaration only once write_state has rendered it,
        # and a gap the plan already carried is not this write's to answer for.
        _require_heading_for_section_records(
            new_text, new_data.get("sections"), before_text=text
        )

    # Idempotency guard: if the patch carries no real content change (e.g. a
    # no-op edit or a round-trip through BeautifulSoup entity-normalisation),
    # skip the disk write and return the current version unchanged.  We detect
    # a no-op by comparing the *parsed* state dicts (excluding version/modified
    # stamps) of the rendered text vs the current on-disk text.
    _STAMP = frozenset(["version", "modified"])
    cur_parsed = _plan_html.read_state(text)
    new_parsed = _plan_html.read_state(new_text)
    legacy_alias = bool(
        re.search(
            r'<meta\b(?=[^>]*\bname=["\']reckon-type["\'])(?=[^>]*\bcontent=["\']doc["\'])[^>]*>',
            text,
            re.IGNORECASE,
        )
    )
    if (
        not legacy_alias
        and not authored_text_changed
        and {k: v for k, v in new_parsed.items() if k not in _STAMP}
        == {k: v for k, v in cur_parsed.items() if k not in _STAMP}
    ):
        return cur_version

    write_atomically(html_file, lambda handle: handle.write(new_text))
    if authored_text_changed or _plan_text_digest(new_text) != _plan_text_digest(text):
        # A state write that inserts or replaces authored markup — a section
        # heading and its body, a field edit, a retired preimage — changes the
        # plan's authored stream, so a later landing cannot tell it from an
        # editor's pending prose unless the store records that it made the
        # transition. The receipt names the two authored contents it connects,
        # which is what lets the landing recognise the change as the store's
        # own and carry its bookkeeping while leaving any other pending prose
        # with its editor.
        try:
            _record_plan_text_write(html_file, text, new_text, authorship="state")
        except Exception:
            # A failed receipt must neither license an unwritten edit nor
            # leave a successful edit without its promotion provenance.
            write_atomically(html_file, lambda handle: handle.write(text))
            raise
    if successor_moves:
        # A descope that names a successor is two plan writes: this one, and the
        # successor's half carrying the section's prose, effort, capability and
        # open gates. The successor is written only after this plan has landed,
        # so a refused source write moves nothing.
        _write_successor_moves(successor_moves, root)
    if (
        state_type == "plan"
        and docs_dir is not None
        and html_file is not None
        and current_status not in TERMINAL_STATUSES
        and requested_status in _LANDED_STATUSES
    ):
        # A plan's report is written once, when it reaches a terminal status,
        # and says which plan it documents and which sprint it ran in. The
        # close has already passed its guards and this file is the record of a
        # decision taken, so a composition failure cannot undo it: the close
        # stands, a durable record names the plan and the error, and the caller
        # is told the record was not written. Every failure is caught, not only
        # the ones this module names: an error of any other kind would otherwise
        # leave the close committed with no report and no account of why.
        from reckon import evidence

        try:
            evidence.compose_closed_plan_report(docs_dir, project, slug)
        except Exception as exc:  # noqa: BLE001 — the close stands whatever failed
            message = (
                f"plan {project}/{slug} closed but its report was not composed: {exc}"
            )
            try:
                evidence.record_close_failure(project, slug, exc)
            except Exception as record_exc:  # noqa: BLE001 — never undo the close
                message = f"{message} (and the failure record could not be written: {record_exc})"
            warnings.warn(message, stacklevel=2)
            if report_warnings is not None:
                report_warnings.append(message)
    return new_data["version"]


# ── Public API ─────────────────────────────────────────────────────────────


def read_plan(
    project: str,
    slug: str,
    root: str | Path | None = None,
    artifact_type: str | None = None,
) -> tuple[dict, int]:
    """Read the data blob and version for a plan (or JSON config doc).

    For plan slugs: reads the semantic HTML state; version = state["version"].
    For JSON slugs (index/project): reads the JSON envelope; version = data["_version"].

    ``root`` (a checkout repo root) targets that checkout's ``docs`` tree for
    BOTH plan HTML and JSON config (index/project) — the multi-worktree path.
    Defaults to the mounts-registered / config-home (main) checkout.

    Returns:
        (data, version) — returns ({}, 0) if absent and refuses corrupt input.
    """
    from reckon.project_state import (
        RESOURCE_TYPES as PROJECT_RESOURCE_TYPES,
        compose_project_state,
        project_state_mode,
        read_resource,
    )

    docs_dir = _docs_dir_for_project(project, root)
    if artifact_type in PROJECT_RESOURCE_TYPES:
        if docs_dir is None:
            return {}, 0
        return read_resource(docs_dir, project, artifact_type, slug)
    if _is_json_slug(slug, artifact_type):
        if slug == "index" and docs_dir is not None:
            mode = project_state_mode(docs_dir)
            if mode.format == "distributed":
                data = compose_project_state(docs_dir, project)
                return data, 0
        return _load_json_envelope(state_path(project, slug, root))
    return _read_state(project, slug, root, artifact_type)


def _generation_path(project: str, family: str) -> Path:
    """Return one project's counter for one family of writes.

    A counter is one file per project per family under the crew home, which the
    whole fleet shares, so a write made by any process on any node is visible to
    every other reader of that project. It is deliberately not in the docs
    tree: a counter inside the tree would move the tree's own signature and
    make every write look like a plan-file change.

    Each family is its own file so that a write of one kind cannot move a key
    another kind's readers hold. A plan write and a ledger write share no
    documents, so a single counter made each one invalidate the other's cache.
    """
    readable = re.sub(r"[^A-Za-z0-9._-]", "-", project).strip("-") or "project"
    digest = hashlib.sha256(project.encode()).hexdigest()[:12]
    return _config_home() / "crew" / family / f"{readable}-{digest}"


def write_generation_path(project: str) -> Path:
    """Return the file holding one project's plan-write generation."""
    return _generation_path(project, "write-generation")


def ledger_write_generation_path(project: str) -> Path:
    """Return the file holding one project's ledger-write generation.

    Only a ledger write advances this counter, and only a ledger reader keys on
    it. A plan write leaves it alone, so a ledger index keyed on it survives a
    promotion's plan record, a comment or a section edit: those write no run
    document, so there is nothing for the index to revalidate.
    """
    return _generation_path(project, "ledger-write-generation")


def _read_generation(path: Path) -> str:
    """Read one generation as a comparable string, absence reading as ``none``.

    Absence reads as ``"none"`` rather than as an error: a project never
    written through this path has no generation, and a reader that treats the
    missing file as invalid would recompute forever. The whole read is one
    open, so a read that only wants the key pays one open per project.
    """
    try:
        return path.read_text().strip() or "none"
    except OSError:
        return "none"


def read_write_generation(project: str) -> str:
    """Read one project's plan-write generation as a comparable string."""
    return _read_generation(write_generation_path(project))


def read_ledger_write_generation(project: str) -> str:
    """Read one project's ledger-write generation as a comparable string."""
    return _read_generation(ledger_write_generation_path(project))


def _advance_generation(path: Path) -> None:
    """Advance one counter past its current value.

    Monotonic and never rewound: the value only has to differ from the one a
    reader last saw, so a counter that cannot be read or written is not fatal
    to the write it follows. A failed advance is what a reader sees as an
    unchanged generation, and it falls back to the revalidation window.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        current = int(path.read_text().strip())
    except (OSError, ValueError):
        current = 0
    with suppress(OSError):
        path.write_text(f"{current + 1}\n")


def advance_write_generation(project: str) -> None:
    """Advance one project's plan-write generation past its current value."""
    _advance_generation(write_generation_path(project))


def advance_ledger_write_generation(project: str) -> None:
    """Advance one project's ledger-write generation past its current value."""
    _advance_generation(ledger_write_generation_path(project))


def write_plan(
    project: str,
    slug: str,
    data: dict,
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
    retire_preimages: list[str] | None = None,
    report_warnings: list[str] | None = None,
) -> int:
    """Write a plan through the store and advance its write generation.

    Every plan-state writer in every process reaches ``write_plan`` — the MCP
    editors above it and the HTTP handler alike — so the generation advances
    for all of them at one place, whether or not the write commits and whether
    or not a change watch is running.

    ``report_warnings`` collects the sentences a close owes when the plan's
    evidence report could not be composed, so the caller's own result states
    that no report was written rather than leaving it to a process-wide warning
    nobody reads. A caller that passes no list still hears it through
    :func:`warnings.warn`, and the durable failure record is written either
    way.

    The whole write runs inside :func:`reckon._plan_html.one_parse_per_document`,
    so the version check, the heading guard, the coverage check and the
    renderer share one parse of the stored document and one of the document it
    writes.
    """

    from reckon import _plan_html

    with _plan_html.one_parse_per_document():
        version = _write_plan_at_version(
            project,
            slug,
            data,
            expected_version,
            root,
            artifact_type,
            retire_preimages,
            report_warnings,
        )
    advance_write_generation(project)
    return version


def _write_plan_at_version(
    project: str,
    slug: str,
    data: dict,
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
    retire_preimages: list[str] | None = None,
    report_warnings: list[str] | None = None,
) -> int:
    """Write a full data blob back with version check.

    For plan slugs: rewrites the semantic HTML state atomically.
    For JSON slugs: rewrites the JSON envelope atomically.

    ``root`` (a checkout repo root) targets that checkout's ``docs`` tree for
    BOTH plan HTML and JSON config (index/project) — the multi-worktree path.
    Defaults to the mounts-registered / config-home (main) checkout.

    Raises VersionConflict if expected_version does not match current.
    Returns the new version.
    """
    from reckon.project_state import (
        RESOURCE_TYPES as PROJECT_RESOURCE_TYPES,
        LegacyIndexReadOnly,
        project_state_mode,
        write_resource,
    )

    docs_dir = _docs_dir_for_project(project, root)
    if artifact_type in PROJECT_RESOURCE_TYPES:
        if docs_dir is None:
            raise FileNotFoundError(f"No docs dir found for project {project!r}")
        return write_resource(
            docs_dir,
            project,
            artifact_type,
            slug,
            data,
            expected_version,
        )
    if _is_json_slug(slug, artifact_type):
        if slug == "index" and docs_dir is not None:
            mode = project_state_mode(docs_dir)
            if mode.format == "distributed":
                raise LegacyIndexReadOnly(
                    "legacy_index_read_only: aggregate index writes are disabled; "
                    "read resource_versions and edit the named sprint, milestone, "
                    "blocker, timeline, project, or review resource with doc_type"
                )
        return _write_json_envelope(
            state_path(project, slug, root), project, slug, data, expected_version
        )
    return _write_state(
        project,
        slug,
        data,
        expected_version,
        root,
        artifact_type,
        retire_preimages,
        report_warnings,
    )


def _replace_authored_html(
    html_text: str,
    preimage: str,
    replacement: str,
    *,
    selector_name: str,
) -> str:
    """Replace one exact authored fragment without touching structured state."""

    occurrences = html_text.count(preimage)
    if occurrences != 1:
        raise ValueError(
            f"{selector_name} must match exactly once; found {occurrences} occurrences"
        )
    start = html_text.index(preimage)
    return _replace_authored_span(
        html_text,
        start,
        start + len(preimage),
        replacement,
        selector_name=selector_name,
    )


def _replace_authored_span(
    html_text: str,
    start: int,
    end: int,
    replacement: str,
    *,
    selector_name: str,
) -> str:
    """Replace the authored bytes at one already-located span.

    A caller that has located the span itself — from the section's own heading
    and record element — needs no text search, and must not be given one: a
    section's authored span is empty of prose until something is written there,
    and an empty span matched as text is a bare newline that occurs throughout
    the document. The span is still held to every check the text form applies,
    so this is the same replacement path with a second entry point rather than
    a second mechanism.
    """

    from reckon import _plan_html

    if any(
        start < protected_end and end > protected_start
        for protected_start, protected_end in _plan_html.structured_section_spans(
            html_text
        )
    ):
        raise ValueError(
            f"{selector_name} overlaps a section[data-reckon] structured-state region"
        )

    replaced = html_text[:start] + replacement + html_text[end:]
    stamps = frozenset({"version", "modified"})
    before_state = _plan_html.read_state(html_text)
    if before_state.get("type", "plan") == "plan":
        _require_new_section_contracts(html_text, replaced)
    after_state = _plan_html.read_state(replaced)
    before = {key: value for key, value in before_state.items() if key not in stamps}
    after = {key: value for key, value in after_state.items() if key not in stamps}
    if before != after:
        raise ValueError(
            f"{selector_name} changes structured plan state; use "
            "edit_plan structured ops for metadata or data-reckon sections"
        )
    return replaced


#: The effort and capability a section record is authored with when the writer
#: states none. The worked example and every caller-built item share these, so
#: the shape a refusal prints and the shape a finding prints cannot drift.
_SECTION_RECORD_EXAMPLE_DEFAULTS = {
    "effort_hours": 1.25,
    "capability": {
        "version": "1.0",
        "class": "general",
        "requirements": {
            "reasoning": "standard",
            "verification": "strict",
            "risk": "low",
        },
    },
    "links": [],
}

#: The new-section example, whose ``body`` makes it the create route.
_NEW_SECTION_EXAMPLE_ITEM = {
    "id": "s2",
    "title": "Implement and verify",
    "body": "<p>Describe the work and its acceptance check.</p>",
    **_SECTION_RECORD_EXAMPLE_DEFAULTS,
}


def _section_contract_refusal(
    detail: str, item: Mapping[str, Any] | None = None
) -> str:
    """Give authors the state-mode append that adopts the section being refused.

    ``item`` is the record the caller needs written, rendered inside the same
    envelope the write boundary owns; a caller that passes none gets the
    new-section example, whose ``body`` makes it the create route, so a
    pre-existing message prints byte-for-byte what it printed before.
    """
    example = {
        "op": "append",
        "target": "sections",
        "item": dict(item) if item is not None else dict(_NEW_SECTION_EXAMPLE_ITEM),
    }
    return f"{detail}. Use edit_plan mode=state. Example: {json.dumps(example)}"


def _new_section_record(working: dict, section: dict) -> dict:
    """Validate a new section's typed record, refusing with the worked example."""
    from pydantic import ValidationError

    from reckon._schema import SectionRecord

    fields = {"id", "title", "body", "effort_hours", "capability", "links"}
    extra = section.keys() - fields
    if extra:
        raise OpError(
            _section_contract_refusal(f"unsupported section fields: {sorted(extra)}")
        )
    declarations = working.get("section_declarations") or {}
    record_fields = {
        key: value for key, value in section.items() if key not in {"title", "body"}
    }
    try:
        return SectionRecord.model_validate(
            {
                **record_fields,
                "attempts": 0,
                "status": (
                    declarations.get(section["id"], "implementable")
                    if isinstance(section.get("id"), str)
                    else "implementable"
                ),
            }
        ).model_dump(by_alias=True, exclude_none=True)
    except ValidationError as exc:
        raise OpError(_section_contract_refusal(str(exc))) from exc


def _carries_authored_prose(item: dict) -> bool:
    """Whether an append item writes a heading and body, or only a record.

    ``body`` is the discriminator: an item carrying one is authored work
    entering the file, and one that omits it is the typed record a reader
    already holds for a section whose heading is in the file.
    """
    return "body" in item


def section_coverage_gaps(
    html_text: str, declarations: Any
) -> tuple[list[str], list[str]]:
    """Authored headings and their declarations that fail to pair up.

    Returns ``(undeclared, orphaned)``: the ids of authored section headings
    carrying no declaration, and the declared ids naming no authored heading,
    both sorted. One comparison, read by the write guard and by ``reckon
    audit-doc``, so the audit's report of a gap and the write's refusal of one
    cannot disagree. The headings come from ``authored_section_headings`` — the
    single reader of a plan's section ids — and the declarations are the keys of
    the ``section_declarations`` map the document carries.
    """
    from reckon import _plan_html

    headings = {
        identity for identity, _ in _plan_html.authored_section_headings(html_text)
    }
    declared = {str(key) for key in (declarations or {})}
    return sorted(headings - declared), sorted(declared - headings)


def _coverage_gaps_of(html_text: str | None) -> tuple[list[str], list[str]]:
    """Both gap lists a document carries, read from its own declarations map."""
    from reckon import _plan_html

    if not html_text:
        return [], []
    try:
        declarations = (
            _plan_html.read_state(html_text).get("section_declarations") or {}
        )
    except ValueError:
        # Malformed state is refused elsewhere; compare what can be read rather
        # than masking the parse failure.
        declarations = {}
    return section_coverage_gaps(html_text, declarations)


def new_section_coverage_gaps(
    before_html: str | None, after_html: str
) -> tuple[list[str], list[str]]:
    """Gaps the after document carries that the before document did not.

    A plan that already carries a gap stays writable: most live plans predate
    section declarations entirely, so refusing every gapped plan would refuse
    much of the corpus at its next write. ``reckon audit-doc`` reports such a
    gap; only a gap the write itself introduces is refused. A plan with no prior
    document has an empty before set.
    """
    before_undeclared, before_orphaned = _coverage_gaps_of(before_html)
    after_undeclared, after_orphaned = _coverage_gaps_of(after_html)
    return (
        sorted(set(after_undeclared) - set(before_undeclared)),
        sorted(set(after_orphaned) - set(before_orphaned)),
    )


def _require_no_new_section_coverage_gaps(
    before_html: str | None, after_html: str
) -> None:
    """Refuse a write that newly leaves a heading and its declaration unpaired.

    A heading with no declaration has no todo item to tick
    (``section-without-todo``); a declaration naming no heading points at a
    section the reader cannot open (``todo-without-section``). Only the ids the
    write added to either set are named, so a plan that already carried a gap is
    not refused over it.
    """
    undeclared, orphaned = new_section_coverage_gaps(before_html, after_html)
    if undeclared:
        raise OpError(
            f"authored section heading {undeclared[0]!r} carries no "
            "section_declarations entry (section-without-todo); every authored "
            "section needs a declaration, so tick it in the same write that adds it"
        )
    if orphaned:
        raise OpError(
            f"section_declarations names {orphaned[0]!r} but the plan carries no "
            "authored section heading with that id (todo-without-section); remove "
            "the stale declaration or restore the heading"
        )


def _require_heading_for_section_records(
    html_text: str, sections: Any, *, before_text: str | None = None
) -> None:
    """Refuse a typed record whose id has no authored h2 to attach to, and — when
    a prior document is given — a heading/declaration gap the write introduced.

    A record rides with a ``section`` heading: the write regenerates the record
    span beside it and leaves the heading's text and the prose around it
    byte-identical, so an id with no heading has nothing to attach to. The
    refusal names the id, because the writer's next move — authoring the
    heading and prose — is a different call from the one it attempted.

    ``before_text`` is the document as it stood when the write started: the
    current file on the text path, the stored plan the state path read. The
    coverage half compares the gaps of the HTML the write produced against that
    document's, so a plan already carrying a gap stays writable while a write
    that adds one is refused. Pass ``None`` to run only the record half.
    """
    from reckon import _plan_html

    if isinstance(sections, list):
        heading_ids = {
            heading.own_id
            for heading in _plan_html.plan_headings(html_text)
            if heading.level == 2 and heading.own_id is not None
        }
        missing = sorted(
            str(record.get("id"))
            for record in sections
            if isinstance(record, dict) and str(record.get("id")) not in heading_ids
        )
        if missing:
            raise OpError(
                _section_contract_refusal(
                    f"no authored h2 heading with id {missing[0]!r} to attach a "
                    "section record to (a record rides with an existing section "
                    "heading; supply 'title' and 'body' in the same append to write "
                    "the heading and prose as well)"
                )
            )

    if before_text is not None:
        _require_no_new_section_coverage_gaps(before_text, html_text)


def _require_new_section_contracts(before_html: str, after_html: str) -> None:
    """Require records for newly introduced numbered plan headings only."""
    from reckon import _plan_html

    old_ids = {
        heading.own_id
        for heading in _plan_html.plan_headings(before_html)
        if heading.level == 2 and heading.own_id is not None
    }
    added = {
        heading.own_id
        for heading in _plan_html.plan_headings(after_html)
        if heading.level == 2
        and re.fullmatch(rf"s{_plan_html.SECTION_NUMBER_PATTERN}", heading.own_id or "")
        and heading.own_id not in old_ids
    }
    if not added:
        return
    try:
        records = _plan_html.read_state(after_html).get("sections", [])
    except ValueError as exc:
        raise ValueError(_section_contract_refusal(str(exc))) from exc
    record_ids = {record["id"] for record in records}
    missing = {
        sid for sid in added if _plan_html.section_record_id(sid) not in record_ids
    }
    if missing:
        raise ValueError(
            _section_contract_refusal(
                f"new sections {sorted(missing)!r} missing effort_hours and capability: "
                "no typed section record"
            )
        )


# An archived EVIDENCE record stays writable; an archived plan or research
# snapshot does not. The distinction is the documented contract rather than a
# convenience: a frozen snapshot is a record of what a plan said at a moment and
# rewriting it destroys the thing it exists to preserve, while a cumulative
# execution record is appendable by design and outlives the plan that prompted
# it. Measured 2026-09-14: a withdrawn measurement in an archived evidence
# record still carried the sizing conclusions drawn from it, and correcting them
# through this path was refused, so the correction was made by hand outside the
# version check that exists to make such edits safe.
_ARCHIVED_WRITABLE_TYPES = frozenset({"evidence"})


def _refuse_immutable_snapshot(resource) -> None:
    """Refuse a write to a frozen snapshot, naming why rather than 'not found'."""
    if resource.archived and resource.type not in _ARCHIVED_WRITABLE_TYPES:
        raise ValueError(
            f"archived {resource.type} {resource.slug!r} is a frozen snapshot "
            "and is immutable; edit the live resource, or append to its "
            "evidence record"
        )


PLAN_BOOKKEEPING_ATTRIBUTES = frozenset(
    {"data-effort-hours", "data-attempts", "data-status", "data-links"}
)


def plan_text_projection(document: str) -> tuple[str, list[tuple[int, str]]]:
    """Separate canonical authored HTML from the store's owned regions.

    Each owned region retains its offset in the authored stream, so a landing
    can carry the current bookkeeping while leaving pending prose with its
    editor. Attribute slots preserve bookkeeping on otherwise authored tags.
    """
    from bs4 import BeautifulSoup, NavigableString

    from reckon import _plan_html

    soup = BeautifulSoup(document, "html.parser")
    token = secrets.token_hex(16)
    while token in document:
        token = secrets.token_hex(16)
    owned: dict[str, str] = {}

    def mark(content: str) -> str:
        marker = f"reckon_{token}_{len(owned)}"
        owned[marker] = content
        return marker

    for element in list(soup.find_all(True)):
        if element.parent is None:
            continue
        state_meta = element.name == "meta" and str(
            element.get("name") or ""
        ).lower().startswith("plan-")
        if (
            state_meta
            or element.has_attr(_plan_html.RECKON_ATTRIBUTE)
            or "r-comment" in (element.get("class") or [])
        ):
            element.replace_with(NavigableString(mark(str(element))))
            continue
        attributes = {
            key: element.attrs.pop(key)
            for key in list(element.attrs)
            if key in PLAN_BOOKKEEPING_ATTRIBUTES or key.startswith("data-capability-")
        }
        if attributes:
            rendered = str(soup.new_tag("span", attrs=attributes))[5:-8]
            marker = mark(rendered)
            attribute = f"data-reckon-projection-{token}"
            element[attribute] = marker
            owned[f' {attribute}="{marker}"'] = owned.pop(marker)
    masked = str(soup)
    if not owned:
        return masked, []
    pattern = re.compile("|".join(re.escape(marker) for marker in owned))
    chunks: list[str] = []
    slots: list[tuple[int, str]] = []
    cursor = length = 0
    for match in pattern.finditer(masked):
        chunk = masked[cursor : match.start()]
        chunks.append(chunk)
        length += len(chunk)
        slots.append((length, owned[match.group()]))
        cursor = match.end()
    chunks.append(masked[cursor:])
    authored = "".join(chunks)
    whitespace = list(re.finditer(r"(?<=>)\s+(?=<)", authored))
    slots = [
        (
            offset
            - sum(
                min(max(offset - match.start(), 0), match.end() - match.start())
                for match in whitespace
            ),
            content,
        )
        for offset, content in slots
    ]
    return re.sub(r"(?<=>)\s+(?=<)", "", authored), slots


def _plan_text_receipt_path(path: Path) -> Path:
    key = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
    # Workers can write the plan lock namespace while the shared state root
    # remains sealed. The receipt shares that coordination grant.
    return _config_home() / "locks" / "plan-text-writes" / f"{key}.json"


def _plan_text_receipts(path: Path) -> dict[str, list[str]]:
    try:
        data = json.loads(_plan_text_receipt_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or any(
        not isinstance(key, str)
        or not isinstance(values, list)
        or any(not isinstance(value, str) for value in values)
        for key, values in data.items()
    ):
        return {}
    return data


def _plan_text_digest(document: str) -> str:
    authored, _slots = plan_text_projection(document)
    return hashlib.sha256(authored.encode("utf-8")).hexdigest()


def _record_plan_text_write(
    path: Path, before: str, after: str, *, authorship: str = "text"
) -> None:
    """Record a content-bound edge under the plan writer's existing lock.

    ``authorship`` names the surface the edge came from. A ``state`` write
    inserts or replaces the plan's structure — a section heading and its body,
    a section field — so a landing commits it as the plan state it is. A
    ``text`` write is an editor's pending prose: the same edge records that the
    store applied it, and the landing carries its bookkeeping while leaving the
    prose with its editor. The two are kept apart because the same authored
    transition can arrive through either surface and the landing answers each
    one differently.
    """
    receipts = _plan_text_receipts(path)
    prefix = "" if authorship == "text" else f"{authorship}:"
    source = prefix + _plan_text_digest(before)
    destination = prefix + _plan_text_digest(after)
    targets = receipts.setdefault(source, [])
    if destination not in targets:
        targets.append(destination)
    receipt_path = _plan_text_receipt_path(path)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomically(receipt_path, receipts)


def recorded_plan_text_write(
    path: Path, before: str, after: str, *, authorship: str = "text"
) -> bool:
    """Whether recorded writes of this authorship connect these exact contents."""
    prefix = "" if authorship == "text" else f"{authorship}:"
    start = prefix + _plan_text_digest(before)
    destination = prefix + _plan_text_digest(after)
    if start == destination:
        return False
    receipts = _plan_text_receipts(path)
    pending = [start]
    visited = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        for target in receipts.get(current, []):
            if target == destination:
                return True
            pending.append(target)
    return False


def replace_plan_text(
    project: str,
    slug: str,
    old_html: str,
    new_html: str,
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
) -> tuple[int, Path]:
    """Replace one exact authored HTML fragment and advance the plan version.

    Structured metadata and ``data-reckon`` sections are deliberately outside
    this operation.  Their parsed state must remain identical, so callers use
    :func:`write_plan` or the MCP ``edit_plan`` tool for those fields.
    """

    return _replace_plan_text(
        project,
        slug,
        [(old_html, new_html)],
        expected_version,
        root,
        artifact_type,
        indexed=False,
    )


def replace_plan_text_batch(
    project: str,
    slug: str,
    replacements: Sequence[Mapping[str, str]],
    expected_version: int,
    root: str | Path | None = None,
    artifact_type: str | None = None,
) -> tuple[int, Path]:
    """Apply an ordered batch of authored HTML replacements as one versioned write.

    Each entry carries ``old_html`` and ``new_html``, exactly as the single
    replacement does. The pairs are applied to a working copy in order, so a
    later pair sees the text an earlier one wrote, and the file is written once
    with one version advance. Every pair keeps :func:`replace_plan_text`'s
    refusals — a non-unique match, an overlap with a ``section[data-reckon]``
    region, or a change to structured plan state — and a refusal names the
    pair's index in ``replacements`` while leaving the file and version
    untouched.
    """

    if not replacements:
        raise ValueError(
            "replacements must be a non-empty list of {old_html, new_html} pairs"
        )
    pairs: list[tuple[str, str]] = []
    for index, entry in enumerate(replacements):
        selector = f"replacements[{index}]"
        if not isinstance(entry, Mapping):
            # ValueError, not TypeError: text mode's refusal channel is
            # ValueError, which the MCP handler maps to text_edit_error.
            raise ValueError(  # noqa: TRY004
                f"{selector} must be an object with old_html and new_html"
            )
        unknown = sorted(set(entry) - {"old_html", "new_html"})
        if unknown:
            raise ValueError(f"{selector} has unsupported fields: {unknown}")
        missing = [key for key in ("old_html", "new_html") if key not in entry]
        if missing:
            raise ValueError(f"{selector} is missing {missing[0]!r}")
        old_html = entry["old_html"]
        new_html = entry["new_html"]
        if not isinstance(old_html, str) or not isinstance(new_html, str):
            # ValueError for the same reason: it is the refusal the MCP
            # handler maps to text_edit_error.
            raise ValueError(  # noqa: TRY004
                f"{selector} old_html and new_html must be strings"
            )
        pairs.append((old_html, new_html))
    return _replace_plan_text(
        project,
        slug,
        pairs,
        expected_version,
        root,
        artifact_type,
        indexed=True,
    )


@shares_one_parse
def _replace_plan_text(
    project: str,
    slug: str,
    pairs: Sequence[tuple[str, str]],
    expected_version: int,
    root: str | Path | None,
    artifact_type: str | None,
    *,
    indexed: bool,
) -> tuple[int, Path]:
    from reckon import _plan_html
    from reckon._schema import TYPE_ENUM
    from reckon.resources import canonical_type, resolve_resource

    checked: list[tuple[str, str, str]] = []
    for index, (old_html, new_html) in enumerate(pairs):
        selector = f"replacements[{index}].old_html" if indexed else "old_html"
        if not old_html:
            raise ValueError(f"{selector} must be non-empty")
        if old_html == new_html:
            raise ValueError(f"{selector} and new_html are identical")
        # Only the text this pair adds is new, so a plan whose prose already
        # carries the term stays editable. ValueError is text mode's refusal
        # channel, which the MCP handler maps to text_edit_error.
        added = _deferred_work_term_a_text_edit_adds(old_html, new_html)
        if added is not None:
            written = f"replacements[{index}].new_html" if indexed else "new_html"
            raise ValueError(
                f"{written} must not contain {_deferred_work_term_reason(added)}"
            )
        checked.append((old_html, new_html, selector))

    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        raise FileNotFoundError(f"No docs dir found for project {project!r}")
    selected_type = canonical_type(artifact_type) if artifact_type else None
    matches = []
    for candidate_type in [selected_type] if selected_type else TYPE_ENUM:
        resource = resolve_resource(
            docs_dir,
            project,
            slug,
            candidate_type,
            include_archived=True,
        )
        if resource is not None:
            matches.append(resource)
    if not matches:
        raise FileNotFoundError(f"resource {slug!r} does not exist")
    if len(matches) > 1:
        kinds = ", ".join(sorted(resource.type for resource in matches))
        raise ValueError(
            f"resource slug {slug!r} is ambiguous across types: {kinds}; "
            "supply artifact_type"
        )
    resource = matches[0]
    _refuse_immutable_snapshot(resource)
    html_file = resource.path
    with _serialized_path_lock(html_file, "plans"):
        text = html_file.read_text(encoding="utf-8", errors="strict")
        current_state = _plan_html.read_state(text)
        current_version = int(current_state.get("version", 0) or 0)
        if expected_version != current_version:
            raise VersionConflict(expected_version, current_version, current_state)

        replaced = text
        for old_html, new_html, selector in checked:
            replaced = _replace_authored_html(
                replaced,
                old_html,
                new_html,
                selector_name=selector,
            )

        stamped_state = dict(current_state)
        stamped_state["modified"] = date.today().isoformat()
        stamped_state["version"] = current_version + 1
        rendered = _plan_html.write_state(
            replaced, stamped_state, drop_authored_impl_meta=True
        )
        if str(current_state.get("type", "plan") or "plan") == "plan":
            # A text replacement never enters _write_state_locked, so the same
            # heading/declaration coverage guard runs here, against the rendered
            # document and the file as it stood when the write began. The text
            # path's callers catch ValueError; the guard raises OpError for the
            # state path.
            try:
                _require_heading_for_section_records(
                    rendered, current_state.get("sections"), before_text=text
                )
            except OpError as exc:
                raise ValueError(str(exc)) from exc
        write_atomically(html_file, lambda handle: handle.write(rendered))
        try:
            _record_plan_text_write(html_file, text, rendered)
        except Exception:
            # A failed receipt must neither license an unwritten edit nor
            # leave a successful edit without its promotion provenance.
            write_atomically(html_file, lambda handle: handle.write(text))
            raise
        return current_version + 1, html_file


def patch_plan(
    project: str,
    slug: str,
    patch: dict[str, Any],
    expected_version: int,
) -> int:
    """JSON merge-patch into the existing data blob (top-level keys only).

    Returns the new version.
    """
    cur_data, cur_version = read_plan(project, slug)
    if expected_version != cur_version:
        raise VersionConflict(expected_version, cur_version, cur_data)

    merged = {**cur_data, **patch}
    return write_plan(project, slug, merged, cur_version)


def append_to_list(
    project: str,
    slug: str,
    field: str,
    item: Any,
    expected_version: int,
) -> int:
    """Append item to data[field] (a list), creating it if absent.

    Returns the new version.
    """
    cur_data, cur_version = read_plan(project, slug)
    if expected_version != cur_version:
        raise VersionConflict(expected_version, cur_version, cur_data)

    if field == "followups":
        if not isinstance(item, dict):
            raise OpError("followup must be an object")
        _refuse_deferred_work_term(
            str(item.get("body") or ""), subject="followups body"
        )
        item = {
            **item,
            "prompt": _validate_new_followup_prompt(item.get("prompt", "")),
        }
        if _followup_is_open(item):
            _refuse_hiding_followup(cur_data, item, project=project)
    lst = list(cur_data.get(field, []))
    if isinstance(item, dict) and item.get("id"):
        _refuse_duplicate_id(lst, field, str(item["id"]))
    lst.append(item)
    merged = {**cur_data, field: lst}
    return write_plan(project, slug, merged, cur_version)


def set_nested(
    project: str,
    slug: str,
    field: str,
    key: str,
    value: Any,
    expected_version: int,
) -> int:
    """Set data[field][key] = value (creates field dict if absent).

    Used by lock_decision: data["decisions"][key] = {...}.

    IMPORTANT: if both the existing data[field][key] and `value` are dicts,
    the new value is MERGED into the existing entry (preserving authored
    fields like title/context/choices) — not replaced wholesale.  This
    ensures a lock_decision call never drops the authored decision title,
    context, or choices array.

    Returns the new version.
    """
    cur_data, cur_version = read_plan(project, slug)
    if expected_version != cur_version:
        raise VersionConflict(expected_version, cur_version, cur_data)

    d = dict(cur_data.get(field, {}))
    existing = d.get(key)
    if isinstance(existing, dict) and isinstance(value, dict):
        # Merge: authored fields (title, context, choices) survive; locked
        # fields (choice, rationale, when, by) from `value` win.
        d[key] = {**existing, **value}
    else:
        d[key] = value
    merged = {**cur_data, field: d}
    return write_plan(project, slug, merged, cur_version)


def resolve_in_list(
    project: str,
    slug: str,
    field: str,
    item_id: str,
    updates: dict[str, Any],
    expected_version: int,
) -> int:
    """Find item in data[field] where item["id"] == item_id and merge updates.

    Raises KeyError if item_id not found.
    Returns the new version.
    """
    cur_data, cur_version = read_plan(project, slug)
    if expected_version != cur_version:
        raise VersionConflict(expected_version, cur_version, cur_data)

    lst = list(cur_data.get(field, []))
    hit = _find_open_by_id(lst, item_id)
    if hit is None:
        raise KeyError(_missing_open_entry_detail(lst, field, item_id))
    idx, item = hit
    lst[idx] = {**item, **updates}

    merged = {**cur_data, field: lst}
    return write_plan(project, slug, merged, cur_version)


# ── Cross-plan scan ────────────────────────────────────────────────────────


def _stored_plan_states(docs_dir: Path, project: str) -> dict[str, dict]:
    """Return each unchanged file's persisted parse, keyed by docs-relative path.

    The persisted metadata index keeps, per file, the semantic state a read was
    parsed into and its ``<meta>`` record beside it, each entry keyed by the
    file's content digest. A cross-plan scan that answers from this store reads
    follow-ups and questions without rebuilding a soup per plan, so a fresh
    process over a built store parses nothing whose bytes are unchanged. A file
    whose digest moved, or one the store does not cover, is left out and parsed
    by the caller rather than read as a stale answer.
    """
    from reckon import metadata_index

    return metadata_index.discovery_state(docs_dir, project)


def _docs_relative(path: Path, docs_dir: Path) -> str | None:
    """Return ``path``'s docs-relative posix key, the store's own entry key."""

    try:
        return path.relative_to(docs_dir).as_posix()
    except ValueError:
        return None


def _plan_states(project: str, root: str | Path | None):
    """Yield ``(slug, title, state)`` for every plan in a project.

    The state comes from the persisted parse when the file's bytes are
    unchanged and from a fresh parse otherwise, so a scan over an unchanged tree
    touches no plan document it has already parsed.
    """
    from reckon import _plan_html
    from reckon.resources import resource_map

    docs_dir = _docs_dir_for_project(project, root)
    if docs_dir is None:
        return

    stored = _stored_plan_states(docs_dir, project)
    for resource in resource_map(
        docs_dir,
        project,
        include_archived=False,
        ignore_invalid=True,
    ).values():
        if resource.type != "plan":
            continue
        relative = _docs_relative(resource.path, docs_dir)
        entry = stored.get(relative) if relative is not None else None
        state = entry.get("state") if entry is not None else None
        if state is not None:
            meta = entry.get("meta") or {}
            slug = meta.get("slug") or resource.slug
            yield slug, meta.get("title") or slug, state
            continue
        try:
            rec = _plan_html.parse_plan(resource.path)
        except Exception:
            continue
        slug = rec["slug"]
        yield slug, rec.get("title") or slug, rec


def list_followups_across(
    project: str,
    unresolved_only: bool = True,
    root: str | Path | None = None,
) -> list[dict]:
    """Return followups from all plan HTML files in a project.

    Reads each plan's parsed state from the persisted metadata index when its
    bytes are unchanged, so a fresh process over a built store answers without
    re-parsing the tree; a file the store cannot answer for is parsed here.
    Entries carry plan_slug and plan_title. Skips infrastructure files/dirs
    per PLAN-FORMAT.md.
    """
    results: list[dict] = []
    for slug, title, state in _plan_states(project, root):
        for f in state.get("followups") or []:
            if unresolved_only and f.get("resolved_at"):
                continue
            results.append({"plan_slug": slug, "plan_title": title, **f})
    return results


def list_questions_across(
    project: str,
    unresolved_only: bool = True,
    root: str | Path | None = None,
) -> list[dict]:
    """Return questions from all plan HTML files in a project.

    Shares the store-backed read with :func:`list_followups_across`, so a fresh
    process over a built store answers without re-parsing the tree. Adds
    plan_slug and plan_title to each entry.
    """
    results: list[dict] = []
    for slug, title, state in _plan_states(project, root):
        for q in state.get("questions") or []:
            if unresolved_only and q.get("resolved_at"):
                continue
            results.append({"plan_slug": slug, "plan_title": title, **q})
    return results


# ── Op-application engine (edit_plan) ───────────────────────────────────────
#
# A single, pure, version-free op applier shared by the collapsed edit_plan
# tool. It MUTATES a working DICT in place (the read_state / index-data shape)
# and returns a list of non-fatal warnings. On a structurally invalid op it
# raises OpError — edit_plan catches that and returns ok:false WITHOUT writing.
# Schema validation (PlanState/IndexState) and the version-checked atomic write
# are the caller's job — this helper never touches disk.

from datetime import datetime as _dt  # noqa: E402


class OpError(Exception):
    """Raised by apply_ops on a structurally invalid op (bad verb, dup id,
    move-not-found, …). Carries a human-readable message; edit_plan turns it
    into {ok: false, error: "op_error", detail: <message>} and writes nothing.

    A collision — an append whose id already addresses an entry — also carries
    ``existing_item``, a one-phrase description of the entry already stored, so
    the writer can tell which item it collided with without re-reading the plan.
    """

    def __init__(self, message: str, *, existing_item: str | None = None) -> None:
        super().__init__(message)
        self.existing_item = existing_item


def _utc_ts() -> str:
    """Server UTC timestamp (seconds precision) for resolved_at/when fields."""
    from datetime import timezone

    return _dt.now(tz=timezone.utc).isoformat(timespec="seconds")


def _gen_id(prefix: str) -> str:
    """Generate a server-side id like ``c-20260529T101112123456`` (UTC, µs)."""
    from datetime import timezone

    return f"{prefix}-{_dt.now(tz=timezone.utc):%Y%m%dT%H%M%S%f}"


_DEFAULT_FOLLOWUP_AUTHOR = "reckon-edit"


def _default_followup_provenance(item: dict) -> None:
    """Fill a followup's author and date when the caller names neither.

    The append examples carry a title, a body and a prompt and no provenance,
    so a record built from one is dated today and attributed to the editing
    surface rather than refused for two fields the caller was never shown.
    """
    if not str(item.get("written_by") or "").strip():
        item["written_by"] = _DEFAULT_FOLLOWUP_AUTHOR
    if not str(item.get("written_at") or "").strip():
        item["written_at"] = _dt.now(tz=UTC).date().isoformat()


def _validate_new_followup_prompt(value: Any) -> str:
    """Return one canonical session invocation or raise at the write boundary."""
    prompt = str(value)
    if (
        prompt != prompt.strip()
        or len(prompt.splitlines()) != 1
        or not prompt.startswith("/reckon-build ")
    ):
        raise OpError(
            "followup prompt must be one /reckon-build invocation line; "
            "store guidance in the plan"
        )
    return prompt


# Top-level plan scalar fields a `set` op may target directly (everything else
# routes through dotted handling for decisions.<key>.<field>).
_PLAN_SET_TOP = frozenset(
    {
        "status",
        "impl",
        "standalone",
        "section_declarations",
        "roi",
        "effort_hours",
        "effort",
        "milestone",
        "sprint",
        "graph_handle",
        "north_star",
        "capability",
        "owner",
        "summary",
        "title",
        "type",
        "archived",
        "read",
        "reviewed_at",
        "recorded_at",
        "verdict",
        "environment",
        "source",
        "source_quality",
        "slug",
        "depends_on",
        "blocks",
        "after",
        "informs",
        "evidence_for",
        "verifies",
        "supersedes",
        "commits",
        "artifacts",
    }
)

# Index top-level fields a `set` op may target directly.
_INDEX_SET_TOP = frozenset({"active_sprint_id", "north_stars"})

# Dotted set forms the plan writer handles outside the flat scalar table, keyed
# by the head that selects them and written in the spelling a caller sends.
# The unsupported-path refusal reads this table, so the forms it names are the
# ones the writer handles rather than a copy of them kept beside the message.
_PLAN_SET_KEYED_FORMS: Mapping[str, str] = {
    "section_depends_on": "section_depends_on.SECTION",
    "sections": "sections.SECTION.FIELD",
    "gates": "gates.ID.FIELD",
}


def _nearest_settable_path(path: str, candidates: Sequence[str]) -> str | None:
    """The settable path ``path`` is closest to, in its own spelling, or None.

    A hyphen where the store spells an underscore is the miss a caller reaches
    for by habit, and it measures as a poor match against the stored spelling
    while being the same word to a reader. Case and hyphens are folded on both
    sides before the comparison, so the answer names the stored path a reader
    would have to type.
    """
    import difflib

    def folded(name: str) -> str:
        return name.replace("-", "_").lower()

    by_folded: dict[str, str] = {}
    for candidate in candidates:
        by_folded.setdefault(folded(candidate), candidate)
    # A suggestion is a claim that the caller meant this path, so the bar is
    # high: at difflib's 0.6 default a short input matches on three shared
    # letters alone, and "gate" would be answered with "after". A real
    # misspelling of a stored path scores far above this bound.
    match = difflib.get_close_matches(folded(path), list(by_folded), n=1, cutoff=0.8)
    return by_folded[match[0]] if match else None


def _unsupported_plan_set_path_detail(path: str) -> str:
    """A refusal that names what can be set instead, and the nearest path."""
    settable = ", ".join(sorted(_PLAN_SET_TOP))
    keyed = ", ".join(
        _PLAN_SET_KEYED_FORMS[head] for head in sorted(_PLAN_SET_KEYED_FORMS)
    )
    detail = (
        f"unsupported plan set path {path!r} — "
        f"settable paths: {settable}. "
        f"keyed forms: {keyed}"
    )
    # Only a whole top-level field can be suggested: a keyed head is settable
    # through its dotted form and refused bare, so offering it as a bare path
    # would send the caller to a second refusal. An input that does reach a
    # keyed head is already answered by the forms listed above.
    nearest = _nearest_settable_path(path, sorted(_PLAN_SET_TOP))
    if nearest is not None:
        detail += f" — nearest settable path {nearest!r}"
    return detail


def _find_by_id(lst: list, ident: str, id_field: str = "id") -> tuple[int, dict] | None:
    for i, el in enumerate(lst):
        if isinstance(el, dict) and el.get(id_field) == ident:
            return i, el
    return None


def _move_section_record(working: dict, section_id: str, status: Any) -> None:
    """Move the typed record a declaration must agree with.

    A declaration and the record beside it are one statement copied into the
    map and into the markup, so a write that moves one and not the other lands
    a plan whose records contradict its declaration map — and the parse on the
    way back in refuses the file the write just produced. A declaration with no
    record yet (a section whose record is not authored) has nothing to move.
    """
    sections = working.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if isinstance(section, dict) and section.get("id") == section_id:
                section["status"] = status
                break


#: The keys a reasoned declaration value carries, and the only ones it may.
_DESCOPED_DECLARATION_KEYS = frozenset({"status", "reason", "moved_to"})


def _descoped_declaration_value(
    section_id: str, value: Any
) -> tuple[Any, str | None, str | None]:
    """Split a declaration value into its declaration, reason and successor.

    A plain string is a declaration with no reason, which every value but
    ``descoped`` accepts. A ``descoped`` declaration states why the section was
    dropped, so it may also be written as ``{"status": "descoped", "reason":
    ...}``; that shape carries the reason in the same op as the declaration, so
    a write cannot land one without the other.

    ``moved_to`` names the successor section that now owns the work, written
    ``[project:]slug#section``. It is the second way to clear a deferred
    section, and it carries the section's state to the successor rather than
    dropping it.
    """
    if isinstance(value, str):
        return value, None, None
    if not isinstance(value, Mapping):
        return value, None, None
    unknown = sorted(str(key) for key in value if key not in _DESCOPED_DECLARATION_KEYS)
    if unknown:
        raise OpError(
            f"section_declarations.{section_id}: a reasoned declaration carries "
            f"'status', 'reason' and 'moved_to'; got the extra key(s) {unknown}"
        )
    reason = value.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise OpError(
            f"section_declarations.{section_id}.reason must be a string stating "
            "why the section was dropped"
        )
    moved_to = value.get("moved_to")
    if moved_to is not None and not isinstance(moved_to, str):
        raise OpError(
            f"section_declarations.{section_id}.moved_to must be a string naming "
            "the successor section as [project:]slug#section"
        )
    return (
        value.get("status"),
        (reason or "").strip() or None,
        (moved_to or "").strip() or None,
    )


def _normalised_section_ref(ref: PlanRef) -> str:
    """The canonical spelling of a successor ref, project kept only when named."""
    prefix = f"{ref.project}:" if ref.project else ""
    return f"{prefix}{ref.slug}#{ref.stage}"


def _resolve_successor_section(
    project: str, section_id: str, moved_to: str, root: str | Path | None = None
) -> tuple[str, str, str, str]:
    """Resolve ``moved_to`` to a declared section, or refuse the declaration.

    A move is only meaningful if the section it names exists: the successor
    must be a plan this store can read and must declare the named section.
    Refusing here, before any write, is what keeps a plan from recording a move
    to nothing.
    """
    from reckon._schema import parse_plan_ref

    ref = parse_plan_ref(moved_to)
    if ref is None or not ref.stage:
        raise OpError(
            f"section_declarations.{section_id}.moved_to: {moved_to!r} does not "
            "name a section; expected [project:]slug#section"
        )
    target_project = ref.project or project
    try:
        target_state, _version = read_plan(target_project, ref.slug, root)
    except (OSError, CorruptEnvelopeError, ValueError) as exc:
        raise OpError(
            f"section_declarations.{section_id}.moved_to: {moved_to!r} does not "
            f"resolve — {ref.slug!r} could not be read ({exc})"
        ) from exc
    declarations = target_state.get("section_declarations") or {}
    if not isinstance(declarations, Mapping) or ref.stage not in declarations:
        raise OpError(
            f"section_declarations.{section_id}.moved_to: {moved_to!r} does not "
            f"resolve — plan {ref.slug!r} declares no section {ref.stage!r}"
        )
    return target_project, ref.slug, ref.stage, _normalised_section_ref(ref)


def _carry_descope_reason(
    working: dict,
    section_id: str,
    declaration: Any,
    reason: str | None,
) -> None:
    """Put the reason on the section's typed record, or in the reasons map.

    The record is what the page carries and what a read parses, so a section
    that has one keeps its reason there. A plan can declare a section it
    carries no record for — a plan whose headings are bare ``<h2>`` elements
    and whose work is a declarations map — and there is no record to hold the
    reason, so it goes in the ``plan-descope-reasons`` map the read parses out
    beside the declarations. Without that store no descope could be written on
    such a plan at all, which is what left the refusal naming a remedy that
    could not run.

    A declaration that is not ``descoped`` carries no reason, so any reason the
    section held before is cleared from whichever store held it rather than
    left behind contradicting the declaration.

    A move records its successor on the record as a link, but only once the
    write knows which checkout it is resolving against — the successor is a
    different document, so the link is set by :func:`_carry_section_moves`.
    """
    if str(declaration or "").strip() == "descoped":
        if not reason:
            raise OpError(
                f"section_declarations.{section_id} cannot be 'descoped' without a "
                'reason: set {"status": "descoped", "reason": "<why>"} so '
                "the record says why the section was dropped"
            )
    else:
        reason = None
    carried = False
    sections = working.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if isinstance(section, dict) and section.get("id") == section_id:
                if reason is None:
                    section.pop("descope_reason", None)
                else:
                    section["descope_reason"] = reason
                carried = True
                break
    existing = working.get("descope_reasons")
    reasons = dict(existing) if isinstance(existing, Mapping) else {}
    if reason is None or carried:
        reasons.pop(section_id, None)
    else:
        reasons[section_id] = reason
    if reasons or isinstance(existing, Mapping):
        working["descope_reasons"] = reasons
    # The map is also queued as a document edit: the write path schema-validates
    # the state dict and drops any key the typed contract does not carry, so a
    # map held only in the dict would guard the batch and then be lost on the
    # way to disk.
    _queue_write_effect(
        "descope_reason_edits",
        working,
        {"section": section_id, "reason": reasons.get(section_id) or ""},
    )


def _apply_descope_reason_edits(
    source_text: str, requests: list[dict[str, str]]
) -> str:
    """Rewrite the ``plan-descope-reasons`` meta from queued edits.

    Each request sets one section's reason, or removes the section's entry when
    the reason is empty. The mapping is read back from the document, so an edit
    lands on the reasons already on the page rather than replacing its
    siblings. An empty mapping removes the meta entirely, which the read parses
    as no descope reasons at all.
    """
    from reckon import _plan_html

    if not requests:
        return source_text
    edits = []
    for request in requests:
        reason = str(request.get("reason") or "").strip()
        edits.append((str(request["section"]), reason or None))
    return _plan_html.edit_keyed_meta(
        source_text, _plan_html.DESCOPE_REASONS_META, edits
    )


def _require_descope_reasons(state: Mapping[str, Any]) -> None:
    """Refuse a working state whose descoped sections carry no reason.

    The last word on every write path, so a declaration reaching ``descoped``
    by any route — a dotted set, a whole-map set, an op batch that reorders the
    two — still has to state its reason before the plan is stored.
    """
    declarations = state.get("section_declarations")
    if not isinstance(declarations, Mapping):
        return
    reasons = {
        str(record.get("id") or ""): str(record.get("descope_reason") or "").strip()
        for record in state.get("sections") or []
        if isinstance(record, Mapping)
    }
    # The record is consulted first and the reasons map second: a plan without
    # section records has no other store, and a plan with them keeps the reason
    # where it has always lived.
    stored_reasons = state.get("descope_reasons")
    if isinstance(stored_reasons, Mapping):
        for section, reason in stored_reasons.items():
            reasons.setdefault(str(section), str(reason or "").strip())
    missing = sorted(
        str(section)
        for section, classification in declarations.items()
        if str(classification or "").strip() == "descoped"
        and not reasons.get(str(section))
    )
    if missing:
        raise OpError(
            "a descoped section must state why it was dropped; no reason on "
            f"{', '.join(missing)} — set section_declarations.<id> to "
            '{"status": "descoped", "reason": "<why>"}'
        )


_CAPABILITY_DEMAND = {
    "reasoning": {"standard": 0, "deep": 1},
    "verification": {"standard": 0, "strict": 1},
    "risk": {"low": 0, "moderate": 1, "high": 2},
}


def _stricter_capability(existing: Any, moved: Any) -> Any:
    """The capability that satisfies both sections' demands.

    A move carries the moved section's capability requirement to the successor,
    so the successor asks for at least what either section needed. Unknown
    values keep the successor's own, because there is no scale to compare them
    on and inventing one would silently raise or lower a requirement.
    """
    if not isinstance(existing, dict):
        return moved if isinstance(moved, dict) else existing
    if not isinstance(moved, dict):
        return existing
    merged = dict(existing)
    requirements = dict(existing.get("requirements") or {})
    for key, value in (moved.get("requirements") or {}).items():
        scale = _CAPABILITY_DEMAND.get(str(key), {})
        if scale.get(str(value), -1) > scale.get(str(requirements.get(key)), -1):
            requirements[key] = value
    merged["requirements"] = requirements
    return merged


def _section_record(state: Mapping[str, Any], section_id: str) -> dict | None:
    for record in state.get("sections") or []:
        if isinstance(record, dict) and str(record.get("id") or "") == section_id:
            return record
    return None


def _gate_touches_section(gate: Any, section_id: str) -> bool:
    if not isinstance(gate, dict):
        return False
    if str(gate.get("section") or "") == section_id:
        return True
    return section_id in [str(s) for s in (gate.get("gated_sections") or [])]


def _section_prose_text(document: str, section_id: str) -> str:
    """The authored prose a section carries, read from the document itself."""
    from reckon import _plan_html

    for identity, prose in _plan_html.section_prose(
        document, keep_landed_cards=True, keep_landed_notes=True
    ):
        if identity == section_id:
            return prose.strip()
    return ""


def _insert_section_prose(document: str, section_id: str, prose: str) -> str:
    """Append carried prose to a section's body, through the plan reader."""
    from reckon import _plan_html

    try:
        return _plan_html.insert_section_prose(document, section_id, prose)
    except ValueError as exc:
        raise OpError(str(exc)) from exc


def _resolve_section_moves(
    moves: list[dict[str, str]],
    project: str,
    slug: str,
    root: str | Path | None,
) -> list[tuple[dict[str, str], str, str, str, str]]:
    """Resolve every move's successor, or refuse before anything is written.

    The successor is a different document, read against the checkout the write
    targets. A ref that names no section there, or a ref naming a section of the
    plan being written, refuses the whole batch here — ahead of the evidence
    append, which writes a file of its own, so a refusal cannot leave one half
    of a batch on disk.

    The plan's own identity is the caller's, which is the plan this write
    targets. Reading it back out of the payload would let a payload that omits
    it defeat the same-plan refusal entirely.
    """
    resolved: list[tuple[dict[str, str], str, str, str, str]] = []
    for request in moves:
        section = str(request.get("section") or "")
        moved_to = str(request.get("moved_to") or "")
        target_project, target_slug, target_section, successor_ref = (
            _resolve_successor_section(project, section, moved_to, root)
        )
        if (target_project, target_slug) == (project, slug):
            raise OpError(
                f"section_declarations.{section}.moved_to must name a section of "
                "another plan: the successor's half is a second plan write, and "
                "the plan being written cannot receive it"
            )
        resolved.append(
            (request, target_project, target_slug, target_section, successor_ref)
        )
    return resolved


def _carry_section_moves(
    state: dict,
    source_text: str,
    resolved: list[tuple[dict[str, str], str, str, str, str]],
    slug: str,
) -> list[dict[str, Any]]:
    """Take each moved section off this plan and describe its successor's half.

    The descope says the work left this plan; this half belongs to the plan
    being written, so it runs before the document is rendered: the moved
    section's open gates are collected to travel with it, and its comments are
    re-anchored on the move record this write leaves, so no comment here still
    names work that has gone. A closed gate is an outcome already recorded, not
    work to carry, so it stays on this plan as evidence. The successor's half
    comes back as a payload written after this plan lands, so a refused source
    write moves nothing.

    ``resolved`` comes from :func:`_resolve_section_moves`, which ran before
    this write touched any file, so every successor is known to exist and to be
    another plan's section. ``slug`` is the caller's, so the source ref names
    the plan being written even when the payload leaves its identity out.
    """
    payloads: list[dict[str, Any]] = []
    for request, target_project, target_slug, target_section, successor_ref in resolved:
        # The reason is written into a comment on this write, so it is authored
        # comment prose and the term is refused here, before anything lands.
        _refuse_deferred_work_term(
            str(request.get("reason") or ""), subject="a section move's reason"
        )
        moved_section = str(request.get("section") or "")
        moved_record = _section_record(state, moved_section)
        if moved_record is None:
            continue

        links = list(moved_record.get("links") or [])
        if successor_ref not in links:
            links.append(successor_ref)
        moved_record["links"] = links

        moved_gates = [
            gate
            for gate in state.get("gates") or []
            if _gate_touches_section(gate, moved_section)
            and str(gate.get("status") or "open").strip().lower() == "open"
        ]

        comments = state.get("comments")
        if not isinstance(comments, dict):
            comments = {}
            state["comments"] = comments
        anchored = list(comments.pop(moved_section, []) or [])
        anchor = f"c-move-{moved_section}"
        records = list(comments.get(anchor) or [])
        records.append(
            {
                "id": anchor,
                "who": "reckon",
                "when": _utc_ts(),
                "body": (
                    f"Moved to <code>{html.escape(successor_ref)}</code>: "
                    f"{html.escape(str(request.get('reason') or ''))}"
                ),
            }
        )
        records.extend(anchored)
        comments[anchor] = records

        payloads.append(
            {
                "project": target_project,
                "slug": target_slug,
                "section": target_section,
                "source_ref": f"{slug}#{moved_section}",
                "effort_hours": moved_record.get("effort_hours"),
                "capability": moved_record.get("capability"),
                "gates": [
                    {
                        **dict(gate),
                        "section": target_section,
                        "gated_sections": [
                            target_section if str(section) == moved_section else section
                            for section in (gate.get("gated_sections") or [])
                        ],
                    }
                    for gate in moved_gates
                ],
                "prose": _section_prose_text(source_text, moved_section),
            }
        )
    return payloads


def _write_successor_moves(
    payloads: list[dict[str, Any]], root: str | Path | None = None
) -> None:
    """Write each successor plan with the moved section's state on it.

    Runs after the source plan has landed, and only against a different plan:
    re-entering the write that is still returning would deadlock on its lock.
    """
    pending: dict[tuple[str, str], dict[str, Any]] = {}
    for payload in payloads:
        key = (payload["project"], payload["slug"])
        if key not in pending:
            state, version = read_plan(payload["project"], payload["slug"], root)
            path = _resolve_html_file(payload["project"], payload["slug"], root)
            if path is None:
                raise OpError(
                    f"section move: no document found for plan {payload['slug']!r}"
                )
            pending[key] = {
                "project": payload["project"],
                "slug": payload["slug"],
                "state": state,
                "version": version,
                "text": path.read_text(encoding="utf-8", errors="replace"),
                "path": path,
            }
        entry = pending[key]
        target_record = _section_record(entry["state"], payload["section"])
        if target_record is None:
            continue
        links = list(target_record.get("links") or [])
        if payload["source_ref"] in links:
            # Idempotent: repeating a descope must not carry the effort or the
            # gates across a second time.
            continue
        links.append(payload["source_ref"])
        target_record["links"] = links
        target_record["effort_hours"] = float(
            target_record.get("effort_hours") or 0
        ) + float(payload.get("effort_hours") or 0)
        target_record["capability"] = _stricter_capability(
            target_record.get("capability"), payload.get("capability")
        )
        target_gates = entry["state"].setdefault("gates", [])
        if not isinstance(target_gates, list):
            target_gates = []
            entry["state"]["gates"] = target_gates
        target_gates.extend(payload["gates"])
        entry["text"] = _insert_section_prose(
            entry["text"], payload["section"], payload.get("prose") or ""
        )

    for entry in pending.values():
        entry["path"].write_text(entry["text"], encoding="utf-8")
        write_plan(
            entry["project"],
            entry["slug"],
            entry["state"],
            entry["version"],
            root,
        )


def _check_north_star_ids(entries: Any, warnings: list[str]) -> None:
    """Refuse duplicate direction ids and report the advisory collection cap."""
    if not isinstance(entries, list):
        return
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        ident = entry["id"]
        if ident in seen:
            raise OpError(f"duplicate north-star id {ident!r}")
        seen.add(ident)

    from reckon.project_state import NORTH_STAR_ADVISORY_CAP

    if len(entries) > NORTH_STAR_ADVISORY_CAP:
        warning = (
            f"project declares {len(entries)} north-stars; "
            f"the advisory cap is {NORTH_STAR_ADVISORY_CAP}"
        )
        if warning not in warnings:
            warnings.append(warning)


def _entry_is_open(entry: dict[str, Any]) -> bool:
    """Whether an id-addressed workflow entry is still open."""
    if entry.get("resolved_at"):
        return False
    status = str(entry.get("status", "") or "").lower()
    return not status or status == "open"


def _find_open_by_id(lst: list, ident: str) -> tuple[int, dict] | None:
    """Return the first open entry with ``ident``, ignoring closed matches."""
    for i, entry in enumerate(lst):
        if (
            isinstance(entry, dict)
            and entry.get("id") == ident
            and _entry_is_open(entry)
        ):
            return i, entry
    return None


def _collection_label(collection: str) -> str:
    return {
        "followups": "followup",
        "questions": "question",
        "research": "research entry",
        "comments": "comment",
    }.get(collection, collection.rstrip("s") or "entry")


def _shorten(text: str, limit: int = 72) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _describe_entry(entry: Any) -> str:
    """One short phrase naming an existing entry inside a duplicate refusal.

    A section's authored heading and prose live in the plan file rather than in
    its typed record, so a record with no narrative field is described by the
    scalar fields it does carry (its id and status).
    """
    if isinstance(entry, dict):
        for field in ("title", "question", "measure", "body", "description", "who"):
            value = entry.get(field)
            if isinstance(value, str) and value.strip():
                return _shorten(f"{field} {value.strip()!r}")
        scalars = [
            f"{key}={value!r}"
            for key, value in entry.items()
            if isinstance(value, (str, int, float, bool)) and value != ""
        ]
        if scalars:
            return _shorten(", ".join(scalars))
    return _shorten(str(entry))


def _refuse_duplicate_id(entries: list, collection: str, ident: str) -> None:
    """Refuse an append whose id already addresses an existing entry."""
    hit = _find_by_id(entries, ident)
    if hit is not None:
        _, existing = hit
        raise OpError(
            f"{_collection_label(collection)} {ident!r} already exists",
            existing_item=_describe_entry(existing),
        )


def _missing_open_entry_detail(entries: list, collection: str, ident: str) -> str:
    """Describe whether a resolve missed entirely or found only closed entries."""
    label = _collection_label(collection)
    if _find_by_id(entries, ident) is not None:
        return f"{label} {ident!r} has no open entry"
    return f"{label} {ident!r} not found"


def _comment_entries(comments: Any) -> list:
    """Flatten section-addressed comments for document-wide id checks."""
    if not isinstance(comments, dict):
        return []
    return [
        comment
        for section_comments in comments.values()
        if isinstance(section_comments, list)
        for comment in section_comments
    ]


def sprint_item_slug(item: Any) -> str:
    """The plan slug a sprint item names, from either item shape on read.

    A sprint item is either a bare slug string or a mapping; a mapping names
    its plan under ``slug``, with ``path`` accepted as the older spelling.
    """
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, Mapping):
        for key in ("slug", "path"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _apply_set(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    path = op.get("path")
    if not path or not isinstance(path, str):
        raise OpError("set op requires a non-empty 'path'")
    if "value" not in op:
        raise OpError(f"set op for {path!r} requires a 'value'")
    value = op["value"]
    parts = path.split(".")
    head = parts[0]

    if value is None and not is_index:
        from reckon import _store_section_ops

        if _store_section_ops.handles_null_removal(parts):
            _store_section_ops.apply_null_removal(working, parts, warnings)
            return

    if is_index:
        if head == "active_sprint_id" and len(parts) == 1:
            working["active_sprint_id"] = value
            return
        if head in ("sprints", "milestones", "north_stars") and len(parts) >= 3:
            # list-by-id dotted path: sprints.<id>.<field>[.<sub>...]
            ident = parts[1]
            lst = working.get(head)
            if not isinstance(lst, list):
                raise OpError(f"index has no {head} list")
            hit = _find_by_id(lst, ident)
            if hit is None:
                raise OpError(f"{head[:-1]} {ident!r} not found")
            idx, el = hit
            new_el = dict(el)
            field = parts[2]
            if len(parts) == 3:
                if head == "sprints" and field == "status":
                    _apply_sprint_status(
                        working, lst, idx, new_el, ident, value, warnings
                    )
                    return
                new_el[field] = value
            else:
                # deeper nesting — build dotted into the element
                cur = new_el
                for p in parts[2:-1]:
                    nxt = cur.get(p)
                    if not isinstance(nxt, dict):
                        nxt = {}
                        cur[p] = nxt
                    cur = nxt
                cur[parts[-1]] = value
            lst[idx] = new_el
            if head == "north_stars":
                _check_north_star_ids(lst, warnings)
            return
        if head in _INDEX_SET_TOP and len(parts) == 1:
            working[head] = value
            if head == "north_stars":
                _check_north_star_ids(value, warnings)
            return
        if head == "inventory":
            # inventory[] is SYNTHESISED live by discover_plans and never
            # persisted — a set here is accepted (folds update_inventory_item)
            # but is a durable no-op. Mutate the working copy so the op "applies",
            # knowing _write_json_envelope's data is overwritten by discovery on
            # the next GET. Honours the frozen contract: "keep it accepted but
            # document it does nothing lasting."
            inv = working.setdefault("inventory", [])
            if len(parts) >= 3 and isinstance(inv, list):
                hit = _find_by_id(inv, parts[1], id_field="slug")
                if hit is not None:
                    idx, el = hit
                    inv[idx] = {**el, parts[2]: value}
            return
        raise OpError(f"unsupported index set path {path!r}")

    # ── plan set ──
    if (
        head == "status"
        and len(parts) == 1
        and str(working.get("type", "plan") or "plan") == "plan"
        and str(value or "").strip().lower() in TERMINAL_STATUSES
    ):
        raise OpError(
            "a plan's terminal status is set with the 'close' op, not 'set': "
            "{op:'close', status, outcome, by} sets the status and resolves "
            "every open followup in one write"
        )
    if head == "sections" and len(parts) >= 2:
        from reckon import _store_section_ops

        _store_section_ops.apply_section_field_set(working, parts, value, warnings)
        return
    if head == "section_declarations" and len(parts) == 2:
        from reckon._schema import SECTION_DECLARATION_ENUM

        section_id = parts[1]
        if not is_section_identity(section_id):
            raise OpError(
                "section declaration id must match "
                f"a safe section identity; got {section_id!r}"
            )
        declaration, reason, moved_to = _descoped_declaration_value(section_id, value)
        if declaration not in SECTION_DECLARATION_ENUM:
            raise OpError(
                f"section declaration must be one of {SECTION_DECLARATION_ENUM}; "
                f"got {value!r}"
            )
        declarations = working.setdefault("section_declarations", {})
        if not isinstance(declarations, dict):
            raise OpError("plan has no section declarations map")
        declarations[section_id] = declaration
        _move_section_record(working, section_id, declaration)
        if moved_to is not None:
            # The successor is resolved against the checkout being written, and a
            # bare ``apply_ops`` caller has no checkout at all, so the resolution
            # belongs to the write that carries the move. Only the ref's shape is
            # judged here, before any op of the batch is accepted.
            from reckon._schema import parse_plan_ref

            ref = parse_plan_ref(moved_to)
            if ref is None or not ref.stage:
                raise OpError(
                    f"section_declarations.{section_id}.moved_to: {moved_to!r} does "
                    "not name a section; expected [project:]slug#section"
                )
        _carry_descope_reason(working, section_id, declaration, reason)
        if moved_to is not None:
            _queue_write_effect(
                "section_moves",
                working,
                {
                    "section": section_id,
                    "moved_to": moved_to,
                    "reason": reason or "",
                },
            )
        return
    if head == "section_declarations" and len(parts) == 1:
        # The whole map writes the same statement the dotted form writes one
        # entry at a time, so every entry carries its record with it. Assigning
        # the map alone left the records contradicting it, and the plan refused
        # the file that write produced on the way back in.
        if isinstance(value, dict):
            # Each entry is normalised through the same split the dotted form
            # uses, so a reasoned value is accepted here and the stored map
            # stays a map of strings. A plain string entry carries no reason,
            # and ``_carry_descope_reason`` refuses a descoped one — naming the
            # reasoned form the dotted write accepts.
            from reckon._schema import SECTION_DECLARATION_ENUM

            normalised: dict[str, Any] = {}
            for declared_id, declared_value in value.items():
                declared_section = str(declared_id)
                declaration, reason, moved_to = _descoped_declaration_value(
                    declared_section, declared_value
                )
                if declaration not in SECTION_DECLARATION_ENUM:
                    raise OpError(
                        "section declaration must be one of "
                        f"{SECTION_DECLARATION_ENUM}; got {declared_value!r}"
                    )
                normalised[declared_section] = declaration
                _move_section_record(working, declared_section, declaration)
                _carry_descope_reason(working, declared_section, declaration, reason)
                if moved_to is not None:
                    from reckon._schema import parse_plan_ref

                    ref = parse_plan_ref(moved_to)
                    if ref is None or not ref.stage:
                        raise OpError(
                            f"section_declarations.{declared_section}.moved_to: "
                            f"{moved_to!r} does not name a section; expected "
                            "[project:]slug#section"
                        )
                    _queue_write_effect(
                        "section_moves",
                        working,
                        {
                            "section": declared_section,
                            "moved_to": moved_to,
                            "reason": reason or "",
                        },
                    )
            value = normalised
        working[head] = value
        return
    if head == "decisions" and len(parts) >= 3:
        decisions = working.setdefault("decisions", {})
        if not isinstance(decisions, dict):
            raise OpError("plan has no decisions map")
        key = parts[1]
        if len(parts) == 3 and parts[2] == "sections":
            value = _normalise_decision_scope(working, key, value)
        dec = dict(decisions.get(key, {}))
        cur = dec
        for p in parts[2:-1]:
            nxt = cur.get(p)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[p] = nxt
            cur = nxt
        cur[parts[-1]] = value
        decisions[key] = dec
        return
    if head == "followups" and len(parts) == 3 and parts[2] == "prompt":
        followups = working.setdefault("followups", [])
        if not isinstance(followups, list):
            raise OpError("plan has no followups list")
        hit = _find_by_id(followups, parts[1])
        if hit is None:
            raise OpError(f"followup {parts[1]!r} not found")
        idx, followup = hit
        followups[idx] = {
            **followup,
            "prompt": _validate_new_followup_prompt(value),
        }
        return
    if head == "followups" and len(parts) == 3:
        from reckon import _store_section_ops

        _store_section_ops.apply_followup_field_set(working, parts, value, warnings)
        return
    if head == "gates" and len(parts) == 3:
        from reckon import _store_section_ops

        _store_section_ops.apply_gate_field_set(working, parts, value, warnings)
        return
    if head == "section_depends_on" and len(parts) == 2:
        from reckon import _store_section_ops

        _store_section_ops.apply_section_depends_on_set(working, parts, value, warnings)
        return
    if len(parts) != 1 or head not in _PLAN_SET_TOP:
        raise OpError(_unsupported_plan_set_path_detail(path))
    if head == "impl":
        from reckon import _plan_html

        _, source = _plan_html.derive_impl_with_source(
            working.get("sections"), working.get("section_declarations")
        )
        if source == "computed":
            raise OpError(
                "impl is computed from the section records on this plan: the sum of "
                "effort over sections whose status is done, over that sum plus the "
                "predicted effort of every remaining implementable section. It is "
                "not authorable — move a section's status instead."
            )
        if source == "declarations":
            # Every read derives impl from the declaration count and discards the
            # stored figure, so an accepted write would be lost without a trace.
            raise OpError(
                "impl is counted from the section declarations on this plan: "
                "sections declared done over those declared done or implementable. "
                "It is not authorable — set section_declarations.<id> to done when "
                "a section lands instead."
            )
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise OpError(f"impl must be a number, got {value!r}") from None
        working["impl"] = max(0.0, min(1.0, f))  # clamp 0..1 (was reject)
        return
    if head == "effort_hours":
        working["effort_hours"] = value
        working["effort_calibrated"] = True
        if working.get("effort"):
            warnings.append(
                "legacy effort letter is redundant because explicit worker-hours win"
            )
        return
    if head == "capability":
        working["capability"] = value
        if working.pop("tier", None):
            warnings.append("legacy tier removed because capability was set explicitly")
        return
    if head == "summary":
        working[head] = _validate_plan_summary(value)
        return
    working[head] = value


def _apply_sprint_status(
    working: dict,
    sprints: list,
    idx: int,
    new_el: dict,
    sprint_id: str,
    value: Any,
    warnings: list[str],
) -> None:
    """Mirror update_sprint's active_sprint_id side-effects for a status set."""
    new_el["status"] = value
    sprints[idx] = new_el
    active_id = working.get("active_sprint_id")
    if value == "active":
        already = next(
            (
                x
                for x in sprints
                if isinstance(x, dict)
                and x.get("status") == "active"
                and x.get("id") != sprint_id
            ),
            None,
        )
        if already:
            warnings.append(
                f"sprint {already['id']} is already active — consider closing it first"
            )
        working["active_sprint_id"] = sprint_id
    elif value == "done" and active_id == sprint_id:
        working["active_sprint_id"] = None


def _decision_options_as_choices(options: Any) -> tuple[list[str], dict[str, str]]:
    """Normalise a caller's option spelling to ``(values, value -> label)``.

    Accepts the shapes a JSON caller produces: a list of strings, a list of
    objects carrying ``value`` (optionally ``label``), and a mapping of value
    to label. An unrecognised shape is refused rather than dropped, because a
    silently discarded option is the same defect this normalisation closes.
    A JSON null is refused in the same breath: reading it as absent and then
    stringifying it made ``str(None)`` a valid option literally spelled
    ``None``, which the emptiness check below cannot see.
    """
    values: list[str] = []
    labels: dict[str, str] = {}
    if isinstance(options, list):
        for entry in options:
            if isinstance(entry, dict):
                # A missing value key is refused before it can be confused with
                # a null one: ``entry.get("value", entry.get("label"))`` reads
                # both alike, so an option carrying only a label was accepted
                # with the label as its value, and an option carrying neither
                # was refused as a null when no key was present at all.
                if "value" not in entry:
                    raise OpError(f"decision option {entry!r} carries no 'value' key")
                value = entry["value"]
                label = entry.get("label", value)
            elif isinstance(entry, str):
                value = entry
                label = entry
            else:
                raise OpError(
                    f"decision option {entry!r} is neither a string nor an object"
                )
            if value is None:
                raise OpError(f"decision option {entry!r} carries a null 'value'")
            value = str(value)
            if not value:
                raise OpError("decision option carries no 'value'")
            values.append(value)
            labels[value] = str(label)
        return values, labels
    if isinstance(options, dict):
        for value, label in options.items():
            if value is None:
                raise OpError(f"decision option {value!r} carries a null 'value'")
            values.append(str(value))
            labels[str(value)] = str(value if label is None else label)
        return values, labels
    raise OpError(
        "decision 'options' must be a list of values or a mapping of value to label"
    )


def _decision_as_stored(item: Any) -> dict:
    """Fold the read view's decision spelling onto the stored block.

    The open-decisions view hands a caller ``question`` and ``options``, while
    the stored block speaks ``title`` and ``choices``. A caller echoing back the
    decision it just read therefore used to land a block whose question
    paragraph fell back to the key and which rendered no options at all: the
    append returned ok and the decision was unanswerable. Both spellings are
    accepted here so a round trip through the view preserves the decision.
    """
    if not isinstance(item, dict):
        return {}
    stored = dict(item)
    question = stored.pop("question", None)
    if not stored.get("title") and question:
        stored["title"] = question
    options = stored.pop("options", None)
    if options is not None and not stored.get("choices"):
        values, labels = _decision_options_as_choices(options)
        stored["choices"] = values
        if labels:
            stored["option_labels"] = {
                **labels,
                **(stored.get("option_labels") or {}),
            }
    return stored


_FIRST_SECTION_RECORD_WARNING = (
    "first section record: impl becomes computed once the records cover "
    "every declared section"
)


def _apply_append(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    target = op.get("target")
    if not target or not isinstance(target, str):
        raise OpError("append op requires a 'target' collection")
    item = op.get("item")

    if is_index:
        if target == "sprints":
            if not isinstance(item, dict) or not item.get("id"):
                raise OpError("append sprints requires an item object with an 'id'")
            sprints = working.setdefault("sprints", [])
            if _find_by_id(sprints, item["id"]) is not None:
                raise OpError(f"sprint {item['id']!r} already exists")
            new_sprint = {
                "id": item["id"],
                "status": item.get("status", "planned"),
                "theme": item.get("theme", ""),
                "items": list(item.get("items", [])),
            }
            for k in ("starts", "ends", "description", "summary"):
                if k in item:
                    new_sprint[k] = item[k]
            sprints.append(new_sprint)
            if new_sprint["status"] == "active":
                prev = working.get("active_sprint_id")
                if prev and prev != new_sprint["id"]:
                    warnings.append(f"sprint {prev} was active — consider closing it")
                working["active_sprint_id"] = new_sprint["id"]
            return
        if target.startswith("sprints.") and target.endswith(".items"):
            sprint_id = target[len("sprints.") : -len(".items")]
            sprints = working.get("sprints", [])
            hit = _find_by_id(sprints, sprint_id)
            if hit is None:
                raise OpError(f"sprint {sprint_id!r} not found")
            idx, el = hit
            slug = sprint_item_slug(item)
            if not slug:
                raise OpError("sprint item must have a slug")
            if (
                isinstance(item, dict)
                and item.get("tier")
                and not item.get("capability")
            ):
                raise OpError(
                    "new sprint items must use capability instead of legacy tier"
                )
            items = list(el.get("items", []))
            if slug in {sprint_item_slug(x) for x in items}:
                raise OpError(f"{slug!r} already in sprint {sprint_id}")
            items.append(item)
            sprints[idx] = {**el, "items": items}
            return
        if target == "milestones":
            if not isinstance(item, dict) or not item.get("id"):
                raise OpError("append milestones requires an item object with an 'id'")
            milestones = working.setdefault("milestones", [])
            if _find_by_id(milestones, item["id"]) is not None:
                raise OpError(f"milestone {item['id']!r} already exists")
            milestones.append(item)
            return
        if target in ("timeline", "blockers"):
            lst = working.setdefault(target, [])
            lst.append(item)
            return
        raise OpError(f"unsupported index append target {target!r}")

    # ── plan append ──
    if target == "sections":
        if str(working.get("type", "plan") or "plan") != "plan":
            raise OpError("append sections is plan-only")
        if not isinstance(item, dict):
            raise OpError(
                _section_contract_refusal("append sections requires an item object")
            )
        record = _new_section_record(working, item)
        sections = working.setdefault("sections", [])
        _refuse_duplicate_id(sections, target, record["id"])
        first_record = not sections
        # An item carrying no body attaches the typed record to a heading the
        # file already holds and writes nothing else; one carrying a body
        # authors the heading and prose too, which is the create route.
        if _carries_authored_prose(item):
            try:
                _queue_authored_section(working, item)
            except OpError as exc:
                raise OpError(_section_contract_refusal(str(exc))) from exc
        sections.append(record)
        working.setdefault("section_declarations", {})[record["id"]] = record["status"]
        if first_record:
            warnings.append(_FIRST_SECTION_RECORD_WARNING)
        return
    if target == "followups":
        if not isinstance(item, dict):
            raise OpError("append followups requires an item object")
        required = {"id", "written_by", "written_at", "title", "body", "prompt"}
        fu = dict(item)
        _default_followup_provenance(fu)
        _refuse_deferred_work_term(str(fu.get("body") or ""), subject="followups body")
        if fu.get("tier") and not fu.get("capability"):
            raise OpError("new followups must use capability instead of legacy tier")
        if not fu.get("id"):
            fu["id"] = _gen_id("f")
        missing = [k for k in sorted(required) if not str(fu.get(k, "")).strip()]
        if missing:
            raise OpError(f"followup missing required fields: {missing}")
        fu["prompt"] = _validate_new_followup_prompt(fu["prompt"])
        if _followup_is_open(fu):
            _refuse_hiding_followup(
                working, fu, project=str(working.get("project") or "")
            )
        followups = working.setdefault("followups", [])
        _refuse_duplicate_id(followups, target, fu["id"])
        followups.append(fu)
        return
    if target == "research":
        if not isinstance(item, dict):
            raise OpError("append research requires an item object")
        r = dict(item)
        if not r.get("id"):
            r["id"] = _gen_id("r")
        research = working.setdefault("research", [])
        _refuse_duplicate_id(research, target, r["id"])
        research.append(r)
        return
    if target == "questions":
        if not isinstance(item, dict):
            raise OpError("append questions requires an item object")
        q = dict(item)
        if not q.get("id"):
            q["id"] = _gen_id("q")
        questions = working.setdefault("questions", [])
        _refuse_duplicate_id(questions, target, q["id"])
        questions.append(q)
        return
    if target == "comments":
        if not isinstance(item, dict):
            raise OpError("append comments requires an item object")
        section = op.get("section") or "_top"
        c = dict(item)
        _refuse_deferred_work_term(str(c.get("body") or ""), subject="comments body")
        if not c.get("id"):
            c["id"] = _gen_id("c")
        comments = working.setdefault("comments", {})
        _refuse_duplicate_id(_comment_entries(comments), target, c["id"])
        comments.setdefault(section, []).append(c)
        return
    if target == "decisions":
        key = op.get("key")
        if not key:
            raise OpError("append decisions requires a 'key'")
        decisions = working.setdefault("decisions", {})
        if key in decisions:
            raise OpError(
                f"decision {key!r} already exists",
                existing_item=_describe_entry(decisions[key]),
            )
        stored = _decision_as_stored(item)
        if stored.get("sections"):
            stored["sections"] = _normalise_decision_scope(
                working, key, stored.get("sections")
            )
        decisions[key] = stored
        return
    raise OpError(f"unsupported plan append target {target!r}")


def _apply_resolve(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    if is_index:
        raise OpError("resolve op is plan-only")
    target = op.get("target")
    ident = op.get("id")
    if target not in ("followups", "questions"):
        raise OpError("resolve target must be 'followups' or 'questions'")
    if not ident:
        raise OpError("resolve op requires an 'id'")
    lst = working.get(target, [])
    hit = _find_open_by_id(lst, ident)
    if hit is None:
        raise OpError(_missing_open_entry_detail(lst, target, ident))
    idx, el = hit
    updates: dict[str, Any] = {
        "resolved_at": _utc_ts(),
        "resolved_by": op.get("by", ""),
    }
    if target == "followups":
        updates["outcome"] = op.get("outcome", "")
        updates["status"] = "resolved"
    else:
        updates["resolution"] = op.get("resolution", "")
    lst[idx] = {**el, **updates}


def _apply_lock(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    if is_index:
        raise OpError("lock op is plan-only")
    key = op.get("key")
    if not key:
        raise OpError("lock op requires a 'key'")
    if op.get("choice"):
        _require_transition_verdict(working, "decision-lockable", decision=key)
    decisions = working.setdefault("decisions", {})
    existing = decisions.get(key)
    merged = {
        "choice": op.get("choice", ""),
        "rationale": op.get("rationale", ""),
        "when": _utc_ts(),
        "by": op.get("by", ""),
    }
    # Preserve authored title/context/choices/option_labels (merge semantics).
    if isinstance(existing, dict):
        decisions[key] = {**existing, **merged}
    else:
        decisions[key] = merged


def _normalise_decision_scope(working: dict, key: str, sections: Any) -> Any:
    """Refuse a decision scope naming a section this plan does not declare.

    A scoped decision is a wait on the sections it names, so a section that
    does not exist is a wait that can never be satisfied — the decision would
    read as a frozen anchor while holding nothing. The refusal names the
    offending section and the plan's own declared identities, so a typo or a
    later rename is answered with the set it should have named. The declared
    set and the refusal codes come from the schema module, so the write
    boundary and the roadmap reader judge one scope by one rule.
    """
    from reckon._schema import decision_section_refusals, declared_section_identities

    value = sections
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    declared = declared_section_identities(working)
    refusals = decision_section_refusals({key: value}, declared)
    if refusals:
        declared_list = ", ".join(sorted(declared)) or "(none)"
        raise OpError(
            f"decision {key!r}: {refusals[0]['message']} — "
            f"declared sections: {declared_list}"
        )
    return value


def _apply_accept(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    """Accept a decision's stored recommendation as its choice, in one action.

    A recommendation is a proposal, so the choice stays empty until someone
    accepts it; this op is that acceptance. An absent recommendation is
    refused rather than locked empty, and a gated decision is held to the same
    transition verdict a direct lock is.
    """
    if is_index:
        raise OpError("accept op is plan-only")
    key = op.get("key")
    if not key:
        raise OpError("accept op requires a 'key'")
    decisions = working.setdefault("decisions", {})
    if not isinstance(decisions, dict):
        raise OpError("plan has no decisions map")
    existing = decisions.get(key)
    if not isinstance(existing, dict):
        raise OpError(f"decision {key!r} does not exist")
    recommendation = str(existing.get("recommended") or "").strip()
    if not recommendation:
        raise OpError(f"decision {key!r} carries no recommendation to accept")
    _require_transition_verdict(working, "decision-lockable", decision=key)
    decisions[key] = {
        **existing,
        "choice": recommendation,
        "when": _utc_ts(),
        "by": op.get("by", ""),
    }


def _apply_withdraw(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    """Withdraw an unlocked decision, keeping its reason and date in the plan.

    A withdrawal takes a decision out of the wait without pretending anyone
    chose: the entry stays in the plan's record with its reason in
    ``rationale`` and the date in ``when``, which are the fields the plan
    reader renders and the roadmap already reads as holding no section. No
    choice is recorded, so nothing reads a withdrawal as a decision that was
    made.

    A locked decision carries someone's answer, so withdrawing it is refused
    naming the decision rather than silently discarding that answer, and a
    withdrawal that states no reason is refused the way a descope without one
    is: a record that says only "withdrawn" leaves the next reader unable to
    tell why the block went.
    """
    if is_index:
        raise OpError("withdraw op is plan-only")
    key = op.get("key")
    if not key:
        raise OpError("withdraw op requires a 'key'")
    reason = str(op.get("reason") or "").strip()
    if not reason:
        raise OpError(
            f"withdrawing decision {key!r} requires a 'reason' saying why it goes"
        )
    decisions = working.setdefault("decisions", {})
    if not isinstance(decisions, dict):
        raise OpError("plan has no decisions map")
    existing = decisions.get(key)
    if not isinstance(existing, dict):
        raise OpError(f"decision {key!r} does not exist")
    if str(existing.get("choice") or "").strip():
        raise OpError(
            f"decision {key!r} is locked and cannot be withdrawn; only an "
            "unlocked decision can be withdrawn"
        )
    decisions[key] = {
        **existing,
        "choice": "",
        "rationale": reason,
        "when": _utc_ts(),
        "by": op.get("by", ""),
        # A withdrawn decision governs nothing, and a recommendation left on it
        # would let an ``accept`` op read the withdrawal back as a choice.
        "sections": [],
        "recommended": "",
        "recommended_by": "",
    }


def _apply_gate(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    """Declare one evidence gate with a stable identity."""
    if is_index:
        raise OpError("gate op is plan-only")
    ident = str(op.get("id", "")).strip()
    measure = str(op.get("measure", "")).strip()
    if not ident:
        raise OpError("gate op requires an 'id'")
    if not measure:
        raise OpError(f"gate {ident!r} requires a non-empty 'measure'")
    gates = working.setdefault("gates", [])
    if not isinstance(gates, list):
        raise OpError("plan has no gates list")
    hit = _find_by_id(gates, ident)
    if hit is not None:
        raise OpError(
            f"gate {ident!r} already exists",
            existing_item=_describe_entry(hit[1]),
        )
    gated_sections = op.get("gated_sections", [])
    if not isinstance(gated_sections, list) or not all(
        isinstance(section, str) for section in gated_sections
    ):
        raise OpError("gate op 'gated_sections' must be a list of strings")
    declared = {
        "id": ident,
        "section": str(op.get("section", "")),
        "gated_sections": gated_sections,
        "status": str(op.get("status", "open")),
        "measure": measure,
        "required_evidence": str(op.get("required_evidence", "")),
        "verdict": "",
        "evidence": "",
        **{
            field: op[field]
            for field in ("transition", "gating_plan", "decision")
            if field in op
        },
    }
    from reckon._schema import Gate

    try:
        Gate.model_validate(declared).validate_for_write()
    except ValueError as exc:
        raise OpError(str(exc)) from exc
    gates.append(declared)


def _gate_requires_evidence(working: dict) -> bool:
    """Read the resolved evidence requirement for the owning project."""
    from reckon.flight import FlightConfigError, resolve

    project = str(working.get("project", "") or "")
    try:
        config = resolve(project=project or None).config
    except FlightConfigError as exc:
        raise OpError(f"cannot resolve gates.require_evidence: {exc}") from exc
    gates = config.get("gates") or {}
    return bool(gates.get("require_evidence", False))


def _apply_gate_verdict(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    """Close one declared gate with the verdict named by the op verb."""
    if is_index:
        raise OpError(f"{op.get('op')} op is plan-only")
    ident = str(op.get("id", "")).strip()
    if not ident:
        raise OpError(f"{op.get('op')} op requires an 'id'")
    gates = working.get("gates", [])
    if not isinstance(gates, list):
        raise OpError("plan has no gates list")
    hit = _find_by_id(gates, ident)
    if hit is None:
        raise OpError(f"gate {ident!r} not found")
    idx, gate = hit
    evidence = str(op.get("evidence", "")).strip()
    verdict = "passed" if op.get("op") == "pass" else "failed"
    if verdict == "passed" and _gate_requires_evidence(working) and not evidence:
        raise OpError(
            f"gate {ident!r} cannot pass without evidence while "
            "gates.require_evidence is enabled"
        )
    gates[idx] = {
        **gate,
        "status": "closed",
        "verdict": verdict,
        "evidence": evidence,
    }


def _apply_retire_prose(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    """Validate an ephemeral exact-preimage retirement directive."""

    if is_index or str(working.get("type", "plan") or "plan") != "plan":
        raise OpError("retire_prose op is plan-only")
    preimage = op.get("preimage")
    if not isinstance(preimage, str) or not preimage:
        raise OpError("retire_prose op requires a non-empty string 'preimage'")


def _require_authored_section_fields(section: dict) -> None:
    """Refuse an authored h2 request whose id, title or body is unusable."""
    section_id = section.get("id")
    title = section.get("title")
    body = section.get("body")
    if not isinstance(section_id, str) or not is_section_identity(section_id):
        raise OpError("insert_section op requires a safe section identity in 'id'")
    if not isinstance(title, str) or not title.strip():
        raise OpError("insert_section op requires a non-empty string 'title'")
    if not isinstance(body, str):
        raise OpError("insert_section op requires a string 'body'")


def _queue_authored_section(working: dict, section: dict) -> None:
    """Queue one validated authored h2 block for the atomic HTML write."""
    _require_authored_section_fields(section)
    _queue_write_effect(
        "section_insertions",
        working,
        {
            "id": section["id"],
            "title": section["title"].strip(),
            "body": section["body"],
        },
    )


def _apply_insert_section(
    working: dict, op: dict, is_index: bool, warnings: list[str]
) -> None:
    """Insert one authored h2 block carrying its typed section record."""
    if is_index or str(working.get("type", "plan") or "plan") != "plan":
        raise OpError("insert_section op is plan-only")
    _require_authored_section_fields(op)
    record = _new_section_record(
        working, {key: value for key, value in op.items() if key != "op"}
    )
    _queue_authored_section(working, op)
    sections = working.setdefault("sections", [])
    first_record = not sections
    sections.append(record)
    working.setdefault("section_declarations", {})[record["id"]] = record["status"]
    if first_record:
        warnings.append(_FIRST_SECTION_RECORD_WARNING)


def _apply_move(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    if not is_index:
        raise OpError("move op is index-only")
    if op.get("target") != "sprint_item":
        raise OpError("move target must be 'sprint_item'")
    slug = op.get("slug")
    frm = op.get("from")
    to = op.get("to")
    if not (slug and frm and to):
        raise OpError("move op requires slug, from, and to")
    sprints = working.get("sprints", [])
    fhit = _find_by_id(sprints, frm)
    thit = _find_by_id(sprints, to)
    if fhit is None:
        raise OpError(f"from sprint {frm!r} not found")
    if thit is None:
        raise OpError(f"to sprint {to!r} not found")
    fi, fs = fhit
    ti, ts = thit
    from_items = list(fs.get("items", []))
    moved = None
    new_from: list = []
    for it in from_items:
        if sprint_item_slug(it) == slug:
            moved = it
        else:
            new_from.append(it)
    if moved is None:
        raise OpError(f"{slug!r} not found in sprint {frm}")
    to_items = list(ts.get("items", []))
    if slug in {sprint_item_slug(x) for x in to_items}:
        raise OpError(f"{slug!r} already in sprint {to}")
    to_items.append(moved)
    sprints[fi] = {**fs, "items": new_from}
    sprints[ti] = {**ts, "items": to_items}


def _apply_close(working: dict, op: dict, is_index: bool, warnings: list[str]) -> None:
    """Set a terminal status and resolve every open followup in one write.

    The single op that closes a plan: it sets the close's status, resolves every
    open followup with the close's outcome, and then runs every guard the
    terminal transition fires, reporting them together so one refusal names
    everything still outstanding rather than only the first.

    The close itself supplies the chain-closing continuation: its outcome is the
    record that ends the plan's work, so no placeholder followup is appended.
    """
    if is_index:
        raise OpError("close op is plan-only")
    status = str(op.get("status") or "").strip().lower()
    outcome = str(op.get("outcome") or "").strip()
    by = str(op.get("by") or "").strip()
    problems: list[str] = []
    if status not in TERMINAL_STATUSES:
        problems.append(
            "close requires a terminal status (one of "
            f"{', '.join(sorted(TERMINAL_STATUSES))}); got {op.get('status')!r}"
        )
    if not outcome:
        problems.append("close op requires a non-empty 'outcome'")
    if not by:
        problems.append("close op requires a 'by'")
    if problems:
        raise OpError(_missing_fields_refusal(problems))
    previous_status = str(working.get("status") or "").strip().lower()

    working["status"] = status
    if op.get("superseded_by"):
        working["superseded_by"] = op["superseded_by"]
    for followup in working.get("followups") or []:
        if isinstance(followup, dict) and _entry_is_open(followup):
            followup.update(
                {
                    "outcome": outcome,
                    "resolved_at": _utc_ts(),
                    "resolved_by": by,
                    "status": "resolved",
                }
            )

    failures = validate_landing_patch(
        working,
        {"status": status, "followups": working.get("followups")},
        _plan_html_text(working),
        report_all=True,
        closing_outcome=outcome,
        before_status=previous_status,
    )
    if failures:
        raise OpError("close refused: " + "; ".join(failures))


_OP_DISPATCH = {
    "set": _apply_set,
    "close": _apply_close,
    "append": _apply_append,
    "resolve": _apply_resolve,
    "lock": _apply_lock,
    "accept": _apply_accept,
    "withdraw": _apply_withdraw,
    "gate": _apply_gate,
    "pass": _apply_gate_verdict,
    "fail": _apply_gate_verdict,
    "retire_prose": _apply_retire_prose,
    "insert_section": _apply_insert_section,
    "append_evidence": _apply_append_evidence,
    "move": _apply_move,
}

# A plan reaching one of these has landed, so its writeback owes an answer about
# what comes next.
_LANDED_STATUSES = frozenset({"shipped", "done"})

# How a followup outcome says the chain deliberately ends here. Recognised in
# text because that is the form the skills already write.
_CHAIN_CLOSED_MARKERS = ("no followup", "no follow-up", "no-followup")


def _chain_closed(text: Any) -> bool:
    """Whether an outcome explicitly records that the chain ends here."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _CHAIN_CLOSED_MARKERS)


CONTINUATION_REQUIRED = (
    "plan landing leaves no continuation: append a followup whose prompt is "
    "the next '/reckon-build <slug> [§N]' invocation, or resolve with an "
    "outcome recording that the chain closes (e.g. 'done — no followup')"
)

# A close resolves every open followup itself, so an appended followup can
# never carry its continuation; the close's own outcome has to.
CLOSE_CONTINUATION_REQUIRED = (
    "plan close leaves no continuation: close resolves every open followup, so "
    "its outcome carries what comes next — name the next "
    "'/reckon-build <other-slug> [§N]' invocation when the work continues in "
    "another plan, or record that the chain ends (e.g. 'done — no followup')"
)

_BUILD_INVOCATION = re.compile(
    r"/reckon-build\s+(?:[A-Za-z0-9_.-]+:)?([A-Za-z0-9_.-]+)"
)


def _names_next_plan(text: Any, own_slug: str) -> bool:
    """Whether an outcome names a build invocation of a plan other than this one.

    A closing plan whose work continues elsewhere records that continuation in
    its outcome; naming its own slug would point back at the plan being closed.
    """
    return any(slug != own_slug for slug in _BUILD_INVOCATION.findall(str(text or "")))


def _refuse_hiding_followup(
    plan: dict[str, Any], followup: dict[str, Any], *, project: str = ""
) -> None:
    """Refuse one open followup whose invocation hides work on its own plan.

    One definition for the ops writer, the append tool and the HTTP patch
    writer, so the three cannot disagree about what a followup does not name:
    work the roadmap can dispatch on this plan.
    """
    from reckon.followup_pointers import classify_followup

    verdict = classify_followup(
        plan,
        followup,
        project=project,
        declarations=plan.get("section_declarations"),
    )
    if not verdict.hides_work:
        return
    ident = str(followup.get("id") or "")
    raise OpError(
        f"followup {ident!r} hides work ({verdict.reason}): its invocation "
        "names no work the roadmap can dispatch — add the work as a section "
        "of this plan, or create a new plan when this one is complete and "
        "point the followup at it; a step that needs authority is recorded "
        "as an open decision instead"
    )


def _followup_is_open(followup: dict[str, Any]) -> bool:
    """Whether a followup is still carrying the chain.

    Mirrors how the schema derives the field: a resolved timestamp means
    resolved whatever the literal status says, and an absent status on an
    unresolved followup means open. Deriving it here too keeps the rule correct
    on a raw dict that has not been through the model.
    """
    return _entry_is_open(followup)


def _plan_is_in_progress(state: dict[str, Any]) -> bool:
    """Whether lifecycle state already names ongoing work."""
    status = str(state.get("status", "draft") or "draft").strip().lower()
    try:
        implementation = float(state.get("impl", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return status not in TERMINAL_STATUSES and implementation < 1.0


def _deferred_sections(state: dict[str, Any]) -> set[str]:
    """The section identities a plan declares deferred.

    A deferred section is declared work nobody on this plan can do: it waits on
    someone else, and the wait is recorded on a decision or a gate.
    """
    from reckon._plan_html import SECTION_DECLARATION_DEFERRED

    declarations = state.get("section_declarations") or {}
    return {
        str(section)
        for section, classification in declarations.items()
        if str(classification or "").strip() == SECTION_DECLARATION_DEFERRED
    }


def _named_sections(record: dict[str, Any]) -> set[str]:
    """The section identities a decision or gate names, ignoring empty ones."""
    candidates = [
        record.get("section"),
        *(record.get("gated_sections") or []),
        *(record.get("sections") or []),
    ]
    return {
        str(candidate).strip()
        for candidate in candidates
        if str(candidate or "").strip()
    }


def _deferred_section_is_held(state: dict[str, Any]) -> bool:
    """Whether a deferred section waits on an open decision or an open gate.

    A section deferred under a decision or gate that has not concluded is
    already visibly waiting: the record says what the section waits on and who
    must act. That record is the plan's continuation, so no followup is
    appended to repeat it.

    A decision is open until it records a choice, which is the attribute the
    lock op writes and the roadmap reads a decision's readiness from. A gate is
    open until it records a verdict; the pass and fail ops set the verdict and
    the closed status together.
    """
    deferred = _deferred_sections(state)
    if not deferred:
        return False
    decisions = state.get("decisions") or {}
    records = decisions.values() if isinstance(decisions, dict) else decisions
    for decision in records:
        if not isinstance(decision, dict):
            continue
        if str(decision.get("choice") or decision.get("chosen") or "").strip():
            continue
        if _named_sections(decision) & deferred:
            return True
    for gate in state.get("gates") or []:
        if not isinstance(gate, dict):
            continue
        if str(gate.get("verdict") or "").strip().lower() in {"passed", "failed"}:
            continue
        if str(gate.get("status") or "").strip().lower() == "closed":
            continue
        if _named_sections(gate) & deferred:
            return True
    return False


def continuation_present(state: dict[str, Any]) -> bool:
    """Whether a plan's state names what comes next, or says nothing does.

    One definition shared by both write paths, so the ops writer and the HTTP
    patch writer cannot disagree about what a closed chain looks like.
    """
    if _plan_is_in_progress(state):
        return True
    followups = [f for f in (state.get("followups") or []) if isinstance(f, dict)]
    if any(_followup_is_open(f) for f in followups):
        return True
    if any(_chain_closed(f.get("outcome")) for f in followups):
        return True
    return _deferred_section_is_held(state)


def _followups_before_the_patch(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's stored followups, read before the patch is written.

    A patch carries the whole followups list, so telling an appended followup
    from one already in the plan needs the state that preceded the write.
    """
    project = str(state.get("project") or "")
    slug = str(state.get("slug") or "")
    if not project or not slug:
        return []
    try:
        data, _version = read_plan(project, slug)
    except (OSError, CorruptEnvelopeError, ValueError):
        return []
    return [f for f in (data.get("followups") or []) if isinstance(f, dict)]


def _refuse_appended_hiding_followups(
    state: dict[str, Any], patch: dict[str, Any]
) -> None:
    """Refuse the open followups a patch introduces that hide work."""
    if "followups" not in patch:
        return
    stored = {str(f.get("id") or "") for f in _followups_before_the_patch(state)}
    project = str(state.get("project") or "")
    for followup in state.get("followups") or []:
        if not isinstance(followup, dict):
            continue
        if str(followup.get("id") or "") in stored:
            continue
        if not _followup_is_open(followup):
            continue
        _refuse_hiding_followup(state, followup, project=project)


def _status_before_the_patch(state: dict[str, Any]) -> str:
    """The plan's stored status, read before the patch is written.

    The patch writer merges the patch into the state before calling its
    validators, so the status the state carries is the requested one and the
    transition cannot be read from it alone. The status that preceded the write
    survives only in the stored plan. When that cannot be read — no project or
    slug to resolve, a read error, or an empty record — the answer is the empty
    string, which is not a terminal status, so the section guard runs rather
    than being silently switched off. This fails closed exactly as the followup
    rule beside it does.
    """
    project = str(state.get("project") or "")
    slug = str(state.get("slug") or "")
    if not project or not slug:
        return ""
    try:
        stored, _version = read_plan(project, slug)
    except (OSError, CorruptEnvelopeError, ValueError):
        return ""
    return str(stored.get("status") or "").strip().lower()


def _require_every_section_ticked(
    state: dict[str, Any], html_text: str | None = None
) -> None:
    """Refuse a landing while any section is still declared open.

    A plan reaches ``shipped`` or ``done`` only when every section's
    declaration is ``done``. An ``implementable`` or ``deferred`` section leaves
    the plan open, so the refusal names the sections still open, in the order
    their declarations were written.

    An authored heading with no declaration is counted as open too, beside
    those: the declaration map alone cannot see it, and a heading nothing
    declares has no item to tick, so reading the map alone lets a plan land with
    a section nobody ever answered for. The headings come from the plan's HTML,
    which the write paths hold; without it the check stays the declaration-map
    one it was.
    """
    from reckon import _plan_html

    open_ids = list(_plan_html.open_sections(state))
    undeclared = _undeclared_headings(state, html_text)
    if not open_ids and not undeclared:
        return
    reasons = []
    if open_ids:
        reasons.append(f"{len(open_ids)} section(s) still open ({', '.join(open_ids)})")
    if undeclared:
        reasons.append(
            "authored heading(s) with no section_declarations entry "
            f"({', '.join(undeclared)}) count as open"
        )
    remedies = (
        "each open section needs a declaration ticked to 'done', or a descoped "
        "declaration naming one of two remedies: a reason alone "
        '({"status": "descoped", "reason": "<why>"}), or a reason with the '
        "successor section that now owns the work "
        '({"status": "descoped", "reason": "<why>", "moved_to": '
        '"<plan>#<section>"})'
    )
    raise OpError(
        "terminal status refused: "
        + "; ".join(reasons)
        + " — "
        + remedies
        + " before the plan can land"
    )


#: The instant the landing-account rule landed, 2026-11-15T10:05:58Z, held as
#: a datetime so no caller parses it. A section whose earliest recorded
#: activity predates it was already done when the rule arrived and owes no
#: account; a section recorded at or after it is refused while it holds none,
#: and one with no recorded activity at all predates the record and is exempt
#: for the same reason. A fixed instant and not the clock, so the verdict reads
#: the same on every later day and a fixture's expectation cannot expire.
LANDING_ACCOUNT_ENFORCED_FROM = datetime(2026, 11, 15, 10, 5, 58, tzinfo=UTC)


def _require_every_landed_section_answered(
    state: dict[str, Any], html_text: str | None = None
) -> None:
    """Refuse closure while a landed section holds no account of its landing.

    A section declared ``done`` is one a node landed, and the landing line is
    the only prose account of that node. Two things supply it: a landing comment
    on the section, or a committed run record naming the section. A done section
    with neither closes the plan with nothing on record about the work.

    Only a section that states a done-when is in the rule. A section giving the
    plan's reasons states no measure, so no node could have landed it and it
    owes no account.

    The rule applies to a section marked done after it landed. A section
    already done when the rule landed is exempt, and the exemption is read from
    the earliest activity the section carries — its first comment, or the
    completion time of the earliest run whose record names it — compared against
    :data:`LANDING_ACCOUNT_ENFORCED_FROM`, one fixed instant. The earliest and
    not the newest, because a section already done stays exempt however its plan
    is edited, and a comment appended afterwards is not evidence that the work
    came later. A section the store records nothing about predates the record
    and is exempt for the same reason. Neither side of that comparison consults
    the clock, so a plan edited today does not change what
    the rule owed yesterday.

    The rule reads the plan's run records once per close, through the same
    section reading the closure overview renders, rather than walking the
    ledger once per unanswered section: every section is answered from one
    population, so two sections cannot be judged against two reads that
    disagree. A plan state that names no project or slug cannot be read at all
    and is refused naming what is missing, rather than being treated as a plan
    with no run record.

    The rule needs the plan's document to read that prose, and a caller without
    one gets no check rather than a refusal: the document is what distinguishes
    a section that owes an account from one that does not, and refusing every
    done section in its absence would refuse exactly the sections the rule
    carves out. The declaration-map shape beside this check degrades the same
    way, for the same reason.
    """
    from reckon import _plan_html

    declarations = state.get("section_declarations") or {}
    landed = [
        str(identity)
        for identity, classification in declarations.items()
        if str(classification or "").strip() == _plan_html.SECTION_DECLARATION_DONE
    ]
    if not landed:
        return
    if html_text is None:
        html_text = _plan_html_text(state)
    if not html_text:
        return
    prose = _section_prose_by_identity(html_text)
    # A landing comment settles a section without touching the ledger, so the
    # run records are read only for the sections that still owe an account.
    owing = [
        section
        for section in landed
        if _states_a_done_when(prose, section)
        and _plan_html._closing_comment(state, section) is None
    ]
    if not owing:
        return
    records = _plan_run_records(state)
    readings = _read_plan_landings(state, html_text, records)
    unanswered: list[str] = []
    for section in owing:
        matched = _landings_for_section(readings, section)
        if any(landing.landed for landing in matched):
            continue
        if _landed_before_the_rule(state, section, matched):
            continue
        unanswered.append(section)
    if not unanswered:
        return
    raise OpError(
        "terminal status refused: "
        f"{len(unanswered)} landed section(s) with no account of their landing "
        f"({', '.join(unanswered)}) — each section declared done that states a "
        "done-when needs a landing comment naming it, or a committed run record "
        "for it, before the plan can close"
    )


def _section_prose_by_identity(html_text: str) -> dict[str, str]:
    """Each authored section's prose, joined in document order, keyed by identity."""
    from reckon import _plan_html

    collected: dict[str, list[str]] = {}
    for identity, prose in _plan_html.section_prose(html_text):
        collected.setdefault(str(identity), []).append(prose or "")
    return {identity: " ".join(parts) for identity, parts in collected.items()}


def _states_a_done_when(prose: dict[str, str], section: str) -> bool:
    """Whether one authored section's prose carries a done-when.

    The locator is the review module's, so a section counts as stating a measure
    here exactly when the review judge reads one there; a second regex over the
    same prose is how the two would come to disagree about which sections hold a
    measure. Imported here rather than at module scope because the review module
    reads this one.
    """
    from reckon._plan_html import section_id_candidates
    from reckon.crew.plan_review import _done_when_paragraph

    text = " ".join(
        prose.get(candidate, "") for candidate in sorted(section_id_candidates(section))
    )
    return _done_when_paragraph(text) is not None


def _plan_run_records(state: dict[str, Any]) -> list[Mapping[str, Any]]:
    """The plan's committed run records, read once for one close.

    The guard reads the ledger once per close rather than once per unanswered
    section: the records are the same population for every section, so a
    per-section read re-walks the store to answer a question the first read
    already answered.

    The read needs the plan's identity. A state that names no project or no
    slug cannot be checked at all, and saying so is the difference between a
    refusal a reader can repair and the silent verdict that such a plan holds
    no run record.
    """
    from reckon import ledger

    project = str(state.get("project") or "").strip()
    slug = str(state.get("slug") or "").strip()
    if not (project and slug):
        missing = "project" if not project else "slug"
        named = "no project and no slug" if not project and not slug else f"no {missing}"
        raise OpError(
            "terminal status refused: cannot read the run ledger to check a "
            f"landed section's account — this plan state names {named}, so the "
            "sections that landed cannot be told from those that did not"
        )
    try:
        return list(ledger.runs(project, plan=slug))
    except ledger.LedgerError as exc:
        raise OpError(
            f"cannot read the run ledger for project {project!r}, plan {slug!r}: "
            f"{exc}"
        ) from exc


def _read_plan_landings(
    state: dict[str, Any],
    html_text: str,
    records: Sequence[Mapping[str, Any]],
) -> list[Any]:
    """What each section landed, read through the closure overview's reader.

    The sprint page and the closing plan's overview both state a section's
    landing, so the close guard asks the same reader they do rather than
    deciding from a second population of records.

    ``root`` is left unset: the guard asks whether a section landed, and no
    figure address or stored review bears on that answer, so the read opens no
    directory it does not need.
    """
    from reckon.evidence import read_section_landings

    return read_section_landings(
        state, html_text, records, str(state.get("project") or "").strip()
    )


def _landings_for_section(readings: Sequence[Any], section: str) -> list[Any]:
    """The readings whose section id names the same section as ``section``."""
    from reckon._plan_html import section_id_candidates

    wanted = section_id_candidates(section)
    return [
        reading
        for reading in readings
        if section_id_candidates(str(getattr(reading, "section", "") or "")) & wanted
    ]


def _landed_before_the_rule(
    state: dict[str, Any], section: str, readings: Sequence[Any]
) -> bool:
    """Whether a section was already done when the landing rule landed.

    Read from the earliest activity the store records for the section and one
    fixed instant, so the verdict neither expires with the calendar nor depends
    on what the plan's prose says today, and a comment appended to a section
    since it was landed cannot take its exemption away. A section the store
    records nothing about predates the record and is exempt; one whose record
    begins at or after the instant is not.

    ``readings`` are the section's landing readings, so the run records are the
    ones the close already read rather than a second ledger walk.
    """
    recorded = _section_first_recorded_at(state, section, readings)
    if recorded is None:
        return True
    return recorded < LANDING_ACCOUNT_ENFORCED_FROM


def _section_first_recorded_at(
    state: dict[str, Any], section: str, readings: Sequence[Any] = ()
) -> datetime | None:
    """The earliest moment the store records anything about one section, or None.

    Two stores carry a per-section time: the plan's comment log and the run
    ledger's completion times. Their earliest stamp is the moment the section
    enters the store's record, and that is what the rule compares against its
    one fixed instant. The earliest and not the newest, because the rule exempts
    a section already done when it landed and that section stays exempt however
    its plan is edited: a comment appended afterwards says the section was
    discussed later, not that it was done later. A section both stores are
    silent about yields None, and a record whose stamp cannot be read
    contributes nothing — an unreadable stamp is not evidence either way.
    """
    from reckon._plan_html import section_id_candidates
    from reckon._timestamps import parse_utc

    wanted = section_id_candidates(section)
    stamps: list[datetime | None] = [
        parse_utc((record or {}).get("when"))
        for identity, records in (state.get("comments") or {}).items()
        if section_id_candidates(str(identity)) & wanted
        for record in records or []
    ]
    stamps.extend(
        parse_utc(record.get("completed_at"))
        for reading in readings
        for record in getattr(reading, "runs", ()) or ()
    )
    readable = [stamp for stamp in stamps if stamp is not None]
    return min(readable) if readable else None


def _plan_html_text(state: dict[str, Any]) -> str | None:
    """The plan's own HTML as it stands on disk, or None if it is not one.

    A caller holding the document passes it, which is the accurate reading on
    every write path. One that holds only the state dict — the op batch before
    the state is written back — reads the file the ops were applied to, whose
    headings are the headings the write produces: an inserted section carries
    its declaration in the same op.
    """
    if str(state.get("type", "plan") or "plan") != "plan":
        return None
    project = str(state.get("project") or "")
    slug = str(state.get("slug") or "")
    if not project or not slug:
        return None
    recent = _RECENT_PLAN_HTML.get()
    if recent is not None and recent[0] == (project, slug):
        return recent[1]
    try:
        html_file = _resolve_html_file(project, slug)
        if html_file is None or not html_file.is_file():
            return None
        return html_file.read_text(encoding="utf-8")
    except OSError:
        return None


def _undeclared_headings(state: dict[str, Any], html_text: str | None) -> list[str]:
    """Authored section headings of the plan that carry no declaration."""
    from reckon import _plan_html

    if html_text is None:
        html_text = _plan_html_text(state)
    if not html_text:
        return []
    declared = {str(key) for key in (state.get("section_declarations") or {})}
    return sorted(
        str(identity)
        for identity, _ in _plan_html.authored_section_headings(html_text)
        if str(identity) not in declared
    )


def validate_landing_patch(
    state: dict[str, Any],
    patch: dict[str, Any],
    html_text: str | None = None,
    *,
    report_all: bool = False,
    closing_outcome: str | None = None,
    before_status: str | None = None,
) -> list[str]:
    """Validate a write that lands a plan; own every guard the transition fires.

    Deliberately keyed to the *write* rather than to the resulting state. A
    state-level invariant would retroactively lock every plan already recorded
    as shipped without a followup — measured at 155 of 202 across the mounted
    projects — so history stays editable and only a new landing owes an answer.

    ``html_text`` is the plan's HTML as it stands when the patch is applied, so
    the section check can see an authored heading nothing declares; a caller
    without the document still gets the declaration-map check.

    This is the one guard list for a terminal transition: the guards below are
    the appended hiding followup, the section-ticked check, the landed-section
    account, the pending transition gate, the terminal evidence record and the
    continuation. Both writers route through it, so a guard added here reaches
    the merge-patch writer and the op writer alike.

    With ``report_all`` the guards are collected rather than raised at the
    first, and the failures come back as a list — the close op's mode, so one
    refused close names everything still outstanding instead of only the
    first. Otherwise the first failure raises and the list is empty.
    """
    failures: list[str] = []

    def guard(check, *args) -> None:
        if not report_all:
            check(*args)
            return
        try:
            check(*args)
        except OpError as exc:
            failures.append(str(exc))

    if str(state.get("type", "plan") or "plan") != "plan":
        return failures
    guard(_refuse_appended_hiding_followups, state, patch)
    requested_status = str(patch.get("status", "")).lower()
    prior_status = (
        before_status if before_status is not None else _status_before_the_patch(state)
    )
    if requested_status in _LANDED_STATUSES and prior_status not in TERMINAL_STATUSES:
        guard(_require_every_section_ticked, state, html_text)
    if requested_status in TERMINAL_STATUSES:
        if prior_status not in TERMINAL_STATUSES:
            guard(_require_every_landed_section_answered, state, html_text)
        guard(_require_transition_verdict, state, "plan-terminal")
        project = str(state.get("project") or "")
        slug = str(state.get("slug") or "")
        if project and slug:
            guard(
                _require_terminal_evidence,
                project,
                slug,
                requested_status,
                None,
                _pending_evidence_plans(state),
            )
    own_slug = str(state.get("slug") or "")
    if (
        requested_status in _LANDED_STATUSES
        and not continuation_present(state)
        and not (
            closing_outcome
            and (
                _chain_closed(closing_outcome)
                or _names_next_plan(closing_outcome, own_slug)
            )
        )
    ):
        failures.append(
            CONTINUATION_REQUIRED
            if closing_outcome is None
            else CLOSE_CONTINUATION_REQUIRED
        )
    if failures and not report_all:
        raise OpError(failures[0])
    return failures


def _require_terminal_evidence(
    project: str,
    slug: str,
    status: str,
    root: str | Path | None = None,
    pending_plans: Iterable[str] = (),
) -> None:
    """Refuse closure until a typed evidence resource claims the plan.

    ``pending_plans`` names the plans this batch's own queued evidence appends
    will reach. They are not on disk yet, and a close batched behind them must
    still see them, so appending the evidence and closing the plan is one write.
    """
    from reckon import ledger

    if slug in pending_plans:
        return
    if ledger.evidence_records_for_plan(project, slug, root):
        return
    expected = f"docs/evidence/archive/{slug}-landed.html"
    raise OpError(
        f"terminal status {status!r} refused for plan {slug!r}: missing "
        f"evidence record {expected}; add "
        f'<meta name="plan-evidence-for" content="{slug}">'
    )


def _require_transition_verdict(
    state: dict[str, Any], transition: str, *, decision: str | None = None
) -> None:
    """Refuse a gated transition while its outcome remains unrecorded."""
    from reckon._schema import pending_transition_gates

    for gate in pending_transition_gates(state.get("gates") or [], transition):
        if decision is not None and gate.get("decision") != decision:
            continue
        raise OpError(
            f"gate {gate.get('id')!r} awaiting verdict from "
            f"{gate.get('gating_plan')!r}: {transition} refused"
        )


def _validate_decision_transitions(working: dict, previous: dict) -> None:
    """Apply the same decision gate to locks and direct state replacements."""
    decisions = working.get("decisions") or {}
    before = previous.get("decisions") or {}
    for key, decision in decisions.items():
        choice = decision.get("choice")
        if choice and choice != (before.get(key) or {}).get("choice"):
            _require_transition_verdict(working, "decision-lockable", decision=key)


def _validate_continuation(working: dict, ops: list[dict]) -> None:
    """Refuse a plan landing that names neither a next step nor an end.

    A batch resolving a followup or setting a terminal status must preserve an
    open continuation or explicitly record that the chain closes. Otherwise a
    landing would discard the next action without leaving a durable outcome.
    """
    resolved = [
        op
        for op in ops
        if op.get("op") == "resolve" and op.get("target") == "followups"
    ]
    landed = any(
        op.get("op") == "set"
        and op.get("path") == "status"
        and str(op.get("value", "")).lower() in _LANDED_STATUSES
        for op in ops
    )
    if not resolved and not landed:
        return
    if continuation_present(working):
        return
    if any(_chain_closed(op.get("outcome")) for op in resolved):
        return
    raise OpError(CONTINUATION_REQUIRED)


def _apply_one_op(
    working: dict, op: Any, index: int, is_index: bool, warnings: list[str]
) -> None:
    """Dispatch one op, tagging any refusal with the index that produced it.

    The index rides on the raised :class:`OpError` so a caller can name which
    op of a batch was refused without re-deriving the position from the message.
    """
    if not isinstance(op, dict):
        raise OpError(f"op #{index} is not an object")
    verb = op.get("op")
    handler = _OP_DISPATCH.get(verb)
    if handler is None:
        raise OpError(f"op #{index}: unknown verb {verb!r}")
    try:
        handler(working, op, is_index, warnings)
    except OpError as exc:
        if getattr(exc, "op_index", None) is None:
            exc.op_index = index
        raise


def collect_refused_ops(
    working: dict, ops: list[dict], is_index: bool, html_text: str | None = None
) -> list[dict[str, Any]]:
    """Every op in ``ops`` the store would refuse, each with its index and reason.

    Applies the ops one at a time against a rolling copy so one bad op does not
    hide the rest: a refused op is recorded and skipped, and the ops around it
    still apply, so a caller learns each refusal in one answer rather than one
    per round trip. Only the per-op handlers run — the whole-batch guards in
    :func:`apply_ops` judge the batch, not one op, and are not consulted here.
    """
    from copy import deepcopy

    if not isinstance(ops, list):
        return [{"index": None, "reason": "ops must be a list"}]
    refusals: list[dict[str, Any]] = []
    trial = deepcopy(working)
    _begin_write_effects(trial)
    for n, op in enumerate(ops):
        snapshot = deepcopy(trial)
        try:
            _apply_one_op(trial, op, n, is_index, [])
        except OpError as exc:
            refusals.append({"index": n, "reason": str(exc)})
            trial = snapshot
    return refusals


def apply_ops(
    working: dict, ops: list[dict], is_index: bool, html_text: str | None = None
) -> list[str]:
    """Apply ``ops`` IN ORDER to the working DICT in place.

    ``working`` is the read_state dict (plan) or the index ``data`` sub-object.
    Returns accumulated non-fatal warnings (e.g. double-active-sprint).
    Raises :class:`OpError` on any structurally invalid op — the caller then
    rejects WITHOUT writing. Pure: never touches disk or version fields.

    ``html_text`` is the plan's HTML as it stands, read only by the terminal
    check so the section check can see an authored heading nothing declares.
    """
    if not isinstance(ops, list):
        raise OpError("ops must be a list")
    from copy import deepcopy

    previous_decisions = deepcopy(working.get("decisions") or {})
    previous_status = str(working.get("status") or "").strip().lower()
    warnings: list[str] = []
    _begin_write_effects(working)
    for n, op in enumerate(ops):
        _apply_one_op(working, op, n, is_index, warnings)
    if not is_index and str(working.get("type", "plan") or "plan") == "plan":
        landing = any(
            op.get("op") == "set"
            and op.get("path") == "status"
            and str(op.get("value") or "").strip().lower() in _LANDED_STATUSES
            for op in ops
        )
        # An already-terminal plan is not re-judged: the guard keys on the
        # transition into a terminal status, not on a terminal status itself.
        if landing and previous_status not in TERMINAL_STATUSES:
            _require_every_section_ticked(working, html_text)
        if any(
            op.get("op") == "set"
            and op.get("path") == "status"
            and str(op.get("value") or "").strip().lower() in TERMINAL_STATUSES
            for op in ops
        ):
            _require_transition_verdict(working, "plan-terminal")
        _validate_decision_transitions(working, {"decisions": previous_decisions})
        _validate_continuation(working, ops)
        _require_descope_reasons(working)
    return warnings


# ── New-plan HTML template (create=True) ────────────────────────────────────


def new_plan_html(project: str, slug: str, title: str | None = None) -> str:
    """Return a minimal, schema-valid plan HTML head for a brand-new plan.

    Carries docs-project + plan-slug metas, a <title>, reckon-type=plan, the two
    shared CSS links, and empty decisions/followups sections so a freshly created
    plan validates and round-trips. edit_plan applies ops on top of this.
    """
    t = title or slug
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
        f'<meta name="docs-project" content="{project}">\n'
        f'<meta name="plan-slug" content="{slug}">\n'
        '<meta name="reckon-type" content="plan">\n'
        f"<title>{t}</title>\n"
        '<link rel="stylesheet" href="/_shared/foundation.css">\n'
        '<link rel="stylesheet" href="/_shared/dashboard.css">\n'
        "</head>\n"
        '<body>\n<main class="plan-doc">\n'
        '<section data-reckon="decisions" id="decisions" class="r-decisions">'
        '\n<h2><span class="sec">§</span> Decisions</h2>\n</section>\n'
        '<section data-reckon="followups" id="followups" class="r-followups">'
        '\n<h2><span class="sec">§</span> Followups</h2>\n</section>\n'
        "</main>\n</body>\n</html>\n"
    )
