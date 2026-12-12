"""The run ledger: promotion, recovery, session reuse and measured effort.

Every test here is hermetic. ``RECKON_HOME`` moves the transient crew directory
into a temp tree, the repository is a real but throwaway git repo, and no test
spawns a harness — the one dispatch path that would substitutes a launcher. The
split under test is the point of most assertions: nothing transient may land in
a working tree, and nothing durable may live only in the cache.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import _store, calibration, capabilities, crew, flight, ledger
from reckon.cli import main as cli_main
from reckon.crew import review as review_module
from tests.real_home_traces import traces_naming

CONFIG = {
    "default_backend": "alpha",
    "backends": {
        "alpha": {
            "launch": "cli",
            "command": "codex",
            "model": "some-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "session_reuse": True,
            "time_budget": "25m",
        },
        "native": {"launch": "in-harness", "time_budget": "25m"},
    },
    "roles": {"implement": {}, "inline": {"backend": "native"}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

FIXTURES = Path(__file__).parent / "fixtures" / "backends"
PROJECT = "proj"
SESSION_ID = "019ff509-8a60-7723-94fd-65942a6d8faa"


def _assert_run_file(project: str, root: Path, record: dict) -> Path:
    """Verify the complete promoted record in its own canonical file."""
    path = root / "docs" / "state" / project / "runs" / f"{record['run_id']}.json"
    assert path.read_text() == ledger.serialize_run(record)
    assert "store_write" not in json.loads(path.read_text())
    return path


# The complete observed row keeps checkout routing independent of which
# promotion fields are populated. A smaller synthetic mapping would not pin
# the boundary that a full promotion record crosses.
MISROUTED_PROMOTED_ROW = json.loads(
    r"""
{
  "run_id": "r-20260903T151345329064-n-a-spend-hold-expires",
  "plan": "sn-west-catalog-release",
  "section": "entry-gate",
  "node": "n-a-spend-hold-expires",
  "node_definition": {
    "done_when": "a test proves a hold built from a rejection whose text names a reset time stores that time and reads as expired once it passes, a second test proves a hold whose reset time is unknown does not block indefinitely but is re-probed, and uv run --project . pytest tests/test_budget.py -q exits 0",
    "estimated_hours": 2.0,
    "goal": "Make a budget hold derived from a provider rejection record the reset time the rejection itself states, so the hold expires on its own, because a hold written from a refusal currently stores no reset time at all and only a served run writes a budget record while a hold blocks every run, which leaves it self-sustaining and refusing a lane the provider is serving",
    "id": "n-a-spend-hold-expires",
    "manifest_path": "/home/ITER/mcintos/.config/reckon/crew/reports/a-spend-hold-expires.json",
    "plan": "sn-west-catalog-release",
    "requires_decisions": [],
    "role": "implement",
    "section": "entry-gate",
    "spec_level": "exact",
    "time_budget": "50m",
    "write_paths": [
      "reckon/budget.py",
      "reckon/ledger.py",
      "tests/test_budget.py"
    ]
  },
  "role": "implement",
  "spec_level": "exact",
  "member": "impl-reckonbudget",
  "backend": "claude",
  "local": false,
  "agent": {
    "alias": "sonnet 5",
    "backend": "claude",
    "effort": "medium",
    "launch": "cli",
    "model": "claude-sonnet-5",
    "sandbox": "worktree-full"
  },
  "dispatched_at": "2026-09-03T15:13:49Z",
  "completed_at": "2026-09-03T15:14:45.180Z",
  "completed_at_source": "terminal_event",
  "worker_seconds": 49,
  "worker_seconds_source": "stream_events",
  "wall_seconds": 56,
  "stalled": false,
  "time_budget": "50m",
  "base_sha": "2322564aa326bcbb6d124608c62c845b1201a119",
  "commits": [],
  "changed_lines": null,
  "tests_added": null,
  "gate": "failed",
  "gate_check": null,
  "suite_delta": null,
  "failure_classification": "correct-refusal",
  "outcome": "a reckon session dispatched a broader node on the same two files five seconds later, so this one yields: the owning project holds the plan record and its goal generalises to any exhaustion judgement outliving its evidence, while this node only parsed the stated reset time",
  "manifest_path": "/home/ITER/mcintos/.config/reckon/crew/reports/a-spend-hold-expires.json",
  "scope_changed": false,
  "session_id": "f79953c7-d26c-4be1-89b0-0bd8d256afb4",
  "budget": {
    "cost_usd": null,
    "detail": "no events yet",
    "headroom": "unknown",
    "rate_limit_period_minutes": null,
    "rate_limit_type": null,
    "refusal": false,
    "resets_at": null,
    "surpassed_threshold": null,
    "threshold_status": null,
    "tokens": null,
    "utilisation_pct": null
  },
  "lineage": null,
  "shadow_controlled": null,
  "shadow_patch": "",
  "unreconciled_override": {
    "grace": "5m",
    "requested": true,
    "waived_runs": []
  },
  "attempt": 1,
  "attempt_kind": "dispatch",
  "no_commit": "stopped in favour of the repository owner's own node on the same file",
  "execution_fit": {
    "allowed": true,
    "execution_capable": true,
    "matched_measure": "pytest tests/test_budget.py",
    "override": false,
    "role": "implement",
    "status": "compatible"
  }
}
"""
)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """Point the transient crew directory at a temp tree."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    # A read body runs on a worker thread under a deadline, and a whole-project
    # read on a loaded node can outrun the production default and be reported
    # as an unknown (storage-slow) result rather than a payload. The tests here
    # assert what each view returns, so the bound is raised generously for them
    # while staying under the suite's own per-test timeout.
    monkeypatch.setenv("RECKON_MCP_READ_DEADLINE_SECONDS", "240")
    return config_home


@pytest.fixture()
def outside_home(tmp_path, monkeypatch):
    """A default crew home the test owns, so a peer's live write is invisible.

    ``RECKON_HOME`` moves the crew's own resolution into the ``home`` fixture's
    temp tree. A write that resolves the default home instead — a home resolved
    past the patch, which is how a fixture pointer once reached the workstation's
    live directory — lands under ``HOME/.config/reckon``. Redirecting ``HOME``
    here makes that fallback test-owned: another session rewriting the shared
    live directory can no longer change an assertion, while such a write still
    lands where the outside-state guard looks, so the guard keeps its teeth.
    """
    userhome = tmp_path / "userhome"
    (userhome / ".config" / "reckon" / "crew" / "live").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(userhome))
    return userhome / ".config" / "reckon"


@pytest.fixture()
def repo(tmp_path):
    """A throwaway git repository with a docs tree and the fleet script."""
    root = tmp_path / "repo"
    (root / "skills" / "reckon-build" / "scripts").mkdir(parents=True)
    source = (
        Path(__file__).parents[1]
        / "skills"
        / "reckon-build"
        / "scripts"
        / "worktree_fleet.py"
    )
    (root / "skills" / "reckon-build" / "scripts" / "worktree_fleet.py").write_text(
        source.read_text()
    )
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "state" / PROJECT / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n"
    )
    (root / "reckon").mkdir()
    (root / "reckon" / "target.py").write_text("value = 1\n")
    (root / "other.py").write_text("outside = 1\n")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "worker@example.invalid"],
        ["config", "user.name", "Worker"],
        ["add", "docs", "skills", "reckon", "other.py"],
        ["commit", "-q", "-m", "chore: seed"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    return root


def _node(**overrides) -> crew.TaskNode:
    fields = {
        "id": "node-a",
        "goal": "record the launch matrix for one backend",
        "plan": "plan-a",
        "section": "§3",
        "done_when": "uv run pytest tests/test_backends.py reports 28 passed",
        "write_paths": ["reckon/target.py"],
        "time_budget": "20m",
        "spec_level": "exact",
    }
    fields.update(overrides)
    return crew.TaskNode(**fields)


# The launcher in _dispatch records the pytest process as the run's worker, so
# a promotion of one of these fixtures is admitted only with the live-run waiver
# an operator would give. What each case asserts is the ledger row a promotion
# writes. No helper wraps the calls, so the one reason is stated here and passed
# at each promotion whose recorded pid is alive.
_PLUMBING_WAIVER = (
    "the pytest process stands in for the worker; this fixture exercises "
    "promotion plumbing"
)


def _dispatch(repo, *, fixture: str | None = None, launcher=None, **kwargs) -> dict:
    node_kwargs = kwargs.pop("node_kwargs", {})
    node_id = str(node_kwargs.get("id") or "node-a")
    record = crew.dispatch(
        node=_node(**node_kwargs),
        project=PROJECT,
        repo=repo,
        config=CONFIG,
        session=kwargs.pop("session", f"sess-{node_id}"),
        launcher=launcher
        or (lambda plan, *, log_path, stderr_path, prompt_path: os.getpid()),
        **kwargs,
    )
    if fixture:
        Path(record["log_path"]).write_text((FIXTURES / fixture).read_text())
    return record


def _deliver(record: dict, *, status: str = "complete") -> None:
    """Write the manifest that is the worker's real delivery."""
    manifest = Path(record["manifest_path"])
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(f"node: {record['node']['id']}\nstatus: {status}\n")


def _commit_work(record: dict) -> str:
    """Commit the run's declared work in its own worktree and return its revision.

    A promotion cites what the run made beyond its base and refuses a citation
    of the base itself, so a fixture that would cite the base must first make a
    commit, as a real run does. The commit is made in the worktree the dispatch
    gave the run, because that is the history the promotion measures a citation
    against: a run's work is what it committed on its own line, not what the
    registered checkout happens to hold. The path is inside the dispatched
    node's declared write scope so the promotion's boundary check sees work the
    run was allowed to make.
    """
    worktree = Path(record["worktree"])
    (worktree / "reckon" / "target.py").write_text("value = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "reckon/target.py"],
        cwd=worktree,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "feat: the run's declared work"],
        cwd=worktree,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_ledger(repo: Path) -> None:
    """Create the project ledger a promotion or a read surface resolves.

    A promotion writes a per-run file and leaves the aggregate alone, so a test
    that reads the aggregate must create it first: the fixture checkout carries
    no ledger until something writes one, and an append no longer creates it.
    """
    ledger.write(PROJECT, {"members": [], "runs": [], "holds": []}, 0, root=repo)
    subprocess.run(
        ["git", "add", f"docs/state/{PROJECT}/crew.json"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "test: seed an empty project ledger"],
        cwd=repo,
        check=True,
        capture_output=True,
    )


_UNREVIEWED_PROMOTION_WAIVED = (
    "the fixture exercises promotion plumbing rather than reviewing this run; "
    "the review lifecycle has its own coverage"
)


def _timestamp_stream(
    record: dict,
    *,
    first: str,
    last: str,
    input_tokens: int = 100,
    output_tokens: int = 10,
    session_id: str = SESSION_ID,
) -> None:
    events = [
        json.loads(line) for line in Path(record["log_path"]).read_text().splitlines()
    ]
    events[0]["thread_id"] = session_id
    events[0]["timestamp"] = first
    events[-1]["timestamp"] = last
    events[-1]["usage"]["input_tokens"] = input_tokens
    events[-1]["usage"]["output_tokens"] = output_tokens
    Path(record["log_path"]).write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )


