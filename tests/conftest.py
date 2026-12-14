"""Suite-wide isolation: no test reaches the real fleet, and none arms it.

Two facts made this file necessary. A test that dispatches arms a project
watch producer detached, which is right for a coordinator and wrong under a
test: the test ends and the producer survives with nothing left that knows it
exists. And two watch locks carrying test input names were found in the real
configuration home, so at least one path resolved the real home rather than a
fixture's temporary one. Both are closed here by default, in one place bound to
a moment that always happens — every test gets this fixture.

A test whose own subject is the producer lifecycle needs a real producer and
reaps what it starts. It says so with the ``arms_watch_producer`` marker; the
default is suppression, so arming is opted into rather than out of.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from types import ModuleType

import pytest

import reckon.crew.dispatch_plan as dispatch_plan_module
from reckon._store import _mounts_path
from reckon.cli import CLAUDE_SKILLS_DIR_ENV
from reckon.crew.dispatch import (
    WATCH_ARMING_ENV,
    WORKER_SCRATCH_ROOT_ENV,
    WORKER_SCRATCH_ROOT_NAME,
)
from reckon.crew.routing import signal_worker
from reckon.flight import mounted_project_docs

# ── No test resolves the real cache ────────────────────────────────────────
#
# A module- or session-scoped fixture is set up before the per-test
# ``isolated_reckon_home``, so while such a fixture built a ledger index
# ``_store.cache_root`` fell through to the real user cache and left a
# ``ledger-*.sqlite`` there. The session fixture below redirects every root
# before any module-scoped fixture runs; the wrapper armed at configure time
# records every ambient resolution so a leak is named from what the code
# resolved, not inferred from the live cache directory, which a concurrent
# reader also writes.
#
# An explicit ``override`` is the caller choosing a root, so it is never a
# leak; the guard watches the ambient resolution the environment produces.
_CACHE_ROOT_LEAKS: list[dict[str, ...]] = []
# The allowed root and the running test's id, held in one mutable mapping so a
# hook and the wrapper share them without rebinding a module-global.
_GUARD_STATE: dict[str, Path | str | None] = {"allowed_root": None, "nodeid": None}


def cache_root_leaks() -> list[dict[str, object]]:
    """Every ambient ``cache_root`` resolution recorded outside the temp tree."""
    return list(_CACHE_ROOT_LEAKS)


def cache_root_leak_report() -> str:
    """Name every recorded leak, its caller and the test it happened under."""
    named = "\n".join(
        f"  {leak['kind']} -> {leak['resolved']}\n    from {leak['caller']}"
        + (f"\n    during {leak['nodeid']}" if leak["nodeid"] else "")
        for leak in cache_root_leaks()
    )
    return (
        "a test or fixture resolved a cache root outside the session temp "
        f"tree:\n{named}\n"
        "point the root at a session temporary directory before the module- "
        "or session-scoped fixture runs."
    )


def _guard_is_within(path: Path, root: Path) -> bool:
    resolved = _resolve(Path(path))
    return resolved == root or root in resolved.parents


def _guard_caller() -> str:
    frame = sys._getframe(2)
    return f"{frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"


def install_cache_root_guard() -> None:
    """Record every ambient ``cache_root`` resolution outside the session temp.

    ``cache_root`` is reached both as an attribute of ``reckon._store`` and,
    in modules that imported it, as a direct binding: rebinding every module's
    ``cache_root`` name that still points at the original covers the second
    spelling, and a module imported later reads the patched attribute.
    """
    from reckon import _store

    original = _store.cache_root
    if getattr(original, "_resolves_real_cache_guard", False):
        return

    def guarded(kind, override=None):
        resolved = original(kind, override)
        allowed = _GUARD_STATE["allowed_root"]
        if (
            override is None
            and allowed is not None
            and not _guard_is_within(resolved, allowed)
        ):
            _CACHE_ROOT_LEAKS.append(
                {
                    "kind": kind,
                    "resolved": str(resolved),
                    "nodeid": _GUARD_STATE["nodeid"],
                    "caller": _guard_caller(),
                }
            )
        return resolved

    guarded._resolves_real_cache_guard = True  # type: ignore[attr-defined]
    guarded._resolves_real_cache_original = original  # type: ignore[attr-defined]
    _store.cache_root = guarded
    for module in list(sys.modules.values()):
        if getattr(module, "cache_root", None) is original:
            try:
                module.cache_root = guarded
            except (AttributeError, TypeError):
                continue


def arm_the_guard_against_a_reload() -> None:
    """Keep the wrapper armed across a module reload.

    ``importlib.reload(_store)`` re-executes ``reckon/_store.py``, which rebinds
    ``cache_root`` to the module's own function and takes the wrapper with it.
    ``tests/mcp_family_reload.py`` reloads the store so the MCP tools' exception
    classes stay in step with a test that redirected storage, and the MCP test
    modules reload it in-process. Re-arming at a test boundary repairs that only
    once the body has finished, so a resolution the reloading test's own
    teardown makes — or one a module-scoped fixture finalised before the next
    setup makes — would go unrecorded. Wrapping ``reload`` re-arms the instant a
    reload returns, which closes that window rather than narrowing it.
    """
    import importlib

    reload_ = importlib.reload
    if getattr(reload_, "_cache_root_guard_rearms", False):
        return

    def reloading(module):
        reloaded = reload_(module)
        install_cache_root_guard()
        return reloaded

    reloading._cache_root_guard_rearms = True  # type: ignore[attr-defined]
    importlib.reload = reloading


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Attribute any resolution a test's setup makes to that test's id.

    The wrapper is re-armed here as well as at import, so a worker that reaches
    the guard test with it absent for any other reason is repaired before the
    record is read.
    """
    install_cache_root_guard()
    _GUARD_STATE["nodeid"] = item.nodeid


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Re-arm before the test's teardown, so a reload in the body is repaired.

    The nodeid is still the finished test's here, so a root its finalizers
    resolve is attributed to the test that reloaded the store.
    """
    install_cache_root_guard()


# Installed at import rather than in a hook: every xdist worker imports this
# file in its own process, and a hook the controller alone reaches would leave
# a worker's resolutions unwatched. The allowed root is filled in by the
# session fixture below, which every worker runs too.
install_cache_root_guard()
arm_the_guard_against_a_reload()


ARMING_MARKER = "arms_watch_producer"

# The marker every test in a module that imports the browser harness carries.
# The browser population is defined by where a test's browser comes from, and
# ``installed_browser_or_skip`` is called at test time, so a module cannot mark
# its own items: the marker is applied at collection, in one hook below.
BROWSER_MARKER = "browser"

# The two spellings the harness is imported under: a test module either binds the
# module itself (``import spa_browser_harness``) or a name from it
# (``from tests.spa_browser_harness import installed_browser_or_skip``). Both
# resolve to one of these module names, and a name defined in the harness carries
# it as its ``__module__``.
_HARNESS_MODULE_NAMES = frozenset({"spa_browser_harness", "tests.spa_browser_harness"})


def module_reaches_the_browser_harness(module: object) -> bool:
    """Whether ``module`` imports the browser harness, in either spelling.

    A module's namespace is scanned rather than its source: the harness import
    binds either the harness module object or a name defined in it, and a name
    defined in the harness names the harness as its own ``__module__``. This is
    the identity the marker hook and the gate test both read, so the population
    is defined one way.
    """
    if not isinstance(module, ModuleType):
        return False
    for value in vars(module).values():
        if isinstance(value, ModuleType) and value.__name__ in _HARNESS_MODULE_NAMES:
            return True
        if getattr(value, "__module__", None) in _HARNESS_MODULE_NAMES:
            return True
    return False


# Promotion fixtures record a command that can run from any temporary
# repository; the interpreter path must exist in the process doing the check.
EXECUTABLE_GATE_COMMAND = f"{shlex.quote(sys.executable)} -c pass"

# How long a producer the reaper signalled is given to exit before its survival
# is read as a leak. The producer is a Python process with no signal handler, so
# the default disposition ends it promptly; the grace exists so a loaded host
# cannot make a terminated producer read as one that ignored the signal.
_REAP_GRACE_SECONDS = 15.0

# Prefixes of throwaway configuration homes tests created outside the pytest
# base temp directory. A home the pytest tree does not contain cannot be found by
# searching that tree, so its name is recorded instead: a producer still naming a
# home with one of these prefixes is this run's leak. Prefixes rather than paths
# because the test removes the directory and a leaked producer goes on naming the
# deleted path.
_TEST_TEMP_HOME_PREFIXES: set[str] = set()

# Modules whose subject IS the producer lifecycle: they start producers on
# purpose and terminate them in their own teardown. Everything else is
# suppressed. Prefer the marker on new tests; these entries carry the modules
# that predate it.
_PRODUCER_LIFECYCLE_MODULES = frozenset(
    {
        "test_crew",
        "test_crew_dispatch_arming",
        "test_crew_dispatch_guard",
        "test_crew_orphan",
        "test_crew_watch_lifetime",
        "test_crew_watch_stream",
        "test_crew_watch_visibility",
        "test_crew_watchlife",
    }
)

# Modules whose subject IS the model catalogue: they resolve against the real
# catalogue to assert what a catalogue layer supplies. Everything else must not
# read it, so the checkout's own catalogue cannot leak alias, effort, model,
# budget group or rates into a fixture host that declared none. A test that
# points ``RECKON_MODEL_CATALOGUE`` at its own fixture is unaffected by the
# default; this set carries only the modules that need the repository's file.
_CATALOGUE_SUBJECT_MODULES = frozenset({"test_flight_catalogue_layer"})

# The environment a crew dispatch exports into the process it launches: the run
# it belongs to, that run's manifest, and when the attempt started. Every one is
# a fact about the worker, not about the code under test, and a suite that
# inherits it reads it as one. Measured with RECKON_RUN_ID exported, as it is in
# every worker's shell: 66 of the 79 tests in tests/test_edit_plan.py fail,
# because a plan write with no checkout_path is resolved against a run that is
# not the test's and the write is refused. Removed for every test; a test whose
# subject IS the run scope sets what it needs for itself.
_DISPATCH_IDENTITY_ENV = (
    "RECKON_RUN_ID",
    "RECKON_MANIFEST",
    "RECKON_ATTEMPT_STARTED_AT",
)


@pytest.fixture(autouse=True)
def without_dispatch_identity(monkeypatch):
    """No test inherits the identity of the worker that ran it."""
    for name in _DISPATCH_IDENTITY_ENV:
        monkeypatch.delenv(name, raising=False)


# A suite run from a live Claude Code session inherits that session's
# CLAUDE_PID, and dispatch names the session's host FIFO from it. A real
# dispatch in a test then writes a request the live host acts on, starting a
# real follower for the fixture's project. A dry run reads the live host as
# waiting, which turns a test that expects watcher-required into one that
# passes only where no host runs. Measured 2026-10-07: one population run
# from a coordinator session left five followers for project "sample" under
# that session's host, and three dry-run tests failed there while passing in
# a worker. Removed for every test; a test whose subject is the host sets the
# pid it means.
@pytest.fixture(autouse=True)
def without_the_live_claude_session(monkeypatch):
    """No test reaches the session host of the Claude session that ran it."""
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    # The session identity is resolved from CLAUDE_CODE_SESSION_ID as well, so a
    # host a test builds would otherwise name the session that ran the suite as
    # its own owner and restart children that session never asked for.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


# A crew-host session exports four variables into every process it starts,
# including the test suite. They tell follower and session code that this
# process runs under a live host: whether a pane is hosted, which process owns
# a follower, which commit and source tree the running image carries. A test
# that drives a follower then inherits a state it never set and behaves as if
# it shared a session with the host that ran it. Measured at main: 86 tests
# fail in bulk when the suite runs from a crew-host session. Removed for every
# test; a test whose subject is that state sets the variable it means through
# monkeypatch.
_FOLLOWER_SESSION_ENV = (
    "RECKON_SESSION_HOST_SETTLE",
    "RECKON_FOLLOWER_OWNER",
    "RECKON_FOLLOWER_IMAGE_COMMIT",
    "RECKON_FOLLOWER_SOURCE_ROOT",
)


@pytest.fixture(autouse=True)
def without_the_follower_session(monkeypatch):
    """No test inherits the follower session of the crew host that ran it."""
    for name in _FOLLOWER_SESSION_ENV:
        monkeypatch.delenv(name, raising=False)


# The picker answers over OpenRouter and authenticates with a live credential.
# Since routing.picker became ``route`` by default, any dispatch that names no
# lane asks the live service; the whole suite then depends on an external
# service, spends money on every run, and reads its judgement back as a test
# outcome. Measured 2026-10-03: a whole-suite run failed
# ``test_a_layer_removing_a_default_leaves_it_writable_and_records_it`` with a
# real "BudgetHold: wave held on budget ... picker selected hold" — a live Jev
# verdict, not a fact about the code under test. Isolation is closed here, in
# one place bound to every test, and the credential file the checkout's real
# ``.env`` supplies is replaced by a path that holds no key, so credential
# resolution fails deterministically and the client raises ``LiveJevDisabled``
# before it builds a request.
@pytest.fixture(autouse=True)
def no_live_jev(request, tmp_path_factory, monkeypatch):
    """No test reaches the live picker service or reads the real credential."""
    from reckon.crew.picker import client

    monkeypatch.delenv("OPENROUTER_API_KEY_RECKON", raising=False)
    absent = tmp_path_factory.mktemp("no-live-jev") / "absent-credential"
    monkeypatch.setenv(client.CREDENTIAL_ENV, str(absent))
    module = getattr(getattr(request.node, "module", None), "__name__", "")
    if module.rsplit(".", 1)[-1] not in _CATALOGUE_SUBJECT_MODULES:
        # Repo state must not leak into a fixture host: the checkout's own
        # catalogue would otherwise fill alias, effort, model, budget group and
        # rates into any backend a test declares. A catalogue test keeps the
        # real file by name above, or points the override at its own fixture.
        monkeypatch.setenv(
            "RECKON_MODEL_CATALOGUE",
            str(tmp_path_factory.mktemp("no-catalogue") / "absent-catalogue.yaml"),
        )

    # Credential absence alone is not isolation: a test that sets the key back
    # builds and sends the request. Whatever credential is present, the client's
    # HTTP call is wrapped so a request aimed at the picker's endpoint raises the
    # same ``LiveJevDisabledError`` the missing credential would, while any other
    # host a test fetches — its own loopback server — still reaches the network
    # through the original call. A test that patches ``urllib.request.urlopen``
    # itself replaces this guard, so a test answering the call with a fixture
    # keeps working.
    original_urlopen = urllib.request.urlopen

    def refuse_live_jev(target, *args, **kwargs):
        url = getattr(target, "full_url", None)
        if url is None and isinstance(target, str):
            url = target
        if url and str(url).startswith(client.DECISIONS_ORIGIN):
            raise client.LiveJevDisabledError(
                "live Jev is disabled under test: the request to the decisions "
                "endpoint was refused before a connection was opened"
            )
        return original_urlopen(target, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", refuse_live_jev)


# The account-surface read. When a lane's receipt-derived position is stale the
# lanes view re-queries the backend's account probe, and for a codex-backed
# backend that probe is ``reckon._backends.run_probe``, which spawns
# ``<command> app-server`` and reads ``account/rateLimits/read``. Whether that
# answers depends on the machine's live codex login, resolved from ``CODEX_HOME``
# (fallback ``$HOME/.codex``): a logged-in home answers in about four seconds and
# the lane adopts the probe's own observation stamp; an unanswerable home costs
# the probe's twenty-second wait instead. Either way a test's outcome and runtime
# then depend on ambient account state rather than on the code under test.
#
# The same ambient account is reachable a second way, which that seam does not
# cover: a claude-backed backend resolves the login's own OAuth credential and
# reads its account over HTTPS, running no model. A test that reads one without
# injecting a transport therefore puts the machine's logged-in account into its
# answer, and its outcome becomes a property of the box rather than of the code
# under test — measured, one pre-flight case read 73 % utilisation on a logged-in
# workstation and unknown on a logged-out one.
#
# Isolation is closed here in one place bound to every test, replacing the launch
# seam with the same "no answer" result the exchange returns when the app server
# cannot reply, so the callers' documented no-answer path stays exercised, and
# replacing the account-surface read with a no-answer stub. A test whose own
# subject is the probe exchange passes the probe a ``runner`` of its own, injects
# its own ``fetch`` — honoured by the stub, since a fetch is a transport the test
# already owns — or patches ``reckon._backends.run_probe`` itself, which replaces
# this guard for that test. A test whose subject is the read itself, injecting a
# dead transport to exercise the read's own failure path, declares it with
# ``unguarded_account_surface_read`` below: the stub answers nothing before that
# injection is ever reached, so the test would otherwise pass for a reason it
# does not name.
_ACCOUNT_PROBE_GUARD_DISABLE_ENV = "RECKON_TEST_DISABLE_ACCOUNT_PROBE_GUARD"

# Carried on the replacement below, so that a test can assert the guard is in
# force without depending on this box being logged in. A reading-shaped
# assertion cannot: an unguarded read on a logged-out machine answers unknown
# too, so it would pass with the guard removed. The replacement itself is the
# fact that holds everywhere.
ACCOUNT_SURFACE_GUARD_MARKER = "_reckon_test_account_surface_is_stubbed"

# Where the replacement keeps the read it stood in for, so a test whose subject
# is that read can be handed it back. A named attribute rather than
# ``__wrapped__`` keeps its one reader findable by grep.
_ACCOUNT_SURFACE_GUARD_REPLACED = "_reckon_account_surface_read_replaced"


def _account_surface_without_a_live_read(original):
    """Wrap a dialect's account read so it cannot leave the machine.

    The no-answer result is the same one the dialect returns when its surface
    says nothing, so a caller's documented unknown path stays exercised. An
    injected ``fetch`` is passed through: it is the test's own transport, and
    the read that uses it never touches the account of the login running the
    suite.
    """

    def read(self, *, backend, fetch=None, now=None):
        if fetch is not None:
            return original(self, backend=backend, fetch=fetch, now=now)
        return None

    setattr(read, ACCOUNT_SURFACE_GUARD_MARKER, True)
    setattr(read, _ACCOUNT_SURFACE_GUARD_REPLACED, original)
    return read


def unguarded_account_surface_read(monkeypatch):
    """Lift the guard for one test whose own subject is the account read.

    A test that injects a dead transport to exercise the read's failure path
    needs the real read to run; under the guard its injection is inert, and
    the test passes for a reason it does not name. It declares that subject by
    calling this.

    The marker on the installed read is what this reads before lifting. It
    confirms the replacement is this guard's — the call cannot silently strip
    a stub another test installed — and it refuses by name when the guard is
    not in force, as in a run with
    ``RECKON_TEST_DISABLE_ACCOUNT_PROBE_GUARD=1``: there is nothing to go
    through then, and a loud refusal is cheaper than a test that quietly reads
    the machine's own account.
    """
    from reckon import _backends

    surface = type(_backends.dialect_for({"command": "claude"}))
    guarded = surface.read_account_surface
    if not getattr(guarded, ACCOUNT_SURFACE_GUARD_MARKER, False):
        raise RuntimeError(
            "this test declares the account read as its subject, but no "
            "account-surface guard is in place to go through"
        )
    monkeypatch.setattr(
        surface,
        "read_account_surface",
        getattr(guarded, _ACCOUNT_SURFACE_GUARD_REPLACED),
    )


_HOOK_TRUST_KEY = "/<session-flags>/config.toml:post_tool_use:0:0"


def _isolated_probe_answer(probe):
    """Answer the one probe whose question is where trust comes from, unspawned.

    A codex launch asks its app server to list the inbox hook so the argv can
    carry the harness's own trust key and hash; refusing to answer therefore
    reads as untrusted and refuses every dispatch. The answer below echoes the
    hook command the probe is itself loading, with a key and hash of this
    stub's own making, so it stands in for the harness's reply without
    reproducing the harness's derivation and without spawning anything.
    """
    if not any(
        isinstance(request, dict) and request.get("method") == "hooks/list"
        for request in probe.requests
    ):
        return None
    from reckon.hooks.install import worker_inbox_group

    command = worker_inbox_group()["hooks"][0]["command"]
    return {
        "result": {
            "data": [
                {
                    "hooks": [
                        {
                            "source": "sessionFlags",
                            "eventName": "postToolUse",
                            "handlerType": "command",
                            "command": command,
                            "key": _HOOK_TRUST_KEY,
                            "currentHash": "sha256:"
                            + hashlib.sha256(command.encode("utf-8")).hexdigest(),
                        }
                    ]
                }
            ]
        }
    }


@pytest.fixture(autouse=True)
def no_live_account_probe(monkeypatch):
    """No test spawns a provider probe or reads the login's live account."""
    if os.environ.get(_ACCOUNT_PROBE_GUARD_DISABLE_ENV) == "1":
        return
    from reckon import _backends

    monkeypatch.setattr(_backends, "run_probe", _isolated_probe_answer)
    surface = type(_backends.dialect_for({"command": "claude"}))
    monkeypatch.setattr(
        surface,
        "read_account_surface",
        _account_surface_without_a_live_read(surface.read_account_surface),
    )


