"""Guidance describes a section without a write-paths sentence.

A run may change any file in its repository, so the skills, the orchestration
reference, the repository guidance and the composed worker contract ask an
author for no write paths on source or test files. Declared paths remain only
for the kinds a textual combination cannot reconcile, and each surface names
them. A plan whose sections name no write paths is still reviewable: a code
review composed around it covers the paths its landed runs changed, measured
here against a real ledger row and commit range.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import flight, ledger
from reckon.crew import plan_review
from reckon.crew.node import TaskNode
from reckon.crew.prompts import compose_prompt
from tests.helpers.git import git as _git

ROOT = Path(__file__).parents[1]

GUIDANCE = (
    ROOT / "AGENTS.md",
    ROOT / "reckon" / "crew" / "AGENTS.md",
    ROOT / "skills" / "reckon-build" / "SKILL.md",
    ROOT / "skills" / "reckon-create" / "SKILL.md",
    ROOT / "skills" / "reckon-edit" / "SKILL.md",
    ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md",
)

ALL_GUIDANCE = (
    ROOT / "AGENTS.md",
    ROOT / "reckon" / "crew" / "AGENTS.md",
    *sorted((ROOT / "skills").rglob("*.md")),
)

RETIRED_INSTRUCTIONS = (
    "every node needs at least one `--write-path`",
    "list each node's write paths",
    "give each node its write paths",
    "list each worker's write paths",
    "write paths enumerated",
)

EXCLUSIVE_KINDS = (
    "plan document",
    "cumulative evidence record",
    "generated state",
    "figure topic directory",
    "dependency lock",
    "directory claim",
)

CONFIG = {
    "default_backend": "worker",
    "local_backend": "worker",
    "backends": {
        "worker": {
            "launch": "in-harness",
            "model": "test-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "time_budget": "20m",
        }
    },
    "roles": {"review": {"backend": "worker", "execution_capable": True}},
    "fences": {"time_budget": "20m", "needs_help_after_failures": 2},
}

PLAN_HTML = """<!doctype html><html><head>
<meta name="docs-project" content="sample">
<meta name="reckon-type" content="plan">
<meta name="plan-slug" content="fixture">
<meta name="plan-title" content="Fixture">
<meta name="plan-status" content="active">
<meta name="plan-version" content="3">
<meta name="plan-section-declarations" content="{&quot;s1&quot;:&quot;implementable&quot;}">
</head><body>
<h2 id="s1">First section</h2>
<p>Deliverable. Extend module <code>a</code>.</p>
<p>Done when the module is extended and the suite passes.</p>
<p>Negative control. At the base revision the check fails.</p>
</body></html>
"""


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def _prompt() -> str:
    return compose_prompt(
        node=TaskNode(
            id="guidance-node",
            goal="check the composed contract asks for no write paths",
            plan="plan-a",
            section="s1",
            role="implement",
            done_when="the composed prompt states the writable worktree",
            write_paths=[],
            time_budget="20m",
        ),
        project="proj",
        worktree="/repo/worktrees/guidance-run",
        working_directory="/repo/worktrees/guidance-run",
        manifest_path="/state/runs/guidance-run/manifest.md",
        time_budget="20m",
        needs_help_after_failures=2,
    )


def test_no_guidance_asks_an_author_or_worker_for_write_paths() -> None:
    offenders: list[str] = []
    for path in ALL_GUIDANCE:
        text = _flat(path.read_text(encoding="utf-8"))
        offenders += [
            f"{path.relative_to(ROOT)}: {phrase!r}"
            for phrase in RETIRED_INSTRUCTIONS
            if phrase in text
        ]
    assert offenders == [], (
        "guidance still asks for a node's write paths; a run may change any "
        "file in its repository:\n" + "\n".join(offenders)
    )


def test_each_guidance_surface_names_the_exclusive_kinds() -> None:
    missing: list[str] = []
    for path in GUIDANCE:
        text = _flat(path.read_text(encoding="utf-8"))
        missing += [
            f"{path.relative_to(ROOT)}: {kind!r}"
            for kind in EXCLUSIVE_KINDS
            if kind not in text
        ]
    assert missing == [], (
        "a surface that stops asking for write paths must still name what "
        "kind of path stays exclusive:\n" + "\n".join(missing)
    )


def test_the_composed_contract_states_the_same_rule() -> None:
    prompt = _flat(_prompt())
    assert "writable: the whole worktree" in prompt
    for kind in EXCLUSIVE_KINDS:
        assert kind in prompt, kind
    for phrase in RETIRED_INSTRUCTIONS:
        assert phrase not in prompt, phrase


@pytest.fixture()
def landed_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "config"
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_VELOCITY_CACHE", str(home / "cache" / "velocity"))
    (home).mkdir()
    repo = tmp_path / "repo"
    (repo / "reckon").mkdir(parents=True)
    (repo / "reckon" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "reckon" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "fixture.html").write_text(PLAN_HTML, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "add", "reckon", "docs")
    _git(repo, "commit", "-q", "-m", "chore: seed fixture")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "reckon" / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "reckon/a.py")
    _git(repo, "commit", "-q", "-m", "feat: extend module a")
    head = _git(repo, "rev-parse", "HEAD")
    (home / "mounts.json").write_text(
        json.dumps({"sample": str(repo / "docs")}), encoding="utf-8"
    )
    monkeypatch.setattr(
        flight, "resolve", lambda *args, **kwargs: SimpleNamespace(config=CONFIG)
    )
    return home, repo, base, head


def test_a_code_review_around_a_plan_with_no_write_paths_covers_its_landed_paths(
    landed_plan,
) -> None:
    _home, repo, base, head = landed_plan
    ledger.append_run(
        "sample",
        ledger.build_record(
            run_id="r-fixture-landed",
            plan="fixture",
            gate="passed",
            base_sha=base,
            commits=[head],
        ),
        allow_create=True,
    )

    subject = plan_review.code_review_subject("sample", "coordinator", around="fixture")

    assert "reckon/a.py" in subject["named_paths"]
    assert str(repo) == subject["repo"]