def _kill(record: dict) -> None:
    """Record the run's worker as a pid that cannot be running.

    A run reads its worker's liveness from the record the supervisor writes when
    it spawns that worker, and the pointer is not that record, so the dead pid
    has to be published to both: an attempt with no worker record is read as one
    still starting, which is a different state from a launched worker that has
    ended.
    """
    dead = 999999999
    pointer = json.loads(crew.pointer_path(record["run_id"]).read_text())
    launched_at = pointer.get("launch_recorded_at") or pointer.get("created_at")
    pointer["pid"] = dead
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)
    (Path(record["manifest_path"]).parent / "worker.json").write_text(
        json.dumps(
            {
                "run_id": record["run_id"],
                "attempt": 1,
                "pid": dead,
                "launched_at": launched_at,
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _porcelain(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def _historical_record(
    repo: Path,
    run_id: str,
    *,
    completed_at: str = "2027-01-01T02:00:00Z",
    completed_at_source: str = "provided",
    worker_seconds: int = 7200,
) -> None:
    """Seed an unsplit historical row for the aggregate repair entry points."""
    data, version = ledger.load(PROJECT, repo)
    data["runs"].append(
        ledger.build_record(
            run_id=run_id,
            plan="plan-a",
            gate="passed",
            dispatched_at="2027-01-01T00:00:00Z",
            completed_at=completed_at,
            completed_at_source=completed_at_source,
            worker_seconds=worker_seconds,
        )
    )
    ledger.write(PROJECT, data, version, repo)
    assert not ledger.run_path(PROJECT, run_id, repo).exists()


def _historical_stream(
    home: Path,
    run_id: str,
    *,
    timestamp: str | None = None,
    mtime: str = "2027-01-01T01:00:00Z",
    resume: bool = False,
) -> Path:
    directory = home / "crew" / "runs" / run_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("resume-1.jsonl" if resume else "stream.jsonl")
    event = {"type": "result"}
    if timestamp is not None:
        event["timestamp"] = timestamp
    path.write_text(json.dumps(event) + "\n")
    instant = datetime.fromisoformat(mtime.replace("Z", "+00:00")).timestamp()
    os.utime(path, (instant, instant))
    return path


# ── Round-trip: pointer in flight, ledger on completion ─────────────────────


def test_a_foreign_projects_promoted_row_reaches_its_registered_checkout(
    home, repo, tmp_path
) -> None:
    owner = tmp_path / "imas-codex"
    owner_state = owner / "docs" / "state" / "imas-codex"
    owner_state.mkdir(parents=True)
    (owner_state / "index.json").write_text(
        json.dumps({"project": "imas-codex", "data": {"_version": 0}}) + "\n"
    )
    (home / "mounts.json").write_text(
        json.dumps(
            {
                PROJECT: str(repo / "docs"),
                "imas-codex": str(owner / "docs"),
            }
        )
        + "\n"
    )

    # The registered checkout is a bare directory with no git history to
    # consult, so an absent ledger there is initialised explicitly rather than
    # through the tracked-path question a checkout-backed promotion asks.
    promoted = ledger.append_run(
        "imas-codex", MISROUTED_PROMOTED_ROW, root=repo, allow_create=True
    )

    owner_run = _assert_run_file("imas-codex", owner, MISROUTED_PROMOTED_ROW)
    stray_ledger = repo / "docs" / "state" / "imas-codex" / "crew.json"
    assert promoted["path"] == str(owner_run)
    assert ledger.runs("imas-codex", owner) == [MISROUTED_PROMOTED_ROW]
    assert promoted["run"] == MISROUTED_PROMOTED_ROW
    assert not (owner_state / "crew.json").exists()
    assert not stray_ledger.exists()
    assert not ledger.run_path(
        "imas-codex", MISROUTED_PROMOTED_ROW["run_id"], repo
    ).exists()


def test_an_explicit_checkout_is_used_when_the_mount_registry_is_absent(
    home, repo
) -> None:
    promoted = ledger.append_run("imas-codex", MISROUTED_PROMOTED_ROW, root=repo)

    requested_run = _assert_run_file("imas-codex", repo, MISROUTED_PROMOTED_ROW)
    assert promoted["path"] == str(requested_run)
    assert ledger.runs("imas-codex", repo) == [MISROUTED_PROMOTED_ROW]
    assert not ledger.ledger_path("imas-codex", repo).exists()
    assert not (home / "mounts.json").exists()


def test_a_promoted_row_without_a_resolvable_checkout_is_refused(
    home, repo, tmp_path
) -> None:
    mounts_path = home / "mounts.json"
    stray_ledger = repo / "docs" / "state" / "imas-codex" / "crew.json"
    other_checkout = tmp_path / "other-checkout"
    (other_checkout / "docs").mkdir(parents=True)
    mounts_path.write_text(json.dumps({PROJECT: str(other_checkout / "docs")}) + "\n")

    with pytest.raises(ledger.LedgerError) as excinfo:
        ledger.append_run("imas-codex", MISROUTED_PROMOTED_ROW, root=repo)

    detail = str(excinfo.value)
    assert str(stray_ledger) in detail
    assert str(mounts_path) in detail
    assert not stray_ledger.exists()


def test_a_projects_own_checkout_remains_its_promotion_target(home, repo) -> None:
    (home / "mounts.json").write_text(json.dumps({PROJECT: str(repo / "docs")}) + "\n")
    row = ledger.build_record(run_id="r-own-checkout", plan="plan-a", gate="passed")

    promoted = ledger.append_run(PROJECT, row, root=repo)

    expected = _assert_run_file(PROJECT, repo, row)
    assert promoted["path"] == str(expected)
    assert ledger.runs(PROJECT, repo) == [row]
    assert not ledger.ledger_path(PROJECT, repo).exists()


def test_completion_promotes_the_pointer_into_the_repositorys_ledger(
    home, repo
) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    _deliver(record)
    work = _commit_work(record)
    before = sorted(path.name for path in crew.live_dir().glob("*.json"))
    assert before == [f"{record['run_id']}.json"]
    # An unnamed dispatch is disposable: it mints a per-run identity and gets
    # no roster row, so the pointer's member names no registered member.
    assert record["member"].startswith("disposable-")
    assert ledger.members(PROJECT, repo) == []
    _init_ledger(repo)
    aggregate = ledger.ledger_path(PROJECT, repo)
    aggregate_before = aggregate.read_bytes()

    result = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[work],
        review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
    )

    run_file = _assert_run_file(PROJECT, repo, result["record"])
    assert result["ledger_path"] == str(run_file)
    assert result["ledger_version"] is None
    assert aggregate.read_bytes() == aggregate_before
    assert result["pointer_removed"] is True
    assert sorted(path.name for path in crew.live_dir().glob("*.json")) == []
    stored = ledger.runs(PROJECT, repo)
    assert [item["run_id"] for item in stored] == [record["run_id"]]
    assert stored[0]["gate"] == "passed"
    assert stored[0]["commits"] == [work]
    # Promotion commits its own run file and leaves no dirty state behind.
    changed = [line for line in _porcelain(repo) if "docs/state" in line]
    assert changed == []
    run_relative = f"docs/state/{PROJECT}/runs/{record['run_id']}.json"
    committed = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert committed == [run_relative]


def test_promotion_reads_terminal_time_and_usage_without_observe(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    events = [
        json.loads(line) for line in Path(record["log_path"]).read_text().splitlines()
    ]
    terminal_time = "2027-01-02T03:04:05Z"
    events[-1]["timestamp"] = terminal_time
    Path(record["log_path"]).write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == terminal_time
    assert stored["completed_at_source"] == "terminal_event"
    assert stored["budget"]["tokens"]["input_tokens"] == 29253
    assert stored["budget"]["tokens"]["output_tokens"] == 5
    assert stored["budget"]["tokens"]["input_tokens_cumulative"] == 29253
    assert stored["budget"]["tokens"]["output_tokens_cumulative"] == 5


def test_stream_duration_is_separate_from_stalled_wall_time(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    _timestamp_stream(
        record,
        first="2027-01-02T01:57:00Z",
        last="2027-01-02T02:42:00Z",
    )
    pointer = crew.read_pointer(record["run_id"])
    pointer["created_at"] = "2027-01-01T00:00:00Z"
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["worker_seconds"] == 45 * 60
    assert stored["worker_seconds_source"] == "stream_events"
    assert stored["wall_seconds"] == 26 * 3600 + 42 * 60
    assert stored["stalled"] is True
    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    assert report["excluded_stalled"] == 1
    assert report["plans"][0]["runs"] == 0


def test_session_cumulative_tokens_become_summable_run_deltas(home, repo) -> None:
    first = _dispatch(
        repo,
        fixture="codex-turn.jsonl",
        session="token-session",
        node_kwargs={"id": "token-first"},
    )
    _timestamp_stream(
        first,
        first="2027-01-01T00:00:00Z",
        last="2027-01-01T00:01:00Z",
        input_tokens=100,
        output_tokens=10,
    )
    first_stored = crew.complete(
        first["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    second = _dispatch(
        repo,
        fixture="codex-turn.jsonl",
        session="token-session",
        node_kwargs={"id": "token-second"},
    )
    _timestamp_stream(
        second,
        first="2027-01-01T00:02:00Z",
        last="2027-01-01T00:03:00Z",
        input_tokens=150,
        output_tokens=15,
    )
    second_stored = crew.complete(
        second["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    session_runs = [first_stored, second_stored]
    assert sum(run["budget"]["tokens"]["input_tokens"] for run in session_runs) == 150
    assert sum(run["budget"]["tokens"]["output_tokens"] for run in session_runs) == 15
    assert second_stored["budget"]["tokens"]["input_tokens"] == 50
    assert second_stored["budget"]["tokens"]["input_tokens_cumulative"] == 150


def test_session_cumulative_cost_is_labelled_and_differenced() -> None:
    first = ledger.per_run_budget({"cost_usd": 1.25})
    previous = {"budget": first}
    second = ledger.per_run_budget({"cost_usd": 2.0}, previous)

    assert first == {"cost_usd": 1.25, "cost_usd_cumulative": 1.25}
    assert second == {"cost_usd": 0.75, "cost_usd_cumulative": 2.0}


def test_unmetered_backend_is_named_and_metered_ones_are_not() -> None:
    assert ledger.is_unmetered_backend("clive") is True
    assert ledger.is_unmetered_backend("clive-glm") is True
    assert ledger.is_unmetered_backend("claude") is False
    assert ledger.is_unmetered_backend("claude-opus") is False
    assert ledger.is_unmetered_backend("") is False


def test_unmetered_backend_cost_is_recorded_as_an_explicit_flagged_absence() -> None:
    """A locally served backend's harness-reported dollar figure is not spend.

    Measured on this repository's own ledger: clive, wired against hardware
    this operation owns, recorded a median $21.59 per node against claude's
    $1.61 — the free lane read as roughly thirteen times the metered one's
    cost. 21.59 is that measured figure, not a synthesised round number.
    """
    record = ledger.build_record(
        run_id="r-clive",
        plan="plan-a",
        gate="passed",
        backend="clive",
        budget={"cost_usd": 21.59, "cost_usd_cumulative": 21.59},
    )

    assert record["budget"]["cost_usd"] is None
    assert record["budget"]["cost_usd_cumulative"] is None
    assert record["budget"]["cost_usd_imputed"] is True


def test_metered_backend_cost_is_unchanged(home, monkeypatch, tmp_path) -> None:
    # The backend is declared metered in this test's own layers, not by the
    # suite-wide absent-catalogue shield: a host layer defines it, and the
    # fixture catalogue assigns it an ordinary wallet (a group that does not end
    # in ``-sub``). Stating both layers here means the assertion rests on a
    # declaration rather than on no catalogue having been read.
    (home / "flight.yaml").write_text(
        "version: 1\n"
        "\n"
        "backends:\n"
        "  metered-lane:\n"
        "    command: codex\n"
    )
    catalogue = tmp_path / "catalogue.yaml"
    catalogue.write_text(
        "version: 1\n"
        "\n"
        "backends:\n"
        "  metered-lane:\n"
        "    budget_group: metered-openai\n"
    )
    monkeypatch.setenv("RECKON_MODEL_CATALOGUE", str(catalogue))

    record = ledger.build_record(
        run_id="r-metered",
        plan="plan-a",
        gate="passed",
        backend="metered-lane",
        budget={"cost_usd": 1.61, "cost_usd_cumulative": 1.61},
    )

    assert record["budget"]["cost_usd"] == 1.61
    assert record["budget"]["cost_usd_cumulative"] == 1.61
    assert "cost_usd_imputed" not in record["budget"]


def test_unmetered_backend_with_no_reported_cost_gains_no_new_keys() -> None:
    record = ledger.build_record(
        run_id="r-clive-quiet",
        plan="plan-a",
        gate="passed",
        backend="clive",
        budget={"tokens": {"input_tokens": 5}},
    )

    assert "cost_usd" not in record["budget"]
    assert "cost_usd_imputed" not in record["budget"]


def test_promotion_uses_stream_mtime_for_untimestamped_stream(
    home, repo, monkeypatch
) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    stream_time = datetime(2027, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    os.utime(record["log_path"], (stream_time.timestamp(), stream_time.timestamp()))
    pointer = crew.read_pointer(record["run_id"])
    pointer["created_at"] = "2027-02-03T04:00:06Z"
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == "2027-02-03T04:05:06Z"
    assert stored["completed_at_source"] == "stream_mtime"
    assert stored["worker_seconds"] == stored["wall_seconds"] == 300
    assert stored["worker_seconds_source"] == "wall_fallback"
    assert stored["stalled"] is False
    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    assert report["plans"][0]["runs"] == 1
    assert report["plans"][0]["measured_minutes"] == 5.0


def test_stalled_untimestamped_stream_records_typed_duration_absence(
    home, repo
) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    stream_time = datetime(2027, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    os.utime(record["log_path"], (stream_time.timestamp(), stream_time.timestamp()))
    pointer = crew.read_pointer(record["run_id"])
    pointer["created_at"] = "2027-02-03T03:00:00Z"
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["worker_seconds"] is None
    assert stored["worker_seconds_source"] == "stalled"
    assert stored["wall_seconds"] == 3906
    assert stored["stalled"] is True
    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    assert report["excluded_stalled"] == 1
    assert report["plans"][0]["runs"] == 0


def test_promotion_prefers_event_time_over_stream_mtime(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    events = [
        json.loads(line) for line in Path(record["log_path"]).read_text().splitlines()
    ]
    events[-1]["timestamp"] = "2027-01-02T03:04:05Z"
    Path(record["log_path"]).write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    later = datetime(2028, 1, 1, tzinfo=timezone.utc).timestamp()
    os.utime(record["log_path"], (later, later))

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == "2027-01-02T03:04:05Z"
    assert stored["completed_at_source"] == "terminal_event"


def test_promotion_uses_newest_resume_stream_mtime(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    directory = Path(record["log_path"]).parent
    resume = directory / "resume-1.jsonl"
    resume.write_text(Path(record["log_path"]).read_text())
    first = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
    second = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
    os.utime(record["log_path"], (first, first))
    os.utime(resume, (second, second))

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == "2027-01-02T00:00:00Z"
    assert stored["completed_at_source"] == "stream_mtime"


def test_resumed_promotion_keeps_the_original_stream_and_orders_turns(
    home, repo
) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    original = Path(record["log_path"])
    directory = original.parent
    streams = {
        1: directory / "resume-1.jsonl",
        2: directory / "resume-2.jsonl",
        10: directory / "resume-10.jsonl",
    }
    for turn, path in streams.items():
        path.write_text(original.read_text())
        instant = datetime(2027, 1, turn + 1, tzinfo=timezone.utc).timestamp()
        os.utime(path, (instant, instant))
    initial = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
    os.utime(original, (initial, initial))

    crew.record_resumption(
        record["run_id"],
        pid=999999999,
        turn=10,
        log_path=streams[10],
        stderr_path=directory / "resume-10.stderr.log",
    )
    pointer = crew.read_pointer(record["run_id"])
    crew_paths = crew._run_streams(original)
    ledger_paths = ledger._run_streams(record["run_id"], crew.crew_home() / "runs")
    stored = crew.complete(record["run_id"], gate="passed")["record"]

    expected = ["stream.jsonl", "resume-1.jsonl", "resume-2.jsonl", "resume-10.jsonl"]
    assert pointer["log_path"] == str(original)
    assert [path.name for path in crew_paths] == expected
    assert [path.name for path in ledger_paths] == expected
    assert stored["completed_at"] == "2027-01-11T00:00:00Z"
    assert stored["completed_at_source"] == "stream_mtime"


def test_promotion_uses_original_stream_when_it_has_newest_mtime(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    directory = Path(record["log_path"]).parent
    resume = directory / "resume-1.jsonl"
    resume.write_text(Path(record["log_path"]).read_text())
    earlier = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
    later = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
    os.utime(resume, (earlier, earlier))
    os.utime(record["log_path"], (later, later))

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == "2027-01-02T00:00:00Z"
    assert stored["completed_at_source"] == "stream_mtime"


def test_promotion_falls_back_when_no_stream_survives(home, repo, monkeypatch) -> None:
    record = _dispatch(repo)
    Path(record["log_path"]).unlink(missing_ok=True)
    monkeypatch.setattr(crew, "_utc_now", lambda: "2027-02-03T04:05:06Z")

    stored = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]

    assert stored["completed_at"] == "2027-02-03T04:05:06Z"
    assert stored["completed_at_source"] == "promotion_time"


def test_every_completed_record_names_its_completion_time_source() -> None:
    stored = ledger.build_record(run_id="r-source", plan="plan-a", gate="passed")

    assert "completed_at_source" in ledger.RECORD_FIELDS
    assert "worker_seconds_source" in ledger.RECORD_FIELDS
    assert "route_mode" in ledger.RECORD_FIELDS
    assert set(ledger.RECORD_FIELDS) <= set(stored)
    assert stored["completed_at_source"] == "promotion_time"
    assert stored["worker_seconds_source"] == "unavailable"
    assert stored["route_mode"] is None
    assert ledger.duration_measurement_state(stored) == "underivable"
    assert stored["duration_measurement"] == {
        "status": "underivable",
        "reason": "wall_clock_unavailable_at_promotion",
    }


def test_dispatch_records_how_its_backend_was_chosen(home, repo, monkeypatch) -> None:
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    monkeypatch.setattr(
        dispatch_module, "_raise_repository_scope_conflict", lambda *_a, **_k: None
    )
    answer = {"action": "route", "backend": "alpha"}
    routed = _dispatch(
        repo, node_kwargs={"id": "routed"}, route="picker", picker_selection=answer
    )
    shadow = _dispatch(
        repo, node_kwargs={"id": "shadowed"}, route="shadow", picker_selection=answer
    )
    explicit = _dispatch(
        repo,
        node_kwargs={"id": "named-lane"},
        backend_override="alpha",
        route="deterministic",
        picker_selection=answer,
    )
    assert routed["route_mode"] == "picker"
    assert shadow["route_mode"] == "shadow"
    assert explicit["route_mode"] == "explicit"


def test_a_completed_record_carries_the_declared_specification_level() -> None:
    stored = ledger.build_record(
        run_id="r-specified", plan="plan-a", gate="passed", spec_level="exact"
    )

    assert "spec_level" in ledger.RECORD_FIELDS
    assert stored["spec_level"] == "exact"


def _review_block(total: int | None, **scores: int) -> dict:
    return {
        "status": "parsed",
        "scores": {
            dimension: scores.get(dimension, 0)
            for dimension in review_module.REVIEW_DIMENSIONS
        },
        "absent": [],
        "total": total,
    }


def test_a_record_without_a_review_is_distinguishable_from_a_zero_scored_one() -> None:
    absent = ledger.build_record(run_id="r-unreviewed", plan="plan-a", gate="passed")
    zero = ledger.build_record(
        run_id="r-zero",
        plan="plan-a",
        gate="passed",
        review=_review_block(0),
    )
    carried = ledger.build_record(
        run_id="r-carried",
        plan="plan-a",
        gate="passed",
        review=_review_block(101, goal_fidelity=18, evidence=15, scope_discipline=17,
                             durability=19, fit=16, reuse=16),
    )

    # A row promoted with no review keeps the key at None; a reviewed row that
    # scored zero carries a parsed block with total 0 — distinguishable in both
    # directions, never read as the same fact.
    assert "review" in ledger.RECORD_FIELDS
    assert absent["review"] is None
    assert zero["review"] is not None
    assert zero["review"]["status"] == "parsed"
    assert zero["review"]["total"] == 0
    assert carried["review"]["total"] == 101
    assert set(carried["review"]["scores"]) == {
        "goal_fidelity",
        "evidence",
        "scope_discipline",
        "durability",
        "fit",
        "reuse",
    }
    assert set(ledger.RECORD_FIELDS) <= set(carried)


def test_review_scores_are_queryable_filtered_on_the_parent_run(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    reviewed = ledger.build_record(
        run_id="r-review-a",
        plan="plan-a",
        node="node-x",
        gate="passed",
        review=_review_block(101, goal_fidelity=18, evidence=15, scope_discipline=17,
                             durability=19, fit=16, reuse=16),
    )
    unreviewed = ledger.build_record(
        run_id="r-plain", plan="plan-a", node="node-x", gate="passed"
    )
    other_plan = ledger.build_record(
        run_id="r-review-b",
        plan="plan-b",
        node="node-x",
        gate="passed",
        review=_review_block(50, goal_fidelity=10, evidence=10, scope_discipline=10,
                             durability=5, fit=5, reuse=10),
    )
    # A synthetic root with no git history cannot answer the tracked-path
    # question, so the absent ledger is initialised explicitly.
    for record in (reviewed, unreviewed, other_plan):
        ledger.append_run(PROJECT, record, root=root, allow_create=True)
    rows, _version = ledger.load(PROJECT, root)

    planned = ledger.review_scores(rows["runs"], plan="plan-a")
    assert planned == [
        {
            "run_id": "r-review-a",
            "plan": "plan-a",
            "node": "node-x",
            "status": "parsed",
            "scores": {
                "goal_fidelity": 18,
                "evidence": 15,
                "scope_discipline": 17,
                "durability": 19,
                "fit": 16,
                "reuse": 16,
            },
            "absent": [],
            "total": 101,
        }
    ]
    # An unreviewed row that still matches the filter is omitted — absence is
    # never replaced by a zero, which would make it read as the reviewed one.
    assert ledger.review_scores(rows["runs"], run_id="r-plain") == []
    assert ledger.review_scores(rows["runs"], node="node-x") == [
        planned[0],
        {
            "run_id": "r-review-b",
            "plan": "plan-b",
            "node": "node-x",
            "status": "parsed",
            "scores": {
                "goal_fidelity": 10,
                "evidence": 10,
                "scope_discipline": 10,
                "durability": 5,
                "fit": 5,
                "reuse": 10,
            },
            "absent": [],
            "total": 50,
        },
    ]


def test_dispatch_refuses_a_node_without_a_specification_level(repo) -> None:
    with pytest.raises(crew.CrewError, match="spec-level: no specification level"):
        _dispatch(repo, node_kwargs={"spec_level": ""})


def test_a_completed_record_carries_shadow_replay_inputs() -> None:
    node = {
        "id": "mechanical-copy",
        "goal": "copy one recorded value",
        "plan": "plan-a",
        "done_when": "pytest reports 1 passed",
        "write_paths": ["reckon/target.py"],
    }
    stored = ledger.build_record(
        run_id="r-shadow-ready",
        plan="plan-a",
        gate="passed",
        node="mechanical-copy",
        node_definition=node,
        lineage={"kind": "shadow", "primary_run_id": "r-primary"},
        shadow_patch="/durable/r-shadow-ready/shadow.patch",
    )

    assert stored["node"] == "mechanical-copy"
    assert stored["node_definition"] == node
    assert stored["lineage"]["kind"] == "shadow"
    assert stored["shadow_patch"].endswith("/shadow.patch")


def test_a_contaminated_shadow_record_keeps_the_reason_and_is_excluded() -> None:
    """A marked shadow row says why and every slice excludes it first."""
    stored = ledger.build_record(
        run_id="r-shadow-contaminated",
        plan="plan-a",
        gate="passed",
        completed_at_source="provided",
        lineage={"kind": "shadow", "primary_run_id": "r-primary"},
        shadow_contaminated="primary_commit_read",
    )
    clean = ledger.build_record(
        run_id="r-shadow-clean",
        plan="plan-a",
        gate="passed",
        completed_at_source="provided",
        lineage={"kind": "shadow", "primary_run_id": "r-primary"},
    )

    assert stored["shadow_contaminated"] == "primary_commit_read"
    assert "shadow_contaminated" not in clean
    assert ledger.measurement_exclusion_reason(stored) == "contaminated"
    assert ledger.measurement_exclusion_reason(clean) is None


def test_ledger_summary_partitions_live_and_shadow_gate_counts(repo) -> None:
    for record in (
        ledger.build_record(
            run_id="r-primary",
            plan="plan-a",
            gate="passed",
        ),
        ledger.build_record(
            run_id="r-shadow",
            plan="plan-a",
            gate="failed",
            lineage={"kind": "shadow", "primary_run_id": "r-primary"},
        ),
    ):
        ledger.append_run(PROJECT, record, root=repo)

    summary = ledger.summary(PROJECT, root=repo)

    assert summary["run_kinds"] == {
        "live": 1,
        "shadow": 1,
    }
    assert summary["gates"] == {
        "live": {"passed": 1},
        "shadow": {"failed": 1},
    }


def test_ledger_summary_keeps_live_only_gate_counts_in_the_live_block(repo) -> None:
    for record in (
        ledger.build_record(run_id="r-pass", plan="plan-a", gate="passed"),
        ledger.build_record(run_id="r-fail", plan="plan-a", gate="failed"),
    ):
        ledger.append_run(PROJECT, record, root=repo)

    assert ledger.summary(PROJECT, root=repo)["gates"] == {
        "live": {"failed": 1, "passed": 1},
        "shadow": {},
    }


def test_ledger_summary_counts_suite_delta_outcomes(repo) -> None:
    for run_id, status in (
        ("r-clean", "clean"),
        ("r-waived", "waived"),
    ):
        ledger.append_run(
            PROJECT,
            ledger.build_record(
                run_id=run_id,
                plan="plan-a",
                gate="passed",
                suite_delta={"status": status},
            ),
            root=repo,
        )
    crew._write_json(
        crew.pointer_path("r-refused"),
        {
            "run_id": "r-refused",
            "project": PROJECT,
            "suite_delta_refusal": {"status": "refused"},
        },
    )

    assert ledger.summary(PROJECT, root=repo)["suite_deltas"] == {
        "clean": 1,
        "refused": 1,
        "waived": 1,
        "unchanged": 0,
    }


def test_completion_repair_reports_event_time_without_writing(home, repo) -> None:
    _historical_record(repo, "historical-event")
    _historical_stream(
        home,
        "historical-event",
        timestamp="2027-01-01T00:30:00Z",
        mtime="2027-01-01T01:00:00Z",
    )
    before, version_before = ledger.load(PROJECT, repo)

    report = ledger.repair_completion(PROJECT, root=repo)

    after, version_after = ledger.load(PROJECT, repo)
    assert report["write_requested"] is False
    assert report["written"] is False
    assert report["updated"] == 1
    assert report["rows"][0]["completion_source"] == "terminal_event"
    assert report["rows"][0]["completed_at"] == "2027-01-01T00:30:00Z"
    assert report["rows"][0]["worker_seconds"] == 1800
    assert after == before
    assert version_after == version_before


def test_completion_repair_writes_newest_resume_stream_mtime(home, repo) -> None:
    _historical_record(repo, "historical-resume")
    _historical_stream(home, "historical-resume", mtime="2027-01-01T00:20:00Z")
    _historical_stream(
        home,
        "historical-resume",
        mtime="2027-01-01T00:45:00Z",
        resume=True,
    )

    report = ledger.repair_completion(PROJECT, root=repo, write_changes=True)

    stored = ledger.runs(PROJECT, repo)[0]
    assert report["written"] is True
    assert report["updated"] == 1
    assert report["rows"][0]["completion_source"] == "stream_mtime"
    assert stored["completed_at"] == "2027-01-01T00:45:00Z"
    assert stored["completed_at_source"] == "stream_mtime"
    assert stored["worker_seconds"] == 2700


def test_completion_repair_leaves_missing_stream_record_unusable(home, repo) -> None:
    _historical_record(repo, "missing-stream")
    before, version_before = ledger.load(PROJECT, repo)

    report = ledger.repair_completion(PROJECT, root=repo, write_changes=True)

    after, version_after = ledger.load(PROJECT, repo)
    row = report["rows"][0]
    effort = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    assert row["action"] == "unusable"
    assert row["calibration_usable"] is False
    assert row["completion_source"] is None
    assert "left unchanged" in row["detail"]
    assert report["written"] is False
    assert after == before
    assert version_after == version_before
    assert effort["excluded_unusable_completion"] == 0
    assert effort["plans"][0]["runs"] == 1


def test_completion_repair_reports_updated_unchanged_and_unusable_rows(
    home, repo
) -> None:
    _historical_record(repo, "needs-update")
    _historical_stream(home, "needs-update", timestamp="2027-01-01T00:30:00Z")
    _historical_record(
        repo,
        "already-derived",
        completed_at="2027-01-01T00:40:00Z",
        completed_at_source="terminal_event",
        worker_seconds=2400,
    )
    _historical_stream(home, "already-derived", timestamp="2027-01-01T00:40:00Z")
    _historical_record(repo, "gone")

    report = ledger.repair_completion(PROJECT, root=repo)

    rows = {row["run_id"]: row for row in report["rows"]}
    assert report["records"] == 3
    assert report["updated"] == 1
    assert report["unchanged"] == 1
    assert report["unusable"] == 1
    assert rows["needs-update"]["action"] == "updated"
    assert rows["needs-update"]["completion_source"] == "terminal_event"
    assert rows["already-derived"]["action"] == "unchanged"
    assert rows["already-derived"]["completion_source"] == "terminal_event"
    assert rows["gone"]["action"] == "unusable"


def test_completion_repair_write_is_idempotent(home, repo) -> None:
    _historical_record(repo, "idempotent")
    _historical_stream(home, "idempotent", mtime="2027-01-01T00:25:00Z")

    first = ledger.repair_completion(PROJECT, root=repo, write_changes=True)
    second = ledger.repair_completion(PROJECT, root=repo, write_changes=True)

    assert first["written"] is True
    assert first["version_after"] == first["version_before"] + 1
    assert second["written"] is False
    assert second["updated"] == 0
    assert second["unchanged"] == 1
    assert second["version_after"] == first["version_after"]


def test_completion_repair_command_requires_write_flag_to_persist(home, repo) -> None:
    _historical_record(repo, "command-record")
    _historical_stream(home, "command-record", timestamp="2027-01-01T00:15:00Z")
    _, version_before = ledger.load(PROJECT, repo)

    preview = CliRunner().invoke(
        cli_main,
        [
            "crew",
            "repair-completion",
            "--project",
            PROJECT,
            "--checkout-path",
            str(repo),
        ],
    )
    _, version_after_preview = ledger.load(PROJECT, repo)
    applied = CliRunner().invoke(
        cli_main,
        [
            "crew",
            "repair-completion",
            "--project",
            PROJECT,
            "--checkout-path",
            str(repo),
            "--write",
        ],
    )

    preview_payload = json.loads(preview.output)
    applied_payload = json.loads(applied.output)
    assert preview.exit_code == applied.exit_code == 0
    assert preview_payload["write_requested"] is False
    assert preview_payload["written"] is False
    assert version_after_preview == version_before
    assert applied_payload["write_requested"] is True
    assert applied_payload["written"] is True
    assert ledger.runs(PROJECT, repo)[0]["completed_at"] == "2027-01-01T00:15:00Z"


def test_record_reads_filter_by_target_time_and_count(home, repo) -> None:
    from reckon import mcp

    aggregate = ledger.ledger_path(PROJECT, repo)
    assert not aggregate.exists()
    for run_id, plan, completed_at in (
        ("run-early", "alpha", "2027-01-01T01:00:00Z"),
        ("run-other", "beta", "2027-01-01T03:00:00Z"),
        ("run-middle", "alpha", "2027-01-01T04:00:00Z"),
        ("run-latest", "alpha", "2027-01-01T05:00:00Z"),
    ):
        ledger.append_run(
            PROJECT,
            ledger.build_record(
                run_id=run_id,
                plan=plan,
                gate="passed",
                completed_at=completed_at,
            ),
            root=repo,
        )

    selected = ledger.runs(
        PROJECT,
        repo,
        plan="alpha",
        since="2027-01-01T02:00:00Z",
        limit=1,
    )
    exposed = mcp._crew(
        PROJECT,
        view="records",
        checkout_path=str(repo),
        plan="alpha",
        since="2027-01-01T02:00:00Z",
        limit=1,
    )

    assert [record["run_id"] for record in selected] == ["run-latest"]
    assert [record["run_id"] for record in exposed["runs"]] == ["run-latest"]
    assert exposed["version"] == 0
    assert not aggregate.exists()
    assert len(list(aggregate.parent.joinpath("runs").glob("*.json"))) == 4
    assert "members" not in exposed
    assert "holds" not in exposed


def test_an_unknown_gate_verdict_is_refused(home, repo) -> None:
    record = _dispatch(repo)
    with pytest.raises(ledger.LedgerError) as excinfo:
        crew.complete(record["run_id"], gate="looks fine")
    assert "not-run" in str(excinfo.value)
    assert crew.pointer_path(record["run_id"]).exists()


def test_complete_command_assumes_utc_for_a_naive_completion_stamp(home, repo) -> None:
    record = _dispatch(repo)

    result = CliRunner().invoke(
        cli_main,
        [
            "crew",
            "complete",
            "--run",
            record["run_id"],
            "--gate",
            "passed",
            "--completed-at",
            "2027-01-01T02:00:00",
            "--gate-command",
            "pytest tests/test_ledger.py",
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            "/durable/r-node-a/gate.log",
            "--waive-live-run",
            _PLUMBING_WAIVER,
            # A promotion is queued for the fleet service unless the call is
            # told to carry it out, and this case reads the outcome of a
            # promotion rather than a request receipt.
            "--wait",
        ],
    )

    payload = json.loads(result.output)
    assert result.exit_code == 0
    assert payload["ok"] is True
    # The reply is the compact receipt; the promotion's full outcome, record
    # included, is retained at the path it names.
    stored = json.loads(Path(payload["record_path"]).read_text())["record"]
    assert stored["completed_at"] == "2027-01-01T02:00:00Z"
    assert stored["worker_seconds"] is None
    assert stored["worker_seconds_source"] == "unavailable"
    assert stored["wall_seconds"] is not None
    assert ledger._worker_seconds("2027-01-01T01:00:00", "2027-01-01T02:00:00") == 3600


def test_explicit_promotion_stamp_reaches_every_duration_consumer(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    pointer = crew.read_pointer(record["run_id"])
    pointer["created_at"] = "2027-01-01T01:45:00Z"
    crew._write_json(crew.pointer_path(record["run_id"]), pointer)
    plan = repo / "docs" / "plans" / "plan-a.html"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        '<meta name="docs-project" content="proj">'
        '<meta name="reckon-type" content="plan">'
        '<meta name="plan-slug" content="plan-a">'
        '<meta name="plan-effort-hours" content="1.0">'
    )

    stored = crew.complete(
        record["run_id"],
        gate="passed",
        completed_at="2027-01-01T02:00:00Z",
        live_run_waiver=_PLUMBING_WAIVER,
    )["record"]
    effort = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    derived = capabilities.derive_capabilities({PROJECT: repo / "docs"})
    observation = calibration._observation(stored)

    assert stored["completed_at_source"] == "provided"
    assert stored["worker_seconds"] == 900
    assert effort["plans"][0]["runs"] == 1
    assert effort["excluded"] == {
        "scope_changed": 0,
        "stalled": 0,
        "unusable_completion": 0,
    }
    assert derived["configurations"][0]["runs"] == 1
    assert derived["excluded"]["unusable_completion"] == 0
    assert observation == ("plan-a", calibration.agent_configuration_key(stored), 0.25)


# ── Nothing transient is committed ──────────────────────────────────────────


def test_no_live_pointer_path_resolves_inside_a_working_tree(home, repo) -> None:
    """The pointer churns every few seconds; committing it would be noise."""
    record = _dispatch(repo)
    for path in (
        crew.crew_home(),
        crew.live_dir(),
        crew.pointer_path(record["run_id"]),
    ):
        assert not path.resolve().is_relative_to(repo.resolve())
    assert not Path(record["log_path"]).resolve().is_relative_to(repo.resolve())


def test_a_run_in_flight_leaves_the_working_tree_clean(home, repo) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    record = _dispatch(repo, member="worker-a")
    assert _porcelain(repo) == []
    # The worker's own scoped files live in its worktree, not the main tree.
    assert Path(record["worktree"]).is_dir()
    assert not Path(record["worktree"]).resolve().is_relative_to(repo.resolve())


# ── Interruption is recoverable ─────────────────────────────────────────────


def test_a_killed_run_that_delivered_is_scoring_pending_review(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    _deliver(record)
    _kill(record)

    report = crew.recover(project=PROJECT)
    row = report["runs"][0]

    # A delivered run whose manifest reached complete but carries no attached
    # independent review classifies scoring: the review lifecycle interposed
    # a state between delivery and promotion, and the older
    # completed_unpromoted name is retired.
    assert row["classification"] == "scoring"
    assert row["manifest_path"] == record["manifest_path"]
    assert row["next_action"].startswith("reckon crew dispatch")
    assert "--role review" in row["next_action"]
    # And promotion then succeeds once the review gate the lifecycle carries
    # is waived, so nothing was lost by the interruption.
    promoted = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[_commit_work(record)],
        review_waiver="this node measures the recovery classification of a "
        "killed delivery; the review lifecycle has its own coverage",
    )
    assert promoted["record"]["run_id"] == record["run_id"]


def test_a_dead_run_that_delivered_nothing_is_interrupted(home, repo) -> None:
    record = _dispatch(repo)
    _kill(record)

    row = crew.recover()["runs"][0]

    # A process that is positively gone with no recorded exit is an interruption
    # with nothing delivered, not an abandonment: the pointer already says no
    # terminal event arrived, so the surviving work is a session to resolve
    # rather than a vanish to redispatch blind.
    assert row["classification"] == "interrupted"
    assert row["interruption"]["reason"] == "dead-pid-no-exit"
    assert "no recorded exit" in row["detail"]
    assert "redispatch" in row["next_action"]
    assert record["worktree"] in row["next_action"]


def test_a_live_process_is_running(home, repo) -> None:
    record = _dispatch(repo)
    row = crew.recover()["runs"][0]
    assert row["classification"] == "running"
    assert row["process_alive"] is True
    assert row["next_action"] == f"reckon crew observe --run {record['run_id']}"


def test_recovery_counts_running_scoring_and_interrupted(home, repo) -> None:
    running = _dispatch(
        repo,
        node_kwargs={"id": "node-live", "write_paths": ["reckon/live.py"]},
    )
    delivered = _dispatch(
        repo,
        fixture="codex-turn.jsonl",
        node_kwargs={"id": "node-done", "write_paths": ["reckon/delivered.py"]},
    )
    _deliver(delivered)
    _kill(delivered)
    dead = _dispatch(
        repo,
        node_kwargs={"id": "node-dead", "write_paths": ["reckon/dead.py"]},
    )
    _kill(dead)

    report = crew.recover()

    assert report["counts"] == {
        "running": 1,
        "scoring": 1,
        "promotable": 0,
        "completed_unpromoted": 0,
        "interrupted": 1,
        "abandoned": 0,
        "lane-event": 0,
    }
    assert {row["run_id"] for row in report["runs"]} == {
        running["run_id"],
        delivered["run_id"],
        dead["run_id"],
    }


def test_derived_member_guard_spans_work_repositories(home, repo) -> None:
    session = "shared-coordinator-session"
    member = crew._session_member_id(session)
    ledger.register_member(PROJECT, member, harness="alpha", root=repo)
    foreign_run = {
        "run_id": "r-foreign",
        "project": PROJECT,
        "repo": str(home.parent / "outside-repository"),
        "member": member,
        "phase": "running",
    }
    crew._write_json(crew.pointer_path(foreign_run["run_id"]), foreign_run)

    with pytest.raises(crew.MemberInFlight) as excinfo:
        _dispatch(
            repo,
            session=session,
            member=member,
            node_kwargs={"id": "node-local"},
        )

    assert excinfo.value.member == member
    assert excinfo.value.run_id == foreign_run["run_id"]
    assert crew.list_live() == [foreign_run]


def test_recovery_never_removes_a_worktree(home, repo) -> None:
    """A refused removal is a visible blocker, not something to force."""
    record = _dispatch(repo)
    _kill(record)
    crew.recover()
    assert Path(record["worktree"]).is_dir()
    assert crew.pointer_path(record["run_id"]).exists()


# ── Concurrent writes are safe ──────────────────────────────────────────────


def test_a_stale_expected_version_is_refused(home, repo) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    data, version = ledger.load_auxiliary(PROJECT, repo)
    ledger.register_member(PROJECT, "worker-b", harness="alpha", root=repo)

    with pytest.raises(ledger.LedgerError) as excinfo:
        ledger.write_members(PROJECT, data["members"], version, repo)

    assert "roster version changed" in str(excinfo.value)
    assert {entry["id"] for entry in ledger.members(PROJECT, repo)} == {
        "worker-a",
        "worker-b",
    }


def test_two_interleaved_promotions_both_survive(home, repo, monkeypatch) -> None:
    """Interleaved appends write separate files without a shared version retry."""
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    aggregate = ledger.ledger_path(PROJECT, repo)
    before = ledger.load_auxiliary(PROJECT, repo)
    assert not aggregate.exists()
    first = ledger.build_record(run_id="r-one", plan="plan-a", gate="passed")
    ledger.append_run(PROJECT, first, root=repo)

    real_open = Path.open
    intruder = ledger.build_record(run_id="r-two", plan="plan-a", gate="passed")
    calls: list[str] = []
    backoffs: list[int] = []

    def racing_open(path, mode="r", *args, **kwargs):
        if mode == "x" and path.parent == aggregate.parent / "runs":
            calls.append(path.name)
            if path.name == "r-three.json":
                ledger.append_run(PROJECT, intruder, root=repo)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", racing_open)
    monkeypatch.setattr(ledger, "_retry_backoff", backoffs.append)
    third = ledger.build_record(run_id="r-three", plan="plan-a", gate="passed")
    ledger.append_run(PROJECT, third, root=repo)

    assert sorted(item["run_id"] for item in ledger.runs(PROJECT, repo)) == [
        "r-one",
        "r-three",
        "r-two",
    ]
    assert calls == ["r-three.json", "r-two.json"]
    assert backoffs == []
    assert ledger.load_auxiliary(PROJECT, repo) == before
    assert not aggregate.exists()
    for row in (first, intruder, third):
        _assert_run_file(PROJECT, repo, row)


def test_promotion_refuses_a_merge_conflicted_ledger(home, repo) -> None:
    record = _dispatch(repo)
    _deliver(record)
    path = ledger.ledger_path(PROJECT, repo)
    conflicted = b'<<<<<<< HEAD\n{"data": {"runs": []}}\n=======\n{}\n>>>>>>> branch\n'
    path.write_bytes(conflicted)

    with pytest.raises(_store.CorruptEnvelopeError) as excinfo:
        crew.complete(
            record["run_id"], gate="passed", root=repo,
            review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
        )

    message = str(excinfo.value)
    assert str(path) in message
    assert "fix any conflict markers" in message
    assert "restore the file from git" in message
    assert path.read_bytes() == conflicted
    assert crew.pointer_path(record["run_id"]).exists()


def test_hold_check_backs_off_after_a_version_conflict(home, repo, monkeypatch) -> None:
    # Interleave a store write so the hold's stale version is refused before retry.
    real_write = ledger._write_auxiliary
    writes = 0
    backoffs: list[int] = []
    refusals: list[str] = []

    def conflicting_write(project, data, expected_version):
        nonlocal writes
        writes += 1
        if writes == 1:
            real_write(project, {"holds": []}, expected_version)
        try:
            return real_write(project, data, expected_version)
        except ledger.LedgerError as exc:
            refusals.append(str(exc))
            raise

    monkeypatch.setattr(ledger, "_write_auxiliary", conflicting_write)
    monkeypatch.setattr(ledger, "_retry_backoff", backoffs.append)

    result = ledger.record_hold_checks(
        PROJECT,
        [{"backend": "alpha", "held": True}],
        checked_at="2026-08-16T20:00:00Z",
        root=repo,
    )

    assert result["version"] == 2
    assert writes == 2
    assert backoffs == [0]
    assert refusals == ["version conflict: expected 0, got 1"]
    assert ledger.holds(PROJECT, repo) == [result["outcomes"][0]["hold"]]
    assert not ledger.ledger_path(PROJECT, repo).exists()
    print(f"store refusal: {refusals[0]}")


def test_promoting_the_same_run_twice_is_refused(home, repo) -> None:
    """A double promotion double-counts every measurement it carries."""
    record = ledger.build_record(run_id="r-one", plan="plan-a", gate="passed")
    ledger.append_run(PROJECT, record, root=repo)

    with pytest.raises(ledger.LedgerError) as excinfo:
        ledger.append_run(PROJECT, record, root=repo)

    assert "double-count" in str(excinfo.value)
    assert len(ledger.runs(PROJECT, repo)) == 1


# ── Session reuse through the roster ────────────────────────────────────────


def test_a_member_with_a_null_session_captures_one_from_its_first_run(
    home, repo
) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    assert ledger.member(PROJECT, "worker-a", repo)["session_id"] is None
    roster_before = ledger.load_auxiliary(PROJECT, repo)

    record = _dispatch(repo, fixture="codex-turn.jsonl", member="worker-a")
    observed = crew.observe(record["run_id"])

    assert observed["session_capture"]["captured"] is True
    captured = crew.read_pointer(record["run_id"])
    assert captured["session_id"] == SESSION_ID
    assert captured["session_harness"] == "codex"
    assert captured["session_model"] == "some-model"
    assert ledger.load_auxiliary(PROJECT, repo) == roster_before


def test_a_second_node_reaches_the_members_captured_session(home, repo) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    first = _dispatch(repo, fixture="codex-turn.jsonl", member="worker-a")
    crew.observe(first["run_id"])
    # A retry of one task reuses its node id, which is also what claims the
    # node's landing fragment, so the first attempt is stopped before the
    # retry: a stopped, empty claim no longer fences the fragment or the
    # member, and the captured session on its pointer is still read.
    _kill(first)

    # A second dispatch of the same task — the same plan and node id — reaches
    # the session the member captured; the resolution is keyed to the task, so
    # a different node under the same member offers nothing.
    second = _dispatch(
        repo,
        member="worker-a",
        session="second",
        node_kwargs={"write_paths": ["reckon/session.py"]},
    )

    assert second["session_id"] == SESSION_ID
    resumed = second["argv"][second["argv"].index("resume") + 1]
    assert resumed == SESSION_ID


def test_a_later_session_is_not_written_over_the_captured_one(home, repo) -> None:
    """Each task retains its own captured session when another task runs."""
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    roster_before = ledger.load_auxiliary(PROJECT, repo)
    # The first launch produced no worker — the stub records a pid that names
    # no process — so its session is free to be continued by the second
    # dispatch this test is about. A pid the kernel has issued would be a live
    # worker, and the member guard would hold it rather than hand it on.
    first = _dispatch(
        repo,
        fixture="codex-turn.jsonl",
        member="worker-a",
        launcher=lambda *args, **kwargs: 0,
    )
    crew.observe(first["run_id"])
    first_record = crew.read_pointer(first["run_id"])

    later = _dispatch(
        repo,
        fixture="codex-turn.jsonl",
        member="worker-a",
        node_kwargs={"id": "node-b", "write_paths": ["reckon/session.py"]},
    )
    later_stream = Path(later["log_path"])
    later_stream.write_text(
        later_stream.read_text().replace(SESSION_ID, "other-session")
    )
    observed = crew.observe(later["run_id"])

    assert observed["session_capture"]["captured"] is True
    later_record = crew.read_pointer(later["run_id"])
    assert first_record["session_id"] == SESSION_ID
    assert first_record["session_harness"] == "codex"
    assert first_record["session_model"] == "some-model"
    assert later_record["session_id"] == "other-session"
    assert later_record["session_harness"] == "codex"
    assert later_record["session_model"] == "some-model"
    assert crew.read_pointer(first["run_id"]) == first_record
    assert ledger.load_auxiliary(PROJECT, repo) == roster_before


def test_dispatching_to_an_unregistered_member_is_refused(home, repo) -> None:
    with pytest.raises(crew.CrewError) as excinfo:
        _dispatch(repo, member="ghost")
    assert "reckon crew member add" in str(excinfo.value)
    assert crew.list_live() == []


def test_a_promoted_record_names_the_member_and_its_session(home, repo) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    record = _dispatch(repo, fixture="codex-turn.jsonl", member="worker-a")
    crew.observe(record["run_id"])
    _deliver(record)

    promoted = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[_commit_work(record)],
        review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
    )

    assert promoted["record"]["member"] == "worker-a"
    assert promoted["record"]["session_id"] == SESSION_ID


def test_local_selection_survives_pointer_promotion(home, repo) -> None:
    config = flight.select_local_backend({**CONFIG, "local_backend": "alpha"})
    record = crew.dispatch(
        node=_node(),
        project=PROJECT,
        repo=repo,
        config=config,
        session="sess-local",
        launcher=lambda plan, *, log_path, stderr_path, prompt_path: os.getpid(),
        local=True,
    )

    assert crew.read_pointer(record["run_id"])["local"] is True
    promoted = crew.complete(
        record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
    )["record"]
    assert promoted["local"] is True
    assert promoted["agent"]["local"] is True


# ── Release path safety ──────────────────────────────────────────────────────


def test_completing_a_record_whose_pid_is_the_releasing_process_never_signals_it(
    home, repo
) -> None:
    """A run record naming the releasing process's own pid must never kill it.

    Calling os.killpg on a recorded pid's own process group would kill the
    release caller. Every dispatch helper in this file substitutes os.getpid()
    for the launched pid, so any completed run reaching an unguarded signal
    branch would kill the pytest runner (exit 143). Asserted on the release
    outcome rather than on survival alone, though survival to this assertion
    is itself part of the evidence: a regression here would take this process
    down before the assertion could run.
    """
    record = _dispatch(repo)
    _deliver(record)

    promoted = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[_commit_work(record)],
        review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
    )

    release = promoted["release"]
    assert release["process_signalled"] is False
    assert "own" in release.get("process_withheld", "")


def test_completing_a_record_with_a_genuine_foreign_pid_still_signals_and_releases_it(
    home, repo
) -> None:
    """The guard must not disarm release for an actual spawned worker.

    The positive to the refusal above: a record naming a real, separate
    process is signalled and released exactly as it was before the guard
    existed. Asserted by confirming the spawned process actually terminates,
    not only that the report claims it did.
    """
    spawned: dict[str, subprocess.Popen] = {}

    def launcher(plan, *, log_path, stderr_path, prompt_path):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=plan.cwd,
            start_new_session=True,
        )
        spawned["process"] = process
        return process.pid

    record = crew.dispatch(
        node=_node(),
        project=PROJECT,
        repo=repo,
        config=CONFIG,
        session="sess-foreign-pid",
        launcher=launcher,
    )
    _deliver(record)
    process = spawned["process"]
    try:
        promoted = crew.complete(
            record["run_id"],
            gate="passed",
            commits=[_commit_work(record)],
            review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
        )

        release = promoted["release"]
        assert release["process_signalled"] is True
        process.wait(timeout=5)
        assert process.returncode is not None
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


# ── Calibration inputs ──────────────────────────────────────────────────────


def test_a_completed_record_carries_every_calibration_input(home, repo) -> None:
    record = _dispatch(repo, fixture="codex-turn.jsonl")
    assert record["route_mode"] == "shadow"
    _deliver(record)

    stored = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[_commit_work(record)],
        tests_added=9,
        outcome="landed the dispatch primitive",
        review_waiver=_UNREVIEWED_PROMOTION_WAIVED,
    )["record"]

    assert set(ledger.RECORD_FIELDS) <= set(stored)
    assert stored["route_mode"] == "shadow"
    assert stored["agent"] == {
        "backend": "alpha",
        "launch": "cli",
        "model": "some-model",
        "effort": "high",
        "sandbox": "worktree-full",
    }
    assert stored["dispatched_at"] and stored["completed_at"]
    assert stored["worker_seconds"] == stored["wall_seconds"]
    assert stored["worker_seconds_source"] == "wall_fallback"
    assert stored["wall_seconds"] is not None
    assert stored["stalled"] is False
    assert stored["time_budget"] == "20m"
    assert stored["tests_added"] == 9
    assert stored["gate"] == "passed"
    assert stored["base_sha"]
    # Whatever headroom the backend reported travels with the record: the pointer
    # that held it is gone, and a later pre-flight reading a call instead would
    # spend the resource it is measuring.
    assert stored["budget"]["headroom"] in ("known", "unknown")


def test_the_scope_changed_flag_defaults_false_and_is_settable(home, repo) -> None:
    honest = _dispatch(
        repo,
        node_kwargs={"id": "node-honest", "write_paths": ["reckon/honest.py"]},
    )
    widened = _dispatch(
        repo,
        node_kwargs={"id": "node-widened", "write_paths": ["reckon/widened.py"]},
    )

    assert (
        crew.complete(
            honest["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER
        )["record"]["scope_changed"]
        is False
    )
    assert (
        crew.complete(
            widened["run_id"],
            gate="passed",
            scope_changed=True,
            live_run_waiver=_PLUMBING_WAIVER,
        )["record"]["scope_changed"]
        is True
    )


def test_changed_lines_are_measured_from_the_scoped_diff(home, repo) -> None:
    """A mergeable path outside the declaration lands, and the row is measured.

    A declared write path is a hint rather than a fence: only a path whose class
    a merge cannot reconcile needs a coordinator's acceptance, so a commit
    beside the declared one promotes on its own. What the row records is the
    measurement of the run's own commits, never a diagnostics mapping a caller
    happened to pass, and the pointer is settled by the promotion.
    """
    record = _dispatch(repo)
    worktree = Path(record["worktree"])
    (worktree / "reckon" / "target.py").write_text("value = 1\nvalue2 = 2\n")
    (worktree / "other.py").write_text("outside = 1\noutside2 = 2\n")
    for args in (
        ["add", "reckon/target.py", "other.py"],
        ["commit", "-q", "-m", "feat: widen the target\n\nBody."],
    ):
        subprocess.run(["git", *args], cwd=worktree, check=True, capture_output=True)
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    stored = crew.complete(
        record["run_id"],
        gate="passed",
        commits=[commit],
        changed_lines={"detail": "not a measurement"},
        live_run_waiver=_PLUMBING_WAIVER,
    )["record"]

    # One line added to each of the two files the run committed, nothing removed.
    assert stored["changed_lines"] == {"added": 2, "removed": 0, "files": 2}
    assert [entry["run_id"] for entry in ledger.runs(PROJECT, root=repo)] == [
        record["run_id"]
    ]
    assert not crew.pointer_path(record["run_id"]).exists()


def test_measured_worker_time_is_reported_against_declared_effort(home, repo) -> None:
    for index, seconds in enumerate((600, 1800)):
        ledger.append_run(
            PROJECT,
            ledger.build_record(
                run_id=f"r-{index}",
                plan="plan-a",
                gate="passed",
                worker_seconds=seconds,
                completed_at_source="terminal_event",
            ),
            root=repo,
        )

    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    row = report["plans"][0]

    assert row["declared_effort"] == "M"
    assert row["runs"] == 2
    assert row["measured_minutes"] == 40.0
    assert row["mean_minutes"] == 20.0
    assert (row["min_minutes"], row["max_minutes"]) == (10.0, 30.0)
    assert row["spread_minutes"] == 20.0
    assert report["by_effort"][0] == {
        "effort": "M",
        "plans": 1,
        "runs": 2,
        "mean_minutes": 20.0,
        "spread_minutes": 20.0,
    }


def test_a_scope_changed_run_is_excluded_from_the_measured_columns(home, repo) -> None:
    """It measures neither the estimate nor the worker."""
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-honest",
            plan="plan-a",
            gate="passed",
            worker_seconds=600,
            completed_at_source="terminal_event",
        ),
        root=repo,
    )
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-widened",
            plan="plan-a",
            gate="passed",
            worker_seconds=6000,
            scope_changed=True,
            completed_at_source="terminal_event",
        ),
        root=repo,
    )

    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})

    assert report["excluded_scope_changed"] == 1
    assert report["plans"][0]["runs"] == 1
    assert report["plans"][0]["mean_minutes"] == 10.0
    assert report["plans"][0]["excluded_scope_changed"] == 1


def test_promotion_time_is_reported_as_unusable_for_calibration(home, repo) -> None:
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-stream",
            plan="plan-a",
            gate="passed",
            worker_seconds=600,
            completed_at_source="stream_mtime",
        ),
        root=repo,
    )
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-promotion",
            plan="plan-a",
            gate="passed",
            worker_seconds=6000,
            completed_at_source="promotion_time",
        ),
        root=repo,
    )

    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})
    row = report["plans"][0]

    assert report["excluded_unusable_completion"] == 1
    assert row["excluded_unusable_completion"] == 1
    assert row["runs"] == 1
    assert row["mean_minutes"] == 10.0


