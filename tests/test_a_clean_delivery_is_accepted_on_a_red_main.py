"""A delivery that adds no failure is accepted while the primary branch carries failures.

Automatic acceptance reads a run's recorded gate from its ``after_suite`` arm
before any log under ``test_logs``. While the tests that import a change carry
failures already present at base, every head arm exits non-zero, so a run that
added nothing is refused as having recorded no passing gate. The run's own gate
log — the one its gate command wrote, listed under ``test_logs`` — is the
passing run of that gate, and acceptance takes it once the head arm adds no
failure to its base arm.

This module drives acceptance and promotion against one temporary repository:

* a delivered run whose suite arms both exit 1 on the same pre-existing
  failures, and whose own gate log exits 0, is accepted on that gate, and the
  gate acceptance reads is named;
* a suite pair whose two arms ran one command, the head naming one extra test
  file the base cannot hold, is judged on its failure ids and accepted without
  a waiver.
* a head arm that adds a failure is refused naming it, through acceptance's
  own fallback rather than through the promotion delta;
* acceptance and promotion resolve a manifest's gate log through one reader:
  the same log when the run's own gate is listed first, last, beside a run's
  negative control, or is the head arm's own log, and the negative control is
  never a candidate;
* acceptance and promotion judge a suite pair's command alike: a head arm
  naming only a test file the base cannot hold is one suite, and a head arm
  adding a word that names no test file is not;
* a run with no passing gate log beside its arms is refused as before.

The negative control runs the first case at the base revision, where acceptance
refuses with "the run records no passing gate to re-run at the merged head".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import crew, ledger
from reckon.crew import (
    promotion_checks,
    promotion_records,
    recovery_review_acceptance,
    runs,
)
from reckon.crew import review as review_module
from reckon.crew.node import CrewError
from reckon.crew.runs import pointer_path
from tests.helpers.git import git as _git
from tests.test_review_acceptance_promotes import (
    PLAN,
    PROJECT,
    RUN_ID,
    _land_run_commit,
    _store_review,
)
from tests.test_review_acceptance_promotes import (
    repository as _shared_repository_fixture,  # noqa: F401
)

GATE = "sh gate.sh"
SUITE = "python -m pytest -q tests/test_arm_population.py"
PREEXISTING = "tests/test_arm_population.py::test_red"
ADDED = "tests/test_arm_population.py::test_new_failure"


@pytest.fixture()
def repository(_shared_repository_fixture: Path) -> Path:  # noqa: F811
    """The same checkout the promotion tests read, under the name they use.

    The setup is shared rather than copied: acceptance here is driven against a
    repository whose gate, mount and remote are the ones the promotion suite
    already asserts, so a change to that setup reaches both suites.
    """
    return _shared_repository_fixture


def _write_manifest(
    tmp_path: Path,
    *,
    head: str,
    baseline: dict[str, object],
    after: dict[str, object],
    gate_log: Path | None,
    other_logs: list[Path] | None = None,
    gate_last: bool = False,
    negative_control_log: Path | None = None,
) -> Path:
    manifest = tmp_path / "manifests" / f"{RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "node: clean-delivery",
        "status: complete",
        f"commits: [{head}]",
        "changed_paths: candidate.txt",
        f"tests: {GATE}",
    ]
    if negative_control_log is not None:
        lines.append(f"negative_control_log: {negative_control_log}")
    lines.append("test_logs:")
    logs = ([gate_log] if gate_log is not None else []) + list(other_logs or [])
    if gate_last:
        logs = list(other_logs or []) + ([gate_log] if gate_log is not None else [])
    lines.extend(f"  - {log}" for log in logs)
    lines.append(f"baseline_suite: {json.dumps(baseline)}")
    lines.append(f"after_suite: {json.dumps(after)}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def _pointer(
    repository: Path,
    *,
    base: str,
    head: str,
    manifest: Path,
    worktree: str,
) -> None:
    runs._write_json(
        pointer_path(RUN_ID),
        {
            "run_id": RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": worktree,
            "base_sha": base,
            "launch": "in-harness",
            "role": "implement",
            "backend": "native",
            "created_at": "2026-01-01T00:00:00Z",
            "manifest_path": str(manifest),
            "suite_command": SUITE,
            "node": {
                "id": "clean-delivery",
                "plan": PLAN,
                "section": "s2",
                "time_budget": "25m",
                "role": "implement",
                "write_paths": ["candidate.txt"],
            },
        },
    )


def _red_log(tmp_path: Path) -> Path:
    log = tmp_path / "suite.log"
    log.write_text("FAILED tests/test_arm_population.py::test_red\nEXIT=1\n")
    return log


def _gate_log(tmp_path: Path) -> Path:
    log = tmp_path / "gate.log"
    log.write_text("gate ran\nEXIT=0\n")
    return log


def _arm(
    revision: str,
    failure_ids: list[str],
    *,
    command: str = SUITE,
    log_path: Path | None = None,
    exit_status: int = 1,
) -> dict[str, object]:
    return {
        "revision": revision,
        "command": command,
        "exit_status": exit_status,
        "completed": True,
        "failure_count": len(failure_ids),
        "failure_ids": failure_ids,
        "log_path": str(log_path) if log_path else None,
    }


def test_red_arms_accept_on_the_runs_own_passing_gate(
    repository: Path, tmp_path: Path
) -> None:
    """The suite pair is red on inherited failures; the run's gate itself passed."""
    base = _git(repository, "rev-parse", "HEAD")
    head = _land_run_commit(repository)
    gate = _gate_log(tmp_path)
    red = _red_log(tmp_path)
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [PREEXISTING], log_path=red),
        after=_arm(head, [PREEXISTING], log_path=red),
        gate_log=gate,
    )
    _pointer(
        repository, base=base, head=head, manifest=manifest, worktree=str(repository)
    )
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    report = recovery_review_acceptance.accept_clean_review(runs.read_pointer(RUN_ID))

    assert report is not None and report["accepted"] is True, report
    assert not pointer_path(RUN_ID).exists()
    [row] = ledger.runs(PROJECT, root=repository)
    assert row["promoted_by"] == "review-acceptance"
    # The ledger row names the gate the run was accepted on: its own passing
    # log, not the red suite arms' log.
    accepted_log = str(row["gate_check"]["log_path"])
    assert accepted_log.endswith("/gate.log"), accepted_log
    assert Path(accepted_log).read_text().rstrip().endswith("EXIT=0")
    assert row["gate_check"]["exit_status"] == 0


