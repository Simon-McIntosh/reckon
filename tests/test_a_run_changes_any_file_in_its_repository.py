"""A run is never blocked for changing a file in its own repository.

A run works in its own detached worktree, so its commits meet every other run's
at the merge, which the lander measures and lands. The fence leaves the whole
worktree writable and seals only the classes git cannot reconcile, so the paths a
dispatch named are what a review compares the diff against, not a boundary. A run
that delivers a source module or a test beside the module it declared is
therefore not blocked, whatever it declared.

Two kinds of path still need a declaration, because git cannot combine them: a
path the repository declares exclusive (a plan document, a cumulative evidence
record, a figure topic directory, generated or empty state), and a path outside
the run's own repository. Either one refuses the run, and the refusal names the
kind.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew.dispatch_sessions import (
    _apply_orientation_check,
    _orientation_substance,
)

DECLARED = "reckon/crew/delivered_module.py"
PLAN_DOCUMENT = "docs/plans/another-plan.html"
FIGURE = "docs/figures/delivered/topic/plot.svg"


def _git(tree: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(tree), *arguments],
        check=True,
        text=True,
        capture_output=True,
    )
    return result.stdout.strip()


def _commit(tree: Path, relative: str, text: str = "delivered\n") -> str:
    target = tree / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(tree, "add", "--", relative)
    _git(tree, "commit", "-m", "feat: deliver")
    return _git(tree, "rev-parse", "HEAD")


@pytest.fixture()
def repository(tmp_path: Path) -> Path:
    tree = tmp_path / "repository"
    tree.mkdir()
    _git(tree, "init", "-q", "-b", "main")
    _git(tree, "config", "user.email", "worker@example.invalid")
    _git(tree, "config", "user.name", "Worker")
    target = tree / DECLARED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("value = 1\n", encoding="utf-8")
    _git(tree, "add", "--", DECLARED)
    _git(tree, "commit", "-q", "-m", "chore: seed the declared module")
    return tree


def _record(tree: Path, base: str) -> dict:
    return {
        "run_id": "r-any-file",
        "phase": "working",
        "project": "fixture",
        "repo": str(tree),
        "worktree": str(tree),
        "base_sha": base,
        "node": {"id": "any-file", "role": "implement", "write_paths": [DECLARED]},
    }


def _findings(record: dict, commits: list[str]) -> list[str]:
    return _orientation_substance(record, {"commits": commits})


def test_an_undeclared_source_and_test_change_is_not_blocked(
    repository: Path,
) -> None:
    """One module declared; three other source and test files committed."""
    base = _git(repository, "rev-parse", "HEAD")
    record = _record(repository, base)

    _commit(repository, "reckon/crew/one_other_module.py", "one = 1\n")
    _commit(repository, "reckon/crew/two_other_module.py", "two = 2\n")
    head = _commit(
        repository, "tests/test_other_module.py", "def test_it():\n    assert True\n"
    )

    findings = _findings(record, [head])

    assert findings == []


def test_the_write_time_audit_leaves_a_mergeable_delivery_alone(
    repository: Path,
) -> None:
    """Through the pointer repair, a complete run stays complete."""
    base = _git(repository, "rev-parse", "HEAD")
    record = _record(repository, base)
    manifest = repository.parent / "manifest.md"
    head = _commit(repository, "reckon/crew/other.py", "other = 2\n")

    fields = {
        "orientation_worktree": record["worktree"],
        "orientation_base_sha": record["base_sha"],
        "orientation_write_paths": record["node"]["write_paths"],
        "status": "complete",
        "commits": [head],
    }
    manifest.write_text(
        "".join(
            f"{key}: {json.dumps(value) if isinstance(value, list) else value}\n"
            for key, value in fields.items()
        ),
        encoding="utf-8",
    )
    _apply_orientation_check(record, manifest)

    assert record["orientation_check"]["matched"] is True, record["orientation_check"]
    assert record["phase"] == "working", record


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (PLAN_DOCUMENT, "a plan document"),
        (FIGURE, "a figure topic directory"),
    ],
)
def test_an_undeclared_exclusive_artifact_is_blocked_naming_the_kind(
    repository: Path, path: str, kind: str
) -> None:
    base = _git(repository, "rev-parse", "HEAD")
    record = _record(repository, base)
    head = _commit(repository, path, "<p>delivered</p>\n")

    findings = _findings(record, [head])

    assert findings, "an undeclared exclusive artifact must refuse the run"
    blocking = [item for item in findings if path in item]
    assert blocking, findings
    assert kind in "\n".join(blocking)


def test_promotion_requires_acceptance_for_a_path_outside_the_repository(
    repository: Path,
) -> None:
    """Promotion's acceptance filter reads the same two classes as the audit."""
    from reckon.crew.promotion_scope import _changed_artifacts_needing_acceptance

    record = _record(repository, "0" * 40)

    assert _changed_artifacts_needing_acceptance(
        [PLAN_DOCUMENT, "reckon/crew/other.py"], record=record, tree=repository
    ) == (PLAN_DOCUMENT,)
    assert _changed_artifacts_needing_acceptance(
        ["/elsewhere/another-repository/module.py"], record=record, tree=repository
    ) == ("/elsewhere/another-repository/module.py",)


@pytest.mark.parametrize(
    "path",
    ["/elsewhere/another-repository/module.py", "../escaped.py"],
)
def test_the_audit_refuses_a_committed_path_outside_the_repository(
    repository: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The audit itself must refuse the path, not only the helper it delegates to."""
    from types import SimpleNamespace

    from reckon.crew import promotion_evidence

    base = _git(repository, "rev-parse", "HEAD")
    record = _record(repository, base)
    _commit(repository, "reckon/crew/mergeable.py", "ok = 1\n")
    monkeypatch.setattr(
        promotion_evidence,
        "_committed_scope",
        lambda **kwargs: SimpleNamespace(
            paths=(path, "reckon/crew/mergeable.py"),
            changed_lines={"available": True},
        ),
    )

    findings = _findings(record, [])

    blocking = [item for item in findings if path in item]
    assert blocking, findings
    assert "a path outside the run's repository" in "\n".join(blocking)
