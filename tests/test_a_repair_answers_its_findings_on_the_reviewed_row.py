"""A repair's manifest answers land on the reviewed run's committed ledger row.

A stored review finding becomes work through the brief carrier: the composed
repair node's brief is copied into the run directory at dispatch, carrying the
finding's id, so nothing is written to the plan and nothing is committed first.
When that repair is promoted, the manifest it delivers answers each finding by
id — the commit that answered it, or the reason it was declined — and those
answers are the reviewed run's record of what it still owes. The reviewed run's
live pointer and worktree are both gone by then, so its committed ledger row is
the only place that record can survive.

This file drives the whole path: promote a reviewed run, store a review of it,
composed from that review and dispatched as a brief, assert the dispatch leaves
the plan's bytes and the repository HEAD untouched, then promote the repair with
a real answering commit and assert the reviewed row names the finding answered
with it. It fails at a base revision that records no answers.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from reckon import _plan_html, crew, ledger
from reckon.crew import repair
from reckon.crew import review as review_module
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git

PROJECT = "repair-answers"
PLAN = "repair-answers-plan"
PLAN_SLUG = "repair-answers-plan"
REVIEWED_RUN = "r-20261010T090000000000-reviewed-run"
REVIEWED_NODE = "a-reviewed-node"
ANSWER_PATH = "reckon/crew/thing.py"

DONE_WHEN = (
    "the repair commits a change answering the finding, its manifest names that "
    "finding by id with the commit that answered it, and the repository's tests "
    "pass"
)

DISPATCH_CONFIG = {
    "default_backend": "native",
    "backends": {
        "native": {
            "launch": "in-harness",
            "model": "embedded-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "time_budget": "20m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "20m", "needs_help_after_failures": 2},
}

FINDING = {
    "file": ANSWER_PATH,
    "line": "10",
    "text": "off-by-one in the loop",
    "severity": "blocking",
}


def _expected_id(finding: dict[str, str]) -> str:
    """The finding id, re-derived here from the finding's own content."""
    material = "\x00".join(
        (finding["file"].strip(), finding["line"].strip(), finding["text"].strip())
    )
    return "f" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:10]


def _write_plan(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN_SLUG}</title>"
        '</head><body><main class="plan-doc">'
        '<h2 id="s2">&sect;2 &mdash; Section two</h2>'
        "</main></body></html>\n"
    )
    path.write_text(
        _plan_html.write_state(
            bare,
            {
                "type": "plan",
                "slug": PLAN_SLUG,
                "title": "Repair answers",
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
    _write_plan(root / "docs" / "plans" / f"{PLAN}.html")
    scripts = root / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = (
        Path(__file__).parents[1]
        / "skills"
        / "reckon-build"
        / "scripts"
        / "worktree_fleet.py"
    )
    (scripts / "worktree_fleet.py").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / ANSWER_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / ANSWER_PATH).write_text("def thing():\n    return 0\n", encoding="utf-8")
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    _git(root, "add", "seed.txt", ANSWER_PATH, "skills", "docs")
    _git(root, "commit", "-q", "-m", "chore: seed the fixture")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _write_pointer(
    repository: Path, run_id: str, *, node_plan: str = PLAN, section: str = "s2"
) -> None:
    manifest = repository.parent / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("status: complete\ncommits: none\n", encoding="utf-8")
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
            "created_at": "2026-10-10T09:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": REVIEWED_NODE,
                "plan": node_plan,
                "section": section,
                "time_budget": "20m",
                "write_paths": [],
            },
        },
    )


def _promote_reviewed(repository: Path) -> dict:
    _write_pointer(repository, REVIEWED_RUN)
    return crew.complete(
        REVIEWED_RUN,
        gate="passed",
        outcome="the reviewed node landed",
        no_commit="the reviewed node's landing is the fixture, not the subject",
        review_waiver="the reviewed node's review is stored by the test",
        root=repository,
    )


def _store_review(repository: Path, base_dir: Path, head: str) -> None:
    review_module.store_review(
        {
            "project": PROJECT,
            "reviewed_run_id": REVIEWED_RUN,
            "reviewed_base_sha": _git(repository, "rev-parse", "HEAD"),
            "reviewed_head_sha": head,
            "status": "parsed",
            "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 15),
            "findings": [FINDING],
        },
        base_dir=base_dir,
    )


def _row(repository: Path, run_id: str) -> dict:
    runs = ledger.load(PROJECT, repository)[0]["runs"]
    return next(item for item in runs if item["run_id"] == run_id)


def _dispatch_repair(
    repository: Path, tmp_path: Path, base_dir: Path, head: str
) -> dict:
    reviewed = _row(repository, REVIEWED_RUN)
    node = repair.compose_repair_for_run(
        PROJECT,
        REVIEWED_RUN,
        base_dir=base_dir,
        reviewed_head_sha=head,
        run_record=reviewed,
        plan=PLAN,
        section="s2",
        session="dispatch-session",
    )
    assert node is not None
    # The carrier takes a brief's path, not its text: the coordinator writes the
    # composed brief where the dispatch can read it, and dispatch copies it into
    # the run directory as the worker's authority.
    brief = tmp_path / f"{node['node_id']}-brief.md"
    brief.write_text(node["brief"], encoding="utf-8")
    return crew.dispatch(
        node=crew.TaskNode(
            id=node["node_id"],
            goal=node["goal"],
            plan=PLAN,
            section="s2",
            spec_level="guided",
            done_when=DONE_WHEN,
            brief=str(brief),
            write_paths=list(node["write_paths"]),
            time_budget="20m",
            manifest_path=str(tmp_path / f"{node['node_id']}.md"),
        ),
        project=PROJECT,
        repo=repository,
        config=DISPATCH_CONFIG,
        session="dispatch-session",
        launcher=lambda *args, **kwargs: 42001,
        check_budget=False,
        repairs=REVIEWED_RUN,
    )


