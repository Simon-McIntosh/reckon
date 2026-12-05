"""A run whose head the primary branch already carries lands as carried.

A run merged by hand reaches ``crew complete --land`` with its head already an
ancestor of the primary branch. The merge regenerated a file the delivery
merely produced, so the branch's copy of that path differs from the head's and
the survival check read the difference as a dropped change. The landing must
read a regenerated path out of that comparison, whether the node declared it at
dispatch or the coordinator names it on the completion, and settle the delivery
as carried: no merge is built and no landing measure is run.

The arms below hold their controls: an ordinary changed path the branch no
longer carries is still refused by the same survival check, and a head that is
not on the primary branch is still measured and merged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import queue_landing
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PROJECT,
    _complete_land,
    _write_origin_and_checkout,
)

ORDINARY = "src/ordinary.py"
GENERATED = "whichpath/generated.html"
ORDINARY_HEAD = 'VALUE = "head"'
ORDINARY_BASE = 'VALUE = "base"\nSECOND = 1\n'


class _Fixture:
    """A temporary origin and checkout with one delivered run on a side branch."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = tmp_path / "config"
        self.home.mkdir()
        monkeypatch.setenv("RECKON_HOME", str(self.home))
        self.origin, self.repository = _seed(tmp_path)
        (self.home / "mounts.json").write_text(
            json.dumps({PROJECT: str(self.repository / "docs")}), encoding="utf-8"
        )
        self.base = _git(self.repository, "rev-parse", "main")
        self.tmp_path = tmp_path

    def delivered_head(self) -> str:
        """Commit the delivery on a side branch and leave ``main`` checked out."""
        _git(self.repository, "checkout", "-q", "-b", "delivery")
        (self.repository / "src" / "ordinary.py").write_text(
            'VALUE = "head"\nSECOND = 1\n', encoding="utf-8"
        )
        (self.repository / "whichpath" / "generated.html").write_text(
            "<!-- generated: head -->\n", encoding="utf-8"
        )
        _git(self.repository, "add", "src", "whichpath")
        _git(self.repository, "commit", "-q", "-m", "feat: deliver the change")
        head = _git(self.repository, "rev-parse", "HEAD")
        _git(self.repository, "checkout", "-q", "main")
        return head

    def merge_by_hand(self, head: str) -> None:
        """Carry the head onto main, then regenerate the produced file."""
        _git(self.repository, "merge", "--no-ff", "-q", "-m", "merge the delivery", head)
        (self.repository / "whichpath" / "generated.html").write_text(
            "<!-- generated: merged -->\n", encoding="utf-8"
        )
        _git(self.repository, "add", "whichpath")
        _git(self.repository, "commit", "-q", "-m", "chore: regenerate the record")

    def drop_the_ordinary_change(self) -> None:
        """Put the ordinary file back, so the branch no longer carries its change."""
        (self.repository / "src" / "ordinary.py").write_text(
            ORDINARY_BASE, encoding="utf-8"
        )
        _git(self.repository, "add", "src")
        _git(self.repository, "commit", "-q", "-m", "revert: drop the delivered value")

    def run(self, head: str, *, regenerate_paths: list[str] | None = None) -> dict:
        run_id = "r-20261205T153518-delivered-work-carried"
        worktree = self.tmp_path / "worktrees" / "carried"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repository, "worktree", "add", "--detach", str(worktree), head)
        manifest = self.tmp_path / "manifests" / f"{run_id}.md"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("node: carried\nstatus: complete\n", encoding="utf-8")
        gate_log = self.tmp_path / "gate.log"
        gate_log.write_text("# command: true\nEXIT=0\n", encoding="utf-8")
        node = {
            "id": "carried",
            "plan": "",
            "section": "",
            "time_budget": "35m",
            "write_paths": [ORDINARY, GENERATED],
        }
        if regenerate_paths:
            node["regenerate_paths"] = list(regenerate_paths)
        _write_json(
            pointer_path(run_id),
            {
                "run_id": run_id,
                "project": PROJECT,
                "repo": str(self.repository),
                "worktree": str(worktree),
                "launch": "in-harness",
                "role": "implement",
                "member": "carried",
                "backend": "native",
                "created_at": "2026-12-05T15:35:18Z",
                "base_sha": self.base,
                "manifest_path": str(manifest),
                "node": node,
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


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    """The landing helper's repository, plus one ordinary and one produced file."""
    origin, repository = _write_origin_and_checkout(tmp_path)
    (repository / "src").mkdir()
    (repository / "whichpath").mkdir()
    (repository / "src" / "ordinary.py").write_text(ORDINARY_BASE, encoding="utf-8")
    (repository / "whichpath" / "generated.html").write_text(
        "<!-- generated: base -->\n", encoding="utf-8"
    )
    _git(repository, "add", "src", "whichpath")
    _git(repository, "commit", "-q", "-m", "test: seed the delivered inputs")
    _git(repository, "push", "-q", "origin", "main")
    return origin, repository


def _measure_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every landing measure the product asks for, and answer unmeasured."""
    asked: list[str] = []

    def measure(run_id, pointer=None):
        asked.append(str(run_id))
        return None

    monkeypatch.setattr(queue_landing, "measure_a_coordinator_landing", measure)
    return asked


def _merges_between(repository: Path, before: str) -> str:
    return _git(repository, "rev-list", "--merges", "--count", f"{before}..HEAD")


def _record(output: str) -> dict:
    """The per-run report a completion writes, from the command's own receipt."""
    receipt = json.loads(output)
    return json.loads(Path(receipt["record_path"]).read_text(encoding="utf-8"))


def test_a_declared_regenerated_path_lands_as_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The node declared the produced path, so the merge's rewrite is expected."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.delivered_head()
    fixture.merge_by_hand(head)
    run = fixture.run(head, regenerate_paths=[GENERATED])
    measure_asked = _measure_calls(monkeypatch)
    main_before = _git(fixture.repository, "rev-parse", "main")

    result = _complete_land(
        run, "--waive-unreviewed-promotion", "the arm measures the landing path"
    )

    assert result.exit_code == 0, result.output
    report = _record(result.output)
    assert report["ok"] is True and report["carried"] is True, report
    assert report["merged"] is False, report
    assert report["steps"]["land"] == {"ok": True, "carried": True}, report
    assert measure_asked == [], "a carried landing ran a measure"
    assert _merges_between(fixture.repository, main_before) == "0"
    assert not run["pointer"].exists()
    assert ORDINARY_HEAD in _git(fixture.repository, "show", f"main:{ORDINARY}")


def test_a_completion_named_regenerated_path_lands_as_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The node declared nothing, and the coordinator names the path instead."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.delivered_head()
    fixture.merge_by_hand(head)
    run = fixture.run(head)
    measure_asked = _measure_calls(monkeypatch)
    main_before = _git(fixture.repository, "rev-parse", "main")

    result = _complete_land(run, "--regenerated-path", GENERATED)

    assert result.exit_code == 0, result.output
    report = _record(result.output)
    assert report["ok"] is True and report["carried"] is True, report
    assert report["merged"] is False, report
    assert measure_asked == [], "a carried landing ran a measure"
    assert _merges_between(fixture.repository, main_before) == "0"
    assert not run["pointer"].exists()


def test_the_landing_pass_reads_a_declared_regenerated_path_as_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admission pass is what refuses a delivery the branch no longer carries."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.delivered_head()
    fixture.merge_by_hand(head)
    run = fixture.run(head, regenerate_paths=[GENERATED])
    pointer = json.loads(run["pointer"].read_text(encoding="utf-8"))

    status, detail = queue_landing._primary_carries_the_delivery(
        pointer, head, _git(fixture.repository, "rev-parse", "main")
    )

    assert status == "carried", detail


def test_an_ordinary_change_the_branch_no_longer_carries_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The survival check still refuses a change the primary branch dropped."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.delivered_head()
    fixture.merge_by_hand(head)
    fixture.drop_the_ordinary_change()
    run = fixture.run(head)
    measure_asked = _measure_calls(monkeypatch)
    main_before = _git(fixture.repository, "rev-parse", "main")

    result = _complete_land(run, "--regenerated-path", GENERATED)

    assert result.exit_code != 0, result.output
    assert "carries this run's head but not its change" in result.output
    assert ORDINARY in result.output
    assert measure_asked == []
    assert _git(fixture.repository, "rev-parse", "main") == main_before
    assert run["pointer"].exists()


def test_a_head_off_the_primary_branch_is_measured_and_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: a head the branch has not got takes the ordinary path."""
    fixture = _Fixture(tmp_path, monkeypatch)
    head = fixture.delivered_head()
    run = fixture.run(head)
    measure_asked = _measure_calls(monkeypatch)

    result = _complete_land(
        run, "--waive-unreviewed-promotion", "the arm measures the landing path"
    )

    assert result.exit_code == 0, result.output
    assert measure_asked == [run["run_id"]], "the landing did not ask for its measure"
    assert ORDINARY_HEAD in _git(fixture.repository, "show", f"main:{ORDINARY}")
    assert _git(fixture.repository, "rev-list", "--merges", "--count", "HEAD") != "0"