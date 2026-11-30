"""The plan-review view lists every stored review's unanswered findings.

A plan can owe an answer on more than one stored review: a design review's
findings stay live while a content review, stored later, reads the content
about to be built. The view that answers "what does this plan still owe" must
list every one of them, each naming the review that raised it, so an answer is
never hidden behind whichever record was stored last. The dispatch gate reads
the same live reviews, so the case below pins the view and the refusal to the
same set of findings.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon import crew, mcp_views
from reckon.crew import node as node_module
from reckon.crew import plan_review

PROJECT = "plan-review-view-fixture"
PLAN = "fixture"

DESIGN_REVIEW = "r-design-review"
CONTENT_REVIEW = "r-content-review"
DESIGN_FINDINGS = ["design-one", "design-two", "design-three"]
CONTENT_FINDINGS = ["content-one"]

CONFIG = {
    "default_backend": "worker",
    "backends": {
        "worker": {
            "launch": "in-harness",
            "model": "test-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "time_budget": "20m",
        }
    },
    "roles": {
        role: {"backend": "worker", "execution_capable": True}
        for role in ("implement", "investigate", "review", "test")
    },
    "fences": {"time_budget": "20m", "needs_help_after_failures": 2},
}

_PLAN_HTML = (
    "<!doctype html>\n<html><head>\n"
    '<meta name="docs-project" content="{project}">\n'
    '<meta name="plan-slug" content="{slug}">\n'
    '<meta name="plan-status" content="active">\n'
    '<meta name="plan-impl" content="0.5">\n'
    '<meta name="plan-version" content="1">\n'
    '<meta name="plan-section-declarations"\n'
    '      content=\'{{"foundation": "done", "delivery": "implementable"}}\'>\n'
    "</head><body>\n"
    '<h2 id="foundation">Foundation</h2><p>Settled.</p>\n'
    '<h2 id="delivery">Delivery</h2><p>Ship one change.</p>\n'
    "</body></html>\n"
)


def _git(tree: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments], cwd=tree, check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


@pytest.fixture()
def plan_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    repo = tmp_path / "repo"
    plans = repo / "docs" / "plans"
    plans.mkdir(parents=True)
    plan_path = plans / f"{PLAN}.html"
    plan_path.write_text(
        _PLAN_HTML.format(project=PROJECT, slug=PLAN), encoding="utf-8"
    )
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "worker@example.invalid"],
        ["config", "user.name", "Worker"],
        ["add", "seed.txt", f"docs/plans/{PLAN}.html"],
        ["commit", "-q", "-m", "chore: seed plan review fixture"],
    ):
        _git(repo, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    return config_home, repo, plan_path


def _review_store_root(config_home: Path) -> Path:
    return config_home / "crew" / "reviews"


def _store_design_review(plan_path: Path, config_home: Path) -> None:
    """Store a design review that read a section still open for implementation.

    The section it read is not done, so the review is not landed, and no later
    review under the design rubric exists, so its findings are live.
    """
    plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_design_review",
            "reviewed_blob_sha": "a" * 40,
            "section_digests": {"delivery": "d"},
            "findings": [
                {"id": finding_id, "type": "reuse", "text": "name the owner"}
                for finding_id in DESIGN_FINDINGS
            ],
            "responses": {},
            "review_run_id": DESIGN_REVIEW,
        },
        base_dir=_review_store_root(config_home),
    )


def _store_content_review(plan_path: Path, config_home: Path) -> None:
    """Store the content review whose fingerprint matches the current plan."""
    plan_review.store_plan_review(
        {
            "project": PROJECT,
            "plan_slug": PLAN,
            "plan_version": 1,
            "rubric": "plan_review",
            "reviewed_blob_sha": "b" * 40,
            "plan_fingerprint": plan_review.plan_fingerprint(plan_path),
            "findings": [
                {"id": finding_id, "type": "wiring", "text": "wire the entry"}
                for finding_id in CONTENT_FINDINGS
            ],
            "responses": {},
            "review_run_id": CONTENT_REVIEW,
        },
        base_dir=_review_store_root(config_home),
    )


def _node(config_home: Path) -> crew.TaskNode:
    return crew.TaskNode(
        id="delivery",
        goal="ship one measured change",
        plan=PLAN,
        section="delivery",
        role="implement",
        spec_level="exact",
        done_when="pytest reports one passing review-view case",
        write_paths=["src/change.py"],
        time_budget="20m",
        manifest_path=str(config_home / "manifests" / "delivery.md"),
    )


def _plan(node: crew.TaskNode, repo: Path):
    config = {**CONFIG, "plan_review_gate": "enforce"}
    return crew.plan_dispatch(
        node=node, config=config, project=PROJECT, repo=repo, base="HEAD"
    )


def test_the_view_lists_every_stored_reviews_unanswered_findings(
    plan_project: tuple[Path, Path, Path],
) -> None:
    config_home, _repo, plan_path = plan_project
    _store_design_review(plan_path, config_home)
    _store_content_review(plan_path, config_home)

    payload = serve_plan_review()

    # The union first: a view that shows only the newest review's findings
    # answers with the content review's one alone, and the message says so.
    assert sorted(payload["unanswered"]) == sorted(
        DESIGN_FINDINGS + CONTENT_FINDINGS
    ), "the view lists the findings of every stored review, not the newest alone"
    rows = payload["unanswered_by_review"]
    by_review = {row["review_run_id"]: row["finding_ids"] for row in rows}
    assert by_review[DESIGN_REVIEW] == DESIGN_FINDINGS
    assert by_review[CONTENT_REVIEW] == CONTENT_FINDINGS


def test_the_dispatch_refusal_names_the_design_reviews_findings(
    plan_project: tuple[Path, Path, Path],
) -> None:
    config_home, repo, plan_path = plan_project
    _store_design_review(plan_path, config_home)
    _store_content_review(plan_path, config_home)

    expected_error = getattr(node_module, "PlanReviewMissingError", crew.CrewError)
    with pytest.raises(expected_error) as excinfo:
        _plan(_node(config_home), repo)

    refusal = str(excinfo.value)
    for finding_id in DESIGN_FINDINGS:
        assert finding_id in refusal


def serve_plan_review() -> dict:
    return mcp_views.serve_crew_view("plan-review", project=PROJECT, plan=PLAN)
