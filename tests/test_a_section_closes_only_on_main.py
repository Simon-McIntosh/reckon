"""A section is declared done only once its code is on the primary branch.

A promotion records a landing and closes the section it delivered. The landing
that carries the run's head onto the primary branch runs after the promotion,
so a promotion whose merge then conflicts — or simply has not happened yet —
used to close the section anyway, on work the branch does not carry, and
release the requests waiting on it against a tree without the code.

Both halves are asserted here. While the merge has not happened, or has
conflicted, the section stays implementable and a request waiting on it stays
held. Once the landing puts the run's head on the branch, the section is
declared done and the waiter is released.

The arms each hold a control. A conflicting ``--land`` leaves the declaration
and the waiter where they were, and the landing pass that later carries the
head declares the section and releases the waiter; a ``--land`` whose merge
conflicts for the reason the node exists (the section is still open when its
only node delivers) is the same call as the one a healthy landing makes, so an
always-refusing guard would fail the second half.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli as cli_module
from reckon.crew import pending_landing, promotion_scope, queue_admission, runs
from reckon.crew.runs import _write_json, pointer_path
from tests import test_a_queued_request_waits_on_its_dependencies as waits
from tests.helpers.git import git as _git

PROJECT = waits.PROJECT
PLAN = waits.PLAN
SESSION = waits.SESSION
RUN_ID = "r-20261201T090000000000-section-closes-only-on-main"
WAITER = "r-n2"
SECTION = "s1"


def _skip_the_guard_if_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the declared mutation: close the section without asking the branch."""
    if not os.environ.get("RECKON_SECTION_SKIP_PRIMARY_CHECK"):
        return
    monkeypatch.setattr(
        promotion_scope,
        "_head_is_on_the_primary_branch",
        lambda checkout, head: {
            "landed": True,
            "head": str(head),
            "remote": "origin",
            "branch": "main",
            "cause": None,
            "detail": "",
        },
    )