def test_explicit_completion_time_is_usable_for_effort(home, repo) -> None:
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-explicit",
            plan="plan-a",
            gate="passed",
            worker_seconds=900,
            completed_at_source="provided",
        ),
        root=repo,
    )

    report = ledger.effort_report(PROJECT, root=repo, declared={"plan-a": "M"})

    assert report["plans"][0]["runs"] == 1
    assert report["plans"][0]["measured_minutes"] == 15.0
    assert report["excluded_unusable_completion"] == 0


def test_declared_effort_is_read_from_the_plans_themselves(home, repo) -> None:
    """One copy of the claim, so it cannot drift from the measurement."""
    plan = repo / "docs" / "plans" / "plan-a.html"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        '<meta name="plan-slug" content="plan-a">'
        '<meta name="plan-effort" content="L">'
        "<title>Plan A</title></head><body></body></html>"
    )
    assert ledger.declared_efforts(PROJECT, repo) == {"plan-a": "L"}


def test_the_summary_rolls_up_gates_roster_and_measured_effort(home, repo) -> None:
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-pass",
            plan="plan-a",
            gate="passed",
            worker_seconds=600,
            completed_at_source="terminal_event",
        ),
        root=repo,
    )
    ledger.append_run(
        PROJECT,
        ledger.build_record(run_id="r-fail", plan="plan-b", gate="failed"),
        root=repo,
    )

    summary = ledger.summary(PROJECT, root=repo)

    assert summary["runs"] == 2
    assert summary["run_kinds"] == {"live": 2, "shadow": 0}
    assert summary["gates"] == {
        "live": {"failed": 1, "passed": 1},
        "shadow": {},
    }
    assert summary["members"] == 1
    assert summary["members_with_session"] == 0
    assert summary["plans"] == ["plan-a", "plan-b"]
    assert summary["effort"]["plans"][0]["plan"] == "plan-a"


