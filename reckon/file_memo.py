"""Memoise per-file parses against the file's stat identity.

Discovery reads the same plan files many times per request and again on every
request, and each open costs milliseconds on a shared filesystem. A parse is a
pure function of the file's bytes, so its result is kept until the file's
device, inode, size, mtime or ctime moves — any write changes at least one.

Callers receive a deep copy, so mutating a returned value never poisons the
entry another request will read. A caller that reads many documents once and
will not change them opens a :func:`read_only_region`, which trades that copy
for a read-only view of the stored value: the copy is what a reader pays per
hand-out, and a caller that changes nothing gains nothing from it.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Self

_MAX_ENTRIES = 50_000

_Signature = tuple[int, int, int, int, int]
#: A stat signature, or a content digest when the caller opted into
#: ``by_content``. The two are never compared with each other: one entry's
#: identity kind follows from the kind its caller asked for.
_Identity = _Signature | str
#: Each file-backed entry also carries a cell ``[value, view]`` that every
#: read-only region shares, so the read-only view of one stored value is built
#: once rather than once per region: a reader that opens its own region around
#: one read would otherwise rebuild the whole document's view on every call.
_CACHE: OrderedDict[tuple[str, str, Hashable], tuple[Any, ...]] = OrderedDict()
_LOCK = threading.Lock()
# The bounded maps a caller holds state in. ``clear`` empties them with the
# memo, so a test asking for a cold read gets one.
_MAPS: list[Any] = []

# How one answer was produced, for a caller measuring what a pass paid for.
# ``cached`` is a value the memo already held, ``extended`` a derivation folded
# from the bytes a file gained, and ``recomputed`` a parse run again in full
# because the file it describes moved. A file parse has no incremental fold, so
# every file-backed kind answers ``cached`` or ``recomputed``; the stream
# reader in :mod:`reckon._backends` is the one kind that extends.
ANSWER_CACHED = "cached"
ANSWER_EXTENDED = "extended"
ANSWER_RECOMPUTED = "recomputed"

_ANSWERS = (ANSWER_CACHED, ANSWER_EXTENDED, ANSWER_RECOMPUTED)


class MemoCounts:
    """Per-kind counts of the answers one measured pass was served.

    A pass that must show whether it did work opens a :func:`counting` scope,
    and every file-backed :func:`memoized` answer served inside it, plus every
    stream observation recorded through :func:`record_memo`, is counted here
    under its kind. ``bytes_read`` is the bytes the answer had to read from disk
    to be produced — the file's size for a full parse, the grown prefix for an
    incremental extension, and nothing for a value the memo already held. A
    path that cannot be stat'ed reads no bytes at all, so it is not counted:
    the reading describes what a pass read from disk, and an answer composed
    from a file that is not there read nothing.

    Only the work asked for on the scope's own thread is counted. A derivation
    another thread runs while the pass is open is another pass's work, and a
    station that attributed it here would report a tick paying for its
    neighbours.
    """

    __slots__ = ("_kinds",)

    def __init__(self) -> None:
        self._kinds: dict[str, dict[str, int]] = {}

    def record(self, kind: str, outcome: str, bytes_read: int = 0) -> None:
        """Count one answer of ``kind``, produced by ``outcome``."""
        if outcome not in _ANSWERS:
            raise ValueError(f"not a memo outcome: {outcome!r}")
        entry = self._kinds.setdefault(
            kind,
            {
                ANSWER_CACHED: 0,
                ANSWER_EXTENDED: 0,
                ANSWER_RECOMPUTED: 0,
                "bytes_read": 0,
            },
        )
        entry[outcome] += 1
        if bytes_read > 0:
            entry["bytes_read"] += int(bytes_read)

    def summary(self) -> dict[str, dict[str, int]]:
        """A copy of every kind's counts, so a reader cannot change them."""
        return {kind: dict(counts) for kind, counts in self._kinds.items()}


# The scope a pass opened, so an answer is charged to the pass that asked for
# it rather than to whatever else the process happens to be doing. A ContextVar
# rather than a process global: a tick and a sweep pass measuring at the same
# time each count their own answers, and a thread that opens no scope records
# nothing.
_COUNTS: ContextVar[MemoCounts | None] = ContextVar("file_memo_counts", default=None)