# The served process's discovery walk-reuse window. ``serve.main`` assigns
# ``reckon.serve._SIGNATURE_TTL_S`` on whichever thread runs the server and does
# not restore it, so a test that starts the served process leaves a live
# discovery memo behind for every later test sharing its process to read. A
# clearer refusal lives in ``tests/test_server_listens_before_it_watches.py``,
# which refuses at setup when it finds a memo it did not arm; this restores each
# test's entry value so that refusal is never triggered by a sibling.
#
# Armed only by the negative-control run: with it set, the restore is skipped
# and a served case's assignment survives into the next test in the process.
_SKIP_DISCOVERY_MEMO_RESTORE_ENV = "RECKON_TEST_SKIP_DISCOVERY_MEMO_RESTORE"


@pytest.fixture(autouse=True)
def restore_discovery_memo_ttl():
    """No test leaves the discovery walk-reuse window changed for the next."""
    if os.environ.get(_SKIP_DISCOVERY_MEMO_RESTORE_ENV) == "1":
        yield
        return
    from reckon import serve

    original = serve._SIGNATURE_TTL_S
    yield
    serve._SIGNATURE_TTL_S = original


# Scheduler verbs a test must never reach unless it put a working one on PATH
# itself. A test asserting on placement or dispatch that forgets to provide one
# reaches the host's real scheduler: measured 2026-09-30, an admitted-dispatch
# case minted a real allocation on every whole-suite run, because the ensure's
# ``salloc`` resolved through the ambient PATH. The guard below refuses that
# reach instead of letting the allocation happen, so the suite cannot hold the
# fleet's shared reservation as a side effect of being run.
_SCHEDULER_VERBS = ("salloc", "sbatch", "srun", "squeue", "scontrol", "scancel")