# ── The read tool ───────────────────────────────────────────────────────────


def _mcp_tool(name: str):
    """Return one client-facing tool entry rather than its implementation helper."""
    from reckon import mcp

    return next(
        item for item in mcp.mcp._tool_manager.list_tools() if item.name == name
    )


def _call_mcp(name: str, **arguments):
    """Exercise the argument validation and dispatch path an MCP client reaches."""
    return asyncio.run(_mcp_tool(name).run(arguments))


def test_every_read_tool_rejects_an_unknown_keyword_with_its_vocabulary() -> None:
    for name in ("read_plan", "roadmap", "audit", "crew"):
        tool = _mcp_tool(name)
        accepted = sorted(tool.parameters["properties"])

        with pytest.raises(Exception, match="Unknown parameters") as rejected:
            asyncio.run(tool.run({"document": "not-an-accepted-parameter"}))

        message = str(rejected.value)
        assert "document" in message
        assert "Accepted parameters:" in message
        assert all(parameter in message for parameter in accepted)
        assert tool.parameters["additionalProperties"] is False


def _assert_default_view(envelope: dict, expected: str) -> None:
    """A default read must name its view; a miss prints the whole envelope."""
    assert envelope.get("view") == expected, json.dumps(
        envelope, indent=2, sort_keys=True, default=str
    )


