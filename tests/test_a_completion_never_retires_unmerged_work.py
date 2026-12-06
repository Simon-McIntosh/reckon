"""A completion never retires unmerged work unless the caller says why.

``crew complete --gate not-run`` records a delivered run and deletes its live
pointer. A pointer that disappears while the run's commits sit on no branch is
the state a coordinator cannot recover from ``crew merge --run``: the run is
gone from the crew's view, and the work is stranded in a worktree nothing names.

The plain-complete guard therefore asks the remote branch whether the run's
cited head is reachable from it, whatever the gate verdict says. A head the
branch does not carry is refused, and the refusal names both the ``--land``
form that merges it and the waiver that records it unmerged deliberately. The
waiver's own words ride the promoted ledger row, so a later reader can tell a
deliberately unmerged delivery from one promoted before the guard existed.

Every refusal below holds a control, because a guard that never fires passes
the same assertions as one that always refuses:

* a not-run completion of an unmerged head refuses, and its pointer stays;
* the same completion with a stated reason promotes, and the row carries it;
* a head the branch already carries promotes as before;
* a commitless completion promotes as before;
* the negative control removes the guard, and the not-run completion then
  promotes and deletes the pointer.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon import cli as cli_module
from reckon import crew_run_commands
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PROJECT,
    _complete_land,
    _write_origin_and_checkout,
)

MARKER = "the delivered change never reached the branch\n"

# Set by the negative control to remove the guard the way the base revision
# lacked it, so the same command promotes an unmerged head and drops the
# pointer. Unset, the guard is the code under test.
SKIP_GUARD = "RECKON_COMPLETE_SKIP_HEAD_CHECK"


def _skip_the_guard_if_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the mutation the negative control names: promote unmerged anyway.

    ``crew_complete resolves the guard as a module global in
    ``reckon.crew_run_commands``; patching it anywhere else installs a name
    nothing calls and the guard stays in place.
    """
    if not os.environ.get(SKIP_GUARD):
        return
    monkeypatch.setattr(
        crew_run_commands,
        "_refuse_a_plain_complete_off_the_branch",
        lambda *a, **k: None,
    )


class _Fixture:
    """A run whose worktree holds one commit the remote branch may or may not."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = tmp_path / "config"
        self.home.mkdir()
        monkeypatch.setenv("RECKON_HOME", str(self.home))
        self.origin, self.repository = _write_origin_and_checkout(tmp_path)
        (self.home / "mounts.json").write_text(
            json.dumps({PROJECT: str(self.repository / "docs")}), encoding="utf-8"
        )
        self.tmp_path = tmp_path
        self.counter = 0
        self.base = _git(self.repository, "rev-parse", "main")
        self.last_file = "reviewed-1.txt"

    def worktree_at(self, head: str, label: str) -> Path:
        worktree = self.tmp_path / "worktrees" / label
        worktree.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repository, "worktree", "add", "--detach", str(worktree), head)
        return worktree

    def committed_head(self) -> str:
        """Commit one file on a side branch, leaving ``main`` checked out."""
        self.counter += 1
        branch = f"reviewed-{self.counter}"
        _git(self.repository, "checkout", "-q", "-b", branch)
        name = f"reviewed-{self.counter}.txt"
        (self.repository / name).write_text(MARKER, encoding="utf-8")
        _git(self.repository, "add", name)
        _git(self.repository, "commit", "-q", "-m", "add the delivered change")
        head = _git(self.repository, "rev-parse", "HEAD")
        _git(self.repository, "checkout", "-q", "main")
        self.last_file = name
        return head

    def run(self, head: str, *, label: str = "node-a") -> dict:
        self.counter += 1
        run_id = f"r-20261109T1200{self.counter:02d}00000000-{label}"
        worktree = self.worktree_at(head, f"{label}-{self.counter}")
        manifest = self.tmp_path / "manifests" / f"{run_id}.md"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("node: node-a\nstatus: complete\n", encoding="utf-8")
        gate_log = self.tmp_path / f"gate-{self.counter}.log"
        gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
        _write_json(
            pointer_path(run_id),
            {
                "run_id": run_id,
                "project": PROJECT,
                "repo": str(self.repository),
                "worktree": str(worktree),
                "launch": "in-harness",
                "role": "implement",
                "member": "worker-a",
                "backend": "native",
                "created_at": "2026-11-09T12:00:00Z",
                "base_sha": self.base,
                "manifest_path": str(manifest),
                "node": {
                    "id": "node-a",
                    "plan": "plan-a",
                    "section": "§5",
                    "time_budget": "35m",
                    "write_paths": [self.last_file],
                },
            },
        )
        return {
            "origin": self.origin,
            "repository": self.repository,
            "worktree": worktree,
            "run_id": run_id,
            "head": head,
            "gate_log": gate_log,
            "pointer": pointer_path(run_id),
        }


def _complete_not_run(run: dict, *extra: str, commit: str | None = None):
    argv = [
        "crew",
        "complete",
        "--wait",
        "--run",
        run["run_id"],
        "--gate",
        "not-run",
        "--outcome",
        "the delivered work is recorded",
        "--checkout-path",
        str(run["repository"]),
        "--no-impl-change",
        "the fixture changes no plan",
    ]
    if commit is not None:
        argv.extend(["--commit", commit])
    argv.extend(extra)
    return CliRunner().invoke(cli_module.main, argv)


def _ledger_row(run: dict) -> dict:
    from reckon import ledger

    path = ledger.run_path(PROJECT, run["run_id"], root=run["repository"])
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_not_run_completion_of_an_unmerged_head_refuses_and_keeps_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivered head is on no branch, and nothing about the run moves."""
    _skip_the_guard_if_declared(monkeypatch)
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.committed_head()
    run = fixture.run(head)
    pointer_before = run["pointer"].read_bytes()
    main_before = _git(run["repository"], "rev-parse", "main")

    result = _complete_not_run(run, commit=head)

    assert result.exit_code != 0, result.output
    assert head in result.output
    assert "--land" in result.output
    assert run["pointer"].read_bytes() == pointer_before
    assert _git(run["repository"], "rev-parse", "main") == main_before


