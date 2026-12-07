"""A gated promotion refuses a stored review that is an approval, not a control.

A review record that scores the six dimensions says the reviewer read the
change. It does not say the reviewer exercised the run: re-derived a number the
node claims, re-ran the node's gate at the head it read, and confirmed the
declared negative control reddens for the claimed reason. A promotion gated on
such a record is the formality the positive-control rule exists to refuse, so
the gate names each missing element rather than accepting the scores.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import _plan_html, crew, ledger
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, pointer_path
from tests.conftest import EXECUTABLE_GATE_COMMAND
from tests.helpers.git import git as _git

PROJECT = "proj"
PLAN = "plan-a"

CONTROL_LINES = (
    "REDERIVED: the manifest's gate count, re-derived as 3 passed from the run's gate log",
    "GATE_RERUN: the recorded gate at " + "a" * 40 + ": passed — 3 passed, 0 failed",
    "CONTROL_CHECK: deleting the guard's None branch: reddened 2 tests, as declared",
)


def _write_resource(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    path.write_text(
        _plan_html.write_state(
            bare,
            {
                "type": "plan",
                "slug": PLAN,
                "title": "Plan A",
                "status": "active",
                "version": 0,
                "comments": {},
            },
        ),
        encoding="utf-8",
    )


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    _write_resource(root / "docs" / "plans" / f"{PLAN}.html")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt", "docs")
    _git(root, "commit", "-q", "-m", "test: seed repository")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _write_pointer(repository: Path, tmp_path: Path, run_id: str) -> None:
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: node-a\n"
        "status: complete\n"
        "commits: []\n"
        "changed_paths: []\n"
        f"tests: {EXECUTABLE_GATE_COMMAND}\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(repository),
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-09-21T06:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": "node-a",
                "plan": PLAN,
                "section": "s2",
                "time_budget": "25m",
                "write_paths": [],
            },
        },
    )


def _emitted(extra: tuple[str, ...] = CONTROL_LINES) -> str:
    lines = [f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS]
    lines.extend(extra)
    return "\n".join(lines)


def _store_review(run_id: str, emitted: str) -> None:
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": f"review-of-{run_id}",
        }
    )
    review_module.store_review(record)


def _row(repository: Path, run_id: str) -> dict:
    return next(
        row
        for row in ledger.load(PROJECT, repository)[0]["runs"]
        if row["run_id"] == run_id
    )


def test_a_review_missing_an_element_is_refused_naming_it(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260921T060500000000-hollow"
    _write_pointer(repository, tmp_path, run_id)
    # The reviewer re-derived a number and re-ran the gate, and never checked
    # the control it declared.
    _store_review(run_id, _emitted(CONTROL_LINES[:2]))

    with pytest.raises(crew.CrewError) as refusal:
        crew.complete(run_id, gate="passed", root=repository)

    message = str(refusal.value)
    assert "positive control" in message
    assert "a control check" in message
    # The elements that are present are not named as missing.
    assert "a re-derived number" not in message
    assert "a merged-head gate re-run" not in message


def test_an_element_present_but_empty_is_refused(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260921T060600000000-empty-cell"
    _write_pointer(repository, tmp_path, run_id)
    # GATE_RERUN names a command but states no result, so it is a field rather
    # than a measurement and the promotion cannot tell it from an intention.
    _store_review(
        run_id,
        _emitted((CONTROL_LINES[0], "GATE_RERUN: the recorded gate", CONTROL_LINES[2])),
    )

    with pytest.raises(crew.CrewError) as refusal:
        crew.complete(run_id, gate="passed", root=repository)

    assert "a merged-head gate re-run" in str(refusal.value)


def test_a_complete_positive_control_promotes_and_reruns(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260921T060700000000-controlled"
    _write_pointer(repository, tmp_path, run_id)
    _store_review(run_id, _emitted())

    crew.complete(run_id, gate="passed", root=repository)

    block = _row(repository, run_id)["review"]
    assert block["status"] == "parsed"
    assert block["rederived_number"].startswith("the manifest's gate count")
    assert "passed" in block["gate_rerun"]
    assert "reddened" in block["control_check"]
    # The cohort the plan's evidence lists reads the same predicate.
    listed = review_module.first_gated_promotions(PROJECT, repository)
    assert [entry["run_id"] for entry in listed] == [run_id]


def test_a_figure_rubric_is_not_asked_for_the_text_rubrics_control() -> None:
    record = {
        "status": "parsed",
        "rubric": review_module.FIGURE_REVIEW_RUBRIC,
    }
    assert review_module.positive_control_shortfall(record) == []


def _write_review_brief(run_id: str, text: str) -> None:
    from reckon.crew.runs import run_dir

    brief = run_dir(f"review-of-{run_id}") / "brief.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    brief.write_text(text, encoding="utf-8")


def test_a_review_whose_brief_never_asked_is_not_held_to_the_control(
    repository: Path, tmp_path: Path
) -> None:
    """A review composed before its brief asked for the lines still promotes.

    Holding it to lines nobody asked for leaves the run promotable to the
    composer, which declines a fresh review, and unpromotable to the gate.
    """
    run_id = "r-20260921T060800000000-asked-nothing"
    _write_pointer(repository, tmp_path, run_id)
    _write_review_brief(run_id, "SCORE <dimension>: <integer 0..20>\n")
    _store_review(run_id, _emitted(()))

    crew.complete(run_id, gate="passed", root=repository)

    assert _row(repository, run_id)["review"]["status"] == "parsed"


def test_a_review_whose_brief_asked_is_still_held_to_the_control(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260921T060900000000-asked"
    _write_pointer(repository, tmp_path, run_id)
    _write_review_brief(
        run_id,
        "REDERIVED: <the number>\nGATE_RERUN: <command>\nCONTROL_CHECK: <mutation>\n",
    )
    _store_review(run_id, _emitted(()))

    with pytest.raises(crew.CrewError) as refusal:
        crew.complete(run_id, gate="passed", root=repository)

    assert "positive control" in str(refusal.value)