def test_red_arms_that_add_a_failure_are_not_accepted_on_a_gate_log(
    repository: Path, tmp_path: Path
) -> None:
    """A passing log beside the arms never excuses a failure the head added."""
    base = _git(repository, "rev-parse", "HEAD")
    head = _land_run_commit(repository)
    gate = _gate_log(tmp_path)
    red = _red_log(tmp_path)
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [PREEXISTING], log_path=red),
        after=_arm(head, [PREEXISTING, ADDED], log_path=red),
        gate_log=gate,
    )
    _pointer(
        repository, base=base, head=head, manifest=manifest, worktree=str(repository)
    )
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    gate_check, _commits = recovery_review_acceptance._recorded_gate_passed(
        runs.read_pointer(RUN_ID)
    )
    assert gate_check is None

    report = recovery_review_acceptance.accept_clean_review(runs.read_pointer(RUN_ID))

    assert report is not None and report["accepted"] is False, report
    assert "no passing gate to re-run" in report["reason"]
    assert pointer_path(RUN_ID).is_file()
    assert ledger.runs(PROJECT, root=repository) == []


def _write_pair(repository: Path, tmp_path: Path, *, test_body: str) -> tuple[str, str]:
    base = _git(repository, "rev-parse", "HEAD")
    (repository / "tests").mkdir(exist_ok=True)
    (repository / "tests" / "test_new.py").write_text(test_body, encoding="utf-8")
    _git(repository, "add", "tests/test_new.py")
    _git(repository, "commit", "-q", "-m", "test: add a head-only test")
    _git(repository, "push", "-q", "origin", "main")
    return base, _git(repository, "rev-parse", "HEAD")


def test_a_pair_differing_only_by_unheld_tests_is_judged_on_failure_ids(
    repository: Path, tmp_path: Path
) -> None:
    """The head arm names a test file the base cannot hold; both arms agree."""
    base, head = _write_pair(
        repository, tmp_path, test_body="def test_new():\n    pass\n"
    )
    gate = _gate_log(tmp_path)
    base_log = tmp_path / "base-arm.log"
    base_log.write_text("2 passed\nEXIT=0\n")
    head_log = tmp_path / "head-arm.log"
    head_log.write_text("3 passed\nEXIT=0\n")
    head_command = f"{SUITE} tests/test_new.py"
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [], command=SUITE, exit_status=0, log_path=base_log),
        after=_arm(head, [], command=head_command, exit_status=0, log_path=head_log),
        gate_log=gate,
    )
    # No worktree: the landing cannot re-measure the pair, so the run stands or
    # falls on the arms it recorded.
    _pointer(repository, base=base, head=head, manifest=manifest, worktree="")
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    crew.complete(RUN_ID, gate="passed", commits=[head], root=repository)

    [row] = ledger.runs(PROJECT, root=repository)
    delta = row["suite_delta"]
    assert delta["status"] == "clean", delta
    assert delta["added_failure_ids"] == [], delta
    assert delta.get("waiver_reason") is None, delta


