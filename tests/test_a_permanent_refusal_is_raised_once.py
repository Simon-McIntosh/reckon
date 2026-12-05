"""A kept launch worktree raises one duty and waits for that tree to change."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reckon.crew import queue_admission, routing, runs
from reckon.crew.node import CrewError
from tests.helpers.git import git
from tests.test_a_queued_launch_keeps_the_run_record import (
    PROJECT,
    SESSION,
    _config_for,
    _launcher,
    _prime_lane,
    _queued_request,
)
from tests.test_a_queued_launch_keeps_the_run_record import (
    admit_repo as _admit_repo,
)
from tests.test_a_queued_launch_keeps_the_run_record import (
    harness_handshake as _harness_handshake,
)

admit_repo = _admit_repo
harness_handshake = _harness_handshake

obligations_module = importlib.import_module("reckon.crew.obligations")
dispatch_module = importlib.import_module("reckon.crew.dispatch")


def _request(repository, tmp_path):
    config, resolve = _config_for()
    _prime_lane(tmp_path, config)
    request = _queued_request(repository, node_id="kept-tree", run_id="r-kept-tree")
    runs.queue_dispatch(request)
    return request, resolve


def _kept_tree(repository):
    tree = routing._launch_worktree_path(repository, SESSION, "kept-tree")
    tree.parent.mkdir(parents=True, exist_ok=True)
    git(repository, "worktree", "add", "--detach", str(tree), "HEAD")
    (tree / "delivered.txt").write_text("recoverable work\n", encoding="utf-8")
    git(tree, "add", "delivered.txt")
    git(tree, "commit", "-qm", "feat: preserve delivered content")
    return tree, git(tree, "rev-parse", "HEAD")


def _duties(run_id):
    return [
        item
        for item in obligations_module.obligations(PROJECT, SESSION)["obligations"]
        if item.get("run_id") == run_id
        and item.get("kind") == obligations_module.QUEUED_PLAN_REFUSED_DUTY_KIND
    ]


def test_a_kept_commit_is_raised_once_and_removal_releases_the_request(
    admit_repo: Path,
    tmp_path: Path,
) -> None:
    request, resolve = _request(admit_repo, tmp_path)
    tree, commit = _kept_tree(admit_repo)
    run_id = request["run_id"]
    launched = []
    launcher = _launcher(launched)

    first = queue_admission.admit_once(config_for=resolve, launcher=launcher)
    pointer = runs.read_pointer(run_id)
    assert first["launched"] == []
    assert "beyond its base" in pointer["failure"], pointer
    assert commit in pointer["failure"], pointer
    assert str(tree) in pointer["failure"], pointer
    assert git(tree, "rev-parse", "HEAD") == commit

    second = queue_admission.admit_once(config_for=resolve, launcher=launcher)
    duties = _duties(run_id)
    verdict = next(row for row in second["verdicts"] if row["run_id"] == run_id)
    print(f"second pass: {verdict['verdict']}; kept-worktree duties: {len(duties)}")
    print(f"refusal: {pointer['failure']}")
    assert verdict["verdict"] == "held-until-changed", verdict
    assert not verdict.get("retry_at"), verdict
    assert not runs.read_pointer(run_id).get("retry_at")
    assert len(duties) == 1, duties
    item = duties[0]
    assert f"project {PROJECT!r}" in item["reason"], item
    assert item["run_id"] == run_id, item
    assert str(tree) in item["reason"], item
    assert commit in item["reason"], item
    assert "recover" in item["next_command"], item
    assert "remove" in item["next_command"], item

    future = datetime.now(UTC) + timedelta(days=1)
    third = queue_admission.admit_once(
        config_for=resolve,
        launcher=launcher,
        now=future,
    )
    assert third["launched"] == []
    assert runs.read_pointer(run_id)["failure_attempts"] == 1
    repeated = _duties(run_id)
    assert len(repeated) == 1, repeated
    for key in ("run_id", "reason", "next_command"):
        assert repeated[0][key] == item[key]
    assert runs.read_pointer(run_id)["failure_at"] == pointer["failure_at"]
    assert launched == []

    git(admit_repo, "worktree", "remove", str(tree))
    released = queue_admission.admit_once(config_for=resolve, launcher=launcher)
    assert released["launched"] == [run_id], released
    assert len(launched) == 1
    assert _duties(run_id) == []
    assert "failure" not in runs.read_pointer(run_id)
    print(
        "measure: 1 refused attempt, 1 duty, 0 repeat launches, 1 launch after removal"
    )


def test_the_dependency_guard_observes_a_kept_worktrees_head(
    admit_repo: Path,
    tmp_path: Path,
) -> None:
    request, resolve = _request(admit_repo, tmp_path)
    tree, _commit = _kept_tree(admit_repo)
    before = queue_admission._dependency_guard(request, resolve)
    git(tree, "commit", "--allow-empty", "-qm", "chore: record recovered content")
    assert queue_admission._dependency_guard(request, resolve) != before


def test_a_transient_worktree_creation_failure_keeps_its_backoff(
    admit_repo: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    request, resolve = _request(admit_repo, tmp_path)
    attempts = []

    def temporarily_refuse(*args, **kwargs):
        attempts.append(1)
        raise CrewError("worktree creation failed: temporary storage lock")

    monkeypatch.setattr(dispatch_module, "_create_worktree", temporarily_refuse)
    queue_admission.admit_once(config_for=resolve, launcher=_launcher([]))
    assert attempts == [1]
    pointer = runs.read_pointer(request["run_id"])
    assert pointer["retry_at"]
    second = queue_admission.admit_once(config_for=resolve, launcher=_launcher([]))
    assert second["verdicts"][0]["verdict"] == "held-on-retry-backoff", second
    assert attempts == [1]
    assert _duties(request["run_id"]) == []
