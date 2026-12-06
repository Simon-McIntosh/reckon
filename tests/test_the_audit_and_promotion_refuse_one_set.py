"""The write-time audit and promotion refuse one set of paths by one rule.

A run may change any file in its own repository, and the merge reconciles the
edit. Two classes of path still need a declaration because git cannot combine
them: an artifact a project declares exclusive (a plan document, a figure topic
directory, generated or cumulative state), and a location outside the run's own
repository.

Both surfaces must refuse exactly those two classes, and each refusal must name
the path and its kind. This file drives the same path through the write-time
audit's own verdict and through promotion's own verdict, so the two cannot drift
into refusing different sets. The audit case is asserted through
:func:`_orientation_substance`, the function that produces the audit's findings,
never through the classifying helper, so dropping a kind from the audit leaves
this file red.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon.crew.dispatch_sessions import _orientation_substance
from reckon.crew.node import CrewError
from reckon.crew.promotion_checks import _landing_scope_products

DECLARED = "reckon/crew/delivered_module.py"
PLAN_DOCUMENT = "docs/plans/another-plan.html"
FIGURE = "docs/figures/delivered/topic/plot.svg"
ORDINARY = "reckon/crew/ordinary.py"
OUTSIDE = "/elsewhere/another-repository/module.py"
OUTSIDE_KIND = "a path outside the run's repository"


def _git(tree: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *arguments],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def _commit(tree: Path, relative: str, text: str = "delivered\n") -> str:
    target = tree / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(tree, "add", "--", relative)
    _git(tree, "commit", "-q", "-m", "feat: deliver")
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
        "run_id": "r-one-set",
        "phase": "working",
        "project": "fixture",
        "repo": str(tree),
        "worktree": str(tree),
        "base_sha": base,
        "node": {"id": "one-set", "role": "implement", "write_paths": [DECLARED]},
    }


def _audit(record: dict, commits: list[str]) -> list[str]:
    """The write-time audit's own findings for a run's committed paths."""
    return _orientation_substance(record, {"commits": commits})


def _promotion(record: dict, commits: list[str]) -> dict:
    """Promotion's own scope verdict for a run's cited commits."""
    return _landing_scope_products(
        record["run_id"],
        record,
        shadow=False,
        node=record["node"],
        commits=commits,
        accepted_paths=None,
    )


def _force_committed_paths(monkeypatch: pytest.MonkeyPatch, *paths: str) -> None:
    """Present ``paths`` as the run's committed change to both surfaces.

    A git commit cannot contain a location outside its repository, and the rule
    is a property of a path rather than of the git object graph, so the run's
    committed paths are read back from this stand-in for the same measurement
    both surfaces take.
    """
    from reckon.crew import promotion_checks, promotion_evidence

    measured = SimpleNamespace(paths=tuple(paths), changed_lines={"available": True})
    monkeypatch.setattr(
        promotion_evidence, "_committed_scope", lambda **kwargs: measured
    )
    monkeypatch.setattr(promotion_checks, "_committed_scope", lambda **kwargs: measured)


def test_a_path_outside_the_repository_is_refused_by_both_naming_the_kind(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _git(repository, "rev-list", "-n", "1", "HEAD")
    record = _record(repository, base)
    _commit(repository, ORDINARY)
    _force_committed_paths(monkeypatch, OUTSIDE)

    findings = _audit(record, [])
    assert any(OUTSIDE in item for item in findings), findings
    assert OUTSIDE_KIND in "\n".join(findings)

    # The outside path cannot survive the head diff, so the cited measurement is
    # the stand-in above rather than a real commit that changed it.
    del record["base_sha"]
    with pytest.raises(CrewError) as error:
        _promotion(record, [base])
    assert OUTSIDE in str(error.value)
    assert OUTSIDE_KIND in str(error.value)


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (PLAN_DOCUMENT, "a plan document"),
        (FIGURE, "a figure topic directory"),
    ],
)
def test_an_exclusive_path_is_refused_by_both_naming_the_kind(
    repository: Path, path: str, kind: str
) -> None:
    base = _git(repository, "rev-list", "-n", "1", "HEAD")
    record = _record(repository, base)
    head = _commit(repository, path)

    findings = _audit(record, [head])
    assert any(path in item for item in findings), findings
    assert kind in "\n".join(findings)

    with pytest.raises(CrewError) as error:
        _promotion(record, [head])
    assert path in str(error.value)
    assert kind in str(error.value)


def test_ordinary_paths_in_the_repository_are_refused_by_neither(
    repository: Path,
) -> None:
    base = _git(repository, "rev-list", "-n", "1", "HEAD")
    record = _record(repository, base)
    first = _commit(repository, ORDINARY)
    second = _commit(repository, "tests/test_ordinary.py", "def test_it():\n    pass\n")

    assert _audit(record, [first, second]) == []
    assert _promotion(record, [first, second])["scope_acceptances"] == []