def test_an_added_failure_is_refused_naming_it(
    repository: Path, tmp_path: Path
) -> None:
    """The pair agrees on its command, but the head arm adds a failure."""
    base, head = _write_pair(
        repository, tmp_path, test_body="def test_new():\n    assert False\n"
    )
    gate = _gate_log(tmp_path)
    base_log = tmp_path / "base-arm.log"
    base_log.write_text("2 passed\nEXIT=0\n")
    head_log = tmp_path / "head-arm.log"
    head_log.write_text("1 failed, 2 passed\nEXIT=1\n")
    head_command = f"{SUITE} tests/test_new.py"
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [], command=SUITE, exit_status=0, log_path=base_log),
        after=_arm(
            head,
            [PREEXISTING, ADDED],
            command=head_command,
            exit_status=1,
            log_path=head_log,
        ),
        gate_log=gate,
    )
    _pointer(repository, base=base, head=head, manifest=manifest, worktree="")
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    with pytest.raises(CrewError) as refusal:
        crew.complete(RUN_ID, gate="passed", commits=[head], root=repository)

    assert ADDED in str(refusal.value), str(refusal.value)
    assert ledger.runs(PROJECT, root=repository) == []


def test_a_run_with_no_passing_gate_log_is_refused(
    repository: Path, tmp_path: Path
) -> None:
    """Red arms and no passing gate beside them are refused as before."""
    base = _git(repository, "rev-parse", "HEAD")
    head = _land_run_commit(repository)
    red = _red_log(tmp_path)
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [PREEXISTING], log_path=red),
        after=_arm(head, [PREEXISTING], log_path=red),
        gate_log=None,
    )
    _pointer(
        repository, base=base, head=head, manifest=manifest, worktree=str(repository)
    )
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )

    gate_check, _commits = recovery_review_acceptance._recorded_gate_passed(
        runs.read_pointer(RUN_ID)
    )
    assert gate_check is None

    report = recovery_review_acceptance.accept_clean_review(runs.read_pointer(RUN_ID))

    assert report is not None and report["accepted"] is False, report
    assert "no passing gate to re-run" in report["reason"]


def _promotion_gate_check(record: dict[str, object]) -> dict[str, object]:
    """The gate check a promotion fills from the run's manifest, through its reader."""
    gate_check, _commits = promotion_records._default_gate_evidence_from_manifest(
        record, verdict="passed", gate_check=None, commits=()
    )
    return gate_check


def _shape_logs(tmp_path: Path, shape: str) -> tuple[dict[str, object], Path, Path]:
    """The manifest arguments that place the run's gate log as ``shape`` names.

    Returns the writer's keyword arguments, the run's own gate log and the other
    log the shape places beside it. The other log failed, so a path that reads it
    as the gate reports a non-zero status rather than agreeing by accident.
    """
    gate = _gate_log(tmp_path)
    other = tmp_path / "other.log"
    other.write_text("FAILED tests/test_arm_population.py::test_red\nEXIT=1\n")
    arguments: dict[str, object] = {"gate_log": gate}
    if shape == "gate_first":
        arguments["other_logs"] = [other]
    elif shape == "gate_last":
        arguments["other_logs"] = [other]
        arguments["gate_last"] = True
    elif shape == "negative_control":
        arguments["other_logs"] = [other]
        arguments["negative_control_log"] = other
    elif shape != "gate_is_head_arm_log":
        raise AssertionError(f"unknown gate-log shape {shape!r}")
    return arguments, gate, other


