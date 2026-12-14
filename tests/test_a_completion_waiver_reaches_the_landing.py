"""A suite-delta waiver given with a completion is applied by the landing.

A coordinator completes a delivered run with ``--waive-suite-delta`` and
``--land`` when the run's suite pair cannot be produced or compared — both arms
abort before a summary, or the arms ran a command the project's arming cannot
express. The promotion records the reason and, when the delivery still owes a
review, refuses the landing and keeps the waiver on the run.

The autonomous landing pass later re-runs that same completion from the run's
own record. It composed the command without the waiver, so its second reading of
the suite delta refused on exactly the pair the coordinator had already accepted,
and the coordinator had to land the run by hand. The pass now carries the reason
the coordinator gave.

Three cases hold the behaviour: a waived run whose pair the waiver covers lands
through the pass and its committed row names the waiver; the same run completed
without a waiver is refused as it was; and a waived run whose held arms add a
failure is refused naming that failure, because a waiver of the arms never waives
a regression inside them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon.cli import main as cli_main
from reckon.crew import landing_measure, promotion_requests, queue_landing
from reckon.crew import review as review_module
from reckon.crew.node import CrewError
from reckon.crew.promotion_records import SUITE_DELTA_WAIVER_RULE
from reckon.crew.runs import _write_json, pointer_path
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import in_place_scheduler
from tests.helpers.review import with_positive_control

PROJECT = "waived-landing-fixture"
PLAN = "waived-landing-target"

#: The command the project armed: the population measure runs it and it reads.
ARMED_COMMAND = "python -m pytest -q tests/"
#: The command the run's gate declared, which names a tree it does not hold, so
#: the landing's own re-measurement of it collects nothing and cannot read it.
DECLARED_COMMAND = "python -m pytest -q tests/gpu_only/"
#: The command the run's recorded arms actually ran.
ARMS_RECORDED = "python -m pytest -q tests/other/"

#: Why the run's suite pair stands waived.
WAIVER_REASON = (
    "both arms ran the project's other partition command and the armed command "
    "cannot run these programs at all, so no arm can ever match the arming"
)


def _suite_observation(
    command: str,
    revision: str,
    failure_ids: list[str] | None = None,
    log_path: str = "",
) -> dict[str, object]:
    return {
        "revision": revision,
        "command": command,
        "exit_status": 1 if failure_ids else 0,
        "log_path": log_path or f"/durable/{revision}.log",
        "completed": True,
        "failure_count": len(failure_ids or ()),
        "failure_ids": list(failure_ids or ()),
    }


def _install_runner(
    monkeypatch: pytest.MonkeyPatch, *, unreadable_command: str = ""
) -> None:
    """Run the measurement's arms without executing a real suite.

    Every arm but the one naming ``unreadable_command`` reaches a pytest summary
    that counts nothing, which is all the landing's population measure reads. The
    named command's tree holds none of the files it names, so it ends having
    collected no test and the landing cannot read an arm from it. Git is passed
    through, because the base tree is built with it, and so are the scheduler
    verbs: the merged-head gate is submitted to the project's partition, and its
    transport runs that submission here so the gate's own log and receipt are
    the product's.
    """
    real_run = subprocess.run
    scheduler = in_place_scheduler()

    def run(argv, **kwargs):
        verb = Path(str(argv[0])).name
        if verb in {"sbatch", "squeue", "sacct", "scancel"}:
            return scheduler(argv, **kwargs)
        if verb == "git":
            return real_run(argv, **kwargs)
        if unreadable_command and unreadable_command in " ".join(argv):
            return subprocess.CompletedProcess(argv, 5, "no tests ran in 0.01s\n", "")
        return subprocess.CompletedProcess(argv, 0, "1 passed\n", "")

    monkeypatch.setattr(landing_measure, "_RUN", run)
    monkeypatch.setattr(landing_measure, "_SCHEDULER_RUN", run)


def _write_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_id: str,
    *,
    head_failure_ids: list[str] | None = None,
    arm_command: str = ARMS_RECORDED,
    declared_command: str = DECLARED_COMMAND,
    separate_arm_log: bool = False,
) -> dict[str, object]:
    """A live run whose arms ran ``arm_command``.

    By default the arms ran their own command, not the armed one, so the pair is
    an arm mismatch. Passing the armed command for both ``arm_command`` and
    ``declared_command`` builds a complete, matched pair instead.

    A matched pair that adds a failure must cite its own arm log: the promotion
    gate and the failing arm are then two records rather than one, so the gate
    stays the passing one the completion presents while the arm reports the
    failure it measured.
    """
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    repository = tmp_path / f"repo-{run_id}"
    repository.mkdir()
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    (repository / "reckon").mkdir()
    (repository / "reckon" / "example.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repository / "tests").mkdir()
    (repository / "tests" / "test_consumer.py").write_text(
        "import reckon.example\n\ndef test_integration():\n    assert True\n",
        encoding="utf-8",
    )
    (repository / "docs" / "state" / PROJECT).mkdir(parents=True)
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    _git(repository, "add", "reckon", "tests", "docs")
    _git(repository, "commit", "-q", "-m", "test: seed the module and its callers")
    base = _git(repository, "rev-parse", "HEAD")
    _git(repository, "remote", "add", "origin", str(origin))
    _git(repository, "push", "-q", "-u", "origin", "main")
    worktree = tmp_path / f"worktree-{run_id}"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    (worktree / "reckon" / "example.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(worktree, "add", "reckon/example.py")
    _git(worktree, "commit", "-q", "-m", "feat: change the module's value")
    head = _git(worktree, "rev-parse", "HEAD")
    gate_log = tmp_path / f"gate-{run_id}.log"
    gate_log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
    log_for_arms = gate_log
    if separate_arm_log:
        log_for_arms = tmp_path / f"arm-{run_id}.log"
        if head_failure_ids:
            log_for_arms.write_text(
                "".join(
                    f"FAILED {failure} - AssertionError\n"
                    for failure in head_failure_ids
                )
                + f"========================= {len(head_failure_ids)} failed in "
                "0.01s =========================\nEXIT=1\n",
                encoding="utf-8",
            )
        else:
            log_for_arms.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
    manifest = tmp_path / f"manifest-{run_id}.md"
    manifest.write_text(
        "\n".join(
            [
                "node: node-a",
                "status: complete",
                f"commits: {head}",
                f"tests: {ARMED_COMMAND}",
                f"test_logs: [{gate_log}]",
                "baseline_suite: " + json.dumps(_suite_observation(arm_command, base)),
                "after_suite: "
                + json.dumps(
                    _suite_observation(
                        arm_command, head, head_failure_ids, str(log_for_arms)
                    )
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repository),
            "worktree": str(worktree),
            "base_sha": base,
            "suite_command": ARMED_COMMAND,
            "gate_declaration": {
                "command": declared_command,
                "reason": "the node's programs only run where this tree is",
            },
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-11-18T00:00:00Z",
            "manifest_path": str(manifest),
            "commits": [head],
            "node": {
                "id": "node-a",
                "plan": PLAN,
                "section": "section-one",
                "time_budget": "20m",
                "write_paths": ["reckon/example.py"],
            },
        },
    )
    _install_runner(monkeypatch, unreadable_command=DECLARED_COMMAND)
    return {
        "run_id": run_id,
        "origin": origin,
        "repository": repository,
        "worktree": worktree,
        "base": base,
        "head": head,
        "gate_log": gate_log,
    }


def _store_review(run: dict[str, object]) -> None:
    emitted = with_positive_control(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    record = review_module.parse_review(emitted)
    record.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run["run_id"],
            "review_run_id": f"r-review-of-{run['run_id']}",
            "reviewed_base_sha": run["base"],
            "reviewed_head_sha": run["head"],
            "added_failure_count": 0,
            "added_failure_ids": [],
            "findings": [],
            "status": "parsed",
        }
    )
    review_module.store_review(record)


def _complete(run: dict[str, object], *extra: str):
    """The coordinator's own completion, presenting the delivered commit."""
    return CliRunner().invoke(
        cli_main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            str(run["run_id"]),
            "--gate",
            "passed",
            "--commit",
            str(run["head"]),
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
            *extra,
        ],
    )