@contextlib.contextmanager
def counting() -> Iterator[MemoCounts]:
    """Open a scope that counts every memo answer served inside it."""
    counts = MemoCounts()
    token = _COUNTS.set(counts)
    try:
        yield counts
    finally:
        _COUNTS.reset(token)


def record_memo(kind: str, outcome: str, bytes_read: int = 0) -> None:
    """Count one answer under ``kind`` when a measuring scope is open."""
    counts = _COUNTS.get()
    if counts is not None:
        counts.record(kind, outcome, bytes_read)


def file_bytes(path: Path | str) -> int:
    """The file's size, or zero when it cannot be stat'ed."""
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


# A read-only region in which a memoised value is shared rather than copied.
# Within the region each document is stat'ed once, decoded once, and handed to
# the caller as a read-only view of the parsed value: the region refuses any
# change to what it hands out, so a caller that would mutate a shared document
# is stopped at the change rather than silently corrupting the process-wide memo
# for every later reader. A caller that must mutate what it reads passes
# ``mutable=True`` and is handed a mutable copy at that hand-over. Outside a
# region the memo keeps returning the copy it always has.
_REGION: ContextVar[dict[tuple[str, str, Hashable], list[Any]] | None] = ContextVar(
    "file_memo_region", default=None
)


class _ReadOnlyDict(dict):
    """A parsed document handed out inside a region; a change to it raises.

    It carries the document's own items, so reads are unchanged —
    ``dict(value)``, ``json.dumps`` and equality all see the document — while
    every mutating method refuses, so a caller that would change a shared
    document is detected at the change rather than poisoning the memo for every
    later reader. Copying is the way to a mutable value: ``copy.copy`` returns a
    plain mapping and ``copy.deepcopy`` a plain, fully mutable document.
    """

    __slots__ = ()

    def __init__(self, source: Mapping[str, Any]) -> None:
        super().__init__({key: _read_only(value) for key, value in source.items()})

    def _refuse(self, *_arguments: Any, **_keywords: Any) -> None:
        raise TypeError("a document handed out inside a read-only region is read-only")

    __setitem__ = _refuse
    __delitem__ = _refuse
    __ior__ = _refuse
    clear = _refuse
    pop = _refuse
    popitem = _refuse
    setdefault = _refuse
    update = _refuse

    def __copy__(self) -> dict[str, Any]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> dict[str, Any]:
        return _plain_copy(self, memo)


