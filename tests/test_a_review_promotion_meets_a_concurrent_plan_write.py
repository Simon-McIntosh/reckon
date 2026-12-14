"""A review promotion finishes when a second writer commits the plan beneath it.

A review's promotion writes its plan comment and its stored review record, then
commits both with its ledger row. Another promotion — a peer review landing its
own comment from a copy it read before this review's comment existed — can
commit the plan in that window, and its commit carries the peer's bytes rather
than this review's comment.

The promotion being retried has already written its comment: an interrupted
attempt left it on the plan beside a live pointer, so the retry renders no new
comment bytes and only its snapshot holds the record it must restore. Refusing
there leaves the review half-landed with its record uncommitted and its pointer
live. The review instead appends its comment to the committed document and
finishes, exactly as a landing does, keeping the other writer's content.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from reckon import _plan_html, crew
from reckon.crew import promotion
from reckon.crew import review as review_module
from reckon.crew.node import CrewError
from reckon.crew.promotion_scope import _landing_comment_update
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.git import git as _git

PROJECT = "review-concurrent-plan-fixture"
PLAN = "review-concurrent-plan-target"
PLAN_PATH = f"docs/plans/{PLAN}.html"
SECTION = "s1"
REVIEWED_RUN_ID = "r-20261210T060000000000-reviewed-run"
REVIEW_RUN_ID = "r-20261210T060100000000-review-of-reviewed-run-0123456789ab"
REVIEW_NODE_ID = f"review-of-{REVIEWED_RUN_ID}"
PEER_RUN_ID = "r-20261210T060200000000-review-of-another-run-aaaaaaaaaaaa"
DISPATCHED_HEAD = "a" * 40
REVIEWED_BASE = "c" * 40
TOTAL = 20 * len(review_module.REVIEW_DIMENSIONS)
DISPATCH_TIME = "2026-12-10T06:01:00Z"
AUTHORED_TEXT = "The authored text."
PEER_TEXT = "The peer review's own verdict"
REFUSAL = "plan content changed after the snapshot; preserving the other writer's plan"


def _plan_document(*, paragraph: str) -> str:
    return (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc">'
        f'<h2 id="{SECTION}">Section one</h2>'
        f'<section data-reckon="section" data-id="{SECTION}" '
        'data-effort-hours="1.0" data-capability-version="1.0" '
        'data-capability-class="general" data-capability-reasoning="standard" '
        'data-capability-verification="strict" '
        'data-capability-risk="moderate" data-status="implementable" '
        'data-links=""></section>'
        f"<p>{paragraph}</p></main></body></html>\n"
    )


def _write_plan(root: Path, *, paragraph: str) -> None:
    (root / PLAN_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / PLAN_PATH).write_text(
        _plan_html.write_state(
            "".join(_plan_document(paragraph=paragraph)),
            {
                "type": "plan",
                "slug": PLAN,
                "title": "A review lands on its plan",
                "status": "active",
                "version": 0,
                "comments": {},
            },
        ),
        encoding="utf-8",
    )


def _append_comment(root: Path, *, run_id: str, narrative: str, when: str) -> None:
    """Write one landing comment onto the plan without committing it."""
    text = (root / PLAN_PATH).read_text(encoding="utf-8")
    state = _plan_html.read_state(text)
    payload, _anchor, _comment, _existing = _landing_comment_update(
        state,
        section=SECTION,
        run_id=run_id,
        narrative=narrative,
        author="reckon coordinator",
        when=when,
    )
    payload = {**payload, "version": int(state.get("version") or 0) + 1}
    (root / PLAN_PATH).write_text(
        _plan_html.write_state(text, payload, drop_authored_impl_meta=True),
        encoding="utf-8",
    )


def _commit_the_plan_alone(root: Path, message: str) -> None:
    """Commit the plan from its working-tree bytes, leaving other writes staged."""
    _git(root, "commit", "-q", "-m", message, "--", PLAN_PATH)


def _record_directory() -> Path:
    return review_module.run_review_record_directory(Path(run_dir(REVIEWED_RUN_ID)))


def _record_path() -> Path:
    return _record_directory() / f"{REVIEWED_RUN_ID}.at-{DISPATCHED_HEAD}.json"


def _declared_paths() -> list[str]:
    return review_module.run_review_record_paths(
        Path(run_dir(REVIEWED_RUN_ID)),
        REVIEWED_RUN_ID,
        reviewed_head_sha=DISPATCHED_HEAD,
    )


def _round() -> dict[str, Any]:
    return {
        "status": "parsed",
        "project": PROJECT,
        "reviewed_run_id": REVIEWED_RUN_ID,
        "review_run_id": REVIEW_RUN_ID,
        "reviewed_base_sha": REVIEWED_BASE,
        "reviewed_head_sha": DISPATCHED_HEAD,
        "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        "findings": [],
        "total": TOTAL,
        "timestamp": DISPATCH_TIME,
    }


def _deliver(repository: Path, tmp_path: Path) -> None:
    manifest = tmp_path / "manifests" / f"{REVIEW_RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: review-of-reviewed-run\n"
        "status: complete\n"
        "checkpoint: the review record is stored\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(REVIEW_RUN_ID),
        {
            "run_id": REVIEW_RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "launch": "in-harness",
            "role": "review",
            "backend": "native",
            "created_at": DISPATCH_TIME,
            "manifest_path": str(manifest),
            "node": {
                "id": REVIEW_NODE_ID,
                "plan": PLAN,
                "section": SECTION,
                "time_budget": "25m",
                "role": "review",
                "write_paths": _declared_paths(),
            },
        },
    )
    _record_path().parent.mkdir(parents=True, exist_ok=True)
    _record_path().write_text(json.dumps(_round()), encoding="utf-8")
    run_root = Path(run_dir(REVIEW_RUN_ID))
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "exit.json").write_text(
        json.dumps({"run_id": REVIEW_RUN_ID, "exit_code": 0}), encoding="utf-8"
    )


def _peer_commits_from_before_our_comment(repository: Path) -> None:
    """A peer review commits its comment from the plan as it stood before ours."""
    committed = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    state = _plan_html.read_state(committed)
    payload, _anchor, _comment, _existing = _landing_comment_update(
        state,
        section=SECTION,
        run_id=PEER_RUN_ID,
        narrative=PEER_TEXT,
        author="reckon coordinator",
        when="2026-12-10T06:05:00Z",
    )
    payload = {**payload, "version": int(state.get("version") or 0) + 1}
    (repository / PLAN_PATH).write_text(
        _plan_html.write_state(committed, payload, drop_authored_impl_meta=True),
        encoding="utf-8",
    )
    _commit_the_plan_alone(repository, "promote(peer): not-run")


def _inject_a_second_writer(monkeypatch: pytest.MonkeyPatch, writer) -> None:
    """Run the second writer's commit after our comment exists and before ours.

    ``_commit_with_plan_snapshot`` is reached once the review has written its
    comment and its record and before it stages and commits either, which is the
    window the peer review's commit landed in.
    """
    real = promotion._commit_with_plan_snapshot

    def wrapper(snapshot, **kwargs):
        if snapshot is not None:
            writer(snapshot)
        return real(snapshot, **kwargs)

    monkeypatch.setattr(promotion, "_commit_with_plan_snapshot", wrapper)


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A committed repository whose docs directory is the project's mount."""
    root = tmp_path / "repo"
    _write_plan(root, paragraph=AUTHORED_TEXT)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True, exist_ok=True)
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt", "docs")
    _git(root, "commit", "-q", "-m", "chore: seed repository")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def test_a_review_promotion_meets_a_committed_plan_write(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deliver(repository, tmp_path)
    # The interrupted attempt left the comment on the plan, so this promotion
    # renders no new comment bytes and its pointer is still live.
    _append_comment(
        repository,
        run_id=REVIEW_RUN_ID,
        narrative="review scored 120, 0 finding(s)",
        when="2026-12-10T06:01:30Z",
    )
    _inject_a_second_writer(
        monkeypatch, lambda snapshot: _peer_commits_from_before_our_comment(repository)
    )

    result = crew.complete(REVIEW_RUN_ID, gate="not-run", root=repository)

    assert result["pointer_removed"] is True
    assert not pointer_path(REVIEW_RUN_ID).exists(), "the review left its pointer live"

    head_plan = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    assert "c-run-" + REVIEW_RUN_ID in head_plan, (
        "the review's own comment is missing from the committed plan"
    )
    assert PEER_TEXT in head_plan, (
        "the second writer's plan comment was dropped from the committed plan"
    )

    tracked = _git(repository, "ls-files", "--", "docs/state")
    assert REVIEW_RUN_ID in tracked, "the review's record is uncommitted"
    status = _git(repository, "status", "--porcelain").strip()
    assert status == "", f"the promotion left modified files: {status!r}"


def test_the_refusal_names_the_concurrent_plan_write(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adoption of only a freshly rendered comment leaves the review refused."""
    real_adopt = promotion._adopt_a_plan_edited_after_the_snapshot

    def adopt_only_a_rendered_comment(snapshot, current):
        if snapshot.expected_content is None:
            return None
        return real_adopt(snapshot, current)

    monkeypatch.setattr(
        promotion,
        "_adopt_a_plan_edited_after_the_snapshot",
        adopt_only_a_rendered_comment,
    )
    _deliver(repository, tmp_path)
    _append_comment(
        repository,
        run_id=REVIEW_RUN_ID,
        narrative="review scored 120, 0 finding(s)",
        when="2026-12-10T06:01:30Z",
    )
    _inject_a_second_writer(
        monkeypatch, lambda snapshot: _peer_commits_from_before_our_comment(repository)
    )

    with pytest.raises(CrewError) as refused:
        crew.complete(REVIEW_RUN_ID, gate="not-run", root=repository)

    assert REFUSAL in str(refused.value)