def _land_by_the_pass(run_id: str) -> dict:
    """Land the run exactly as the autonomous pass does.

    The pass writes a promotion request whose options are the completion it
    composed, and the fleet service executes that request. Reading the request
    from the run and executing it is that same path without the promotion
    service.
    """
    ok, detail = queue_landing._land(run_id)
    assert ok, detail
    request = promotion_requests.read_promotion(run_id)
    assert request["kind"] == "command", request
    return promotion_requests._execute(request)


def _on_primary(repository: Path, head: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repository), "merge-base", "--is-ancestor", head, "main"],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _row(repository: Path, run_id: str) -> dict:
    path = repository / "docs" / "state" / PROJECT / "runs" / f"{run_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_a_waived_completion_lands_through_the_pass_and_names_its_waiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason given at completion is the reason the landing applies."""
    run = _write_run(tmp_path, monkeypatch, "r-20261118T000100000000-node-a")

    # The coordinator's completion records the waiver and is refused for the
    # review the delivery still owes.
    first = _complete(run, "--waive-suite-delta", WAIVER_REASON)
    assert first.exit_code == 1, first.output
    pointer = json.loads(pointer_path(str(run["run_id"])).read_text())
    assert pointer["suite_delta_waiver"]["reason"] == WAIVER_REASON

    _store_review(run)
    landed = _land_by_the_pass(str(run["run_id"]))

    assert landed["ok"] is True, landed
    assert _on_primary(run["repository"], str(run["head"]))
    row = _row(run["repository"], str(run["run_id"]))
    assert row["suite_delta"]["status"] == "waived"
    assert row["suite_delta"]["waiver_reason"] == WAIVER_REASON
    assert row["suite_delta"]["waived_arms"]["reason"] == WAIVER_REASON