def _read_surface_checkout(root: Path) -> Path:
    """A two-plan checkout under a temporary root, isolated from the repository.

    Every read view is exercised against this tree rather than the repository
    under test. A whole-repository read parses every plan the checkout holds
    and resolves git history per document, so it measures the size of the
    checkout rather than the shape of the response, and on a shared checkout it
    contends with peer sessions. Two plans pin the resource list and every
    view's payload without that cost.
    """
    from reckon._plan_html import write_state

    (root / "docs" / "plans").mkdir(parents=True)
    (root / "docs" / "state" / "reckon").mkdir(parents=True)
    for slug, status, impl in (("alpha", "active", 0.4), ("beta", "shipped", 1.0)):
        bare = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="docs-project" content="reckon">'
            f"<title>{slug}</title></head>"
            '<body><main class="plan-doc"></main></body></html>'
        )
        state = {"slug": slug, "title": slug.title(), "status": status, "impl": impl}
        (root / "docs" / "plans" / f"{slug}.html").write_text(
            write_state(bare, state), encoding="utf-8"
        )
    (root / "docs" / "state" / "reckon" / "index.json").write_text(
        json.dumps(
            {"project": "reckon", "doc": "index", "data": {"projects": [], "sprints": []}}
        ),
        encoding="utf-8",
    )
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "worker@example.invalid"],
        ["config", "user.name", "Worker"],
        ["add", "docs"],
        ["commit", "-q", "-m", "chore: seed"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    return root


def test_every_read_view_returns_and_large_defaults_are_compact(
    home, outside_home, tmp_path
) -> None:
    """A client can inspect every read shape without touching workstation state."""
    checkout = _read_surface_checkout(tmp_path / "read-surface")

    before = _outside_state()
    assert _store._config_home() == home.resolve()

    discovery = _call_mcp("read_plan", project="reckon", checkout_path=str(checkout))
    _assert_default_view(discovery, "summary")
    selected = next(
        item for item in discovery["resources"] if item.get("type") == "plan"
    )
    selector = {
        "project": "reckon",
        "type": "plan",
        "id": selected["slug"],
    }

    responses = [discovery]
    responses.extend(
        [
            _call_mcp(
                "read_plan",
                resource=selector,
                view=view,
                checkout_path=str(checkout),
                limit=1,
            )
            for view in ("summary", "detail", "history", "version", "raw", "schema")
        ]
    )
    responses.extend(
        [
            _call_mcp(
                "roadmap",
                project="reckon",
                view=view,
                checkout_path=str(checkout),
                limit=1,
            )
            for view in ("summary", "detail", "raw")
        ]
    )
    responses.extend(
        [
            _call_mcp(
                "audit",
                project="reckon",
                view=view,
                checkout_path=str(checkout),
                limit=1,
            )
            for view in ("summary", "detail", "raw", "schema")
        ]
    )
    responses.extend(
        [
            _call_mcp(
                "crew",
                project="reckon",
                view=view,
                checkout_path=str(checkout),
                limit=1,
            )
            for view in (
                "directory",
                "drain",
                "scopes",
                "summary",
                "flight",
                "live",
                "records",
                "ledger",
                "budget",
            )
        ]
    )

    audit_default = _call_mcp("audit", project="reckon", checkout_path=str(checkout))
    responses.append(audit_default)
    _assert_default_view(audit_default, "summary")
    assert audit_default["state"]["checked"] >= audit_default["state"]["conformant"]
    counts = audit_default["state"]["finding_counts"]
    assert {"by_severity", "by_code"} <= set(counts)
    assert len(json.dumps(discovery)) < 32 * 1024
    assert len(json.dumps(audit_default)) < 32 * 1024
    assert all(isinstance(response, dict) for response in responses)
    assert _store._config_home() == home.resolve()
    assert _outside_state() == before


def test_a_document_audit_keeps_its_own_findings_by_default(home) -> None:
    checkout = Path(__file__).resolve().parents[1]
    document = next((checkout / "docs" / "plans").glob("*.html"))

    result = _call_mcp(
        "audit",
        project="reckon",
        path=str(document),
        checkout_path=str(checkout),
    )

    assert result["checked"] == 1
    assert result["path"] == str(document)
    assert "findings" in result
    assert "view" not in result


def test_hold_history_is_exposed_with_count_and_total_duration(home, repo) -> None:
    held = {
        "backend": "alpha",
        "purpose": "dispatch",
        "held": True,
        "effective_ceiling_pct": 95.0,
        "reason": "utilisation is at the effective ceiling",
        "state": {
            "utilisation_pct": 97.0,
            "resets_at": "2026-08-12T12:10:00Z",
        },
    }
    clear = {**held, "purpose": "resume", "held": False}
    ledger.record_hold_checks(
        PROJECT, [held], checked_at="2026-08-12T12:00:00Z", root=repo
    )
    ledger.record_hold_checks(
        PROJECT, [clear], checked_at="2026-08-12T12:02:15Z", root=repo
    )

    summary = ledger.summary(PROJECT, root=repo)

    def _cli_view(name: str) -> dict:
        result = CliRunner().invoke(
            cli_main,
            [
                "crew",
                "view",
                name,
                "--project",
                PROJECT,
                "--checkout-path",
                str(repo),
            ],
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    records = _cli_view("records")
    # The committed rows are the records view's document; the hold history is
    # the ledger view's, so the count and the total duration are read from it.
    from reckon import mcp

    held_cli = _cli_view("ledger")
    committed = mcp._crew(PROJECT, view="ledger", checkout_path=str(repo))
    assert summary["holds"] == 1
    assert summary["open_holds"] == 0
    assert summary["total_held_seconds"] == 135

    # The rows the records document serves are the committed ones, and this case
    # commits none: what it writes is a hold. Stated as the empty list rather
    # than as equality with the MCP read, which resolves the same owner and so
    # would call an emptied document equal.
    assert records["project"] == PROJECT
    assert records["runs"] == []

    # Every field of the hold this case wrote, against the values it wrote them
    # with: the id derived from the backend and the opening stamp, the duration
    # measured between the opening check and the clearing one, and the state the
    # opening check carried. This is what a read returning the aggregate whole,
    # or returning nothing at all, fails.
    hold = held_cli["holds"][0]
    assert hold["hold_id"] == "hold-alpha-20260812120000"
    assert hold["backend"] == "alpha"
    assert hold["purpose"] == "dispatch"
    assert hold["opened_at"] == "2026-08-12T12:00:00Z"
    assert hold["closed_at"] == "2026-08-12T12:02:15Z"
    assert hold["held_seconds"] == 135
    assert hold["closed_by_purpose"] == "resume"
    assert hold["utilisation_pct"] == 97.0
    assert hold["resets_at"] == "2026-08-12T12:10:00Z"
    assert hold["effective_ceiling_pct"] == 95.0
    assert hold["reason"] == "utilisation is at the effective ceiling"
    # The MCP read on the same owner returns the same recorded row, so both
    # surfaces are held to the fixture's values rather than to each other.
    assert committed["holds"][0]["hold_id"] == "hold-alpha-20260812120000"
    assert committed["holds"][0]["held_seconds"] == 135


def _worktree(repo: Path, name: str) -> Path:
    """Cut a second checkout of the repo, as a worker would work inside."""
    path = repo.parent / name
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(path), "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    return path


def test_the_crew_tool_reads_the_ledger_and_the_live_pointers(home, repo) -> None:
    from reckon import mcp

    record = _dispatch(repo)
    _init_ledger(repo)
    aggregate = ledger.ledger_path(PROJECT, repo)
    before = aggregate.read_bytes()
    _, version_before = ledger.load(PROJECT, repo)
    ledger.append_run(
        PROJECT,
        ledger.build_record(run_id="r-one", plan="plan-a", gate="passed"),
        root=repo,
    )

    committed = mcp._crew(PROJECT, view="ledger", checkout_path=str(repo))
    live = mcp._crew(PROJECT, view="live", checkout_path=str(repo))

    assert [item["run_id"] for item in committed["runs"]] == ["r-one"]
    assert committed["version"] == version_before
    assert aggregate.read_bytes() == before
    _assert_run_file(PROJECT, repo, ledger.runs(PROJECT, repo)[0])
    assert [row["run_id"] for row in live["runs"]] == [record["run_id"]]
    assert live["runs"][0]["classification"] == "running"


def test_the_crew_tool_answers_a_projects_history_from_any_checkout(home, repo) -> None:
    """One store answers the project's history; the path names the asking tree.

    The per-run documents were the ledger, so a read inside a worker's worktree
    answered only the runs promoted into that worktree. The run store under the
    crew home is the store every checkout reads, so a run promoted from the
    registered checkout and one promoted from a worktree both answer, and what
    stays the caller's own is the path the answer reports.
    """
    from reckon import mcp

    worktree = _worktree(repo, "worker-checkout")
    ledger.append_run(
        PROJECT,
        ledger.build_record(run_id="r-main", plan="plan-a", gate="passed"),
        root=repo,
    )
    ledger.append_run(
        PROJECT,
        ledger.build_record(run_id="r-worktree", plan="plan-a", gate="passed"),
        root=worktree,
    )

    from_worktree = mcp._crew(PROJECT, view="ledger", checkout_path=str(worktree))
    from_main = mcp._crew(PROJECT, view="ledger", checkout_path=str(repo))

    assert sorted(item["run_id"] for item in from_worktree["runs"]) == [
        "r-main",
        "r-worktree",
    ]
    assert sorted(item["run_id"] for item in from_main["runs"]) == [
        "r-main",
        "r-worktree",
    ]
    assert from_worktree["path"].startswith(str(worktree))
    assert from_main["path"].startswith(str(repo))


def test_an_unknown_crew_view_names_every_view_it_has(home, repo) -> None:
    from reckon import mcp
    from reckon.mcp_views import CREW_VIEWS

    result = mcp._crew(PROJECT, view="everything")

    assert result["ok"] is False
    assert result["error"] == "invalid_view"
    prefix = result["message"].split(";", 1)[0]
    assert prefix.startswith("view must be ")
    named = prefix[len("view must be ") :].replace(" or ", ", ").split(", ")
    assert not set(CREW_VIEWS) - set(named), (
        f"refusal omits {sorted(set(CREW_VIEWS) - set(named))}"
    )
    assert not set(named) - set(CREW_VIEWS), (
        f"refusal names unregistered {sorted(set(named) - set(CREW_VIEWS))}"
    )
    assert len(named) == len(CREW_VIEWS), f"refusal repeats a name: {named}"


def test_the_crew_tool_reads_budget_headroom_from_the_ledger(home, repo) -> None:
    """The pre-flight an in-harness orchestrator reads is the same one the CLI runs."""
    from reckon import mcp

    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-one",
            plan="plan-a",
            gate="passed",
            agent={"backend": "native"},
            budget={
                "headroom": "known",
                "utilisation_pct": 100.0,
                "resets_at": "2099-01-01T00:00:00Z",
            },
        ),
        root=repo,
    )

    report = mcp._crew(PROJECT, view="budget", checkout_path=str(repo))

    assert report["ok"] is True
    assert report["held"] is True
    assert report["held_backends"] == ["native"]
    assert report["resume_at"] == "2099-01-01T00:00:00Z"


