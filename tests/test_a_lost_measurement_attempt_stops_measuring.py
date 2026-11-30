"""A lost measurement attempt stops submitting arms, and a storage loss does not.

A landing measures a delivery in four arms, each its own scheduler job: the
suite pair (base then head) and the importer population pair. A pair's bound is
sized from the arm before it, so an arm submitted after an unreadable one is a
node spent on a question the attempt can no longer answer.

The cases below pin one rule, then meet it at each arm it can bite:

* the first arm that is unreadable for a reason other than a node's storage
  ends the attempt — no arm after it is submitted — and the measurement's own
  refusal names the arm that ended it;
* a storage refusal is not such an arm: the attempt is measured again with the
  node that could not supply storage excluded;
* when every arm reads, all four are submitted, as before.

Each stopping case asserts both facts: how many submissions the scheduler
received, and the arm the measurement's own refusal names. The refusal is read
from the measurement rather than compared against a string this test supplied,
so no case can pass by echoing its own input.

At the base revision the first case fails: the head arm is submitted after the
base arm has already timed out.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import landing_measure

COMMAND = "python -q -m pytest tests"
SUBJECT = "tests/test_subject.py"
FIGURE = "docs/figures/figure.png"

JOB = "1319168"
NODE = "98dci4-clu-3142"
GREEN = "1 passed in 0.10s\nEXIT=0\n"

TIMED_OUT = "\n".join(
    [
        "# revision: " + "b" * 40,
        "# host: " + NODE,
        "# tree: /tmp/landing/tree",
        "# command: env python -q -m pytest tests/test_subject.py",
        "....... 56%",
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

TREE_BUILD_REFUSED = "\n".join(
    [
        "# revision: " + "b" * 40,
        f"# host: {NODE}",
        "# tree: /tmp/arm/tree",
        f"tar: {FIGURE}: Cannot open: Permission denied",
        "EXIT=2",
        "",
    ]
)

RECEIPT_DISAGREES = "\n".join(
    [
        "# revision: " + "b" * 40,
        f"# host: {NODE}",
        "# tree: /tmp/arm/tree",
        "# command: env python -q -m pytest tests/test_subject.py",
        "1 passed in 0.10s",
        "EXIT=2",
        "",
    ]
)

PARTITIONED = {"landing": {"measure_partition": "all_debug"}}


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


def _scheduler(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]) -> dict:
    """Answer each arm submission with the log it writes and the status it returns."""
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
        # from an empty list, so a stopping case fails on the assertion that
        # counts the submissions and not on a stub that ran out of answers.
        answer = state["answers"].pop(0) if state["answers"] else {"log": GREEN}
        log = state["submissions"][len(state["submissions"]) - 1]["log"]
        text = answer.get("log")
        if text is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(
            argv,
            answer.get("status", 0),
            answer.get("stdout", JOB + "\n"),
            answer.get("stderr", ""),
        )

    monkeypatch.setattr(landing_measure, "partition_submission", submission)
    monkeypatch.setattr(landing_measure, "_RUN", run)
    return state


def _measure(project, tmp_path: Path, *, population_files: tuple[str, ...] = ()):
    repo, base, head = project
    return landing_measure.measure_run(
        command=COMMAND,
        tree=repo,
        base_sha=base,
        head_sha=head,
        logs_dir=tmp_path / "run" / "landing-measure",
        base_tree=repo,
        test_files=(SUBJECT,),
        project="fixture",
        changed=[],
        population_files=population_files,
        config=PARTITIONED,
    )


def _submitted(state: dict) -> list[str]:
    return [Path(entry["log"]).name for entry in state["submissions"]]


def test_a_timed_out_suite_base_arm_submits_nothing_after_it(
    project, tmp_path, monkeypatch
):
    """The base arm's timeout ends the attempt before a head arm is submitted."""
    state = _scheduler(monkeypatch, [{"log": TIMED_OUT, "status": 1, "stdout": ""}])

    measured = _measure(project, tmp_path)

    assert _submitted(state) == ["suite-base.log"], _submitted(state)
    refusal = measured.unreadable
    assert "the base arm" in refusal, refusal
    assert "the head arm" not in refusal, refusal
    assert measured.suite["head"]["unreadable_reason"].startswith("not submitted"), (
        measured.suite["head"]
    )


def test_a_timed_out_suite_head_arm_submits_nothing_after_it(
    project, tmp_path, monkeypatch
):
    """The head arm's timeout ends the attempt before the population is submitted."""
    state = _scheduler(
        monkeypatch,
        [
            {"log": GREEN},
            {"log": TIMED_OUT, "status": 1, "stdout": ""},
        ],
    )

    measured = _measure(project, tmp_path, population_files=(SUBJECT,))

    assert _submitted(state) == ["suite-base.log", "suite-head.log"], _submitted(state)
    refusal = measured.unreadable
    assert "the head arm" in refusal, refusal
    assert "the base arm" not in refusal, refusal
    assert measured.population["base"]["unreadable_reason"].startswith(
        "not submitted"
    ), measured.population["base"]