class _ReadOnlyList(list):
    """A parsed document's list, handed out inside a region; a change raises.

    Copying yields a mutable value: ``copy.copy`` a plain list, ``mutating`` it
    leaves the view untouched, and ``copy.deepcopy`` a plain, fully mutable
    list.
    """

    __slots__ = ()

    def __init__(self, source: Iterable[Any]) -> None:
        super().__init__(_read_only(value) for value in source)

    def _refuse(self, *_arguments: Any, **_keywords: Any) -> None:
        raise TypeError("a document handed out inside a read-only region is read-only")

    __setitem__ = _refuse
    __delitem__ = _refuse
    __iadd__ = _refuse
    __imul__ = _refuse
    append = _refuse
    clear = _refuse
    extend = _refuse
    insert = _refuse
    pop = _refuse
    remove = _refuse
    reverse = _refuse
    sort = _refuse

    def __copy__(self) -> list[Any]:
        return list(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> list[Any]:
        return _plain_copy(self, memo)


class _ReadOnlyTuple(tuple):
    """A document's tuple, handed out inside a region; its containers refuse.

    A tuple is already immutable, so nothing here refuses a change to the tuple
    itself; it exists so the containers a tuple can hold — the members a tuple
    is otherwise a window onto — are wrapped. Copying yields a plain tuple.
    """

    __slots__ = ()

    def __new__(cls, source: Iterable[Any]) -> Self:
        return super().__new__(cls, (_read_only(value) for value in source))

    def __copy__(self) -> tuple[Any, ...]:
        return tuple(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> tuple[Any, ...]:
        return _plain_copy(self, memo)


class _ReadOnlySet(set):
    """A document's set, handed out inside a region; a change to it raises."""

    __slots__ = ()

    def __init__(self, source: Iterable[Any]) -> None:
        super().__init__(_read_only(value) for value in source)

    def _refuse(self, *_arguments: Any, **_keywords: Any) -> None:
        raise TypeError("a document handed out inside a read-only region is read-only")

    __iand__ = _refuse
    __ior__ = _refuse
    __isub__ = _refuse
    __ixor__ = _refuse
    add = _refuse
    clear = _refuse
    difference_update = _refuse
    discard = _refuse
    intersection_update = _refuse
    pop = _refuse
    remove = _refuse
    symmetric_difference_update = _refuse
    update = _refuse

    def __copy__(self) -> set[Any]:
        return set(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> set[Any]:
        return _plain_copy(self, memo)


def _read_only(value: Any) -> Any:
    """Return ``value`` as a read-only view, rebuilding each container once.

    A mapping is rebuilt as a :class:`_ReadOnlyDict`, a list as a
    :class:`_ReadOnlyList`, a tuple as a :class:`_ReadOnlyTuple` and a set as a
    :class:`_ReadOnlySet`, each carrying the value's own items so every read is
    unchanged; a frozenset, which cannot hold a mutable member, is rebuilt as a
    plain frozenset of read-only members, and anything else is returned as it
    is. The rebuild is the region's one added cost, and :func:`_handout` does it once
    per stored value, shared by every region, rather than once per hand-out.
    """

    if isinstance(value, (_ReadOnlyDict, _ReadOnlyList, _ReadOnlyTuple, _ReadOnlySet)):
        return value
    if isinstance(value, dict):
        return _ReadOnlyDict(value)
    if isinstance(value, list):
        return _ReadOnlyList(value)
    if isinstance(value, tuple):
        return _ReadOnlyTuple(value)
    if isinstance(value, set):
        return _ReadOnlySet(value)
    if isinstance(value, frozenset):
        return frozenset(_read_only(member) for member in value)
    return value


def _plain_copy(value: Any, memo: dict[int, Any] | None = None) -> Any:
    """A plain, fully mutable copy of a read-only view.

    Every wrapped container is rebuilt as its plain counterpart and every leaf
    kept as it is, so a caller that copies a document handed out inside a region
    gets back an ordinary value it may change; the view it copied from is
    untouched, and the memo behind it stays unchanged. ``memo`` carries the
    objects :func:`copy.deepcopy` already copied, so a view that names the same
    container twice is copied once.
    """

    seen = {} if memo is None else memo
    existing = seen.get(id(value))
    if existing is not None:
        return existing
    if isinstance(value, _ReadOnlyDict):
        copied: Any = {}
        seen[id(value)] = copied
        for key, leaf in value.items():
            copied[key] = _plain_copy(leaf, seen)
        return copied
    if isinstance(value, _ReadOnlyList):
        copied = []
        seen[id(value)] = copied
        copied.extend(_plain_copy(leaf, seen) for leaf in value)
        return copied
    if isinstance(value, _ReadOnlyTuple):
        copied = tuple(_plain_copy(leaf, seen) for leaf in value)
        seen[id(value)] = copied
        return copied
    if isinstance(value, _ReadOnlySet):
        copied = set()
        seen[id(value)] = copied
        copied.update(_plain_copy(member, seen) for member in value)
        return copied
    return copy.deepcopy(value, seen)


def _handout(entry: list[Any], mutable: bool) -> Any:
    """The value to hand a region's caller: a mutable copy, or the cached view.

    ``entry`` is ``[value, view]``: the region's own value and, once built, the
    read-only view of it. A caller that asked for ``mutable`` gets a mutable
    copy of the value; every other caller shares the one view the region builds.
    """

    if mutable:
        return copy.deepcopy(entry[0])
    view = entry[1]
    if view is None:
        view = _read_only(entry[0])
        entry[1] = view
    return view


@contextlib.contextmanager
def read_only_region() -> Iterator[None]:
    """Open a region in which :func:`memoized` shares a read-only view.

    A reader inside the region is handed a view, so mutating what it reads
    raises rather than mutating the memo; a reader that must mutate asks for it
    with ``mutable=True`` and is handed a copy. The region is per-thread-task,
    so a concurrent reader outside it is unaffected.
    """

    token = _REGION.set({})
    try:
        yield
    finally:
        _REGION.reset(token)


def sharing_reads() -> bool:
    """Whether the caller is inside a :func:`read_only_region`.

    A memo of the caller's own — one that stores its answers outside this
    module — asks this to decide whether it may hand out the value it holds
    rather than a copy of it. The region's contract is that the caller changes
    nothing it is handed, which is what makes the share safe.
    """

    return _REGION.get() is not None


def file_signature(path: Path | str) -> _Signature:
    """Return the stat identity that any write to ``path`` changes."""

    return signature_from_stat(os.stat(path))


def signature_from_stat(stat: os.stat_result) -> _Signature:
    """Return the stat identity that any write to the observed file changes.

    The one place the identity's fields and their order are written. A caller
    that has already observed the file — a shared walk that must not stat it
    again — builds the same identity here rather than naming the fields itself.
    """

    return (
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


def file_revision(stat: os.stat_result) -> str:
    """Return the revision token a served file is addressed by.

    Derived from the file's stat identity — inode, size and modification time —
    so a rewritten file yields a new token and an untouched one yields the same
    token across processes. It is the same value the ETag is built from, so a
    URL carrying it as ``?rev=`` and the response's validator agree by
    construction. The index row carries it and the file routes check it, so a
    caller holding a stat identity builds the token here rather than elsewhere.
    """

    return f"{stat.st_ino:x}-{stat.st_size:x}-{stat.st_mtime_ns:x}"


def content_digest(path: Path | str) -> str:
    """Return a byte digest, sharing an unchanged file's one physical read.

    The row is keyed on the file's bytes rather than its stat identity: a
    rewrite that restores the same bytes — a checkout or a rebuild that only
    touches the mtime — reuses the parsed row, while any byte change re-parses
    it. A shared filesystem also reports a different device number for the same
    file on each host, which a byte digest is blind to, so the served process
    and the readers on other hosts share one persisted index instead of each
    re-parsing the whole project. The process cache is revalidated by the file's
    full stat identity; a changed file is hashed again.

    A parse keyed on this digest is shared by every path holding byte-identical
    content, so the same document reached through a second tree costs one hash
    rather than a second parse. Reading the whole file is dearer than a stat,
    so only a caller that knows its content repeats across paths asks for it —
    see ``memoized(..., by_content=True)``.

    An HTML document's decoded text is stored as it is hashed, so a caller that
    parses the document after keying on this digest decodes the bytes this read
    already returned rather than reading the file a second time. The text is
    stored only under the signature its bytes were read at: the signature is
    taken before the read and checked again before the text is handed over, so
    a write landing in between makes the store re-read rather than pair one
    file's bytes with another's stat identity.
    """

    target = Path(path)

    def read() -> str:
        signature = file_signature(target)
        content = target.read_bytes()
        if target.suffix == ".html":

            def decoded() -> str:
                try:
                    if file_signature(target) == signature:
                        return content.decode("utf-8", errors="replace")
                    return target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return ""

            memoized("plan_text", target, decoded)
        return hashlib.sha256(content).hexdigest()

    return memoized("content_digest", target, read)


def memoized[T](
    kind: str,
    path: Path | str,
    compute: Callable[[], T],
    *,
    variant: Hashable = None,
    mutable: bool = False,
    by_content: bool = False,
    identity: _Identity | None = None,
) -> T:
    """Return ``compute()`` for ``path``, reusing it while the file is unchanged.

    ``kind`` names the parse so two parsers of one file never share an entry;
    ``variant`` distinguishes calls whose arguments change the result. A file
    that cannot be stat'ed is parsed uncached, so its error path is unchanged.

    ``by_content`` swaps the stat identity for the file's content digest, so
    byte-identical content at two paths is parsed once. Every caller that does
    not ask for it keeps the stat signature and pays no hash.

    ``identity`` is for a caller that has already observed the file: the stat
    signature — or the digest, under ``by_content`` — of the bytes its
    ``compute`` reads. The value is then answered only from what was stored
    under that identity, and stored only while the file still reports it, so a
    rename landing between the caller's read and this store leaves nothing
    behind for the file's next identity to be answered with. A caller that
    supplies none is stat'ed here.

    Inside a :func:`read_only_region` the value is stat'ed and decoded once and
    handed to the caller as a read-only view of it, so mutating what is read is
    refused; ``mutable=True`` asks for a mutable copy at that hand-over, for a
    caller that will change what it is given.
    """

    region = _REGION.get()
    if by_content:
        if identity is None:
            try:
                identity = content_digest(path)
            except OSError:
                return compute()
        key = (kind, f"content:{identity}", variant)
    else:
        if identity is None:
            try:
                identity = file_signature(path)
            except OSError:
                return compute()
        key = (kind, os.fspath(path), variant)
    if region is not None and key in region:
        record_memo(kind, ANSWER_CACHED)
        return _handout(region[key], mutable)  # type: ignore[return-value]
    with _LOCK:
        entry = _CACHE.get(key)
        if entry is not None and entry[0] == identity:
            _CACHE.move_to_end(key)
            value = entry[1]
            record_memo(kind, ANSWER_CACHED)
            if region is not None:
                region[key] = entry[2]
                return _handout(region[key], mutable)  # type: ignore[return-value]
            return copy.deepcopy(value)  # type: ignore[return-value]
    record_memo(kind, ANSWER_RECOMPUTED, file_bytes(path))
    value = compute()
    try:
        unchanged = (
            content_digest(path) == identity
            if by_content
            else file_signature(path) == identity
        )
    except OSError:
        unchanged = False
    if not unchanged:
        # A write or a rename landed while the value was computed, so what was
        # computed describes the bytes read at ``identity`` rather than what is
        # on disk now. It is handed to this caller — computing it again would
        # only repeat the same race — and stored under neither.
        if region is not None:
            return _handout([value, None], mutable)  # type: ignore[return-value]
        return value
    if region is not None:
        # One stat and one decode for the region: the computed value is stored
        # itself, the region hands a read-only view of it on from here, so a
        # second reader of the same document inside the region neither stats nor
        # decodes again, and no caller can change the stored value.
        cell: list[Any] = [value, None]
        with _LOCK:
            _CACHE[key] = (identity, value, cell)
            _CACHE.move_to_end(key)
            while len(_CACHE) > _MAX_ENTRIES:
                _CACHE.popitem(last=False)
        region[key] = cell
        return _handout(region[key], mutable)  # type: ignore[return-value]
    # A write that landed mid-parse leaves the entry unstored, so the next
    # reader parses the new bytes rather than a torn read.
    stored = copy.deepcopy(value)
    with _LOCK:
        _CACHE[key] = (identity, stored, [stored, None])
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_ENTRIES:
            _CACHE.popitem(last=False)
    return value


def memoized_key[T](kind: str, key: Hashable, compute: Callable[[], T]) -> T:
    """Memoise a derivation whose caller already carries its complete change key.

    Use the same bounded LRU and lock as file-backed parses. The computation
    stays outside the lock, and callers receive copies so a changed duty cannot
    alter the value a later reader receives.
    """
    cache_key = (kind, "key", key)
    with _LOCK:
        entry = _CACHE.get(cache_key)
        if entry is not None:
            _CACHE.move_to_end(cache_key)
            return copy.deepcopy(entry[1])  # type: ignore[return-value]
    value = compute()
    with _LOCK:
        _CACHE[cache_key] = ("key", copy.deepcopy(value))
        _CACHE.move_to_end(cache_key)
        while len(_CACHE) > _MAX_ENTRIES:
            _CACHE.popitem(last=False)
    return value


class BoundedMap[V]:
    """A bounded, least-recently-used map that shares the memo's lock.

    :func:`memoized` and :func:`memoized_key` answer a value from a key, so a
    caller whose state has to be read and then replaced had nowhere to keep it
    but a second cache of its own, with its own bound and its own lock. This is
    the container for that state: the same lock guards it, the same least
    recently used entry goes first, and :func:`clear` empties it with the rest
    of the memo — ``file_memo.clear()`` therefore empties every cache in the
    process, which is what a test that asks for a cold read means.

    The value is stored and handed back as it is rather than copied: a map
    holds state its owner replaces, not a derivation a later reader must not
    alter. A caller that hands what it stores to a reader copies it there.
    """

    __slots__ = ("_entries", "_limit", "_name")

    def __init__(self, name: str, limit: str | int) -> None:
        self._name = name
        self._limit = max(1, int(limit))
        self._entries: OrderedDict[Hashable, V] = OrderedDict()

    def __len__(self) -> int:
        with _LOCK:
            return len(self._entries)

    def get(self, key: Hashable) -> V | None:
        """The value held for ``key``, marked as the most recently used."""
        with _LOCK:
            if key not in self._entries:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def put(self, key: Hashable, value: V) -> None:
        """Keep ``value`` for ``key``, dropping the oldest entry past the bound."""
        with _LOCK:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._limit:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Empty this map."""
        with _LOCK:
            self._entries.clear()


def bounded_map[V](name: str, *, limit: str | int) -> BoundedMap[V]:
    """A bounded map for one kind of state, emptied by :func:`clear`.

    ``limit`` is the most entries this map keeps; the least recently used one
    goes first, so a process that reads many subjects keeps a fixed number.
    """
    helper: BoundedMap[V] = BoundedMap(name, limit)
    with _LOCK:
        _MAPS.append(helper)
    return helper


def memo_entries() -> int:
    """How many parsed files the process-wide memo currently holds."""
    with _LOCK:
        return len(_CACHE)


def memo_snapshot() -> list[tuple[Any, ...]]:
    """The memo's entries and its bounded maps, for a census of what it holds.

    The values are the memo's own, and the lock is held only to copy the list of
    them: a caller sizing what the process retains must not wait on the memo's
    readers, and a value could only be dropped by a writer between the copy and
    the census, which makes the census read low rather than wrong.
    """
    with _LOCK:
        entries = list(_CACHE.values())
        for helper in _MAPS:
            entries.extend(helper._entries.values())
    return entries


def clear() -> None:
    """Drop every memoised parse and every bounded map."""

    with _LOCK:
        _CACHE.clear()
        for helper in _MAPS:
            helper._entries.clear()


# ── Where the bytes a measured pass read came from ──────────────────────────

#: A read whose path matches no declared source is charged here, so a reader can
#: see what the accounting could not place rather than a total that silently
#: omits it.
READ_SOURCE_OTHER = "everything else"


#: How many bytes this process has read through ``read`` so far, from its own
#: ``/proc`` record. The whole-process figure the per-source breakdown is
#: compared against: a source the accounting misses shows up as a gap between
#: the attributed sum and this, which is what makes a missing source visible
#: instead of invisible.
def read_character_count() -> int | None:
    """The bytes this process has read, or ``None`` when the record is unreadable."""
    try:
        # Read through the descriptor directly rather than through ``open``, so a
        # caller taking this figure inside an accounting scope does not charge
        # the /proc record's own bytes to one of the sources.
        descriptor = os.open("/proc/self/io", os.O_RDONLY)
        try:
            text = os.read(descriptor, 65536).decode("utf-8", "replace")
        finally:
            os.close(descriptor)
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("rchar:"):
            return int(line.split()[1])
    return None


class ReadAccount:
    """Bytes read during a pass, each charged to the source it came from.

    A source is an ordered ``(name, prefixes)`` rule; the first rule whose
    prefix the read path starts with owns the bytes, and a path matching none is
    charged to :data:`READ_SOURCE_OTHER`. A prefix beginning with ``*`` matches
    anywhere in the path instead, which is how a store that lives under every
    mounted checkout rather than under one root is named. Rules are ordered
    because a narrower prefix (the crew home's live pointer directory) must be
    tested before the broader one that contains it (the crew home itself).
    """

    __slots__ = ("_bytes", "_reads", "_rules")

    def __init__(self, rules: Iterable[tuple[str, Iterable[str]]]) -> None:
        self._rules = [
            (str(name), tuple(str(prefix) for prefix in prefixes))
            for name, prefixes in rules
        ]
        self._bytes: dict[str, int] = {}
        self._reads: dict[str, int] = {}

    def source_for(self, path: Path | str) -> str:
        """The source a read of ``path`` is charged to."""
        text = str(path)
        for name, prefixes in self._rules:
            for prefix in prefixes:
                if prefix.startswith("*"):
                    if prefix[1:] in text:
                        return name
                elif text.startswith(prefix):
                    return name
        return READ_SOURCE_OTHER

    def record(self, path: Path | str, count: int) -> None:
        """Charge ``count`` bytes read from ``path`` to its source."""
        if count <= 0:
            return
        source = self.source_for(path)
        self._bytes[source] = self._bytes.get(source, 0) + int(count)
        self._reads[source] = self._reads.get(source, 0) + 1

    def summary(self) -> dict[str, int]:
        """Bytes and reads per source, largest first, and their sum."""
        rows = sorted(self._bytes.items(), key=lambda item: -item[1])
        summary = dict(rows)
        summary["attributed_bytes"] = sum(self._bytes.values())
        return summary

    def read_counts(self) -> dict[str, int]:
        """How many reads each source served."""
        return dict(self._reads)


_ACCOUNT: ContextVar[ReadAccount | None] = ContextVar("file_memo_account", default=None)


class _CountedTextFile:
    """A text file that charges the bytes it hands back to the open account.

    A text read returns characters, and the process's own ``/proc`` figure
    counts the bytes those characters were decoded from. They are charged at
    their encoded size, in the stream's own encoding, so a document of
    multibyte text is not counted at a fraction of what reading it cost.
    """

    __slots__ = ("_account", "_path", "_wrapped")

    def __init__(self, wrapped: Any, account: ReadAccount, path: str) -> None:
        self._wrapped = wrapped
        self._account = account
        self._path = path

    def _encoded(self, text: str) -> int:
        if not text:
            return 0
        encoding = getattr(self._wrapped, "encoding", None) or "utf-8"
        try:
            return len(text.encode(encoding, "surrogatepass"))
        except (LookupError, UnicodeEncodeError):
            return len(text.encode("utf-8", "surrogatepass"))

    def read(self, *arguments: Any) -> str:
        data = self._wrapped.read(*arguments)
        self._account.record(self._path, self._encoded(data))
        return data

    def readline(self, *arguments: Any) -> str:
        data = self._wrapped.readline(*arguments)
        self._account.record(self._path, self._encoded(data))
        return data

    def readlines(self, *arguments: Any) -> list[str]:
        data = self._wrapped.readlines(*arguments)
        self._account.record(self._path, sum(self._encoded(line) for line in data))
        return data

    def __iter__(self) -> Iterator[str]:
        for line in self._wrapped:
            self._account.record(self._path, self._encoded(line))
            yield line

    def __enter__(self) -> Self:
        self._wrapped.__enter__()
        return self

    def __exit__(self, *arguments: object) -> Any:
        return self._wrapped.__exit__(*arguments)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


class _CountedBinaryFile(_CountedTextFile):
    """A binary file that charges the bytes it hands back to the open account."""

    __slots__ = ()

    def read(self, *arguments: Any) -> bytes:
        data = self._wrapped.read(*arguments)
        self._account.record(self._path, len(data))
        return data

    def readline(self, *arguments: Any) -> bytes:
        data = self._wrapped.readline(*arguments)
        self._account.record(self._path, len(data))
        return data

    def readlines(self, *arguments: Any) -> list[bytes]:
        data = self._wrapped.readlines(*arguments)
        self._account.record(self._path, sum(len(line) for line in data))
        return data

    def __iter__(self) -> Iterator[bytes]:
        # A binary line is already its byte count; the text wrapper's iterator
        # would try to encode it.
        for line in self._wrapped:
            self._account.record(self._path, len(line))
            yield line


@contextlib.contextmanager
def attributing(
    rules: Iterable[tuple[str, Iterable[str]]],
) -> Iterator[ReadAccount]:
    """Charge every file read made inside the block to the source it came from.

    ``open`` and the import machinery's ``open_code`` are wrapped for the
    block's duration and restored afterwards, so the accounting costs nothing
    outside its scope. Reads made through C modules (a SQLite page read, a
    memory map) never pass through these entry points; they show up as the gap
    between the attributed sum and :func:`read_character_count`, which the
    caller records beside the breakdown rather than papering over.
    """
    import builtins
    import io

    account = ReadAccount(rules)
    token = _ACCOUNT.set(account)
    original_open = builtins.open
    original_open_code = getattr(io, "open_code", None)

    def counted_open(file: Any, mode: str = "r", *arguments: Any, **keywords: Any):
        handle = original_open(file, mode, *arguments, **keywords)
        path = file if isinstance(file, (str, bytes, os.PathLike)) else ""
        binary = "b" in str(mode)
        proxy: Any = (
            _CountedBinaryFile(handle, account, str(path))
            if binary
            else _CountedTextFile(handle, account, str(path))
        )
        return proxy

    def counted_open_code(path: Any, *arguments: Any, **keywords: Any):
        handle = original_open_code(path, *arguments, **keywords)
        return _CountedBinaryFile(handle, account, str(path))

    original_io_open = io.open
    builtins.open = counted_open
    # ``pathlib`` reaches ``io.open`` by module attribute, so patching the
    # builtin alone would leave every ``Path.read_text`` unaccounted.
    io.open = counted_open
    if original_open_code is not None:
        io.open_code = counted_open_code
    try:
        yield account
    finally:
        builtins.open = original_open
        io.open = original_io_open
        if original_open_code is not None:
            io.open_code = original_open_code
        _ACCOUNT.reset(token)
