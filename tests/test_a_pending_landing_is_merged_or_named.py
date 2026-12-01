"""A promoted run whose merge is owed is finished by the command a coordinator runs.

A promotion that removes its live pointer leaves a pending-landing record naming
the head its review read. The landing pass finishes exactly that record, but a
coordinator who will not wait for the pass had no reckon command to do it:
``crew merge --run`` refused for the live pointer the promotion had already
retired. The command finishes the same landing — the head merged, the section
declared, the record cleared — instead of refusing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import _store, cli
from reckon.crew import pending_landing, runs
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
)

RUN_ID = "r-20261201T070000000000-a-pending-landing-is-merged"
SECTION = "s1"
SOURCE = "reviewed.txt"

_SEED = (
    "<!doctype html><html><head>"
    '<meta name="docs-project" content="proj">'
    '<meta name="reckon-type" content="plan">'
    '<meta name="plan-slug" content="plan-a">'
    '<meta name="plan-status" content="active">'
    "<title>One call lands a run</title>"
    "</head><body>"
    '<h2 id="s1">The section</h2>'
    '<section data-reckon="section" data-id="s1" data-effort-hours="1.0" '
    'data-capability-version="1.0" data-capability-class="general" '
    'data-capability-reasoning="standard" '
    'data-capability-verification="strict" '
    'data-capability-risk="elevated" data-status="implementable" '
    'data-links=""></section>'
    '<main class="plan-doc"></main></body></html>\n'
)
_SEED = _SEED.replace(
    '<meta name="plan-status" content="active">',
    '<meta name="plan-status" content="active">'
    '<meta name="plan-section-declarations" content=\'{"s1":"implementable"}\'>',
)


def _promoted_run_without_its_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict:
    """A run promoted with an owed merge: pointer gone, record naming its head.

    The promotion itself is the product's own ``crew complete --land``. Only its
    landing step is interrupted, which is the state a process killed between the
    promotion and its merge leaves behind: the ledger row and the pending record
    are written, the live pointer is retired, and the reviewed head is not yet
    interrupted on the branch.
    """
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    origin, repository = _write_origin_and_checkout(tmp_path)
    plan = repository / "docs" / "plans" / f"{PLAN}.html"
    plan.write_text(_SEED, encoding="utf-8")
    _git(repository, "add", f"docs/plans/{PLAN}.html")
    _git(repository, "commit", "-q", "-m", "test: declare the section implementable")
    _git(repository, "push", "-q", "origin", "main")
    seed = _git(repository, "rev-parse", "HEAD")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    worktree = tmp_path / "tree"
    _git(repository, "worktree", "add", "--detach", str(worktree), seed)
    (worktree / SOURCE).write_text("the reviewed head landed\n", encoding="utf-8")
    _git(worktree, "add", SOURCE)
    _git(worktree, "commit", "-q", "-m", "test: land one node of the section")
    head = _git(worktree, "rev-parse", "HEAD")
    manifest = tmp_path / "manifest.md"
    manifest.write_text("node: node-a\nstatus: complete\n", encoding="utf-8")
    gate_log = tmp_path / "gate.log"
    gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(worktree),
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-12-01T07:00:00Z",
            "base_sha": seed,
            "manifest_path": str(manifest),
            "node": {
                "id": "node-a",
                "plan": PLAN,
                "section": SECTION,
                "time_budget": "35m",
                "write_paths": [SOURCE],
            },
        },
    )

    from reckon import crew_run_commands

    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            crew_run_commands,
            "_land_a_promoted_run",
            lambda *a, **k: ({"ok": False, "interrupted": True}, 1),
        )
        result = CliRunner().invoke(
            cli.main,
            [
                "crew",
                "complete",
                "--wait",
                "--run",
                RUN_ID,
                "--gate",
                "passed",
                "--commit",
                head,
                "--outcome",
                "the promotion is recorded and its merge is still owed",
                "--checkout-path",
                str(repository),
                "--no-impl-change",
                "the fixture lands one file and moves no plan",
                "--gate-command",
                "true",
                "--gate-exit-status",
                "0",
                "--gate-log-path",
                str(gate_log),
                "--waive-unreviewed-promotion",
                "the fixture promotes its own delivered head",
                "--land",
            ],
        )
    assert result.exit_code != 0, result.output
    return {
        "origin": origin,
        "repository": repository,
        "worktree": worktree,
        "run_id": RUN_ID,
        "head": head,
        "gate_log": gate_log,
        "manifest": manifest,
    }


def _merge_run(run: dict, *, head: str | None = None):
    return CliRunner().invoke(
        cli.main,
        [
            "crew",
            "merge",
            "--project",
            PROJECT,
            "--run",
            run["run_id"],
            "--head",
            head or run["head"],
            "--message",
            "land the reviewed head",
            "--body",
            "the reviewed head reaches every reader",
        ],
    )


def test_a_live_run_keeps_its_own_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with a live pointer owns its land attempt; the record is not read."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "config"))
    run_id = "r-20261201T070001000000-a-live-run-with-an-owed-record"
    head = "a" * 40
    pending_landing.write_pending(run_id, PROJECT, head=head)
    _write_json(pointer_path(run_id), {"run_id": run_id, "project": PROJECT})

    assert pending_landing.finish_a_pending_landing(run_id) is None
    assert pending_landing._record_path(run_id).is_file()


def test_a_pending_landing_is_finished_by_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _promoted_run_without_its_pointer(tmp_path, monkeypatch)
    record_path = pending_landing._record_path(run["run_id"])
    record = pending_landing._read(record_path)
    assert record is not None
    assert record["head"] == run["head"]
    assert not runs.pointer_path(run["run_id"]).exists()
    assert pending_landing._promoted_row(PROJECT, run["run_id"]) is not None

    result = _merge_run(run)

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["ok"] is True, report
    # The reviewed head is on the primary branch, locally and remotely.
    assert _git(run["repository"], "merge-base", run["head"], "main") == run["head"]
    assert _git(run["origin"], "merge-base", run["head"], "main") == run["head"]
    # The section the run implements is declared done.
    state, _version = _store.read_plan(PROJECT, PLAN, run["repository"])
    assert state["section_declarations"][SECTION] == "done", state
    # The record is cleared, and a later landing pass finds nothing to finish.
    assert not record_path.exists()
    later = pending_landing.finish_pending_landings(only_run=run["run_id"])
    assert [row for row in later if row.get("run_id") == run["run_id"]] == [], later


def test_a_head_the_record_does_not_cite_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finishing the record merges the revision a review read and no other."""
    run = _promoted_run_without_its_pointer(tmp_path, monkeypatch)
    record_path = pending_landing._record_path(run["run_id"])
    remote_before = _git(run["origin"], "rev-parse", "main")
    other_head = _git(run["repository"], "rev-parse", "HEAD")
    assert other_head != run["head"]

    result = _merge_run(run, head=other_head)

    assert result.exit_code != 0, result.output
    report = json.loads(result.output)
    assert report["ok"] is False, report
    assert "cites head" in report["error"], report
    assert report["head"] == run["head"], report
    assert _git(run["origin"], "rev-parse", "main") == remote_before
    assert record_path.is_file()
