"""A request a plan fact refuses stops retrying and is reported with its cause."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from reckon.crew import queue_admission, runs
from reckon.crew.node import CrewError, TaskNode

obligations_module = importlib.import_module("reckon.crew.obligations")
holds_module = importlib.import_module("reckon.crew.admission.holds")

PROJECT = "plan-refusal-fixture"
SESSION = "coordinator-a"
PLAN = "fixture-plan"

CONFIG = {
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

DECLARED_DONE = "is declared done, so its work is already on the branch"
TERMINAL_PLAN = "so a dispatch of it can never launch"
REMOVED_SECTION = "no longer exists in plan"


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _plan_html(
    declarations: dict[str, str],
    *,
    status: str = "active",
    sections: tuple[str, ...] = ("s1", "s2"),
    waits: dict[str, list[str]] | None = None,
) -> str:
    quote = '"'
    anchors = "".join(
        f"<h2 id={quote}{name}{quote}>§{name}</h2>\n" for name in sections
    )
    waits_meta = ""
    if waits is not None:
        encoded_waits = json.dumps(waits).replace(quote, "&quot;")
        waits_meta = (
            f"<meta name={quote}plan-section-depends-on{quote} "
            f"content={quote}{encoded_waits}{quote}>\n"
        )
    encoded = json.dumps(declarations).replace(quote, "&quot;")
    return (
        "<!doctype html>\n"
        f"<meta name={quote}docs-project{quote} content={quote}{PROJECT}{quote}>\n"
        f"<meta name={quote}plan-status{quote} content={quote}{status}{quote}>\n"
        f"<meta name={quote}plan-section-declarations{quote} "
        f"content={quote}{encoded}{quote}>\n"
        f"{waits_meta}"
        f"{anchors}"
    )


def _write_plan(
    repository: Path,
    declarations: dict[str, str],
    *,
    status: str = "active",
    sections: tuple[str, ...] = ("s1", "s2"),
    waits: dict[str, list[str]] | None = None,
) -> None:
    (repository / "docs" / "plans" / f"{PLAN}.html").write_text(
        _plan_html(declarations, status=status, sections=sections, waits=waits),
        encoding="utf-8",
    )


def _commit_plan(repository: Path, message: str) -> None:
    _git(repository, "add", "--", f"docs/plans/{PLAN}.html")
    _git(repository, "commit", "-q", "-m", message)


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    root = tmp_path / "checkout"
    (root / "docs" / "plans").mkdir(parents=True)
    state = root / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    _write_plan(root, {"s1": "implementable", "s2": "implementable"})
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "worker@example.invalid")
    _git(root, "config", "user.name", "Worker")
    _git(root, "add", "--", "docs", "seed.txt")
    _git(root, "commit", "-q", "-m", "chore: seed the plan")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _config_for():
    config = json.loads(json.dumps(CONFIG))

    def resolve(pointer):
        return config

    return resolve


def _launcher(recorded: list[str]):
    def launch(plan, *, log_path, stderr_path, prompt_path):
        recorded.append(os.path.basename(str(prompt_path)))
        return os.getpid()

    return launch


def _node(node_id: str, section: str, **extra) -> TaskNode:
    return TaskNode(
        id=node_id,
        goal=f"build {section}",
        plan=PLAN,
        section=section,
        done_when=f"pytest reports passed for {section}",
        write_paths=[f"{section}.txt"],
        time_budget="20m",
        spec_level="exact",
        **extra,
    )


def _queue(repository: Path, *, section: str = "s1", run_id: str = "r-one"):
    return queue_admission.queue_requests(
        [_node(f"n-{run_id}", section)],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=CONFIG,
        run_ids={f"n-{run_id}": run_id},
    )


def _queued(run_id: str) -> dict:
    return runs.read_pointer(run_id)


def _owed_kinds() -> dict[str, str]:
    owed = obligations_module.obligations(PROJECT, SESSION)
    return {
        str(item.get("run_id") or ""): str(item.get("kind") or "")
        for item in owed["obligations"]
    }


def _owed_items() -> dict[str, dict]:
    owed = obligations_module.obligations(PROJECT, SESSION)
    return {str(item.get("run_id") or ""): item for item in owed["obligations"]}


def _refuse_once(repository: Path) -> dict:
    """Run one admission pass, then read the pointer it left behind."""
    queue_admission.admit_once(config_for=_config_for(), launcher=_launcher([]))
    return _queued("r-one")


def test_a_declared_done_section_is_refused_once_and_reported(
    repository: Path,
) -> None:
    """The section is done, so the request is refused once and names that fact.

    A declared-done section is the plan saying its work is on the branch. No
    pass and no lane changes that, so the request is refused once, held rather
    than retried, and reported as one duty naming the refusal and the section
    whose reopening would release the request.
    """
    _write_plan(repository, {"s1": "done", "s2": "implementable"})
    _commit_plan(repository, "chore: land s1")
    _queue(repository)

    pointer = _refuse_once(repository)
    assert pointer["failure_attempts"] == 1, pointer
    assert pointer["failure"].startswith("PermanentLaunchRefusal"), pointer["failure"]
    assert DECLARED_DONE in pointer["failure"]

    # The second pass holds rather than retrying: nothing the request reads has
    # moved, so another attempt could only refuse it again.
    queue_admission.admit_once(config_for=_config_for(), launcher=_launcher([]))
    assert _queued("r-one")["failure_attempts"] == 1, _queued("r-one")

    item = _owed_items()["r-one"]
    assert item["kind"] == obligations_module.QUEUED_PLAN_REFUSED_DUTY_KIND, item
    assert DECLARED_DONE in item["reason"], item
    assert "reopen" in item["next_command"], item


def test_a_terminal_plan_is_refused_the_same_way(repository: Path) -> None:
    """A plan closed after the request was queued refuses the launch outright."""
    _queue(repository)
    _write_plan(
        repository, {"s1": "implementable", "s2": "implementable"}, status="shipped"
    )
    _commit_plan(repository, "chore: close the plan")

    pointer = _refuse_once(repository)
    assert pointer["failure_attempts"] == 1, pointer
    assert TERMINAL_PLAN in pointer["failure"]

    item = _owed_items()["r-one"]
    assert item["kind"] == obligations_module.QUEUED_PLAN_REFUSED_DUTY_KIND, item
    assert TERMINAL_PLAN in item["reason"], item
    assert "reopen plan" in item["next_command"], item


def test_a_removed_section_is_refused_the_same_way(repository: Path) -> None:
    """The plan no longer carries the section, so nothing will ever launch it."""
    _queue(repository, section="s2")
    _write_plan(repository, {"s1": "implementable"}, sections=("s1",))
    _commit_plan(repository, "chore: drop s2")

    pointer = _refuse_once(repository)
    assert pointer["failure_attempts"] == 1, pointer
    assert REMOVED_SECTION in pointer["failure"]

    item = _owed_items()["r-one"]
    assert item["kind"] == obligations_module.QUEUED_PLAN_REFUSED_DUTY_KIND, item
    assert REMOVED_SECTION in item["reason"], item
    assert "restore section" in item["next_command"], item


def test_a_request_waiting_on_it_by_run_reaches_the_same_cause(
    repository: Path,
) -> None:
    """The waiter cannot be released by a request that can never launch."""
    _write_plan(repository, {"s1": "done", "s2": "implementable"})
    _commit_plan(repository, "chore: land s1")
    _queue(repository)

    _write_plan(
        repository,
        {"s1": "done", "s2": "implementable"},
        waits={"s2": ["run:r-one"]},
    )
    _commit_plan(repository, "chore: wait on the refused request")
    queue_admission.queue_requests(
        [_node("n-waiter", "s2")],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=CONFIG,
        run_ids={"n-waiter": "r-waiter"},
    )
    queue_admission.admit_once(config_for=_config_for(), launcher=_launcher([]))

    item = _owed_items()["r-waiter"]
    assert "r-one" in item["reason"], item
    assert DECLARED_DONE in item["reason"], item
    assert "reopen" in item["next_command"], item


def test_reopening_the_section_launches_it_on_the_next_pass(repository: Path) -> None:
    """The plan change that removes the cause releases the request."""
    _write_plan(repository, {"s1": "done", "s2": "implementable"})
    _commit_plan(repository, "chore: land s1")
    _queue(repository)
    _refuse_once(repository)

    _write_plan(repository, {"s1": "implementable", "s2": "implementable"})
    _commit_plan(repository, "chore: reopen s1")

    launched: list[str] = []
    queue_admission.admit_once(config_for=_config_for(), launcher=_launcher(launched))
    assert len(launched) == 1, "the plan change releases the request"
    assert _queued("r-one")["phase"] != queue_admission.QUEUED_PHASE


def test_a_permanent_refusal_is_not_retried_when_its_backoff_elapses(
    repository: Path,
) -> None:
    """The back-off is not what stops the retries; the plan fact is.

    A dispatch that itself refuses the launch records the same message, so this
    arm gives the launcher one and watches whether a later pass reaches it. A
    plan fact is refused before the launcher runs, and stays refused after the
    stamped retry instant has passed, which is the difference the request needed.
    """
    _write_plan(repository, {"s1": "done", "s2": "implementable"})
    _commit_plan(repository, "chore: land s1")
    _queue(repository)

    calls: list[int] = []

    def refusing_launcher(plan, *, log_path, stderr_path, prompt_path):
        calls.append(1)
        raise CrewError(
            "section 's1' of plan 'fixture-plan' is declared done, so its work "
            "is already on the branch"
        )

    queue_admission.admit_once(config_for=_config_for(), launcher=refusing_launcher)
    assert calls == [], "the plan fact is read before the launcher runs"

    future = datetime.now().astimezone() + timedelta(days=1)
    queue_admission.admit_once(
        config_for=_config_for(), launcher=refusing_launcher, now=future
    )
    assert calls == [], "a retry instant passing does not release a plan fact"
    assert _queued("r-one")["failure_attempts"] == 1


def test_a_store_lock_refusal_keeps_its_backoff() -> None:
    """A store lock clears when its holder finishes, so it is still retried."""
    now = datetime.now().astimezone()
    runs._write_json(
        runs.pointer_path("r-locked"),
        {
            "run_id": "r-locked",
            "project": PROJECT,
            "session": SESSION,
            "phase": queue_admission.QUEUED_PHASE,
            "queued_at": (now - timedelta(minutes=5)).isoformat(),
            "failure": "LockHeld: lock held: /store/plans.lock",
            "failure_at": now.isoformat(),
            "failure_attempts": 1,
            "retry_at": (now + timedelta(minutes=5)).isoformat(),
            "node": {"id": "n-locked", "plan": PLAN, "section": "s1"},
        },
    )
    pointer = runs.read_pointer("r-locked")

    assert holds_module._until_changed_hold(pointer, config_for=None) is None
    before = holds_module._retry_backoff_hold(pointer, moment=now, config_for=None)
    assert before and "not retried before" in before, before
    after = holds_module._retry_backoff_hold(
        pointer, moment=now + timedelta(minutes=6), config_for=None
    )
    assert after is None, "the back-off releases the request when it elapses"