# Of those verbs, the ones whose reach fails the test: the verbs that mint an
# allocation or place a step inside one. A read-only probe (``squeue``,
# ``scontrol``) and a cancel are still refused by the stub and recorded, but no
# test is failed for reaching one: a test whose subject is a liveness probe may
# legitimately ask the host's scheduler whether a job is alive, and failing it
# would make this guard the cause of an unrelated red rather than a refusal of
# an allocation. The allocation verbs are the ones whose reach can hold a real
# reservation. ``srun`` is included because a bare step client with no job id
# mints an allocation of its own.
_ALLOCATION_VERBS = ("salloc", "sbatch", "srun")

# Where a reached verb is recorded. The guard stub appends its own argv and the
# test that reached it, so the failing message names both. An evidence run may
# point this at its own log to correlate conftest's refusal with the run's shim.
_SCHEDULER_REACH_LOG_ENV = "RECKON_SCHEDULER_REACH_LOG"

_REFUSING_SCHEDULER_STUB = """#!/bin/sh
name=${0##*/}
printf '%s\\t%s\\n' "${PYTEST_CURRENT_TEST:-<no-test>}" "$name $*" \\
  >> "$RECKON_SCHEDULER_REACH_LOG"
exit 1
"""


def watch_record_dirs(root: Path) -> list[Path]:
    """Watcher-record directories belonging to configuration homes under ``root``.

    Each producer writes its seat record — the pid it registered, under the lock
    it holds — into its own home's ``crew/watch`` directory, so the directory's
    location says which home the producer belongs to.
    """
    found = [
        candidate
        for candidate in root.rglob("watch")
        if candidate.is_dir() and candidate.parent.name == "crew"
    ]
    return sorted(set(found))


# Where a seat record is mirrored before the tree holding it is pruned. The
# record is the evidence a watcher was armed and the handle a session-end reap
# would use; keeping temporary directories only for failures would otherwise
# delete it the moment the arming test passes.
_SEAT_RECORDS_DIR = "_seat-records"


# The field ``preserve_seat_records`` writes into a mirrored record: the home
# the record was written under. A live producer is bound to a run by its
# environment's ``RECKON_HOME``, and the reap compares that against the home it
# reads off a record, so a mirrored record has to carry the original home —
# the copy's own directory sits under the mirror, and the mirror's path is not a
# home any producer names.
_SEAT_RECORD_HOME_FIELD = "home"


