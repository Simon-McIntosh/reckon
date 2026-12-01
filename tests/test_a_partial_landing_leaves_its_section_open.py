"""A landing the coordinator marked partial leaves its section open.

A coordinator records a partial delivery as a ``c-partial-<run>`` comment when
only part of a section's work has landed. The run's landing is still recorded,
but the promotion's close step must not declare the section done: doing so
would make the section read finished minutes after the coordinator said it is
not, and the remaining work would have to be reopened by hand.

Without the comment the same promotion declares the section done, so the check
is the partial-delivery record and not the landing path itself.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import _store
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _complete_land,
    _write_origin_and_checkout,
)

RUN_ID = "r-20261201T020039542077-a-partial-landing-leaves-its-section-open"
SECTION = "s1"

_SEED = (
    "<!doctype html><html><head>"
    '<meta name="docs-project" content="proj">'
    "<title>One call lands a run</title>"
    '</head><body><h2 id="s1">The section</h2>'
    '<section data-reckon="section" data-id="s1" data-effort-hours="1.0" '
    'data-capability-version="1.0" data-capability-class="general" '
    'data-capability-reasoning="standard" '
    'data-capability-verification="strict" '
    'data-capability-risk="elevated" data-status="implementable" '
    'data-links=""></section>'
    '<main class="plan-doc"></main></body></html>\n'
)


def _landing_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A run whose section starts as its only node, ready to land."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    origin, repository = _write_origin_and_checkout(tmp_path)
    plan = repository / "docs" / "plans" / f"{PLAN}.html"
    from reckon import _plan_html

    state = {
        "type": "plan",
        "slug": PLAN,
        "title": "One call lands a run",
        "status": "active",
        "version": 0,
        "section_declarations": {SECTION: "implementable"},
        "comments": {},
    }
    plan.write_text(_plan_html.write_state(_SEED, state), encoding="utf-8")
    _git(repository, "add", f"docs/plans/{PLAN}.html")
    _git(repository, "commit", "-q", "-m", "test: declare the section implementable")
    _git(repository, "push", "-q", "origin", "main")
    seed = _git(repository, "rev-parse", "HEAD")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    worktree = tmp_path / "tree"
    _git(repository, "worktree", "add", "--detach", str(worktree), seed)
    (worktree / "reviewed.txt").write_text(
        "the reviewed head landed\n", encoding="utf-8"
    )
    _git(worktree, "add", "reviewed.txt")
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
            "created_at": "2026-12-01T02:00:39Z",
            "base_sha": seed,
            "manifest_path": str(manifest),
            "node": {
                "id": "node-a",
                "plan": PLAN,
                "section": SECTION,
                "time_budget": "35m",
                "write_paths": ["reviewed.txt"],
            },
        },
    )
    return {
        "origin": origin,
        "repository": repository,
        "worktree": worktree,
        "run_id": RUN_ID,
        "head": head,
        "gate_log": gate_log,
        "manifest": manifest,
    }


def _record_partial_delivery(run: dict) -> None:
    """Record the coordinator's partial-delivery comment for this run."""
    state, version = _store.read_plan(PROJECT, PLAN, run["repository"])
    state.setdefault("comments", {}).setdefault(SECTION, []).append(
        {
            "id": f"c-partial-{RUN_ID}",
            "who": "coordinator",
            "when": "2026-12-01T02:10:00Z",
            "body": "Only part of this section landed; the remainder stays "
            "implementable.",
        }
    )
    _store.write_plan(PROJECT, PLAN, state, version, run["repository"])
    _git(run["repository"], "add", f"docs/plans/{PLAN}.html")
    _git(
        run["repository"],
        "commit",
        "-q",
        "-m",
        "test: record a partial delivery for the run",
    )


def _plan_state(run: dict) -> dict:
    state, _version = _store.read_plan(PROJECT, PLAN, run["repository"])
    return state


def _section_comments(state: dict) -> list[dict]:
    comments = state.get("comments") or {}
    return [item for items in comments.values() for item in items]


def test_a_partial_delivery_comment_keeps_the_section_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _landing_run(tmp_path, monkeypatch)
    _record_partial_delivery(run)

    result = _complete_land(
        run,
        "--waive-unreviewed-promotion",
        "the landing's section closure is what this fixture measures",
    )

    assert result.exit_code == 0, result.output
    state = _plan_state(run)
    assert state["section_declarations"][SECTION] == "implementable", state
    ids = {str(item.get("id") or "") for item in _section_comments(state)}
    assert f"c-partial-{RUN_ID}" in ids, ids
    assert f"c-run-{RUN_ID}" in ids, ids


def test_the_landing_pass_also_honours_the_partial_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reckon.crew import queue_landing, runs

    run = _landing_run(tmp_path, monkeypatch)
    _record_partial_delivery(run)

    refused = queue_landing._landing_beat(runs.read_pointer(RUN_ID), RUN_ID)

    assert refused == "", refused
    state = _plan_state(run)
    assert state["section_declarations"][SECTION] == "implementable", state
    ids = {str(item.get("id") or "") for item in _section_comments(state)}
    assert f"c-close-{SECTION}" not in ids, ids
    assert f"c-landed-{RUN_ID}" in ids, ids


def test_a_landing_without_the_comment_declares_the_section_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _landing_run(tmp_path, monkeypatch)

    result = _complete_land(
        run,
        "--waive-unreviewed-promotion",
        "the landing's section closure is what this fixture measures",
    )

    assert result.exit_code == 0, result.output
    state = _plan_state(run)
    assert state["section_declarations"][SECTION] == "done", state
    ids = {str(item.get("id") or "") for item in _section_comments(state)}
    assert f"c-partial-{RUN_ID}" not in ids, ids