def test_the_crew_budget_view_never_records_a_hold(home, repo) -> None:
    from reckon import mcp

    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-one",
            plan="plan-a",
            gate="passed",
            agent={"backend": "native"},
            budget={
                "headroom": "known",
                "utilisation_pct": 100.0,
                "resets_at": "2099-01-01T00:00:00Z",
            },
        ),
        root=repo,
    )
    before, version_before = ledger.load(PROJECT, repo)

    report = mcp._crew(PROJECT, view="budget", checkout_path=str(repo))

    after, version_after = ledger.load(PROJECT, repo)
    assert report["held"] is True
    assert version_after == version_before
    assert after["holds"] == before["holds"] == []


def test_the_mcp_surface_holds_at_five_tools() -> None:
    from reckon import mcp

    names = {item.name for item in mcp.mcp._tool_manager.list_tools()}

    assert names == {"read_plan", "edit_plan", "roadmap", "audit", "crew"}


# ── Two in-flight measurements survive the pointer they were held on ────────


def _measured_config(default: str) -> dict:
    """CONFIG plus a second CLI lane, so a hand-over has somewhere to go."""
    return {
        **CONFIG,
        "default_backend": default,
        "backends": {
            **CONFIG["backends"],
            "beta": {
                "launch": "cli",
                "command": "claude",
                "sandbox": "worktree-full",
                "time_budget": "25m",
            },
        },
        "budget": {
            "utilisation_ceiling_pct": 100,
            "resume_reserve_pct": 5,
            "exhausted_statuses": [],
        },
    }


def _row_from_disk(repo: Path, run_id: str) -> dict:
    """Read one promoted row back out of its own run file.

    Deliberately not from the promotion return value and not from the pointer:
    the claim under test is that the figures reach durable storage, and a record
    handed back in memory cannot demonstrate that.
    """
    path = repo / "docs" / "state" / PROJECT / "runs" / f"{run_id}.json"
    stored = json.loads(path.read_text())
    assert stored["run_id"] == run_id
    assert "store_write" not in stored
    return stored


def _terminal_result(fixture: str) -> dict:
    """The fixture's own terminal event, so expectations are derived from it."""
    events = [
        json.loads(line)
        for line in (FIXTURES / fixture).read_text().splitlines()
        if line.strip()
    ]
    return events[-1]


def _name_tokens(name: str) -> set[str]:
    """The alphanumeric words in a filename, so a match is a whole word."""
    return {token for token in re.split(r"[^A-Za-z0-9]+", name) if token}


def _entry_belongs_to_this_file(path: Path) -> bool:
    """Whether a live-directory entry could have been created by a test here.

    The live pointer directory under this workstation's real config home is
    shared with peer sessions, so comparing it whole reports a peer's write as
    this suite's. A pointer records the project it claims, and every dispatch
    in this file uses ``PROJECT``, so a pointer naming another project is a
    peer's and is not this suite's to report. A filename carrying ``PROJECT``
    as a whole word is treated the same way, which also covers an entry caught
    between its write and a parseable read.
    """
    if PROJECT in _name_tokens(path.name):
        return True
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and str(record.get("project") or "") == PROJECT