def preserve_seat_records(root: Path) -> None:
    """Copy every seat record out of the test trees ``root`` is about to prune.

    The copy keeps the ``crew/watch`` shape and the home's path relative to
    ``root``, so a reader looking for records under the run's root still finds
    them after the arming test's own directory is removed. Each copy also
    carries the home the record was written under, because the mirror is not
    under that home and a reader that derived the home from the copy's own
    location would name the mirror, which no live producer's environment
    matches. The originals are left in place until the home's whole tree is
    pruned, so a reap taken now still reads the home each record was actually
    written under.
    """
    mirror = root / _SEAT_RECORDS_DIR
    for directory in watch_record_dirs(root):
        if mirror in directory.parents:
            continue
        home = directory.parent.parent
        destination = mirror / directory.relative_to(root)
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        for record in directory.glob("*.lock"):
            try:
                _mirror_seat_record(record, destination / record.name, home)
            except OSError:
                continue


def _mirror_seat_record(record: Path, destination: Path, home: Path) -> None:
    """Copy one seat record into the mirror, naming the home it came from."""
    try:
        value = json.loads(record.read_text() or "{}")
    except ValueError:
        value = None
    if not isinstance(value, dict):
        # Not readable as a record: copy the bytes so the mirror still holds
        # what the producer wrote and the reap reads it exactly as it would the
        # original.
        shutil.copy2(record, destination)
        return
    value.setdefault(_SEAT_RECORD_HOME_FIELD, str(home))
    destination.write_text(json.dumps(value), encoding="utf-8")


def watcher_record_pids(root: Path) -> list[tuple[int, Path]]:
    """Registered watch producer pids, with the home each record was written under.

    The pid comes from the record the producer wrote into its own configuration
    home, never from a scan of command lines. A command-line pattern matches any
    process carrying the words — a peer's producer, the test runner that spawned
    one, the shell that ran the scan — while a record names exactly one home and
    the process registered against it.
    """
    found: list[tuple[int, Path]] = []
    for directory in watch_record_dirs(root):
        for record in sorted(directory.glob("*.lock")):
            value = _record_value(record)
            pid = value.get("pid")
            if isinstance(pid, int) and pid > 0:
                found.append((pid, _record_home(value, directory)))
    return found


def _record_value(record: Path) -> dict:
    try:
        value = json.loads(record.read_text() or "{}")
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _record_home(value: dict, directory: Path) -> Path:
    """The home the record was written under.

    An original record sits in ``<home>/crew/watch``, so the directory names the
    home. A mirrored copy was taken out of its home before the tree was pruned
    and carries the home as a field: deriving the home from the mirror's own
    path would name the mirror, and no live producer's environment ever matches
    it, so the session-end reap would be left with nothing to signal.
    """
    home = value.get(_SEAT_RECORD_HOME_FIELD)
    if isinstance(home, str) and home:
        return Path(home)
    return directory.parent.parent