@pytest.mark.parametrize(
    ("shape", "acceptance_expects"),
    [
        ("gate_first", "gate"),
        ("gate_last", "gate"),
        ("negative_control", "gate"),
        ("gate_is_head_arm_log", "gate"),
    ],
)
def test_both_paths_resolve_the_manifests_gate_log(
    repository: Path, tmp_path: Path, shape: str, acceptance_expects: str
) -> None:
    """Acceptance and promotion resolve a manifest's gate log through one reader."""
    base = _git(repository, "rev-parse", "HEAD")
    head = _land_run_commit(repository)
    arguments, gate, other = _shape_logs(tmp_path, shape)
    if shape == "gate_is_head_arm_log":
        # The run's own gate log is also its head arm's log, so that arm passed
        # and no fallback is needed: both paths read the arm's own evidence.
        after = _arm(head, [PREEXISTING], log_path=gate)
    else:
        after = _arm(head, [PREEXISTING])
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [PREEXISTING]),
        after=after,
        **arguments,  # type: ignore[arg-type]
    )
    _pointer(
        repository, base=base, head=head, manifest=manifest, worktree=str(repository)
    )
    _store_review(
        dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20), base=base, head=head
    )
    pointer = runs.read_pointer(RUN_ID)

    accepted_gate, _commits = recovery_review_acceptance._recorded_gate_passed(pointer)
    assert accepted_gate is not None, "acceptance read no gate beside the red arms"
    assert Path(str(accepted_gate["log_path"])).name == f"{acceptance_expects}.log"

    promoted_gate = _promotion_gate_check(pointer)
    assert Path(str(promoted_gate.get("log_path"))).name == "gate.log"
    # One manifest has one gate log whichever path reads it: a run whose gate
    # log sits behind a failing log still promotes on the log that passed, so
    # the two paths name the same evidence for one delivery.
    assert (
        Path(str(promoted_gate["log_path"])).resolve()
        == Path(str(accepted_gate["log_path"])).resolve()
    )

    # Both paths read one candidate list. The negative control is never on it —
    # a deliberately failing log refuses every sound run it is read as the gate
    # of — and the run's own gate log always is.
    candidates = promotion_records._manifest_gate_log_candidates(
        promotion_checks._fresh_manifest(pointer) or {},
        manifest_path=str(pointer["manifest_path"]),
    )
    if shape == "negative_control":
        assert other.resolve() not in {path.resolve() for path in candidates}
    assert gate.resolve() in {path.resolve() for path in candidates}


def _pair_pointer(
    repository: Path,
    tmp_path: Path,
    *,
    head_command: str,
    test_body: str,
) -> tuple[dict[str, object], str, dict[str, object], dict[str, object]]:
    """A delivered run whose arms name different test selections of one suite."""
    base, head = _write_pair(repository, tmp_path, test_body=test_body)
    gate = _gate_log(tmp_path)
    red = _red_log(tmp_path)
    manifest = _write_manifest(
        tmp_path,
        head=head,
        baseline=_arm(base, [PREEXISTING], log_path=red),
        after=_arm(head, [PREEXISTING], command=head_command, log_path=red),
        gate_log=gate,
    )
    _pointer(
        repository, base=base, head=head, manifest=manifest, worktree=str(repository)
    )
    pointer = runs.read_pointer(RUN_ID)
    baseline = {"command": SUITE}
    after = {"command": head_command}
    return pointer, head, baseline, after


def test_a_pair_differing_only_by_unheld_tests_is_a_match_on_both_paths(
    repository: Path, tmp_path: Path
) -> None:
    """The head names one test file the base cannot hold; both paths match."""
    pointer, head, baseline, after = _pair_pointer(
        repository,
        tmp_path,
        head_command=f"{SUITE} tests/test_new.py",
        test_body="def test_new():\n    pass\n",
    )

    assert promotion_records._pair_differs_only_by_unheld_tests(
        pointer, baseline, after, head=head
    )
    assert promotion_records._pair_commands_match(pointer, baseline, after, head=head)
    assert (
        recovery_review_acceptance._gate_beside_red_suite_arms(
            pointer, {"command": GATE}
        )
        is not None
    )


def test_a_pair_differing_by_a_non_test_word_is_no_match_on_both_paths(
    repository: Path, tmp_path: Path
) -> None:
    """The head adds a word naming no test file, so the pair is a different suite."""
    pointer, head, baseline, after = _pair_pointer(
        repository,
        tmp_path,
        head_command=f"{SUITE} --maxfail=5",
        test_body="def test_new():\n    pass\n",
    )

    assert not promotion_records._pair_differs_only_by_unheld_tests(
        pointer, baseline, after, head=head
    )
    assert not promotion_records._pair_commands_match(
        pointer, baseline, after, head=head
    )
    assert (
        recovery_review_acceptance._gate_beside_red_suite_arms(
            pointer, {"command": GATE}
        )
        is None
    )
