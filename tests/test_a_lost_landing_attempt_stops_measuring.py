"""A landing that has already lost its attempt stops measuring, and its advice runs.

A landing measures a delivery in arms: a suite pair and an importer pair, then
single-test arms. Each arm is a scheduler job, so submitting one that no reader
will accept spends a node for nothing. The cases below pin four pieces of that:

* a measurement whose first arm times out submits no second arm, and its
  refusal names the arm that ended the attempt rather than a later one;
* a storage refusal read from an arm's own tree extraction is judged the node's,
  and the measure is taken again with that node excluded;
* the armed observations the landing takes when a run recorded no usable pair
  surface that storage refusal in the environmental form the landing pass
  retries, rather than as a field the run omitted;
* the completion command a promotion-failed obligation advises carries the
  ``--outcome`` a non-passing gate requires, so pasting it is not refused for a
  missing option.

Each case is sensitive to its branch: removing the early stop submits the
second arm, removing the storage judgement drops the exclusion, removing the
environmental reading returns an un-environmental refusal, and removing the
outcome leaves a command the gate refuses.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reckon import ledger
from reckon.crew import landing_measure, promotion_records, queue_landing
from reckon.crew.node import CrewError
from reckon.crew.promotion_checks import _resolve_promotion_outcome

COMMAND = "python -m pytest -q tests"
SUBJECT = "tests/test_subject.py"
FIGURE = "docs/figures/figure.png"

JOB = "1319168"
NODE = "98dci4-clu-3142"
GREEN = "1 passed in 0.10s\nEXIT=0\n"
TEN_MINUTES = "00:10:00"

TIME_LIMIT_CANCEL = "\n".join(
    [
        "# revision: " + "b" * 40,
        "# host: " + NODE,
        "# tree: /tmp/landing/tree",
        "# command: env python -m pytest tests/test_subject.py",
        "........................................ 56%",
        "slurmstepd: error: *** JOB "
        + JOB
        + " ON "
        + NODE
        + " CANCELLED AT 2026-11-22T20:09:12 DUE TO TIME LIMIT ***",
        "",
    ]
)

STORAGE_SETUP = "\n".join(
    [
        "# revision: " + "b" * 40,
        f"# host: {NODE}",
        "# tree: /tmp/arm/tree",
        f"tar: {FIGURE}: Cannot write: No space left on device",
        "EXIT=2",
        "",
    ]
)


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *arguments], text=True
    ).strip()


@pytest.fixture(name="project")
def project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository whose base and head differ in one module and one test."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "subject.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / SUBJECT).write_text(
        "def test_subject():\n    assert True\n", encoding="utf-8"
    )
    (repo / "docs" / "figures").mkdir(parents=True)
    (repo / FIGURE).write_text("figure\n", encoding="utf-8")
    _git(repo, "add", "subject.py", SUBJECT, FIGURE)
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "subject.py").write_text("VALUE = 'head'\n", encoding="utf-8")
    _git(repo, "add", "subject.py")
    _git(repo, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    return repo, base, head


def _scheduler(monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, int, str]]):
    """Answer each arm submission from ``(log text, job exit, sbatch stdout)``."""
    state: dict[str, Any] = {"submissions": [], "answers": list(answers)}
    real_submission = landing_measure.partition_submission
    real_run = subprocess.run

    def submission(**options):
        selected, argv, env = real_submission(**options)
        state["submissions"].append(
            {
                "argv": argv,
                "script": options["script"],
                "log": Path(options["log_path"]),
            }
        )
        return selected, argv, env

    def run(argv, **options):
        if not argv or argv[0] != "sbatch":
            return real_run(argv, **options)
        if any(argument == "--job-name=landing-arm-sweep" for argument in argv):
            return subprocess.CompletedProcess(argv, 0, "900000\n", "")
        # An unexpected extra submission is answered green rather than popped
        # from an empty list, so the case fails on the assertion that counts
        # the submissions and not on a stub that ran out of answers.
        text, status, stdout = (
            state["answers"].pop(0) if state["answers"] else (GREEN, 0, JOB)
        )
        log = state["submissions"][len(state["submissions"]) - 1]["log"]
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(argv, status, stdout, "")

    monkeypatch.setattr(landing_measure, "partition_submission", submission)
    monkeypatch.setattr(landing_measure, "_RUN", run)
    return state


def _measure(project, tmp_path: Path, config: dict[str, Any]):
    repo, base, head = project
    return landing_measure.measure_run(
        command=COMMAND,
        tree=repo,
        base_sha=base,
        head_sha=head,
        base_tree=repo,
        logs_dir=tmp_path / "run" / "landing-measure",
        test_files=(SUBJECT,),
        project="fixture",
        changed=[],
        population_files=(),
        config=config,
    )


PARTITIONED = {"landing": {"measure_partition": "all_debug"}}


def test_a_timed_out_first_arm_submits_no_second_arm(project, tmp_path, monkeypatch):
    """The base arm's timeout ends the attempt before a head arm is submitted."""
    # One answer: if the measurement submits a head arm after the base times
    # out, the second pop raises StopIteration and the case fails.
    state = _scheduler(monkeypatch, [(TIME_LIMIT_CANCEL, 1, "")])

    measured = _measure(project, tmp_path, PARTITIONED)

    assert len(state["submissions"]) == 1, (
        "a second arm was submitted after the first had already decided the attempt"
    )
    assert state["answers"] == []
    refusal = measured.unreadable
    assert "the base arm" in refusal, refusal
    assert "exceeded its" in refusal, refusal
    assert "did not run" not in refusal, refusal