def _named_config_home(pid: int) -> Path | None:
    """The configuration home ``pid`` names in its own environment, if any."""
    try:
        environ = Path("/proc", str(pid), "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    for item in environ:
        name, _, value = item.partition(b"=")
        if name == b"RECKON_HOME" and value:
            return Path(os.fsdecode(value))
    return None


def reapable_watch_pids(root: Path, *, include_named_half: bool = False) -> list[int]:
    """Pids this run may terminate, from the records under ``root`` and, when
    ``include_named_half``, from live producers whose environment names a home
    under ``root``.

    A record names the pid that registered it at the time it registered, which
    is a claim about the past: the number may since have been reused by an
    unrelated process. The process's own environment settles it. A pid whose
    environment names a configuration home other than the record's is refused,
    so a record that has drifted from the process it points at cannot turn the
    session teardown into a signal aimed at somebody else's watcher. A pid whose
    environment cannot be read is refused too — an unreadable environment is not
    evidence that the process is ours.

    The second half reaches a producer that has not written its record yet: a
    test that arms one and ends before the record landed leaves nothing for the
    record path to find. That half is a scan of every live process, so it is
    off by default: a caller that needs it passes ``include_named_half=True``,
    and one that does not — the session-end reap, which reaps records and reads
    liveness for the rest — pays nothing for it.
    """
    recorded = set(_recorded_watch_pids(root))
    if include_named_half:
        recorded.update(unrecorded_watch_producers_naming(root))
    return sorted(recorded)


def _recorded_watch_pids(root: Path) -> list[int]:
    """Pids this run may terminate, from the records under ``root`` alone.

    The record names a pid, but the number may since have been reused by an
    unrelated process; the process's own environment names the home it reports
    into, and only a pid whose environment names the record's home is ours. A
    pid whose environment cannot be read is refused — an unreadable environment
    is not evidence that the process is ours.
    """
    pids: list[int] = []
    for pid, home in watcher_record_pids(root):
        named = _named_config_home(pid)
        if named is None or named.resolve() != home.resolve():
            continue
        pids.append(pid)
    return pids


def unrecorded_watch_producers_naming(root: Path) -> list[int]:
    """Live watch producers naming a configuration home under ``root``.

    The record-based reap reaches only a producer that reached its seat. A
    producer armed but not yet registered when its test ends has no record to be
    found by, and would survive the per-test reap to fail the session-end scan.
    Its own environment still names the home it reports into, so a live producer
    naming a home under this test's tree is this test's to end whatever it has
    written. The standard is the record reap's: a process whose environment
    cannot be read, or that names any other home, is left alone — an unreadable
    environment is not evidence the process is ours, and another home is
    somebody else's producer.
    """
    try:
        wanted = root.resolve()
    except OSError:
        wanted = root
    found: list[int] = []
    for pid, named in _live_watch_producers():
        resolved = _resolve(named)
        if resolved == wanted or wanted in resolved.parents:
            found.append(pid)
    return found


def per_test_reap_pids(root: Path, *, armed: bool) -> list[int]:
    """The pids a per-test reaper signals, for a test that did or did not arm.

    A test marked ``arms_watch_producer`` may have armed a producer that never
    wrote its record, so its reap reads both the records under ``root`` and the
    live producers whose environment names a home under it. An unmarked test
    arms nothing — the shared fixture suppresses arming for it — so its reap is
    the record path alone, and the whole-host process scan the named half costs
    is not paid after every ordinary test.
    """
    return reapable_watch_pids(root, include_named_half=armed)


@pytest.fixture(scope="session", autouse=True)
def reaped_watch_producers(tmp_path_factory):
    """Nothing armed against this run's temporary homes outlives the run.

    Arming is detached by design, so a producer a test starts is not the
    test's child and no teardown of the test's own can be relied on to end it:
    a suite interrupted at a fence leaves its `finally` blocks unrun. This is
    the backstop for the tests that legitimately arm, and it is bound to the
    one moment that always happens.

    Reaping by record is not enough on its own. A record names a producer that
    reached its seat; a producer that died earlier, or one started by a path
    that never wrote a record, is not listed and would survive the reaper in
    silence. So the reaped pids are given a bounded grace to exit and then every
    live ``crew watch`` process naming a home this run created is read from
    ``/proc`` and the session is failed on it, by pid and by home.
    """
    root = tmp_path_factory.getbasetemp()
    yield
    reaped = reapable_watch_pids(root, include_named_half=False)
    for pid in reaped:
        signal_worker(pid, signal.SIGTERM)
    await_exit(reaped)
    leaks = leaked_watch_producers(root)
    if leaks:
        named = ", ".join(f"pid {pid} (RECKON_HOME={home})" for pid, home in leaks)
        pytest.fail(
            "crew watch producers this session armed outlived it: "
            f"{named}. They poll a temporary configuration home the suite is "
            "about to remove; a test that arms a producer must reap it, and the "
            "session fixture's reaper must be able to see it."
        )


def await_exit(pids: list[int], grace: float = _REAP_GRACE_SECONDS) -> None:
    """Wait, bounded, for every pid in ``pids`` to disappear from ``/proc``.

    ``/proc`` rather than ``os.kill(pid, 0)``: a signalled process can linger as
    a zombie only relative to its own parent, and the pids here are detached,
    so their absence from ``/proc`` is the fact that matters.
    """
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not any(Path("/proc", str(pid)).exists() for pid in pids):
            return
        time.sleep(0.05)


@pytest.fixture(autouse=True)
def reap_watch_producers_armed_by_this_test(request, tmp_path, tmp_path_factory):
    """Reap, before the test's temporary homes are pruned, what it armed.

    A detached watch producer is found through the seat record under its
    configuration home. When temporary directories are kept only for failures,
    that home is removed at the test's own end — before the session-scoped
    reaper runs — so the session-end scan is left answering for a producer whose
    record is already gone. Signalling here, at this test's teardown, keeps the
    record in place long enough to attribute the producer; requesting
    ``tmp_path`` makes this fixture finalize before ``tmp_path`` does.

    The record is not the only way to reach a producer. A producer that has been
    armed but has not yet written its record when the test ends is invisible to
    the record-based reap, and would survive this fixture to fail the session-end
    scan. So a test that armed a producer also reaps the live producers whose own
    environment names a home under the base temp tree (``per_test_reap_pids``).
    That named half is a scan of every live process, so it runs only for a test
    marked ``arms_watch_producer``: every other test has arming suppressed and
    nothing of its own to find, and paying the scan after each of them would tax
    the whole suite for a case none of them produce. A producer that escapes
    both halves — one naming a home this test did not create — is still caught
    by the session-end scan.
    """
    yield
    root = tmp_path_factory.getbasetemp()
    armed = request.node.get_closest_marker(ARMING_MARKER) is not None
    reaped = per_test_reap_pids(root, armed=armed)
    for pid in reaped:
        signal_worker(pid, signal.SIGTERM)
    await_exit(reaped)
    preserve_seat_records(root)


# The obligation sweep runs on a daemon thread a producer starts off its own
# transition path, and nothing joins that thread: a sweep can outlive the test
# that triggered it and still be running while the next test replaces the
# modules it reads. Measured on 2026-10-03 at b5f74d36b in a whole-suite half:
# a sweep thread an earlier test started decoded the ledger after
# ``test_append_run_writes_one_run_file.py`` had replaced the decoder with a
# refusal, and that test errored at teardown with the thread's exception — the
# verdict depended on which test ran next. The join is bound to the one moment
# that always happens, so the thread ends with the test that started it; one
# that outlives the bound fails that test by name instead of reading as the
# next test's failure. Requesting ``tmp_path`` and ``monkeypatch`` finalizes
# this fixture before the tree and the configuration home a sweep was started
# against are taken down, so the join sees the same environment the test did.
# A producer that lives inside the watch claim is popped from the registry when
# the claim exits, which can happen while its sweep is still in flight, so the
# registry walk cannot see every live sweep; joining the threads by their own
# name reaches the producers the registry has already dropped.
@pytest.fixture(autouse=True)
def joined_watch_sweeps(request, tmp_path, monkeypatch):
    """No test leaves an obligation sweep thread running for the next test."""
    yield
    import threading

    from reckon.crew import runs as runs_module

    stragglers = runs_module.join_watch_sweeps()
    for thread in list(threading.enumerate()):
        if not thread.name.startswith("reckon-obligations-sweep"):
            continue
        thread.join(runs_module.WATCH_SWEEP_JOIN_SECONDS)
        if thread.is_alive():
            stragglers.append(thread.name)
    if stragglers:
        pytest.fail(
            f"{request.node.nodeid} left obligation sweep threads running past "
            f"their join bound: {', '.join(sorted(stragglers))}"
        )


# The per-test reap walks every ``*.lock`` seat record under the run's root,
# which includes the mirror ``preserve_seat_records`` keeps for the session-end
# reap. A test that forges a process-global reader — ``Path.read_bytes``
# ``json.loads``, ``Path.open`` — and a record mirrored from an earlier test
# then collide at teardown: the reap's attribution read lands on the forgery.
# Measured on 2026-10-03 at c147ccad in one xdist worker: the four teardown
# errors of ``tests/test_append_run_writes_one_run_file.py`` after
# ``tests/test_obligations_snapshot_is_published.py`` were all reads by
# ``reap_watch_producers_armed_by_this_test`` — ``/proc/<pid>/environ`` and a
# mirrored watch record — landing on that file's own forged guards, not on any
# thread. The mirror is read only by the session-end reap, so it is moved aside
# while tests run and restored by a finalizer the session reap outlives.
_SEAT_RECORD_MIRROR_ASIDE = "_seat-records-aside"


def _seat_record_mirror_aside(root: Path) -> Path:
    # A sibling of ``root``, not a child: the reap looks for ``crew/watch``
    # directories anywhere under ``root``, so a hidden mirror that kept that
    # shape would still be read.
    return root.with_name(f"{root.name}{_SEAT_RECORD_MIRROR_ASIDE}")


def _set_aside_seat_record_mirror(root: Path) -> None:
    mirror = root / _SEAT_RECORDS_DIR
    if not mirror.exists():
        return
    aside = _seat_record_mirror_aside(root)
    # Merge into the aside rather than replacing it. The mirror is set aside on
    # every test's setup and put back only once, at session end, so a cycle that
    # discarded the previous aside would leave the restore holding the last
    # test's records alone: every earlier test's records — the ones whose homes
    # the prune has already removed, which the record-based reap cannot reach
    # any other way — would be gone by the time the session-end reap runs.
    shutil.copytree(mirror, aside, dirs_exist_ok=True)
    shutil.rmtree(mirror)


def _restore_seat_record_mirror(root: Path) -> None:
    aside = _seat_record_mirror_aside(root)
    if not aside.exists():
        return
    mirror = root / _SEAT_RECORDS_DIR
    if mirror.exists():
        shutil.rmtree(mirror)
    aside.rename(mirror)


@pytest.fixture(autouse=True)
def seat_records_mirror_is_hidden_from_the_running_tests(tmp_path_factory):
    """Only the session-end reap reads another test's mirrored seat records."""
    _set_aside_seat_record_mirror(tmp_path_factory.getbasetemp())


@pytest.fixture(scope="session", autouse=True)
def seat_record_mirror_is_restored_for_the_session_reap(
    reaped_watch_producers, tmp_path_factory
):
    """Put the mirror back before the session-end reap reads it."""
    yield
    _restore_seat_record_mirror(tmp_path_factory.getbasetemp())


def _live_watch_producers() -> list[tuple[int, Path]]:
    """Every live ``crew watch`` process, with the home its environment names.

    Read from ``/proc`` by argv and environment, never by a command-line
    pattern alone: a pattern matches any process carrying the words, including a
    peer's producer and the shell that ran the scan, while the process's own
    environment names the one home it reports into.
    """
    found: list[tuple[int, Path]] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            environ = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"watch" not in argv or b"--project" not in argv:
            continue
        home = _environ_config_home(environ)
        if home is not None:
            found.append((int(entry.name), home))
    return found


def _environ_config_home(environ: list[bytes]) -> Path | None:
    for item in environ:
        name, _, value = item.partition(b"=")
        if name == b"RECKON_HOME" and value:
            return Path(os.fsdecode(value))
    return None


# The session's temporary root, published for helpers a test calls indirectly.
# A process a test spawns has no pytest fixture to ask for ``tmp_path``, and a
# helper it calls must still place its files in the tree pytest retains and
# prunes rather than the shared system temp directory. The session exports the
# base temp directory's path here, and such a helper reads it when nothing has
# bound a directory for the running test.
TEST_TEMP_ROOT_ENV = "RECKON_TEST_TEMP_ROOT"


@pytest.fixture(scope="session", autouse=True)
def _publish_session_temp_root(tmp_path_factory):
    """Publish the base temp directory for helpers running without a fixture."""
    root = tmp_path_factory.getbasetemp()
    previous = os.environ.get(TEST_TEMP_ROOT_ENV)
    os.environ[TEST_TEMP_ROOT_ENV] = str(root)
    yield root
    if previous is None:
        os.environ.pop(TEST_TEMP_ROOT_ENV, None)
    else:
        os.environ[TEST_TEMP_ROOT_ENV] = previous


# The root a dispatched run's scratch directory is created beneath. Dispatch
# honours ``RECKON_WORKER_SCRATCH_ROOT`` so a caller can own the root; without
# an override it resolves to the node's real ``/tmp/reckon-crew-scratch``, a
# node-local directory shared by every session on the machine, where an entry
# a test wrote is owned by nobody and removed by nothing. The session points
# the override at the base temp tree pytest retains and prunes, so scratch a
# dispatched run creates dies with the session instead of accumulating in the
# shared root. Subprocesses inherit the assignment with the rest of the
# environment, which is what reaches a dispatch a test drives indirectly.


@pytest.fixture(scope="session", autouse=True)
def _publish_worker_scratch_root(tmp_path_factory):
    """Point run scratch beneath the session's base temp for the whole session."""
    root = tmp_path_factory.getbasetemp() / WORKER_SCRATCH_ROOT_NAME
    previous = os.environ.get(WORKER_SCRATCH_ROOT_ENV)
    os.environ[WORKER_SCRATCH_ROOT_ENV] = str(root)
    yield root
    if previous is None:
        os.environ.pop(WORKER_SCRATCH_ROOT_ENV, None)
    else:
        os.environ[WORKER_SCRATCH_ROOT_ENV] = previous


# Dispatch refuses when the scratch root's filesystem is short of space, and
# the session places that root under pytest's base temp, so every test that
# dispatches would read the free space of whatever disk holds the base temp:
# on a shared node whose /tmp other processes have filled, the whole dispatch
# population fails on the host rather than the code. The check is answered for
# every test except the module that drives it with a fabricated filesystem.
# A dispatch a test drives through a subprocess still reads the real disk.
_HEADROOM_SUBJECT_MODULES = frozenset(
    {
        "test_dispatch_refuses_without_tmp_headroom",
        "test_the_scratch_floor_is_announced_with_its_owners",
    }
)


@pytest.fixture(autouse=True)
def _answered_scratch_headroom(request, monkeypatch):
    """Answer the scratch headroom check unless it is the test's own subject."""
    if request.module.__name__.rsplit(".", 1)[-1] in _HEADROOM_SUBJECT_MODULES:
        return
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    monkeypatch.setattr(
        dispatch_plan_module,
        "require_worker_scratch_headroom",
        lambda config: {"free_bytes": 1, "floor_bytes": 0},
    )


def make_temp_config_home(
    prefix: str,
    *,
    directory: Path | None = None,
) -> Path:
    """A throwaway configuration home a test created, registered for attribution.

    With ``directory`` given — the requesting test's ``tmp_path`` — the home is
    created inside it, so pytest's retention removes it with the rest of that
    tree. Without one the home is created under the system temp directory and
    its prefix is recorded instead: two tests must place a home where the
    arming guard does not look — the one that shows arming proceeding for an
    ordinary home, and the one that shows a record under another home is
    refused. Those cannot live under the pytest base temp directory, because
    that directory is exactly what the guard treats as a throwaway, and each
    removes its own home when it is done. Recording the prefix keeps such a
    home attributable anyway: a producer still naming one after the reaper ran
    is this run's leak even though the directory sat outside the base temp tree
    and the test has since removed it.
    """
    _TEST_TEMP_HOME_PREFIXES.add(prefix)
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=directory))