def test_a_stated_reason_promotes_and_the_row_carries_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The waiver records why an unmerged delivery is recorded anyway."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.committed_head()
    run = fixture.run(head)
    reason = "the commit is held for a coordinator's hand merge"

    result = _complete_not_run(run, "--waive-unmerged-promotion", reason, commit=head)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True
    assert not run["pointer"].exists()
    row = _ledger_row(run)
    assert row["unmerged_waiver"]["reason"] == reason
    # The ledger records the fact, never hides it: the commit is still off main.
    assert head not in _git(run["origin"], "rev-parse", "main")


def test_a_head_the_branch_already_carries_promotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the refusal: the same call on a head that is on main."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.committed_head()
    _git(fixture.repository, "merge", "--ff-only", "-q", head)
    _git(fixture.repository, "push", "-q", "origin", "main")
    run = fixture.run(head)

    result = _complete_not_run(run, commit=head)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True
    assert not run["pointer"].exists()
    assert "unmerged_waiver" not in _ledger_row(run)


def test_a_commitless_completion_promotes_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report-only run cites no head, so there is nothing off the branch."""
    fixture = _Fixture(tmp_path, monkeypatch)
    run = fixture.run(_git(fixture.repository, "rev-parse", "main"))

    result = _complete_not_run(run, "--no-commit", "a report-only delivery")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True
    assert not run["pointer"].exists()
    assert "unmerged_waiver" not in _ledger_row(run)


def test_the_negative_control_promotes_and_deletes_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the guard removed the very same call promotes, which is the harm."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.committed_head()
    run = fixture.run(head)

    monkeypatch.setattr(
        crew_run_commands,
        "_refuse_a_plain_complete_off_the_branch",
        lambda *a, **k: None,
    )
    result = _complete_not_run(run, commit=head)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ok"] is True
    assert not run["pointer"].exists()
    assert head not in _git(run["origin"], "rev-parse", "main")


def test_a_land_completion_still_merges_the_unmerged_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--land`` is the remedy the refusal names, and it works."""
    fixture = _Fixture(tmp_path, monkeypatch)
    run = fixture.run(fixture.committed_head())

    result = _complete_land(run)

    assert result.exit_code == 0, result.output
    report = json.loads(Path(json.loads(result.output)["record_path"]).read_text())
    assert report["steps"]["land"]["pushed"] is True, report
    assert MARKER.strip() in _git(run["origin"], "show", "main:reviewed-1.txt")
