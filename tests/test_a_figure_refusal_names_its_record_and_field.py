"""A figure-guard refusal says which record, which head and what failed.

A landing refused by the figure guard used to answer every case with one
sentence, so a run whose figure review was never stored, a run whose
review judged an earlier head, and a run whose review left one figure rubric
field unanswered were indistinguishable to a coordinator reading the refusal.
This pins the three answers apart: the first says no record is stored for the
delivered head; the second names the head the stored record covers beside the
delivered head; the third names the record path and the rubric field it left
unanswered.

Every repository, review store and live pointer resolves inside the temporary
configuration home, so nothing here reads or writes the operator's own store.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from reckon.crew import queue_landing, review_landing, runs
from reckon.crew import review as review_module
from reckon.crew.node import CrewError

PROJECT = "figure-refusal-fixture"
PLAN = "figure-refusal-plan"
FIGURE = "docs/figures/figure-refusal-plan/implementation/panel.svg"
MISSING_ITEM = review_module.FIGURE_REVIEW_ITEMS[-1]


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _delivery(tmp_path: Path, run_id: str) -> dict:
    """A delivered run whose commits add a figure image, so it owes both reviews."""
    repo = tmp_path / f"repo-{run_id}"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-q", "-m", "chore: seed the figure fixture")
    base = _git(repo, "rev-parse", "HEAD")
    figure = repo / FIGURE
    figure.parent.mkdir(parents=True)
    figure.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>\n", encoding="utf-8")
    _git(repo, "add", FIGURE)
    _git(repo, "commit", "-q", "-m", "feat: draw the panel figure")
    head = _git(repo, "rev-parse", "HEAD")
    manifest = runs.run_dir(run_id) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        f"node: implementation\nstatus: complete\ncommits: [{head}]\n",
        encoding="utf-8",
    )
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
        "repo": str(repo),
        "worktree": str(repo),
        "base_sha": base,
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": PLAN,
            "section": "s1",
            "role": "implement",
            "write_paths": [FIGURE],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    return {
        "run_id": run_id,
        "repo": repo,
        "base": base,
        "head": head,
        "pointer": pointer,
    }


def _store_text_review(delivery: dict) -> None:
    """Store the run's code review: every dimension scored, no finding."""
    parsed = review_module.parse_review(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    parsed.update(
        {
            "project": PROJECT,
            "reviewed_run_id": delivery["run_id"],
            "review_run_id": f"review-of-{delivery['run_id']}",
            "reviewed_base_sha": delivery["base"],
            "reviewed_head_sha": delivery["head"],
        }
    )
    review_module.store_review(parsed)


def _store_figure_review(
    delivery: dict, *, recorded_head: str | None = None, missing_item: str | None = None
) -> Path:
    """Store a figure review, optionally of another head and missing one field."""
    verdicts = dict.fromkeys(
        review_module.FIGURE_REVIEW_ITEMS, "the rendered figure passes"
    )
    if missing_item is not None:
        verdicts.pop(missing_item)
    record = {
        "project": PROJECT,
        "reviewed_run_id": delivery["run_id"],
        "review_run_id": f"review-of-{delivery['run_id']}-figure",
        "reviewed_base_sha": delivery["base"],
        "reviewed_head_sha": recorded_head or delivery["head"],
        "rubric": review_module.FIGURE_REVIEW_RUBRIC,
        "status": "parsed",
        "rubric_items": verdicts,
        "findings": [],
        "added_failure_count": 0,
        "added_failure_ids": [],
    }
    return review_module.store_review(record)


def _refusal(delivery: dict) -> str:
    """The refusal ``prepare_landing`` raises for this delivery."""
    with pytest.raises(CrewError) as raised:
        review_landing.prepare_landing(delivery["pointer"], str(delivery["head"]), {})
    return str(raised.value)


@pytest.fixture()
def delivery(
    tmp_path: Path, isolated_reckon_home: Path, monkeypatch: pytest.MonkeyPatch
) -> dict:
    monkeypatch.setenv("RECKON_HOME", str(isolated_reckon_home))
    return _delivery(tmp_path, "r-delivered-figure-run")


def test_an_absent_figure_review_says_none_is_stored(delivery: dict) -> None:
    """The first case: nothing is stored for this head, and the refusal says so."""
    _store_text_review(delivery)

    refusal = _refusal(delivery)

    assert "none is stored" in refusal, refusal
    assert str(delivery["head"]) in refusal, refusal
    assert "does not accept this head" not in refusal, refusal


def test_a_figure_review_of_an_older_head_names_both_heads(delivery: dict) -> None:
    """The second case: the record covers a revision the delivery moved past."""
    _store_text_review(delivery)
    figure_path = _store_figure_review(delivery, recorded_head=delivery["base"])

    refusal = _refusal(delivery)

    assert str(delivery["head"]) in refusal, refusal
    assert str(delivery["base"]) in refusal, refusal
    assert "covers head" in refusal, refusal
    assert str(figure_path) in refusal, refusal


def test_a_figure_record_missing_a_rubric_field_names_the_record_and_field(
    delivery: dict,
) -> None:
    """The third case: the record covers this head but left one field unanswered."""
    _store_text_review(delivery)
    figure_path = _store_figure_review(delivery, missing_item=MISSING_ITEM)

    refusal = _refusal(delivery)

    assert str(figure_path) in refusal, refusal
    assert MISSING_ITEM in refusal, refusal


def test_the_three_refusals_are_distinct(tmp_path: Path) -> None:
    """A coordinator can tell the three failures apart by the text alone."""
    texts = []
    for case in ("absent", "stale", "field"):
        delivery = _delivery(tmp_path, f"r-figure-{case}")
        _store_text_review(delivery)
        if case == "stale":
            _store_figure_review(delivery, recorded_head=delivery["base"])
        elif case == "field":
            _store_figure_review(delivery, missing_item=MISSING_ITEM)
        texts.append(_refusal(delivery))
    assert len(set(texts)) == 3, texts


def test_the_figure_tier_reports_the_head_its_record_covers(delivery: dict) -> None:
    """The lander reads the figure tier at the delivered head, not any record."""
    _store_text_review(delivery)
    _store_figure_review(delivery, recorded_head=delivery["base"])

    review, described = queue_control(delivery)

    assert review is None, review
    assert described.startswith(str(delivery["base"])), described


def queue_control(delivery: dict):
    return queue_landing._review_for_tier(
        PROJECT,
        delivery["run_id"],
        str(delivery["head"]),
        delivery["repo"],
        queue_landing.FIGURE_REVIEW_TIER,
    )


def test_a_figure_review_at_the_delivered_head_is_complete(delivery: dict) -> None:
    """The control: a full record at this head satisfies the figure guard."""
    _store_text_review(delivery)
    _store_figure_review(delivery)

    review, described = queue_control(delivery)

    assert review is not None, described
    assert queue_landing._review_tier_is_complete(
        queue_landing.FIGURE_REVIEW_TIER, review
    )