def test_the_same_delivery_without_a_waiver_is_refused_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No waiver recorded, no waiver invented: the pass refuses the pair."""
    run = _write_run(tmp_path, monkeypatch, "r-20261118T000200000000-node-a")

    first = _complete(run)
    assert first.exit_code == 1, first.output
    assert "suite_delta_waiver" not in json.loads(
        pointer_path(str(run["run_id"])).read_text()
    )

    _store_review(run)
    with pytest.raises(CrewError) as refused:
        _land_by_the_pass(str(run["run_id"]))

    detail = str(refused.value)
    assert "suite-delta-refused" in detail
    assert "baseline_suite.command_matches_suite_command" in detail
    assert not _on_primary(run["repository"], str(run["head"]))


def test_a_waiver_never_covers_a_failure_the_held_arms_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carried waiver is the same waiver: a regression is still refused."""
    added = "tests/test_one.py::test_new"
    run = _write_run(
        tmp_path,
        monkeypatch,
        "r-20261118T000300000000-node-a",
        head_failure_ids=[added],
    )

    first = _complete(run, "--waive-suite-delta", WAIVER_REASON)
    assert first.exit_code == 1, first.output

    _store_review(run)
    with pytest.raises(CrewError) as refused:
        _land_by_the_pass(str(run["run_id"]))

    assert added in str(refused.value)
    assert not _on_primary(run["repository"], str(run["head"]))


def _scratch(tmp_path: Path, name: str) -> Path:
    """A fresh directory for one run, so several runs share one tmp_path."""
    directory = tmp_path / name
    directory.mkdir()
    return directory


def _one_line(text: str) -> str:
    """Fold help-text wrapping to single spaces before matching a rule."""
    return " ".join(text.split())


def test_the_help_and_the_refusal_state_one_waiver_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flag's help, the refusal and the behaviour all state one rule.

    The two cases the rule distinguishes both promote: a complete, matched pair
    that adds a failure is waived by the reason the coordinator gives, and a
    waiver given for arms that ran a different command records those arms as
    unmeasured.
    """
    helped = CliRunner().invoke(cli_main, ["crew", "complete", "--help"])
    assert helped.exit_code == 0, helped.output
    assert _one_line(SUITE_DELTA_WAIVER_RULE) in _one_line(helped.output)

    # The refusal a mismatched pair with no waiver reaches names the same rule.
    unmatched = _write_run(_scratch(tmp_path, "unmatched"), monkeypatch, "r-n1")
    _store_review(unmatched)
    with pytest.raises(CrewError) as refused:
        _land_by_the_pass(str(unmatched["run_id"]))
    assert _one_line(SUITE_DELTA_WAIVER_RULE) in _one_line(str(refused.value))

    # A complete, matched pair that adds a failure is waived and lands.
    added = "tests/test_one.py::test_new"
    matched = _write_run(
        _scratch(tmp_path, "matched"),
        monkeypatch,
        "r-n2",
        head_failure_ids=[added],
        arm_command=ARMED_COMMAND,
        declared_command=ARMED_COMMAND,
        separate_arm_log=True,
    )
    _store_review(matched)
    landed = _complete(matched, "--waive-suite-delta", WAIVER_REASON)
    assert landed.exit_code == 0, landed.output
    row = _row(matched["repository"], str(matched["run_id"]))
    assert row["suite_delta"]["status"] == "waived"
    assert row["suite_delta"]["added_failure_ids"] == [added]
    assert row["suite_delta"]["waiver_covered_fields"] == []
    assert _on_primary(matched["repository"], str(matched["head"]))

    # Arms that ran only a different command are waived as unmeasured and land.
    differing = _write_run(_scratch(tmp_path, "differing"), monkeypatch, "r-n3")
    _store_review(differing)
    landed = _complete(differing, "--waive-suite-delta", WAIVER_REASON)
    assert landed.exit_code == 0, landed.output
    row = _row(differing["repository"], str(differing["run_id"]))
    assert row["suite_delta"]["status"] == "waived"
    assert row["suite_delta"]["added_failure_ids"] == []
    assert row["suite_delta"]["waiver_covered_fields"]
    assert _on_primary(differing["repository"], str(differing["head"]))