@pytest.fixture()
def chain_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The chain fixture, given a bare origin so the branch has a remote.

    The plan gains the title a plan carries: the landing writes the plan back
    through the state writer, which refuses a plan whose title is empty, and the
    chain fixture seeds only the metas its own arms read.
    """
    repository = waits.chain_repo.__wrapped__(tmp_path, monkeypatch)
    plan_path = repository / "docs" / "plans" / f"{PLAN}.html"
    plan_path.write_text(
        '<meta name="plan-title" content="The chain">\n'
        + plan_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _git(repository, "add", "--", str(plan_path.relative_to(repository)))
    _git(repository, "commit", "-q", "-m", "chore: title the plan")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(repository, "remote", "add", "origin", str(origin))
    _git(repository, "push", "-q", "-u", "origin", "main")
    return repository


def _deliver_section(repository: Path, *, move_the_primary: bool) -> dict:
    """A complete run at a head committed from the revision it started at.

    When the primary branch has since changed the same file, merging the head
    conflicts, which is the state the branch is left in by a merge that cannot
    be finished where it starts. When it has not, the same delivery lands
    cleanly, which is the route a successful ``--land`` takes.
    """
    base = _git(repository, "rev-parse", "HEAD")
    if move_the_primary:
        (repository / "shared.txt").write_text("the primary branch's version\n")
        _git(repository, "add", "shared.txt")
        _git(repository, "commit", "-q", "-m", "chore: the primary branch moves")
        _git(repository, "push", "-q", "origin", "main")

    worktree = repository.parent / "run-tree"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    (worktree / "shared.txt").write_text("the run's version\n")
    _git(worktree, "add", "shared.txt")
    _git(worktree, "commit", "-q", "-m", f"feat: deliver {SECTION}")
    head = _git(worktree, "rev-parse", "HEAD")

    manifest = repository.parent / "manifests" / f"{RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    log = manifest.with_suffix(".log")
    log.write_text(
        f"# command: pytest tests/test_a_section_closes_only_on_main.py\n"
        f"# revision: {head}\n"
        "1 passed\n"
        "EXIT=0\n",
        encoding="utf-8",
    )
    manifest.write_text(
        "node: section-closes-only-on-main\n"
        "status: complete\n"
        f"commits: {head}\n"
        "changed_paths: shared.txt\n"
        "tests: pytest tests/test_a_section_closes_only_on_main.py\n"
        f"test_logs: {log}\n"
        "artifacts: none\n"
        "evidence_inputs: none\n"
        "blockers: none\n"
        f"orientation_base_sha: {base}\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(worktree),
            "base_sha": base,
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-12-01T09:00:00Z",
            "manifest_path": str(manifest),
            "node": {
                "id": "section-closes-only-on-main",
                "plan": PLAN,
                "section": SECTION,
                "time_budget": "20m",
                "write_paths": ["shared.txt"],
            },
        },
    )
    return {
        "repository": repository,
        "worktree": worktree,
        "run_id": RUN_ID,
        "head": head,
        "base": base,
        "gate_log": log,
    }


def _complete_land(run: dict):
    return CliRunner().invoke(
        cli_module.main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            run["run_id"],
            "--gate",
            "passed",
            "--commit",
            run["head"],
            "--outcome",
            "one call promoted, merged and pushed the run",
            "--checkout-path",
            str(run["repository"]),
            "--no-impl-change",
            "the fixture lands one file and moves no plan",
            "--gate-command",
            "true",
            "--gate-exit-status",
            "0",
            "--gate-log-path",
            str(run["gate_log"]),
            "--land",
        ],
    )


def _declarations(repository: Path) -> dict[str, str]:
    path = repository / "docs" / "plans" / f"{PLAN}.html"
    text = path.read_text(encoding="utf-8")
    import re

    match = re.search(r'name="plan-section-declarations" content="([^"]*)"', text)
    assert match is not None, "the fixture always writes a declarations meta"
    raw = match.group(1)
    return json.loads(raw.replace("&quot;", '"').replace("&amp;", "&"))


def _waiter_phase() -> str:
    return str(runs.read_pointer(WAITER).get("phase") or "")


def _queue_the_waiter(repository: Path) -> dict:
    """One request on ``s2``, which the plan declares waits on ``s1``.

    Nothing is queued for ``s1`` itself: the section's only node is the run this
    module delivers, so this landing is the section's last and its declaration
    is this run's to make.
    """
    return queue_admission.queue_requests(
        [waits._node("n2", "s2")],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=waits.CONFIG,
        run_ids={"n2": WAITER},
    )


def _is_ancestor(repository: Path, revision: str, target: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", revision, target],
            cwd=repository,
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def _merge_the_head_by_hand(repository: Path, head: str) -> None:
    """Carry the run's head onto the primary branch and publish it.

    The conflicting change the primary branch made is reverted first, so the
    head merges cleanly. A coordinator does exactly this when the conflict's
    repair is not going to arrive in time, and the landing pass then finds a
    head the branch already carries.
    """
    _git(
        repository,
        "merge",
        "--no-ff",
        "-q",
        "-X",
        "theirs",
        "-m",
        f"merge {head}",
        head,
    )
    _git(repository, "push", "-q", "origin", "main")


def test_a_conflicting_landing_leaves_the_section_open_and_its_waiter_held(
    chain_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _skip_the_guard_if_declared(monkeypatch)
    queue_admission._RELEASE_TICK_LAST["at"] = 0.0
    _queue_the_waiter(chain_repo)
    assert _waiter_phase() == queue_admission.AWAITING_UPSTREAM_PHASE
    run = _deliver_section(chain_repo, move_the_primary=True)
    remote_before = _git(chain_repo.parent / "origin.git", "rev-parse", "main")

    result = _complete_land(run)

    assert result.exit_code != 0, result.output
    assert _git(chain_repo.parent / "origin.git", "rev-parse", "main") == remote_before
    assert _is_ancestor(chain_repo, run["head"], "main") is False
    # The promotion recorded the landing, and the merge it owed did not happen.
    promotions = [
        row for row in _ledger_rows(chain_repo) if row.get("run_id") == RUN_ID
    ]
    assert promotions, "the promotion recorded no row for the run"
    assert promotions[0].get("promoted_revision") == run["head"]
    # The section reads implementable, and the request waiting on it is held.
    assert _declarations(chain_repo)[SECTION] == "implementable"
    assert _waiter_phase() == queue_admission.AWAITING_UPSTREAM_PHASE


def test_the_landing_that_carries_the_head_declares_the_section_and_releases_it(
    chain_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _skip_the_guard_if_declared(monkeypatch)
    queue_admission._RELEASE_TICK_LAST["at"] = 0.0
    _queue_the_waiter(chain_repo)
    run = _deliver_section(chain_repo, move_the_primary=True)
    assert _complete_land(run).exit_code != 0
    assert _declarations(chain_repo)[SECTION] == "implementable"

    _merge_the_head_by_hand(chain_repo, run["head"])
    assert _is_ancestor(chain_repo.parent / "origin.git", run["head"], "main")
    finished = pending_landing.finish_pending_landings()

    assert any(row.get("status") == "already-landed" for row in finished), finished
    assert all(not row.get("refusal") for row in finished), finished
    assert _declarations(chain_repo)[SECTION] == "done"
    assert _git(chain_repo.parent / "origin.git", "show", "main:shared.txt") == (
        "the run's version"
    )
    queue_admission._release_tick(now=2000.0)
    assert _waiter_phase() == queue_admission.QUEUED_PHASE


def test_a_clean_land_declares_the_section_and_releases_its_waiter(
    chain_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The successful ``--land`` route declares the section itself.

    The arms above reach the declaration through a conflicted landing and the
    pass that finishes it. This one lands the same delivery cleanly in one call,
    so the declaration and the waiter release that the merge makes are measured
    on their own rather than only after a repair.
    """
    _skip_the_guard_if_declared(monkeypatch)
    queue_admission._RELEASE_TICK_LAST["at"] = 0.0
    _queue_the_waiter(chain_repo)
    run = _deliver_section(chain_repo, move_the_primary=False)

    result = _complete_land(run)

    assert result.exit_code == 0, result.output
    assert _is_ancestor(chain_repo.parent / "origin.git", run["head"], "main")
    assert _git(chain_repo.parent / "origin.git", "show", "main:shared.txt") == (
        "the run's version"
    )
    assert _declarations(chain_repo)[SECTION] == "done"
    queue_admission._release_tick(now=2000.0)
    assert _waiter_phase() == queue_admission.QUEUED_PHASE


def test_the_landing_reads_the_declarations_through_the_lookup_its_owner_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One lookup answers both the dispatch and the landing.

    The declaration map is normalised and matched in one place, so a landing
    cannot read a section the dispatch would not. A local copy of that lookup
    would answer this call and leave the owner uncalled, which is what this arm
    measures.
    """
    from reckon.crew.dispatching import measurement

    seen: dict[str, object] = {}
    real = measurement.section_declaration_of

    def read(state, section):
        seen["state"] = state
        return real(state, section)

    monkeypatch.setattr(measurement, "section_declaration_of", read)
    key, refused = promotion_scope._section_declaration(
        {"section_declarations": {"s1": "implementable"}}, "§1"
    )

    assert seen, (
        "the landing matched the declarations without the lookup its owner publishes"
    )
    assert (key, refused) == ("s1", "")


def _ledger_rows(repository: Path) -> list[dict]:
    from reckon import ledger

    data, _version = ledger.load(PROJECT, root=repository)
    return [dict(row) for row in data.get("runs") or ()]
