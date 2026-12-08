"""A section closed, reopened and landed again closes a second time.

The landing writes the section's closing record in the same call that ticks it
done. A section that was closed once and later reopened already holds that
first record, so a landing that reused its id would be refused by the plan
store and the run could never land. The new close is kept beside the old one,
and the section's closing record reads as the newer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import _plan_html, _store
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _complete_land,
    _write_origin_and_checkout,
)

RUN_ID = "r-20261208T060000000000-a-reopened-section-lands"
SECTION = "s1"
EARLIER_CLOSE = "Landed an earlier run; the section was reopened after it."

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
    '<section data-reckon="comments" id="comments" class="r-comments">'
    '<div class="r-comment" data-section="s1" data-id="c-close-s1" '
    'data-who="reckon-build" data-when="2026-11-22T18:26:06+00:00">'
    f'<div class="r-comment-body"><p>{EARLIER_CLOSE}</p></div></div>'
    "</section>"
    '<main class="plan-doc"></main></body></html>\n'
)


def _landing_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    origin, repository = _write_origin_and_checkout(tmp_path)
    plan = repository / "docs" / "plans" / f"{PLAN}.html"
    plan.write_text(_SEED, encoding="utf-8")
    _git(repository, "add", f"docs/plans/{PLAN}.html")
    _git(repository, "commit", "-q", "-m", "test: a section closed once and reopened")
    _git(repository, "push", "-q", "origin", "main")
    seed = _git(repository, "rev-parse", "HEAD")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    worktree = tmp_path / "tree"
    _git(repository, "worktree", "add", "--detach", str(worktree), seed)
    (worktree / "reviewed.txt").write_text("the reopened work\n", encoding="utf-8")
    _git(worktree, "add", "reviewed.txt")
    _git(worktree, "commit", "-q", "-m", "test: land the reopened section")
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
            "created_at": "2026-12-08T06:00:00Z",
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


def test_a_reopened_section_lands_and_reads_its_newest_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _landing_run(tmp_path, monkeypatch)

    result = _complete_land(
        run,
        "--waive-unreviewed-promotion",
        "the landing's section closure is what this fixture measures",
    )

    assert result.exit_code == 0, result.output
    assert "already exists" not in result.output, result.output
    state, _version = _store.read_plan(PROJECT, PLAN, run["repository"])
    assert state["section_declarations"][SECTION] == "done", state
    ids = [item.get("id") for item in (state.get("comments") or {}).get(SECTION, [])]
    assert "c-close-s1" in ids, ids
    assert f"c-close-s1--{RUN_ID}" in ids, ids
    closing = _plan_html._closing_comment(state, SECTION)
    assert RUN_ID in str(closing.get("body") or ""), closing


def test_the_close_id_of_one_section_does_not_match_another() -> None:
    state = {"comments": {"s1-2": [{"id": "c-close-s1-2", "body": "other"}]}}
    assert _plan_html._closing_comment(state, "s1") is None
    assert _plan_html.section_close_comment_id(state, "s1", RUN_ID) == "c-close-s1"
