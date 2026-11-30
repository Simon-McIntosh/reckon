"""A landing keeps its section open while a sibling node is still owed.

A section split across nodes is finished by its last landing. A landing reads
the section's open nodes, then writes the declaration, and a sibling dispatched
in the window between the two must still be seen: otherwise the section reads
done while half its endpoint is unbuilt, and the sibling's request reads as a
dispatch of finished work.
"""

from __future__ import annotations

import json
import sys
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

RUN_ID = "r-20261130T041500000000-a-landing-keeps-a-sibling-owed"
SIBLING_RUN_ID = "r-20261130T041501000000-the-sibling-node"
SECTION = "s1"

_SEED = (
    "<!doctype html><html><head>"
    '<meta name="docs-project" content="proj">'
    '<meta name="reckon-type" content="plan">'
    '<meta name="plan-slug" content="plan-a">'
    '<meta name="plan-status" content="active">'
    '<meta name="plan-section-declarations" '
    'content=\'{"s1":"implementable"}\'>'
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
            "created_at": "2026-11-30T04:15:00Z",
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


def _sibling_pointer(run: dict) -> dict:
    """The live pointer a second node of the same section carries while queued"""
    return {
        "run_id": SIBLING_RUN_ID,
        "project": PROJECT,
        "repo": str(run["repository"]),
        "phase": "queued",
        "role": "implement",
        "node": {"id": "node-b", "plan": PLAN, "section": SECTION},
    }


def _dispatch_while_landing_closes(run: dict, monkeypatch: pytest.MonkeyPatch):
    """Dispatch the sibling the moment the landing reads its plan to declare.

    The read inside the section-closing decision is the last read before the
    declaration write, so a pointer created here is one a landing must still
    see. The loader is replaced rather than the decision, so the product's own
    ordering is what the test exercises.
    """
    fired = {"done": False}
    real_read_plan = _store.read_plan

    def read_plan(*args, **kwargs):
        caller = sys._getframe(1).f_code.co_name
        if not fired["done"] and caller == "_close_a_landed_section":
            fired["done"] = True
            _write_json(pointer_path(SIBLING_RUN_ID), _sibling_pointer(run))

        return real_read_plan(*args, **kwargs)

    monkeypatch.setattr(_store, "read_plan", read_plan)
    return fired


def _plan_state(run: dict) -> dict:
    state, _version = _store.read_plan(PROJECT, PLAN, run["repository"])
    return state


def _section_comments(state: dict) -> list[dict]:
    comments = state.get("comments") or {}
    return [item for items in comments.values() for item in items]


def test_a_sibling_dispatched_mid_flight_keeps_the_section_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _landing_run(tmp_path, monkeypatch)
    fired = _dispatch_while_landing_closes(run, monkeypatch)

    result = _complete_land(
        run,
        "--waive-unreviewed-promotion",
        "the landing's section closure is what this fixture measures",
    )

    assert result.exit_code == 0, result.output
    assert fired["done"] is True, "the sibling was never dispatched mid-flight"
    state = _plan_state(run)
    assert state["section_declarations"][SECTION] == "implementable", state
    bodies = " ".join(str(item.get("body") or "") for item in _section_comments(state))
    assert SIBLING_RUN_ID in bodies or "node-b" in bodies, bodies


def test_a_landing_without_a_sibling_declares_the_section_done(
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
    bodies = " ".join(str(item.get("body") or "") for item in _section_comments(state))
    assert "stays implementable" not in bodies, bodies