def _home_is_test_owned(home: Path, base: Path) -> bool:
    """True when ``home`` is a configuration home this run created."""
    try:
        resolved = home.resolve()
    except OSError:
        resolved = home
    if resolved == base or base in resolved.parents:
        return True
    temp = Path(tempfile.gettempdir())
    if home.parent == temp:
        return any(home.name.startswith(prefix) for prefix in _TEST_TEMP_HOME_PREFIXES)
    return False


def real_store_home() -> Path:
    """The workstation's real configuration home, as the running code resolves it.

    Resolve a separate environment mapping without ``RECKON_HOME``. The
    process environment stays isolated while background dispatch or promotion
    threads run, including during a guard's read of the operator's directory.
    The resolver also covers a legacy ``~/docs-server`` installation.
    """
    from reckon import _store

    environment = dict(os.environ)
    environment.pop("RECKON_HOME", None)
    return _store._config_home(env=environment)


FIXTURE_PROJECTS = {
    "alpha",
    "promotion-fixture",
    "session-duties-fixture",
    "concurrent-dispatch-fixture",
}


def real_crew_live_directory() -> Path:
    """The operator pointer directory, resolved without redirecting test writers."""
    return real_store_home() / "crew" / "live"


def fixture_pointers(
    directory: Path | None = None, *, include_names=()
) -> dict[str, dict]:
    """Snapshot fixture names, exact contents and modification times, read-only."""
    directory = real_crew_live_directory() if directory is None else directory
    found = {}
    for path in sorted(directory.glob("*.json")):
        try:
            with path.open("rb") as stream:
                content = stream.read()
                modified = os.fstat(stream.fileno()).st_mtime_ns
        except FileNotFoundError:
            continue
        record = json.loads(content)
        if path.name in include_names or (
            isinstance(record, dict) and record.get("project") in FIXTURE_PROJECTS
        ):
            found[path.name] = {
                "project": record.get("project") if isinstance(record, dict) else None,
                "content": content,
                "mtime_ns": modified,
            }
    return found


def assert_fixture_pointers_unchanged(before: dict, after: dict) -> None:
    """Refuse any added fixture pointer or changed content or modification time."""
    added = sorted(after.keys() - before.keys())
    changed = sorted(
        name for name in after.keys() & before.keys() if after[name] != before[name]
    )
    assert not added and not changed, (
        f"fixture pointers leaked: added={added}, changed={changed}"
    )


def real_store_is_not_a_fixture_target(store: Path) -> None:
    """Refuse a fixture whose target IS the workstation's real configuration home.

    Every test runs against a temporary ``RECKON_HOME``; a fixture that names
    the real store as its target bypasses that isolation and writes where the
    operator's own state lives. A fixture that must watch the real store (to
    fire on an escaped write) reads it through ``real_store_home`` and asserts
    here that its own store is elsewhere.
    """
    real = real_store_home().resolve()
    assert Path(store).resolve() != real, (
        f"the fixture targets the real configuration home {real}; a test's store "
        "must be a temporary home, never the workstation's own"
    )


def producers_naming_home(home: Path) -> list[tuple[int, Path]]:
    """Live ``crew watch`` producers whose own environment names ``home``.

    The binding a caller asserts against is the configuration home, not a
    project or an argv pattern: under a parallel run a peer's producer for the
    same project is a different fact, and a scan that cannot tell the two apart
    fails on whatever else the host happens to be running.
    """
    try:
        wanted = home.resolve()
    except OSError:
        wanted = home
    return [
        (pid, named)
        for pid, named in _live_watch_producers()
        if _resolve(named) == wanted
    ]


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def leaked_watch_producers(base: Path) -> list[tuple[int, Path]]:
    """Live ``crew watch`` producers still naming a home this run created.

    A stored seat record is a claim about the past — the pid it names may since
    have exited and been reused — so liveness is read from the process itself.
    A producer naming an ordinary home, or one belonging to a peer session, is
    not this run's and is left alone.
    """
    return [
        (pid, home)
        for pid, home in _live_watch_producers()
        if _home_is_test_owned(home, base)
    ]


# A session given an explicit ``--basetemp`` removes and recreates that
# directory at startup, and this suite's reaper then signals every crew watch
# producer whose home lies under the same root. Two sessions sharing one
# basetemp therefore destroy each other's fixtures. The lock below admits one
# holder at a time, so a second session is refused before pytest removes
# anything. Sequential reuse is unaffected: an exited session releases the
# lock, and a lock whose pid is dead is taken over.
#
# The lock is a file beside the basetemp directory, never inside it, because
# the directory it guards is exactly what a session removes at startup.

_BASETEMP_LOCK_SUFFIX = ".lock"

# A lock present but not yet readable is a session mid-acquisition, not a
# stale lock to be taken over. The writer links a fully written file into
# place, so at rest the lock is always readable; the window still to guard is
# a lock another process created but has not finished writing, or one left by
# an interrupted write. Such a lock is refused while it is younger than this,
# and unlinked as stale once it is older.
_LOCK_PARTIAL_GRACE_SECONDS = 5.0


class BasetempInUseError(Exception):
    """A live session already holds the basetemp this one was given."""

    def __init__(self, basetemp: Path, holder_pid: int | None) -> None:
        self.basetemp = basetemp
        self.holder_pid = holder_pid
        if holder_pid is None:
            detail = (
                "--basetemp: a lock is being written by a session that has not "
                "yet named itself"
            )
        else:
            detail = f"--basetemp {basetemp} is held by a live pytest session (pid {holder_pid})"
        super().__init__(
            f"{detail}. A second session on the same basetemp removes "
            "and recreates it at startup, destroying the running session's "
            "fixtures; give this session its own basetemp."
        )


def basetemp_lock_path(basetemp: Path) -> Path:
    """The lock guarding ``basetemp``: a sibling file, never inside it."""
    return basetemp.parent / (basetemp.name + _BASETEMP_LOCK_SUFFIX)


def _lock_record(lock: Path) -> dict | None:
    """The lock's decoded holder record, or ``None`` if it is not readable yet."""
    try:
        value = json.loads(lock.read_text() or "{}")
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _lock_holder_pid(lock: Path) -> int | None:
    record = _lock_record(lock)
    if record is None:
        return None
    pid = record.get("pid")
    return pid if isinstance(pid, int) and pid > 0 else None


def _lock_holder(lock: Path) -> tuple[int, int | None] | None:
    """The holder's pid and recorded start time, or ``None`` when unreadable."""
    record = _lock_record(lock)
    if record is None:
        return None
    pid = record.get("pid")
    if not (isinstance(pid, int) and pid > 0):
        return None
    start = record.get("start")
    return (pid, start if isinstance(start, int) else None)