def _owned_live_state(live: Path) -> list[tuple[str, int]]:
    """The live-pointer entries a test in this file could have created."""
    if not live.exists():
        return []
    return sorted(
        (str(path), path.stat().st_mtime_ns)
        for path in live.rglob("*")
        if path.is_file() and _entry_belongs_to_this_file(path)
    )


def _outside_state() -> list[tuple[str, int]]:
    """Snapshot the durable state this test suite must never touch.

    Two directories, because the two hazards are different. The live pointer
    directory under this workstation's real config home is where a test that
    forgets its isolation corrupts another session's view of what is running.
    The checkout's own state tree is where it would corrupt the project's real
    ledger. An isolated read does not prove an isolated write, so both are
    compared before and after a promotion; absence is a legitimate state.

    Both arms are narrowed to the state a test *in this file* could create. The
    live directory is shared with peer sessions, so only the entries naming the
    project this file dispatches under are compared; the checkout state arm is
    the same project's slice of the state tree, which is the only part a test
    here could write.
    """
    isolated = os.environ.pop("RECKON_HOME", None)
    try:
        live = _store._config_home() / "crew" / "live"
    finally:
        if isolated is not None:
            os.environ["RECKON_HOME"] = isolated
    state = Path(__file__).resolve().parents[1] / "docs" / "state" / PROJECT
    return sorted(
        _owned_live_state(live)
        + [
            (str(path), path.stat().st_mtime_ns)
            for path in state.rglob("*")
            if path.is_file()
        ]
    )


def test_the_outside_state_guard_ignores_a_peer_and_catches_only_its_own(
    home, repo, tmp_path
) -> None:
    """A peer's live write is invisible; this file's own is not.

    The guard exists to fail a run that leaves a pointer in the real live
    directory, but that directory is shared with peer sessions, so an
    unfiltered comparison fails on a peer's write. Both directions run against
    a stand-in directory rather than the real one, so this test never writes
    the workstation state it is describing.
    """
    record = _dispatch(repo)
    real_pointer = home / "crew" / "live" / f"{record['run_id']}.json"
    assert real_pointer.is_file()

    stand_in = tmp_path / "live"
    stand_in.mkdir()
    before = _owned_live_state(stand_in)

    # A peer's pointer, with a filename that carries "project" as a substring
    # but not as a whole-word token, and a project this file never dispatches.
    peer = stand_in / "r-20260101T000000000000-a-project-that-is-not-ours.json"
    peer.write_text(
        json.dumps({"project": "some-peer-project", "node": "a-project-node"})
    )
    assert _owned_live_state(stand_in) == before

    # This file's own pointer, copied byte-for-byte from the run it dispatched.
    own = stand_in / real_pointer.name
    own.write_text(real_pointer.read_text())
    assert _owned_live_state(stand_in) != before


def test_a_dispatch_that_bypasses_the_crew_home_is_caught_by_the_guard(
    home, repo, outside_home, monkeypatch
) -> None:
    """The outside guard must fire on the write it exists to catch.

    A home resolved past the ``RECKON_HOME`` patch is how a fixture pointer
    reached the workstation's live directory, and the value of the guard is
    that it still reports such a write once it looks at a home the test owns.
    Here the dispatch the isolation case runs is made with the patch absent, so
    its live pointer lands in the default home; the guard sees the change and
    reports it, rather than passing because it looks nowhere.
    """
    outside = _outside_state()
    with monkeypatch.context() as without_patch:
        without_patch.delenv("RECKON_HOME", raising=False)
        _dispatch(repo)
    assert _outside_state() != outside


def test_a_promoted_row_carries_the_throughput_its_observation_measured(
    home, repo, outside_home
) -> None:
    """The rate a run generated at must outlive the pointer that measured it.

    Every figure here is read off the terminal event the worker's own stream
    carries. Discarding them at promotion is what makes a past slice
    unrecomputable: the only way to learn how fast a configuration produced is
    to dispatch it again, which spends the resource the question is about.
    """
    outside = _outside_state()
    config = _measured_config("beta")
    record = crew.dispatch(
        node=_node(),
        project=PROJECT,
        repo=repo,
        config=config,
        session="rate-session",
        launcher=lambda plan, *, log_path, stderr_path, prompt_path: os.getpid(),
    )
    Path(record["log_path"]).write_text((FIXTURES / "claude-turn.jsonl").read_text())
    result = _terminal_result("claude-turn.jsonl")
    generation_seconds = result["duration_api_ms"] / 1000
    window = min(entry["contextWindow"] for entry in result["modelUsage"].values())

    crew.complete(record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER)

    row = _row_from_disk(repo, record["run_id"])
    measured = row["throughput"]
    assert measured["generation_seconds"] == generation_seconds
    assert measured["machine_seconds"] == round(
        result["duration_ms"] / 1000 - generation_seconds, 3
    )
    assert measured["tokens_per_second"] == round(
        measured["generated_tokens"] / generation_seconds, 2
    )
    assert measured["input_utilisation_pct"] == round(
        100.0 * measured["peak_input_tokens"] / window, 1
    )
    assert _outside_state() == outside


def test_a_run_that_measured_no_rate_omits_the_keys_it_could_not_measure(
    home, repo
) -> None:
    """A missing span must read as missing, never as a rate of nothing.

    This backend reports what a turn consumed but not how long inference took,
    so it can support a token count and no generation rate at all. The row must
    carry the counts it has and omit the rest — a stored null or zero would tell
    a later reader the rate was measured and found to be nil, which is a claim
    about the model rather than about the stream.
    """
    record = _dispatch(repo, fixture="codex-turn.jsonl")

    crew.complete(record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER)

    row = _row_from_disk(repo, record["run_id"])
    measured = row["throughput"]
    assert measured["generated_tokens"] > 0
    for key in (
        "generation_seconds",
        "machine_seconds",
        "tokens_per_second",
        "input_utilisation_pct",
    ):
        assert key not in measured
    assert None not in measured.values()


def test_a_run_with_no_terminal_observation_carries_no_throughput_at_all(
    home, repo
) -> None:
    """Nothing measured means no block, not an empty one.

    An empty mapping is the failure this guards: it is truthy enough to survive
    a careless ``if row.get("throughput")`` and reads to a human as a
    measurement that came back blank.
    """
    record = _dispatch(repo)
    Path(record["log_path"]).write_text("")

    crew.complete(record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER)

    assert "throughput" not in _row_from_disk(repo, record["run_id"])


def test_a_promoted_row_carries_the_budget_fallback_its_pointer_held(
    home, repo, outside_home
) -> None:
    """A hand-over recorded only on the pointer is lost at promotion.

    The substitution is the one fact that stops a calibration slice crediting a
    fallback run to the lane the caller named, and the pointer holding it is
    deleted by the very act that writes the row.
    """
    outside = _outside_state()
    config = _measured_config("alpha")
    config["backends"] = {
        **config["backends"],
        "alpha": {**config["backends"]["alpha"], "fallback": "beta"},
    }
    ledger.append_run(
        PROJECT,
        ledger.build_record(
            run_id="r-spent",
            plan="plan-a",
            gate="passed",
            agent={"backend": "alpha"},
            completed_at="2099-01-01T00:00:00Z",
            budget={
                "headroom": "known",
                "utilisation_pct": 100.0,
                "resets_at": "2099-01-01T01:00:00Z",
            },
        ),
        root=repo,
    )
    ledger.register_member(PROJECT, "worker-a", harness="alpha", root=repo)
    record = crew.dispatch(
        node=_node(),
        project=PROJECT,
        repo=repo,
        config=config,
        session="handover-session",
        member="worker-a",
        launcher=lambda plan, *, log_path, stderr_path, prompt_path: os.getpid(),
    )
    assert record["backend"] == "beta"
    assert record["budget_fallback"]["requested_backend"] == "alpha"

    crew.complete(record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER)

    fallback = _row_from_disk(repo, record["run_id"])["budget_fallback"]
    assert fallback["requested_backend"] == "alpha"
    assert fallback["used_backend"] == "beta"
    assert fallback["hold"]["held"] is True
    assert fallback["hold"]["backend"] == "alpha"
    assert _outside_state() == outside


def test_a_run_that_was_never_handed_over_omits_the_fallback_key(home, repo) -> None:
    """Ran-on-the-lane-asked-for and was-substituted must not read alike."""
    record = _dispatch(repo, fixture="codex-turn.jsonl")

    crew.complete(record["run_id"], gate="passed", live_run_waiver=_PLUMBING_WAIVER)

    assert "budget_fallback" not in _row_from_disk(repo, record["run_id"])


# ── The backfill entry point fills rows the recording predates ───────────────
#
# Rows promoted before the two per-run figures were recorded at promotion are
# recovered by a re-runnable extractor that fills them from the streams still
# on disk, reporting rows filled and rows skipped for a missing stream as
# separate numbers, and recording absent (never zero) for a stream that is
# gone. Proven against a synthetic ledger; the repository ledger is not touched.


def _backfill_figure_stream_text() -> str:
    events = [
        {
            "type": "assistant",
            "message": {
                "id": "probe",
                "content": [{"type": "text", "text": "reading"}],
                "usage": {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 30,
                    "cache_read_input_tokens": 68,
                },
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "write",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Write",
                        "input": {"file_path": "src/fig.py"},
                    },
                    {
                        "type": "tool_use",
                        "name": "Edit",
                        "input": {"file_path": "src/fig.py"},
                    },
                ],
                "usage": {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 98,
                },
            },
        },
    ]
    return "\n".join(json.dumps(event) for event in events) + "\n"


def test_backfill_fills_two_figures_and_reports_missing_streams_as_skipped(
    home: Path, repo: Path
) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        from derive_run_figures import backfill_run_figures
    finally:
        sys.path.pop(0)

    filled_dir = home / "crew" / "runs" / "r-fillable"
    filled_dir.mkdir(parents=True)
    filled_stream = filled_dir / "stream.jsonl"
    filled_stream.write_text(_backfill_figure_stream_text(), encoding="utf-8")
    filled = ledger.build_record(
        run_id="r-fillable",
        plan="work",
        gate="passed",
        node_definition={"id": "r-fillable", "write_paths": ["src/fig.py"]},
        spec_level="guided",
        role="implement",
        agent={"model": "fig-model", "effort": "medium"},
        completed_at_source="provided",
        changed_lines={"added": 4, "removed": 0, "files": 1},
        manifest_path=str(filled_dir / "manifest.md"),
    )
    missing = ledger.build_record(
        run_id="r-missing",
        plan="work",
        gate="passed",
        node_definition={"id": "r-missing", "write_paths": ["src/fig.py"]},
        spec_level="guided",
        role="implement",
        agent={"model": "fig-model", "effort": "medium"},
        completed_at_source="provided",
        changed_lines={"added": 4, "removed": 0, "files": 1},
        manifest_path=str(home / "crew" / "runs" / "r-missing" / "manifest.md"),
    )
    # The backfill consumes unsplit historical rows; append_run creates only
    # current per-run files, so seed the historical source explicitly.
    ledger.write(
        PROJECT, {"members": [], "holds": [], "runs": [filled, missing]}, 0, repo
    )
    assert not ledger.run_path(PROJECT, "r-fillable", repo).exists()
    assert not ledger.run_path(PROJECT, "r-missing", repo).exists()

    result = backfill_run_figures(PROJECT, root=repo)

    assert result["rows_filled"] == 1
    assert result["rows_skipped"] == 1
    data, _version = ledger.load(PROJECT, root=repo)
    rows = {row["run_id"]: row for row in data["runs"]}
    assert rows["r-fillable"]["tool_steps"] == 2.0
    assert rows["r-fillable"]["orientation_input_tokens"] == 220.0
    # A missing stream records each figure as absent, never as zero: an
    # unmeasured run must not read as a free one.
    assert rows["r-missing"]["tool_steps"] is None
    assert rows["r-missing"]["orientation_input_tokens"] is None
    assert rows["r-missing"]["tool_steps"] != 0
    assert rows["r-missing"]["orientation_input_tokens"] != 0

    again = backfill_run_figures(PROJECT, root=repo)
    assert again["rows_filled"] == 0
    assert again["rows_skipped"] == 0


