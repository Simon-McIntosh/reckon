"""A landing group is formed only at the heads its members stand at.

The landing pass lands compatible reviewed deliveries as one group, measured and
promoted together. A run whose worktree has moved past the head its review
describes stands at no reviewed revision: grouping it lands the revision its
review read while the run itself stands somewhere else. The same group is then
dissolved at that member on every pass, and the next pass forms it again.

These cases pin the guard: a group is formed only when every member's worktree
stands at the head the group would land. A member with a commit past its
reviewed head is left to the ordinary path, where it waits for the review of the
head it stands at, and takes no group request with it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon import _plan_html
from reckon.crew import landing_measure, promotion_requests, queue_landing, runs
from reckon.crew import review as review_module

PROJECT = "landing-fixture"
PLAN = "delivery-plan"
SESSION = "owner"
FIRST = "r-first-delivery"
SECOND = "r-second-delivery"
SUITE = "python -m pytest -q tests/test_alpha.py"


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _write_plan(repo: Path) -> Path:
    path = repo / "docs" / "plans" / f"{PLAN}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    authored = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        '<title>Delivery plan</title></head><body><main class="plan-doc">'
        '<h2 id="s1">One section</h2><p>The section body.</p>'
        "</main></body></html>"
    )
    path.write_text(
        _plan_html.write_state(
            authored,
            {
                "project": PROJECT,
                "type": "plan",
                "slug": PLAN,
                "title": "Delivery plan",
                "status": "active",
                "modified": "2026-10-27",
                "version": 0,
                "section_declarations": {"s1": "implementable"},
                "sections": [
                    {
                        "id": "s1",
                        "effort_hours": 1.0,
                        "capability": {
                            "version": "1.0",
                            "class": "general",
                            "requirements": {
                                "reasoning": "standard",
                                "verification": "strict",
                                "risk": "low",
                            },
                        },
                        "attempts": 0,
                        "status": "implementable",
                        "links": [],
                    }
                ],
            },
        ),
        encoding="utf-8",
    )
    return path


def _register_run(
    run_id: str,
    *,
    repo: Path,
    worktree: Path,
    base: str,
    head: str,
    changed: str,
    log: Path,
) -> None:
    manifest = runs.run_dir(run_id) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: implementation\n"
        "status: complete\n"
        f"commits: [{head}]\n"
        f"changed_paths: [{changed}]\n"
        f"tests: {SUITE}\n"
        f"test_logs: [{log}]\n",
        encoding="utf-8",
    )
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repo),
            "worktree": str(worktree),
            "base_sha": base,
            "suite_command": SUITE,
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "manifest_path": str(manifest),
            "node": {
                "id": f"implementation-{run_id}",
                "plan": PLAN,
                "section": "s1",
                "role": "implement",
                "write_paths": [changed],
            },
        },
    )


def _accept(*, base: str, head: str, run_id: str) -> None:
    parsed = review_module.parse_review(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    parsed.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": f"review-of-{run_id}",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(parsed)


def _record(run_id: str, *, head: str, main_sha: str) -> None:
    queue_landing._record_suite_evidence(
        run_id,
        landing_measure.Measurement(
            command=SUITE,
            suite={"command": SUITE, "base": {}, "head": {}},
            population={
                "files": [],
                "base_sha": main_sha,
                "main_sha": main_sha,
                "candidate_sha": head,
            },
            head=head,
            project=PROJECT,
        ),
    )


class _Yield:
    def __init__(self, tree: Path) -> None:
        self._tree = tree

    def __enter__(self) -> Path:
        return self._tree

    def __exit__(self, *_exc) -> None:
        return None


@pytest.fixture()
def deliveries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    scratch = tmp_path / "scratch-root"
    scratch.mkdir()
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(scratch))

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    _write_plan(repo)
    state = repo / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}),
        encoding="utf-8",
    )
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_alpha.py").write_text(
        "def test_real():\n    pass\n", encoding="utf-8"
    )
    module = repo / "reckon" / "crew"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("", encoding="utf-8")
    (module / "queue_landing.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "docs", "tests", "reckon")
    _git(repo, "commit", "-q", "-m", "chore: seed fixture")
    base = _git(repo, "rev-parse", "HEAD")
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )

    prepared = tmp_path / "prepared-tree"
    _git(repo, "worktree", "add", "-q", "--detach", str(prepared), "HEAD")
    monkeypatch.setattr(
        landing_measure,
        "base_checkout",
        lambda repo, sha, timeout=0.0, **_: _Yield(prepared),
    )
    monkeypatch.setattr(
        landing_measure,
        "candidate_checkout",
        lambda repo, primary, head, timeout=0.0, **_: _Yield((head, prepared)),
    )

    trees: dict[str, Path] = {}
    heads: dict[str, str] = {}
    for run_id, name in ((FIRST, "first"), (SECOND, "second")):
        tree = tmp_path / name
        _git(repo, "worktree", "add", "-q", "--detach", str(tree), base)
        delivered = f"{name}.txt"
        (tree / delivered).write_text(name + "\n", encoding="utf-8")
        _git(tree, "add", delivered)
        _git(tree, "commit", "-q", "-m", f"feat: deliver {name}")
        head = _git(tree, "rev-parse", "HEAD")
        log = tmp_path / f"{name}-gate.log"
        log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
        _register_run(
            run_id,
            repo=repo,
            worktree=tree,
            base=base,
            head=head,
            changed=delivered,
            log=log,
        )
        _accept(base=base, head=head, run_id=run_id)
        _record(run_id, head=head, main_sha=base)
        trees[run_id] = tree
        heads[run_id] = head

    return {"repo": repo, "base": base, "trees": trees, "heads": heads}


def _land(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    landed: list[str] = []

    def fake(run_id: str) -> tuple[bool, str]:
        landed.append(run_id)
        return True, ""

    monkeypatch.setattr(queue_landing, "_land", fake)
    return landed


def _deliver_in(tree: Path, name: str) -> str:
    (tree / name).write_text(name, encoding="utf-8")
    _git(tree, "add", name)
    _git(tree, "commit", "-q", "-m", f"feat: {name}")
    return _git(tree, "rev-parse", "HEAD")


def _group_members(request: dict) -> set[str]:
    return {
        str(member["pointer"]["run_id"])
        for member in (request.get("options") or {}).get("members") or []
    }


def test_two_deliveries_at_their_reviewed_heads_group(deliveries, monkeypatch):
    landed = _land(monkeypatch)

    result = queue_landing.land_once()

    first = runs.read_pointer(FIRST)
    second = runs.read_pointer(SECOND)
    request = promotion_requests.read_promotion(FIRST)
    assert first.get("landing_group") == second.get("landing_group"), (
        "two compatible deliveries standing at their reviewed heads were not "
        f"grouped: {first.get('landing_group')!r} / {second.get('landing_group')!r}"
    )
    assert first.get("landing_group") == FIRST
    assert request.get("kind") == "landing-group", request
    assert _group_members(request) == {FIRST, SECOND}, request
    assert not landed, "a grouped delivery was also landed on its own"
    assert result.get("promotion_requested")


def test_a_delivery_past_its_reviewed_head_is_not_grouped(deliveries, monkeypatch):
    landed = _land(monkeypatch)
    moved = _deliver_in(deliveries["trees"][SECOND], "second-extra.txt")

    result = queue_landing.land_once()

    request = promotion_requests.read_promotion(FIRST)
    assert SECOND not in _group_members(request), (
        "a run that moved past its reviewed head was grouped at the old head: "
        f"{sorted(_group_members(request))}"
    )
    assert promotion_requests.read_promotion(SECOND).get("kind") != "landing-group"
    held = runs.read_pointer(SECOND).get("admission_landing") or {}
    assert held.get("status") == "awaiting-review", (
        f"the moved run was not left waiting for the review of its current head: {held}"
    )
    assert held.get("head") == moved, held
    assert landed == [FIRST], landed
    assert result.get("landed") == [FIRST], result