def _process_start_time(pid: int) -> int | None:
    """Field 22 of ``/proc/<pid>/stat``: the process's start time in clock ticks.

    The executable name (field 2) may contain spaces and parentheses, so the
    fields after it are read from after the last ``)``. The returned value is
    fixed for the life of the process, so it distinguishes a live holder from
    an unrelated process that has since reused its pid. ``None`` when the file
    cannot be read (the process is gone, or is not ours).
    """
    try:
        stat = Path("/proc", str(pid), "stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        tail = stat[stat.rindex(")") + 2 :]
    except ValueError:
        return None
    fields = tail.split()
    index = 22 - 3  # ``tail`` begins at field 3 (state); starttime is field 22.
    if len(fields) <= index:
        return None
    try:
        return int(fields[index])
    except ValueError:
        return None


def _process_is_alive(pid: int) -> bool:
    """Whether ``pid`` names a process that has not exited.

    ``os.kill(pid, 0)`` is the check: it raises ``ProcessLookupError`` for a
    pid the kernel holds no process for, ``PermissionError`` for a live process
    that is not ours, and returns otherwise. The last two both mean the pid is
    live, which is what the lock cares about.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _holder_is_live(holder: tuple[int, int | None]) -> bool:
    """Whether the lock's holder is the same still-running process that took it.

    A pid alone is not the identity: the kernel reuses pids, so a lock left by
    a killed session whose number an unrelated process now carries would refuse
    its basetemp forever. The holder records its start time beside its pid, and
    a live pid whose start time no longer matches is a different process — the
    lock is stale and is taken over. When either side has no start time to
    compare (a lock written before this field existed, or a ``/proc`` read that
    is not permitted), the pid being alive is the only evidence there is.
    """
    pid, recorded = holder
    if not _process_is_alive(pid):
        return False
    if recorded is None:
        return True
    current = _process_start_time(pid)
    if current is None:
        return True
    return recorded == current


def _lock_is_young(lock: Path) -> bool:
    """Whether ``lock`` was written less than ``_LOCK_PARTIAL_GRACE_SECONDS`` ago."""
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return False
    return age < _LOCK_PARTIAL_GRACE_SECONDS


def _link_lock(lock: Path, basetemp: Path) -> None:
    """Create ``lock`` atomically, fully written, or fail if it already exists.

    The holder's record is written to a temporary sibling and linked into place
    with ``os.link``, which is atomic and refuses an existing target. The lock
    path therefore never exists without the holder's pid and start time: a
    reader that opens it mid-acquisition cannot see a half-written record and
    mistake it for a lock it may take.
    """
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "start": _process_start_time(os.getpid()),
            "basetemp": str(basetemp),
        }
    )
    staging = lock.with_name(f"{lock.name}.{os.getpid()}.tmp")
    try:
        with open(staging, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.link(staging, lock)
    finally:
        with contextlib.suppress(FileNotFoundError):
            staging.unlink()


def acquire_basetemp_lock(basetemp: Path) -> Path:
    """Take the lock beside ``basetemp``, or refuse when a live session holds it.

    ``os.link`` of a fully written sibling is the atomic step that decides
    ownership. A lock already present is refused when its holder is still the
    process that took it, or when it is too young to read and may be mid-write;
    a stale lock — its pid dead, or its pid reused by a different process — is
    removed and the acquisition retried, so a session that crashed without
    releasing is taken over rather than blocking reuse.
    """
    lock = basetemp_lock_path(basetemp)
    while True:
        try:
            _link_lock(lock, basetemp)
            return lock
        except FileExistsError:
            holder = _lock_holder(lock)
            if holder is not None and _holder_is_live(holder):
                raise BasetempInUseError(basetemp, holder[0]) from None
            if holder is None and _lock_is_young(lock):
                raise BasetempInUseError(basetemp, None) from None
            with contextlib.suppress(FileNotFoundError):
                lock.unlink()
            continue


def release_basetemp_lock(lock: Path) -> None:
    """Drop ``lock`` if this process still holds it."""
    if _lock_holder_pid(lock) != os.getpid():
        return
    with contextlib.suppress(FileNotFoundError):
        lock.unlink()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"{ARMING_MARKER}: the test owns and reaps a real watch producer",
    )
    config.addinivalue_line(
        "markers",
        f"{BROWSER_MARKER}: the test is in a module that imports the browser harness",
    )
    basetemp = getattr(config.option, "basetemp", None)
    if not basetemp:
        return
    resolved = Path(os.path.abspath(basetemp))
    _GUARD_STATE["allowed_root"] = resolved
    install_cache_root_guard()
    try:
        lock = acquire_basetemp_lock(resolved)
    except BasetempInUseError as refused:
        raise pytest.UsageError(str(refused)) from None
    config.add_cleanup(lambda: release_basetemp_lock(lock))


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    for item in items:
        module = getattr(item, "module", None)
        name = getattr(module, "__name__", "").rsplit(".", 1)[-1]
        if name in _PRODUCER_LIFECYCLE_MODULES:
            item.add_marker(getattr(pytest.mark, ARMING_MARKER))
        if module_reaches_the_browser_harness(module):
            item.add_marker(getattr(pytest.mark, BROWSER_MARKER))
    _run_cache_root_guard_last(items)


# The module whose test reads the leak record the wrapper has built all session,
# so it runs after every module whose fixtures could leak. Collected in place it
# would run before the module-scoped fixtures it exists to watch.
_CACHE_ROOT_GUARD_MODULE = "test_no_test_resolves_the_real_cache"


def _run_cache_root_guard_last(items: list[pytest.Item]) -> None:
    """Move the cache-root guard test after every other collected item."""
    guard = [
        item
        for item in items
        if getattr(getattr(item, "module", None), "__name__", "").rsplit(".", 1)[-1]
        == _CACHE_ROOT_GUARD_MODULE
    ]
    if not guard:
        return
    rest = [item for item in items if item not in guard]
    items[:] = rest + guard


# The variable a caller sets to own uv's cache. uv reads ``XDG_CACHE_HOME``
# for its default location, so redirecting the cache home moves uv's cache with
# it and a wheel build then cannot resolve its backend from the shared store.
UV_CACHE_DIR_ENV = "UV_CACHE_DIR"


def _uv_cache_dir_before_the_redirect() -> Path:
    """uv's own cache directory, as it resolves before ``XDG_CACHE_HOME`` moves."""
    already = os.environ.get(UV_CACHE_DIR_ENV)
    if already:
        return Path(already)
    cache_home = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "uv"


@pytest.fixture(scope="session", autouse=True)
def session_cache_roots_are_isolated(tmp_path_factory):
    """Keep every ``_store.cache_root`` resolution inside the session temp tree.

    pytest sets a session-scoped fixture up before a module-scoped one, so this
    runs before the module-scoped fixture that renders the SPA and builds a
    ledger index. The mechanism follows ``_store.cache_root``'s own order:
    ``XDG_CACHE_HOME`` is the one lever every kind reads, so it alone is moved;
    no per-kind override is set and ``RECKON_HOME`` is left as found, because a
    test that steers a root through ``cache_root``'s environment — the kinds
    read before the cache home included — must still steer it, and an override
    the fixture set would outrank the ``RECKON_HOME`` the test chose.

    uv's cache would move with ``XDG_CACHE_HOME``, so its own directory is
    pinned first, which a wheel build needs to resolve its backend. A caller
    that already owns ``UV_CACHE_DIR`` keeps what it set.
    """
    root = tmp_path_factory.mktemp("session-cache")
    assignments = {"XDG_CACHE_HOME": str(root)}
    if not os.environ.get(UV_CACHE_DIR_ENV):
        assignments[UV_CACHE_DIR_ENV] = str(_uv_cache_dir_before_the_redirect())
    previous = {name: os.environ.get(name) for name in assignments}
    os.environ.update(assignments)
    # Every worker's own base temp is the tree its resolutions must stay in.
    _GUARD_STATE["allowed_root"] = tmp_path_factory.getbasetemp()
    try:
        yield Path(root)
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        leaks = cache_root_leaks()
        if leaks:
            raise AssertionError(cache_root_leak_report())


# ── The operator's mount registry, read before any test override ───────────
#
# A session-scoped fixture that read ``flight.mounted_project_docs()`` at its own
# setup resolved the mounts file through whatever configuration home was in
# force when it first ran. Under xdist that can be a peer's throwaway home, so
# the leak scan in tests/test_split_existing_runs.py could watch an empty
# registry and fire its vacuity guard on a fixture-order accident rather than a
# defect. The registry the scan must consult is the operator's, so its path is
# captured here at import — before any fixture replaces RECKON_HOME or
# RECKON_MOUNTS_PATH.
WORKSTATION_MOUNTS_PATH = _mounts_path()