def test_a_storage_refusal_from_a_tree_extraction_is_retried_off_that_node(
    project, tmp_path, monkeypatch
):
    """An ENOSPC while unpacking an arm charges the node and is measured again."""
    state = _scheduler(
        monkeypatch,
        [
            (STORAGE_SETUP, 0, JOB + "\n"),
            (GREEN, 0, JOB + "\n"),
            (GREEN, 0, JOB + "\n"),
        ],
    )

    measured = _measure(project, tmp_path, PARTITIONED)

    retry = measured.storage_retry
    refusal = retry["refusal"]
    assert "the base arm" in refusal, refusal
    assert f"could not run on {NODE}" in refusal, refusal
    assert "No space left on device" in refusal, refusal
    assert retry["excluded_nodes"] == [NODE], retry
    # The first attempt took one arm, then the retry took both again.
    assert len(state["submissions"]) == 3, len(state["submissions"])


def test_an_armed_storage_refusal_is_environmental(tmp_path, monkeypatch):
    """The landing's own armed reading surfaces storage loss as retryable."""
    manifest = tmp_path / "manifest.md"
    manifest.write_text(
        "node: fixture-run\nstatus: complete\ntests: " + COMMAND + "\n",
        encoding="utf-8",
    )
    record = {
        "run_id": "fixture-run",
        "project": "fixture",
        "manifest_path": str(manifest),
        "base_sha": "b" * 40,
        "suite_command": COMMAND,
    }
    refusal = (
        f"the measured baseline arm could not run on {NODE}: No space left on device"
    )
    monkeypatch.setattr(
        promotion_records,
        "_measure_missing_arms",
        lambda *a, **k: {"unreadable": refusal},
    )

    with pytest.raises(ledger.SuiteDeltaError) as raised:
        promotion_records._evaluate_suite_delta("fixture-run", record, waiver_reason="")

    guard = str(raised.value)
    assert guard == f"landing measure unreadable: {refusal}", guard
    assert queue_landing._is_environmental(guard), (
        "an arm that could not run for want of storage was not read as "
        "environmental, so the landing pass would hold the delivery instead of "
        "re-measuring it on another node"
    )


def test_the_advised_completion_for_a_promotion_failure_states_its_outcome(
    tmp_path, monkeypatch
):
    """The advised ``crew complete`` carries the ``--outcome`` its gate requires."""
    from reckon.crew import promotion_requests as requests

    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(requests, "_JUDGING_CODE_REVISION", "0" * 40, raising=False)
    monkeypatch.setattr(requests, "_current_code_revision", lambda: "0" * 40)

    run_id = "r-advised-completion"
    requests.runs._write_json(
        requests.runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "phase": "complete",
            "project": "advised-fixture",
            "session": "advised-session",
        },
    )
    request = requests.request_promotion(
        run_id, options={"gate": "not-run"}, retry=True
    )

    def execute(_request):
        raise CrewError("the promotion could not read its evidence")

    service = requests.PromotionService(width=1, execute=execute)
    service.tick()
    service.settle(timeout=10)

    items = requests.failure_obligations("advised-fixture", "advised-session")
    item = next(row for row in items if row["run_id"] == request["run_id"])
    advised = str(item["next_command"])
    tokens = shlex.split(advised)
    assert "--outcome" in tokens, advised
    supplied = tokens[tokens.index("--outcome") + 1]
    assert supplied.strip(), advised

    # The option is load-bearing: the same completion without it is refused.
    with pytest.raises(CrewError, match="non-passing gate requires --outcome"):
        _resolve_promotion_outcome(run_id, {}, verdict="not-run")
    assert (
        _resolve_promotion_outcome(run_id, {}, verdict="not-run", outcome=supplied)
        == supplied
    )
