"""A finished read-only review completes and retires its pointer with no commits.

A plan review reads work rather than adding it. It carries the ``review`` role,
which ``crew complete`` already treats as commitless, but a plan review's
manifest lists the plan it read in ``changed_paths`` and writes prose in
``commits`` (``none - read-only review``). The commit guard demanded a commit
whenever ``changed_paths`` named a repository path, whatever the role, so the
finished run was refused with the missing-commits reason and stayed a live
delivered pointer that counted as unreconciled.

The review role's own rule settles it: a review whose worktree shows no
repository change against its base completes, whatever its manifest writes in
``commits`` or lists in ``changed_paths``. A review whose worktree really holds a
commit is still refused, and an implement run that names a repository path with
no commit is still refused as before.

The fixture runs a repository, a real worktree for the run, and a pointer under
``tmp_path``, and asserts afterwards that the workstation's real crew pointer
directory is untouched, because an isolated read does not prove an isolated
write.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import _plan_html, crew, ledger
from reckon.crew.runs import _write_json, list_live, pointer_path
from tests.conftest import EXECUTABLE_GATE_COMMAND
from tests.helpers.git import git as _git

PROJECT = "read-only-review-fixture"
PLAN = "read-only-review-target"
PLAN_PATH = f"docs/plans/{PLAN}.html"
RUN_IDS = [
    f"r-20261202T12000000{index:03d}-plan-review-of-{PLAN}"
    for index in range(1, 4)
]

REVIEW_COMMITS_PROSE = "none - read-only review"


@pytest.fixture(autouse=True)
def real_crew_home_is_not_a_fixture_target() -> None:
    """No fixture may reach the workstation's real crew pointer directory."""
    real_live = Path.home() / ".config" / "reckon" / "crew" / "live"
    assert not any((real_live / f"{run_id}.json").exists() for run_id in RUN_IDS)
    yield
    assert not any((real_live / f"{run_id}.json").exists() for run_id in RUN_IDS)


def _write_plan(root: Path) -> Path:
    path = root / "docs" / "plans" / f"{PLAN}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    state = {
        "type": "plan",
        "slug": PLAN,
        "title": "Read-only review target",
        "status": "active",
        "version": 0,
        "comments": {},
    }
    path.write_text(_plan_html.write_state(bare, state), encoding="utf-8")
    return path


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository holding the plan a review reads and one seed file."""
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = tmp_path / "repo"
    _write_plan(root)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True, exist_ok=True)
    (root / "candidate.txt").write_text("seed\n", encoding="utf-8")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
        ("add", "docs", "candidate.txt"),
        ("commit", "-q", "-m", "test: seed repository"),
    ):
        _git(root, *arguments)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root



@pytest.fixture()
def run_tree(repository: Path, tmp_path: Path) -> tuple[Path, str]:
    """A real worktree at the repository's HEAD, and the base sha it sits on."""
    base = _git(repository, "rev-parse", "HEAD")
    tree = tmp_path / "worktrees" / "run"
    tree.parent.mkdir(parents=True, exist_ok=True)
    _git(repository, "worktree", "add", "--detach", "--quiet", str(tree), base)
    return tree, base


def _manifest(
    tmp_path: Path, run_id: str, *, changed_paths: str, commits: str
) -> Path:
    manifest = tmp_path / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: read-only-review\n"
        "status: complete\n"
        f"commits: {commits}\n"
        f"changed_paths: {changed_paths}\n"
        f"tests: {EXECUTABLE_GATE_COMMAND}\n",
        encoding="utf-8",
    )
    return manifest


def _pointer(
    repository: Path,
    run_id: str,
    manifest: Path,
    *,
    role: str,
    node_id: str,
    tree: Path,
    base_sha: str,
) -> None:
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(tree),
            "base_sha": base_sha,
            "launch": "in-harness",
            "role": role,
            "backend": "native",
            "created_at": "2026-12-02T12:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": node_id,
                "plan": PLAN,
                "section": "s1",
                "time_budget": "25m",
                "write_paths": ["candidate.txt"],
            },
        },
    )


def _plan_review_run(
    repository: Path, tmp_path: Path, run_id: str, *, tree: Path, base_sha: str
) -> None:
    manifest = _manifest(
        tmp_path, run_id, changed_paths=PLAN_PATH, commits=REVIEW_COMMITS_PROSE
    )
    _pointer(
        repository,
        run_id,
        manifest,
        role="review",
        node_id=f"plan-review-of-{PLAN}",
        tree=tree,
        base_sha=base_sha,
    )


def _implement_run(
    repository: Path, tmp_path: Path, run_id: str, *, tree: Path, base_sha: str
) -> None:
    manifest = _manifest(tmp_path, run_id, changed_paths="candidate.txt", commits="")
    _pointer(
        repository,
        run_id,
        manifest,
        role="implement",
        node_id=f"build-{PLAN}",
        tree=tree,
        base_sha=base_sha,
    )


def _committed_file(tree: Path, name: str) -> None:
    target = tree / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed\n", encoding="utf-8")
    _git(tree, "add", "--", name)
    _git(tree, "commit", "-q", "-m", "test: change " + name)


def test_a_finished_plan_review_completes_and_retires_its_pointer(
    repository: Path, tmp_path: Path, run_tree: tuple[Path, str]
) -> None:
    tree, base_sha = run_tree
    run_id = RUN_IDS[0]
    _plan_review_run(repository, tmp_path, run_id, tree=tree, base_sha=base_sha)

    promoted = crew.complete(run_id, gate="passed", root=repository)

    assert promoted["record"]["commits"] == []
    assert not pointer_path(run_id).exists()
    assert list_live(project=PROJECT) == []
    assert [row.get("run_id") for row in ledger.runs(PROJECT, root=repository)] == [
        run_id
    ]


def test_a_plan_review_whose_worktree_committed_a_change_is_refused(
    repository: Path, tmp_path: Path, run_tree: tuple[Path, str]
) -> None:
    tree, base_sha = run_tree
    run_id = RUN_IDS[1]
    _committed_file(tree, "candidate.txt")
    _plan_review_run(repository, tmp_path, run_id, tree=tree, base_sha=base_sha)

    with pytest.raises(crew.CrewError, match="cites no commit") as refusal:
        crew.complete(run_id, gate="passed", root=repository)

    assert "candidate.txt" in str(refusal.value)
    assert pointer_path(run_id).is_file()
    assert ledger.runs(PROJECT, root=repository) == []


def test_an_implement_run_naming_a_repository_path_with_no_commits_is_refused(
    repository: Path, tmp_path: Path, run_tree: tuple[Path, str]
) -> None:
    tree, base_sha = run_tree
    run_id = RUN_IDS[2]
    _implement_run(repository, tmp_path, run_id, tree=tree, base_sha=base_sha)

    with pytest.raises(crew.CrewError, match="manifest field 'commits' is missing"):
        crew.complete(run_id, gate="passed", root=repository)

    assert pointer_path(run_id).is_file()
    assert ledger.runs(PROJECT, root=repository) == []