def test_a_timed_out_population_base_arm_submits_nothing_after_it(
    project, tmp_path, monkeypatch
):
    """The population base arm's timeout ends the attempt before its head arm."""
    state = _scheduler(
        monkeypatch,
        [
            {"log": GREEN},
            {"log": GREEN},
            {"log": TIMED_OUT, "status": 1, "stdout": ""},
        ],
    )

    measured = _measure(project, tmp_path, population_files=(SUBJECT,))

    assert _submitted(state) == [
        "suite-base.log",
        "suite-head.log",
        "population-base.log",
    ], _submitted(state)
    refusal = measured.unreadable
    assert "the population base arm" in refusal, refusal
    assert measured.population["head"]["unreadable_reason"].startswith(
        "not submitted"
    ), measured.population["head"]


def test_a_suite_base_arm_that_cannot_build_its_tree_stops_the_attempt(
    project, tmp_path, monkeypatch
):
    """A setup failure that is not storage still ends the attempt at that arm."""
    state = _scheduler(
        monkeypatch,
        [{"log": TREE_BUILD_REFUSED, "status": 2, "stdout": JOB + "\n"}],
    )

    measured = _measure(project, tmp_path)

    assert _submitted(state) == ["suite-base.log"], _submitted(state)
    refusal = measured.unreadable
    assert "the base arm" in refusal, refusal
    assert "failed in its setup" in refusal, refusal
    assert "No space left on device" not in refusal, refusal


def test_a_suite_base_arm_whose_submission_never_reaches_the_scheduler_stops_the_attempt(
    project, tmp_path, monkeypatch
):
    """A submission the scheduler refused ends the attempt at that arm."""
    state = _scheduler(
        monkeypatch,
        [
            {
                "log": None,
                "status": 1,
                "stdout": "",
                "stderr": (
                    "sbatch: error: Batch job submission failed: invalid "
                    "partition name specified"
                ),
            }
        ],
    )

    measured = _measure(project, tmp_path)

    assert _scheduler_count(state) == 1, _submitted(state)
    refusal = measured.unreadable
    assert "the base arm" in refusal, refusal
    assert "never reached the scheduler" in refusal, refusal


def test_a_suite_base_arm_with_an_unreadable_status_stops_the_attempt(
    project, tmp_path, monkeypatch
):
    """A receipt that disagrees with the job's own status ends the attempt."""
    state = _scheduler(
        monkeypatch,
        [{"log": RECEIPT_DISAGREES, "status": 0, "stdout": JOB + "\n"}],
    )

    measured = _measure(project, tmp_path)

    assert _scheduler_count(state) == 1, _submitted(state)
    refusal = measured.unreadable
    assert "the base arm" in refusal, refusal


def _scheduler_count(state: dict) -> int:
    return len(state["submissions"])


def test_a_storage_refusal_is_measured_again_on_another_node(
    project, tmp_path, monkeypatch
):
    """An ENOSPC while unpacking an arm charges the node and is measured again."""
    state = _scheduler(
        monkeypatch,
        [
            {"log": STORAGE_SETUP, "status": 2, "stdout": JOB + "\n"},
            {"log": GREEN},
            {"log": GREEN},
            {"log": GREEN},
        ],
    )

    measured = _measure(project, tmp_path, population_files=(SUBJECT,))

    retry = measured.storage_retry
    refusal = retry["refusal"]
    assert "the base arm" in refusal, refusal
    assert f"could not run on {NODE}" in refusal, refusal
    assert "No space left on device" in refusal, refusal
    assert retry["excluded_nodes"] == [NODE], retry
    # The first attempt took one arm; the retry took all four with that node out.
    assert _scheduler_count(state) == 5, _submitted(state)
    assert measured.unreadable == "", measured.unreadable


def test_all_four_arms_reading_submits_all_four(project, tmp_path, monkeypatch):
    """Nothing is withheld when every arm reads."""
    state = _scheduler(
        monkeypatch,
        [{"log": GREEN}, {"log": GREEN}, {"log": GREEN}, {"log": GREEN}],
    )

    measured = _measure(project, tmp_path, population_files=(SUBJECT,))

    assert _submitted(state) == [
        "suite-base.log",
        "suite-head.log",
        "population-base.log",
        "population-head.log",
    ], _submitted(state)
    assert measured.unreadable == "", measured.unreadable
    assert measured.storage_retry == {}, measured.storage_retry