def test_duration_backfill_uses_shared_observation_and_marks_real_gaps(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import backfill_run_durations as duration_backfill
    finally:
        sys.path.pop(0)

    streams = tmp_path / "streams"
    measured_stream = streams / "r-measured" / "stream.jsonl"
    measured_stream.parent.mkdir(parents=True)
    measured_stream.write_text(
        (FIXTURES / "claude-turn.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    spanless_stream = streams / "r-spanless" / "stream.jsonl"
    spanless_stream.parent.mkdir(parents=True)
    spanless_stream.write_text(
        json.dumps({"type": "assistant", "message": {"content": []}}) + "\n",
        encoding="utf-8",
    )
    codex_stream = streams / "r-codex-legacy" / "stream.jsonl"
    codex_stream.parent.mkdir(parents=True)
    codex_stream.write_text(
        (FIXTURES / "codex-turn.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    rows = []
    for run_id, backend in (
        ("r-measured", "claude"),
        ("r-spanless", "claude"),
        ("r-codex-legacy", "codex"),
        ("r-missing", "claude"),
    ):
        row = ledger.build_record(
            run_id=run_id,
            plan="work",
            gate="passed",
            backend=backend,
            worker_seconds=20,
        )
        # These rows model records committed before duration status existed.
        row.pop("duration_measurement")
        rows.append(row)
    ledger.write(
        PROJECT,
        {"members": [], "runs": rows, "holds": []},
        0,
        root=repo,
    )

    shared_observe = duration_backfill.observe_stream
    observed = []

    def recording_observe(**kwargs):
        observed.append(kwargs["backend"]["command"])
        return shared_observe(**kwargs)

    monkeypatch.setattr(duration_backfill, "observe_stream", recording_observe)
    receipt_sessions = []

    class Receipt:
        generation_seconds = 12.0
        machine_seconds = 8.0

    def receipt_for(session_id, **_kwargs):
        receipt_sessions.append(session_id)
        return Receipt()

    monkeypatch.setattr(duration_backfill, "read_rollout_receipt", receipt_for)

    result = duration_backfill.backfill_run_durations(
        PROJECT, root=repo, streams_root=streams
    )

    assert result == {
        "project": PROJECT,
        "rows_processed": 4,
        "rows_measured": 2,
        "rows_underivable": 2,
        "streams_found": 3,
        "streams_missing": 1,
        "ledger_version": 2,
    }
    assert observed == ["claude", "claude", "codex"]
    assert receipt_sessions == ["019ff509-8a60-7723-94fd-65942a6d8faa"]
    data, _version = ledger.load(PROJECT, root=repo)
    by_id = {row["run_id"]: row for row in data["runs"]}
    measured = by_id["r-measured"]
    assert ledger.duration_measurement_state(measured) == "measured"
    assert measured["wall_seconds"] == pytest.approx(
        measured["throughput"]["generation_seconds"]
        + measured["throughput"]["machine_seconds"]
    )
    assert by_id["r-spanless"]["duration_measurement"]["reason"] == (
        "stream_has_no_model_span"
    )
    assert ledger.duration_measurement_state(by_id["r-codex-legacy"]) == "measured"
    assert by_id["r-missing"]["duration_measurement"] == {
        "status": "underivable",
        "reason": "stream_missing",
    }
    assert by_id["r-missing"]["duration_measurement"] != 0

    again = duration_backfill.backfill_run_durations(
        PROJECT, root=repo, streams_root=streams
    )
    assert again["rows_processed"] == 0


def test_committed_runs_measure_or_explain_every_duration(
    repo: Path, tmp_path: Path
) -> None:
    """Every run row is scored: it measures its duration or states why it cannot.

    The repository no longer commits run documents — history lives in the
    durable store — so a case that read the repository's own ledger would assert
    this invariant over an empty population and prove nothing. The population
    here is one the test owns, scored by the same backfill a promotion runs:
    one run whose stream is present, one whose stream is gone. What is asserted
    is the invariant the retired corpus had to satisfy.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import backfill_run_durations as duration_backfill
    finally:
        sys.path.pop(0)

    streams = tmp_path / "streams"
    measured_stream = streams / "r-measured" / "stream.jsonl"
    measured_stream.parent.mkdir(parents=True)
    measured_stream.write_text(
        (FIXTURES / "claude-turn.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    rows = []
    for run_id in ("r-measured", "r-missing"):
        row = ledger.build_record(
            run_id=run_id, plan="work", gate="passed", backend="claude"
        )
        # These rows model records committed before duration status existed.
        row.pop("duration_measurement")
        rows.append(row)
    ledger.write(PROJECT, {"members": [], "runs": rows, "holds": []}, 0, root=repo)
    duration_backfill.backfill_run_durations(
        PROJECT, root=repo, streams_root=streams
    )

    data, _version = ledger.load(PROJECT, root=repo)

    missing = [
        str(row.get("run_id") or "")
        for row in data["runs"]
        if ledger.duration_measurement_state(row) == "missing"
    ]
    underivable = [
        row
        for row in data["runs"]
        if ledger.duration_measurement_state(row) == "underivable"
    ]

    assert missing == []
    assert underivable
    assert all(
        str(row["duration_measurement"].get("reason") or "").strip()
        for row in underivable
    )
    assert any(
        row["duration_measurement"]["reason"] == "stream_missing"
        for row in underivable
    )


# ── The run store exists beside the committed file ─────────────────────────
#
# The expand stage of the store swap: every promotion writes one durable row
# and its detail into an embedded SQLite store as a shadow, and no shadow
# failure may turn a committed file row into a failed promotion. The store is
# deliberately unread by every existing reader, so deleting it leaves every
# existing answer identical.


def _real_store_path() -> Path:
    xdg = Path.home() / ".config" / "reckon"
    config_home = xdg if xdg.exists() else Path.home() / "docs-server"
    return config_home / "crew" / "run_store.db"


def _real_store_traces(*run_ids: str) -> list[str]:
    """Any trace of these run ids in the real crew store's file, if any.

    The store a test writes is a shadow beside the committed ledger, resolved
    under the temporary config home; the real one is read only to prove nothing
    naming this test's runs landed in it. Searching the store's bytes for those
    run ids, rather than comparing the file's mere existence before and after,
    is what a peer promotion rewriting the real store cannot fail: a peer's row
    names the peer's runs, so it is no hit. The store is a single file, read
    directly; the real home's directory trees are not walked.
    """
    store = _real_store_path()
    return traces_naming(store.parent, (store.name,), run_ids)


def test_append_run_writes_the_shadow_store_beside_the_file(home, repo) -> None:
    from reckon import run_store

    record = ledger.build_record(
        run_id="r-store-echo",
        plan="plan-a",
        gate="passed",
        member_id="worker-a",
        completed_at="2026-09-09T00:00:00Z",
    )

    result = ledger.append_run(PROJECT, record, root=repo)

    assert result["store"] == {"status": "written"}
    store_location = run_store.store_path()
    assert store_location.is_file()
    with sqlite3.connect(str(store_location)) as connection:
        connection.row_factory = sqlite3.Row
        stored = connection.execute(
            'SELECT * FROM "runs" WHERE "run_id" = ?', ("r-store-echo",)
        ).fetchone()
        assert stored is not None
        detail = json.loads(
            connection.execute(
                'SELECT "detail" FROM "run_details" WHERE "run_id" = ?',
                ("r-store-echo",),
            ).fetchone()[0]
        )
    # The five query keys are answered from real columns on the runs row…
    assert stored["run_id"] == "r-store-echo"
    assert stored["member"] == "worker-a"
    assert stored["node"] == ""
    assert stored["project"] == PROJECT
    assert stored["completed_at"] == "2026-09-09T00:00:00Z"

    # …while the complete durable record still lives in the payload beside
    # them, so a field the declaration does not index is still kept forever.
    durable = json.loads(stored["payload"])
    assert durable["run_id"] == "r-store-echo"
    # The project routes the row through its column; it is not a field of the
    # record, so the payload is the row the promotion wrote and nothing more.
    assert "project" not in durable
    assert durable["member"] == "worker-a"
    assert durable["node"] == ""
    assert durable["gate"] == "passed"
    assert durable["completed_at"] == "2026-09-09T00:00:00Z"
    # The detail half carries only the declared wide fields, keyed to the run
    # by the shared run_id; no durable field leaks into what rotation may
    # wash out.
    assert set(detail) <= set(run_store.DETAIL_FIELDS)
    assert "run_id" not in detail
    assert {"member", "node", "project", "gate", "completed_at"}.isdisjoint(detail)
    # The real crew config home was not written to.
    # The real crew store carries no row for the run this test wrote.
    assert _real_store_traces("r-store-echo") == []


def test_a_raising_store_write_refuses_and_leaves_no_row(
    home, repo, monkeypatch
) -> None:
    """A store that will not take the row refuses the promotion.

    The run store is the durable authority for a promoted run, so an append it
    declines is a refusal rather than a merely unhealthy index: the run file
    written before the store is taken back, and neither store keeps the row.
    """
    from reckon import run_store

    record = ledger.build_record(run_id="r-store-fail", plan="plan-a", gate="passed")

    def broken_append(_project: str, _record_entry: dict) -> None:
        raise RuntimeError("injected store failure")

    monkeypatch.setattr(run_store, "append", broken_append)

    with pytest.raises(ledger.LedgerError, match="injected store failure"):
        ledger.append_run(PROJECT, record, root=repo)

    # Neither store keeps the refused row.
    assert ledger.runs(PROJECT, repo) == []
    assert not ledger.run_path(PROJECT, "r-store-fail", repo).exists()
    # The real crew store carries no row for the run this test wrote.
    assert _real_store_traces("r-store-fail") == []


def test_a_successful_index_write_follows_the_file_and_is_reported(
    home, repo, monkeypatch
) -> None:
    from reckon import run_store

    record = ledger.build_record(run_id="r-store-ok", plan="plan-a", gate="passed")
    append = run_store.append
    attempts = []

    def observed_append(project, row):
        _assert_run_file(project, repo, row)
        attempts.append(row["run_id"])
        append(project, row)

    monkeypatch.setattr(run_store, "append", observed_append)

    result = ledger.append_run(PROJECT, record, root=repo)

    assert result["store"] == {"status": "written"}
    stored = ledger.runs(PROJECT, repo)[0]
    assert stored == record
    assert "store_write" not in stored
    assert attempts == [record["run_id"]]
    assert ledger.index_lag(PROJECT, repo) == 0
    # The real crew store carries no row for the run this test wrote.
    assert _real_store_traces("r-store-ok") == []


def test_a_failed_index_write_keeps_the_rows_already_written(
    home, repo, monkeypatch
) -> None:
    """A refused append disturbs neither store and leaves no lag behind.

    The run store is the authority, so a failed append is a refusal rather than
    a row left for a repair pass: the run file is taken back, the row already
    written stays as it was, and the file and the store still agree.
    """
    from reckon import run_store

    first = ledger.build_record(run_id="r-store-first", plan="plan-a", gate="passed")
    succeeded = ledger.append_run(PROJECT, first, root=repo)
    raw = ledger.runs(PROJECT, repo)[0]
    assert raw == first
    assert succeeded["store"] == {"status": "written"}
    assert "store_write" not in raw
    assert ledger.index_lag(PROJECT, repo) == 0
    attempts = []

    def broken_append(project: str, record_entry: dict) -> None:
        attempts.append(record_entry["run_id"])
        raise RuntimeError("injected store failure")

    monkeypatch.setattr(run_store, "append", broken_append)
    second = ledger.build_record(run_id="r-store-second", plan="plan-a", gate="passed")
    index_before = run_store.store_path().read_bytes()
    with pytest.raises(ledger.LedgerError, match="injected store failure"):
        ledger.append_run(PROJECT, second, root=repo)

    assert attempts == [second["run_id"]]
    stored = {entry["run_id"]: entry for entry in ledger.runs(PROJECT, repo)}
    assert stored == {"r-store-first": first}
    assert "store_write" not in stored["r-store-first"]
    assert not ledger.run_path(PROJECT, "r-store-second", repo).exists()
    assert run_store.store_path().read_bytes() == index_before
    assert ledger.index_lag(PROJECT, repo) == 0


def test_existing_readers_are_identical_with_the_store_present_and_deleted(
    home, repo
) -> None:
    from reckon import run_store

    for suffix, gate, member in (("one", "passed", "m-a"), ("two", "failed", "m-b")):
        record = ledger.build_record(
            run_id=f"r-reader-{suffix}",
            plan="plan-a",
            gate=gate,
            member_id=member,
            completed_at=f"2026-09-09T00:0{suffix}1:00Z",
        )
        ledger.append_run(PROJECT, record, root=repo)
    ledger.register_member(PROJECT, "m-a", harness="native", root=repo)
    ledger.register_member(PROJECT, "m-b", harness="native", root=repo)

    def snapshot() -> dict:
        data, version = ledger.load(PROJECT, repo)
        return {
            "load_runs": [entry["run_id"] for entry in data["runs"]],
            "load_members": sorted(
                entry["id"] for entry in ledger.members(PROJECT, repo)
            ),
            "member_lookup": ledger.member(PROJECT, "m-a", root=repo)["id"],
            "read_records": [
                entry["run_id"] for entry in ledger.read_records(PROJECT, root=repo)[0]
            ],
            "runs": [entry["run_id"] for entry in ledger.runs(PROJECT, repo)],
            "summary_gates": ledger.summary(PROJECT, root=repo)["gates"],
            "version": version,
        }

    roster, _ = ledger.load_auxiliary(PROJECT, repo)
    with_store = snapshot()
    store_file = run_store.store_path()
    assert store_file.is_file()
    store_file.unlink()
    assert not store_file.exists()

    # Run history can be reimported; the authoritative roster needs restoring
    # through its own API when the entire store is deliberately deleted.
    run_store.import_ledger(PROJECT, root=repo)
    _, version = ledger.load_auxiliary(PROJECT, repo)
    ledger.write_members(PROJECT, roster["members"], version, root=repo)
    assert snapshot() == with_store


def test_the_store_is_created_from_empty_and_counts_its_rows_as_a_number(
    home, repo
) -> None:
    """The expand stage starts from no store and creates it on the first write.

    A fresh config home holds no SQLite database, so the first promotion
    creates the store from empty rather than migrating anything; after three
    promotions the store holds exactly three rows — the same count the
    committed file holds — and the real crew config home is never touched.
    The count is the number the dual-write stage is later believed on, so it
    is asserted as a number rather than as presence.
    """
    from reckon import run_store

    store_file = run_store.store_path()
    assert not store_file.exists()

    for index in range(3):
        record = ledger.build_record(
            run_id=f"r-from-empty-{index}",
            plan="plan-a",
            gate="passed",
            member_id="worker-a",
            completed_at=f"2026-09-09T00:00:0{index}Z",
        )
        result = ledger.append_run(PROJECT, record, root=repo)
        assert result["store"] == {"status": "written"}

    assert store_file.is_file()
    with run_store.RunStore() as stored:
        rows = stored.durable_rows(PROJECT)
    assert len(rows) == 3
    assert sorted(rows) == ["r-from-empty-0", "r-from-empty-1", "r-from-empty-2"]
    assert [entry["run_id"] for entry in ledger.runs(PROJECT, repo)] == [
        "r-from-empty-0",
        "r-from-empty-1",
        "r-from-empty-2",
    ]
    # The real crew store carries no row for the run this test wrote.
    assert _real_store_traces("r-from-empty-") == []


def test_tearing_the_store_down_leaves_the_committed_file_byte_identical(
    home, repo
) -> None:
    """Deleting the index preserves every authoritative run file and its readers."""
    from reckon import run_store

    store_file = run_store.store_path()
    aggregate = ledger.ledger_path(PROJECT, repo)

    for index in range(4):
        record = ledger.build_record(
            run_id=f"r-teardown-{index}",
            plan="plan-a",
            gate="passed",
            member_id="worker-a",
            completed_at=f"2026-09-09T00:00:{index}0Z",
        )
        ledger.append_run(PROJECT, record, root=repo)

    with run_store.RunStore() as stored:
        stored_count = len(stored.durable_rows(PROJECT))
    assert stored_count == 4
    before = {
        path: path.read_bytes()
        for path in aggregate.parent.joinpath("runs").glob("*.json")
    }
    assert len(before) == 4
    assert not aggregate.exists()
    assert store_file.is_file()

    store_file.unlink()
    assert not store_file.exists()

    assert {path: path.read_bytes() for path in before} == before
    assert ledger.index_lag(PROJECT, repo) == "no index"
    assert not store_file.exists()
    assert [entry["run_id"] for entry in ledger.runs(PROJECT, repo)] == [
        "r-teardown-0",
        "r-teardown-1",
        "r-teardown-2",
        "r-teardown-3",
    ]
    # The real crew store carries no row for the run this test wrote.
    assert _real_store_traces("r-teardown-") == []