def workstation_mounts() -> dict[str, Path]:
    """Every mounted project's docs directory, from the import-time path.

    Delegates to ``reckon.flight.mounted_project_docs`` with the captured mounts
    file, so the registry the leak scan reads is the operator's rather than the
    one the configuration home in force now points at — a test that has replaced
    that home still reads the operator's own registry. The at-least-one-project
    guard lives with the caller, which fires it rather than watching an empty
    set in silence.
    """
    return mounted_project_docs(WORKSTATION_MOUNTS_PATH)


@pytest.fixture(scope="session", autouse=True)
def held_reckon_home(tmp_path_factory):
    """A crew home that holds between tests, not only during one.

    The per-test isolation narrows ``RECKON_HOME`` for the length of a test and
    restores the previous value when the test ends. Anything a test leaves
    running — a worker reaper, a landing or promotion thread, a watch — then
    resolves the configuration home with no override in force, which on the
    operator's machine is their real ``~/.config/reckon``: the process writes a
    live pointer and a watch event into a crew store that is not the one its
    fixtures named, and a real admission pass can read that pointer and launch
    a worker for a fixture run. Seating one temp home for the whole session
    means every resolution outside a test's own override lands in a directory
    the session owns, so nothing this process writes reaches the operator's
    store whatever it leaves behind.

    Session-scoped rather than function-scoped for the same reason: a fixture
    scoped wider than a test would not see a function-scoped override, and the
    gap this closes is precisely the one no function-scoped fixture covers.

    The seat is deliberately not restored at the end of the session. A
    non-daemon thread a test started keeps the interpreter alive after the
    session's fixtures are torn down, so restoring the previous value there
    would hand that thread the operator's home again — the same gap, moved to
    the one moment nothing else covers it.
    """
    home = tmp_path_factory.mktemp("held-reckon-home")
    os.environ["RECKON_HOME"] = str(home)
    return home


@pytest.fixture(autouse=True)
def isolated_reckon_home(request, tmp_path_factory, monkeypatch):
    """Isolate app and user-unit configuration for each test; suppress arming."""
    home = tmp_path_factory.mktemp("reckon-home")
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    (home / "fleet-state").mkdir()
    monkeypatch.setenv("FLEET_STATE_DIR", str(home / "fleet-state"))
    # The harness's live-session records live under the real home; a test reads
    # an empty directory of its own unless it writes records there itself.
    monkeypatch.setenv("RECKON_HARNESS_SESSIONS_DIR", str(home / "harness-sessions"))
    # A fleet supervisor started by a test keeps its session temp in the test's
    # home rather than the node's real /dev/shm.
    monkeypatch.setenv("FLEET_SESSION_TMP_ROOT", str(home / "shm"))
    monkeypatch.setenv(
        WATCH_ARMING_ENV,
        "on" if request.node.get_closest_marker(ARMING_MARKER) else "off",
    )
    return home


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A test's own configuration home; overrides the session default set by the
    # autouse ``isolated_reckon_home`` with a path under the test's own tmp_path.
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    return config_home


def test_shared_home_fixture_never_targets_the_real_store(home: Path) -> None:
    """The shared fixture hands a test a temporary home, never the operator's."""
    real_store_is_not_a_fixture_target(home)


@pytest.fixture()
def a_running_session():
    """Publish the census pair that makes a session read as running.

    The fleet answers whether a session runs from the session-host census: a
    live host names its owner process, and the harness's own record names the
    session that process carries. A test that needs a running coordinator
    publishes both, naming this test process as the owner so the census keeps
    the host, and names no follower child: a running session is answered before
    its follower is armed.
    """
    from reckon.crew import harness_sessions, run_paths, session_host

    def seed(session: str, *, pid: int | None = None) -> str:
        owner_pid = os.getpid() if pid is None else pid
        directory = harness_sessions.sessions_dir()
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{owner_pid}.json").write_text(
            json.dumps({"sessionId": session, "pid": owner_pid, "name": session}),
            encoding="utf-8",
        )
        census = run_paths.crew_home() / "session-hosts"
        census.mkdir(parents=True, exist_ok=True)
        stem = f"{owner_pid}-{session}"
        (census / f"{stem}.json").write_text(
            json.dumps(
                {
                    "pid": owner_pid,
                    "owner": {
                        "pid": owner_pid,
                        "start_time": session_host.process_start_time(owner_pid) or "",
                    },
                    "children": [],
                    "waiting_for_dispatch": True,
                    "updated_at": "",
                }
            ),
            encoding="utf-8",
        )
        return stem

    return seed


@pytest.fixture(scope="session", autouse=True)
def isolated_claude_skills_dir(tmp_path_factory):
    """No test's sync or doctor reads or writes the real ~/.claude/skills.

    ``reckon sync`` links the session-host plugin into the personal skills
    directory and ``reckon doctor`` reads it back. Without an override both
    resolve the operator's real ``~/.claude/skills``, so a test that exercises
    either moves, repoints or reports on the operator's own skill links and its
    outcome then depends on ambient state. The override is set for the whole
    session rather than for one test: a fixture scoped wider than a test — a
    module- or session-scoped fixture that runs sync — would not see a
    function-scoped override and would reach the real directory.

    The directory is made under the session's base temp tree rather than a
    test's own ``tmp_path``: a fixture that added an entry to ``tmp_path`` would
    change what a test listing or comparing that directory sees.
    """
    skills = tmp_path_factory.mktemp("claude-skills")
    previous = os.environ.get(CLAUDE_SKILLS_DIR_ENV)
    os.environ[CLAUDE_SKILLS_DIR_ENV] = str(skills)
    try:
        yield skills
    finally:
        if previous is None:
            os.environ.pop(CLAUDE_SKILLS_DIR_ENV, None)
        else:
            os.environ[CLAUDE_SKILLS_DIR_ENV] = previous


@pytest.fixture(scope="session", autouse=True)
def _refuse_real_scheduler(tmp_path_factory):
    """Put a refusing stub for every scheduler verb first on PATH for the session.

    A test that provides its own recording scheduler prepends its own directory
    later, so its stub takes precedence and this one is never reached; a test
    that reaches a scheduler verb without providing one hits this stub instead,
    which records the reach and exits non-zero rather than letting the real
    client run.
    """
    directory = tmp_path_factory.mktemp("scheduler-shim")
    for verb in _SCHEDULER_VERBS:
        stub = directory / verb
        stub.write_text(_REFUSING_SCHEDULER_STUB, encoding="utf-8")
        stub.chmod(0o755)
    log = os.environ.get(_SCHEDULER_REACH_LOG_ENV)
    if not log:
        log = str(directory / "reached.tsv")
    os.environ[_SCHEDULER_REACH_LOG_ENV] = log
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join([str(directory), previous])
    try:
        yield Path(log)
    finally:
        os.environ["PATH"] = previous


def reached_allocation_verbs(nodeid: str, log_text: str) -> list[str]:
    """The refused allocation verbs a test reached, each rendered as 'verb argv'.

    The guard stub appends one ``<test id>\\t<verb argv>`` line per refusal.
    Only the allocation verbs are returned: a read-only probe is recorded but
    does not fail the test that made it, so the guard refuses an allocation
    reach without turning an unrelated liveness probe red.
    """
    prefix = f"{nodeid} "
    reached: list[str] = []
    for line in log_text.split("\n"):
        if not line.startswith(prefix):
            continue
        verb_argv = line.split("\t", 1)[-1]
        if verb_argv.split(" ", 1)[0] in _ALLOCATION_VERBS:
            reached.append(verb_argv)
    return reached


@pytest.fixture(autouse=True)
def _fails_on_a_reached_scheduler(request, _refuse_real_scheduler):
    """Fail the test that reached an allocation verb it did not provide.

    The guard stub records every reach as it refuses; this reads back the
    allocation reaches attributed to this test and names the verb and its argv,
    so a forgotten recording scheduler surfaces as the assertion that names it
    rather than as a downstream failure. A read-only probe the test made is
    recorded but does not fail it.
    """
    yield
    log = _refuse_real_scheduler
    if not log.exists():
        return
    reached = reached_allocation_verbs(
        request.node.nodeid, log.read_text(encoding="utf-8")
    )
    if reached:
        raise AssertionError(
            "this test reached a scheduler verb it did not provide: "
            + "; ".join(reached)
            + " — provide a recording scheduler on PATH, or place into a held "
            "reservation, so no real scheduler client is run."
        )