def _answer_in_the_repair_worktree(record: dict) -> str:
    """Commit the repair's change in its own worktree and return the commit."""
    worktree = Path(crew.read_pointer(record["run_id"])["worktree"])
    target = worktree / ANSWER_PATH
    target.write_text("def thing():\n    return 1\n", encoding="utf-8")
    _git(worktree, "add", ANSWER_PATH)
    manifest = Path(record["manifest_path"])
    manifest.parent.mkdir(parents=True, exist_ok=True)
    # The commit is made first so its sha can be declared in the manifest,
    # exactly as a worker writes its manifest after committing its answer.
    _git(worktree, "commit", "-q", "-m", "fix: answer the finding")
    return _git(worktree, "rev-parse", "HEAD")


def _write_manifest(record: dict, sha: str, answer: str) -> None:
    Path(record["manifest_path"]).write_text(
        f"status: complete\ncommits: {sha}\n{answer}\n", encoding="utf-8"
    )


def test_a_dispatch_writes_nothing_to_the_plan_or_a_commit(
    repository: Path, tmp_path: Path
) -> None:
    _promote_reviewed(repository)
    head = _git(repository, "rev-parse", "HEAD")
    base_dir = tmp_path / "reviews"
    _store_review(repository, base_dir, head)
    plan = repository / "docs" / "plans" / f"{PLAN}.html"
    before_bytes = plan.read_bytes()

    record = _dispatch_repair(repository, tmp_path, base_dir, head)

    # The brief carrier is what makes the finding work, and it is copied into
    # the run directory: the plan is byte-identical and HEAD has not moved.
    assert record["repairs"] == REVIEWED_RUN
    assert plan.read_bytes() == before_bytes
    assert _git(repository, "rev-parse", "HEAD") == head
    pointer = crew.read_pointer(record["run_id"])
    assert pointer["repairs"] == REVIEWED_RUN
    brief_path = pointer["node"].get("brief_path")
    assert brief_path and Path(brief_path).is_file()
    assert _expected_id(FINDING) in Path(brief_path).read_text(encoding="utf-8")


def test_promotion_writes_the_answer_onto_the_reviewed_row(
    repository: Path, tmp_path: Path
) -> None:
    _promote_reviewed(repository)
    head = _git(repository, "rev-parse", "HEAD")
    base_dir = tmp_path / "reviews"
    _store_review(repository, base_dir, head)

    record = _dispatch_repair(repository, tmp_path, base_dir, head)
    finding_id = _expected_id(FINDING)
    sha = _answer_in_the_repair_worktree(record)
    _write_manifest(record, sha, f"acted {finding_id}: {sha}")

    crew.complete(
        record["run_id"],
        gate="passed",
        outcome="the repair answered the stored finding",
        root=repository,
        review_waiver="the repair's own review is not this node's subject",
    )

    reviewed = _row(repository, REVIEWED_RUN)
    answers = reviewed["findings_answered"]
    assert {answer["id"] for answer in answers} == {finding_id}
    answer = answers[0]
    assert answer["action"] == "acted"
    assert answer["commit"] == sha
    assert answer["reason"] is None
    # The answer is in the reviewed run's commit history, not a dirty file.
    row_path = ledger.run_path(PROJECT, REVIEWED_RUN, repository)
    relative = str(row_path.relative_to(repository))
    assert _git(repository, "status", "--porcelain", "--", relative) == ""
    committed = json.loads(_git(repository, "show", f"HEAD:{relative}"))
    assert committed["findings_answered"] == answers


def test_a_declined_answer_is_recorded_with_its_reason(
    repository: Path, tmp_path: Path
) -> None:
    _promote_reviewed(repository)
    head = _git(repository, "rev-parse", "HEAD")
    base_dir = tmp_path / "reviews"
    _store_review(repository, base_dir, head)
    record = _dispatch_repair(repository, tmp_path, base_dir, head)
    finding_id = _expected_id(FINDING)
    sha = _answer_in_the_repair_worktree(record)
    _write_manifest(
        record,
        sha,
        f"declined {finding_id}: the check it names already covers this path",
    )

    crew.complete(
        record["run_id"],
        gate="passed",
        outcome="the repair declined the stored finding with a reason",
        root=repository,
        review_waiver="the repair's own review is not this node's subject",
    )

    answer = _row(repository, REVIEWED_RUN)["findings_answered"][0]
    assert answer["id"] == finding_id
    assert answer["action"] == "declined"
    assert answer["commit"] is None
    assert "already covers this path" in answer["reason"]
