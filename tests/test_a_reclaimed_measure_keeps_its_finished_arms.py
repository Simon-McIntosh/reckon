"""A reclaimed landing measure keeps an arm that finished before the interruption.

A landing measure runs its arms as scheduler jobs and each arm writes its own
log under the run directory. When the admission service restarts mid-measure,
it reclaims the request and measures it again; the arms that already finished
would then be submitted a second time for an answer that is already on disk.
The reclaimed measure reads those logs back instead, so only the arms the
interruption left unfinished run again, and the landing record names every arm
as reused or rerun.

The log is what decides it: complete when it carries the arm's own ``EXIT=``
receipt, and reusable when its header names the same revision and command the
new attempt would run. A log that is missing, incomplete, or names another
revision or command runs again. At a revision without this reading every arm
is rerun, which is the behaviour these tests measure the change against.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reckon.crew import landing_measure

COMMAND = "python -q -m pytest tests"
SUBJECT = "tests/test_subject.py"
TEST_ID = "tests/test_subject.py::test_subject"
JOB = "1319168"
NODE = "98dci4-clu-3142"

GREEN_BODY = "1 collected, 1 passed\n1 passed in 0.10s"
FAILED_BODY = f"FAILED {TEST_ID}\n1 failed in 0.10s"

PARTITIONED = {"landing": {"measure_partition": "all_debug"}}

_ARM_COMMAND = re.compile(r"printf '# command: %s\s*' '(?P<command>[^']*)'")
_ARM_REVISION = re.compile(
    r"printf '# revision: %s\s*# host: %s\s*# tree: %s\s*' (?P<revision>\S+)"
)


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *arguments], text=True
    ).strip()


@pytest.fixture(name="project")
def project_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository whose base and head differ in one module."""
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.check_call(["git", "-C", str(repo), "init", "-q"])
    subprocess.check_call(
        ["git", "-C", str(repo), "config", "user.email", "fixture@example.invalid"]
    )
    subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "Fixture"])
    (repo / "subject.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / SUBJECT).write_text(
        "def test_subject():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "add", "subject.py", SUBJECT)
    _git(repo, "commit", "-qm", "test: prepare base\n\nRecord fixture inputs.")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "subject.py").write_text("VALUE = 'head'\n", encoding="utf-8")
    _git(repo, "add", "subject.py")
    _git(repo, "commit", "-qm", "test: prepare head\n\nRecord delivered input.")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def _arm_headers(script: str) -> tuple[str, str]:
    """The revision and command a submitted arm's own script prints."""
    flat = script.replace("'\"'\"'", "'")
    revision = _ARM_REVISION.search(flat)
    command = _ARM_COMMAND.search(flat)
    assert revision is not None and command is not None, flat[-600:]
    return revision.group("revision").strip("'"), command.group("command")


def _finished(body: str = GREEN_BODY, status: int = 0) -> dict[str, Any]:
    return {"body": body, "status": status, "complete": True}


def _interrupted(body: str = "") -> dict[str, Any]:
    return {"body": body, "interrupted": True}


def _scheduler(
    monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]
) -> dict[str, Any]:
    """Stand in for the scheduler, writing each arm's log from its own script.

    The header is taken from the submitted script rather than from the answer,
    so a log's revision and command are exactly what that arm was asked to run.
    """
    state: dict[str, Any] = {"submissions": [], "answers": list(answers)}
    real_submission = landing_measure.partition_submission
    real_run = subprocess.run

    def submission(**options):
        selected, argv, env = real_submission(**options)
        state["submissions"].append(
            {"argv": argv, "env": env, "log": Path(options["log_path"])}
        )
        return selected, argv, env

    def run(argv, **options):
        if not argv or argv[0] != "sbatch":
            return real_run(argv, **options)
        if any(argument == "--job-name=landing-arm-sweep" for argument in argv):
            return subprocess.CompletedProcess(argv, 0, "900000\n", "")
        answer = state["answers"].pop(0) if state["answers"] else {}
        entry = state["submissions"][len(state["submissions"]) - 1]
        script = argv[argv.index("--wrap") + 1]
        revision, command = _arm_headers(script)
        text = (
            f"# revision: {revision}\n"
            f"# host: {NODE}\n"
            f"# tree: /tmp/arm/tree\n"
            f"# command: {command}\n"
            f"{answer.get('body', '')}\n"
        )
        if not answer.get("interrupted"):
            text += f"EXIT={answer.get('status', 1)}\n"
        entry["log"].parent.mkdir(parents=True, exist_ok=True)
        entry["log"].write_text(text, encoding="utf-8")
        if "raise" in answer:
            raise answer["raise"]
        status = 1 if answer.get("interrupted") or answer.get("status") else 0
        return subprocess.CompletedProcess(argv, status, JOB + "\n", "")

    monkeypatch.setattr(landing_measure, "partition_submission", submission)
    monkeypatch.setattr(landing_measure, "_RUN", run)
    return state


def _measure(
    project,
    tmp_path: Path,
    *,
    base_sha: str | None = None,
    command: str = COMMAND,
):
    repo, base, head = project
    return landing_measure.measure_run(
        command=command,
        tree=repo,
        base_sha=base_sha or base,
        head_sha=head,
        base_tree=tmp_path / "base-tree",
        logs_dir=tmp_path / "run" / "landing-measure",
        test_files=(SUBJECT,),
        project="fixture",
        changed=[],
        population_files=(),
        config=PARTITIONED,
    )


def _logs(state: dict[str, Any]) -> list[Path]:
    return [Path(entry["log"]) for entry in state["submissions"]]


def _partition_of(argv: list[str]) -> str:
    for token in argv:
        if token.startswith("--partition="):
            return token.split("=", 1)[1]
    return ""


def _assert_complete(log_path: str, revision: str) -> None:
    """A complete arm log names its revision and command and ends in EXIT."""
    text = Path(log_path).read_text(encoding="utf-8")
    assert text.startswith(f"# revision: {revision}\n"), text[:200]
    assert "# command: " in text, text[:400]
    assert landing_measure._arm_receipt(text) is not None, text[-200:]


def test_a_reclaimed_measure_reuses_the_finished_base_arm_and_reruns_the_head(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A base arm that finished before the interruption is not run again."""
    _repo, base, head = project
    first = _scheduler(
        monkeypatch,
        [
            _finished(),
            {**_interrupted(".... 45%"), "raise": RuntimeError("restarted")},
        ],
    )
    with pytest.raises(RuntimeError):
        _measure(project, tmp_path)
    assert len(_logs(first)) == 2, [path.name for path in _logs(first)]

    second = _scheduler(monkeypatch, [_finished()])
    measured = _measure(project, tmp_path)

    assert len(_logs(second)) == 1, [path.name for path in _logs(second)]
    assert _logs(second)[0].name.startswith("suite-head"), _logs(second)
    assert measured.suite["base"]["reused"] is True, measured.suite["base"]
    assert measured.suite["head"]["reused"] is False, measured.suite["head"]
    assert measured.unreadable == ""
    # The base reading is the log the first attempt wrote, not a fresh one.
    assert measured.suite["base"]["log_path"] == str(_logs(first)[0])
    _assert_complete(measured.suite["base"]["log_path"], base)
    _assert_complete(measured.suite["head"]["log_path"], head)


def test_a_finished_arm_whose_revision_moved_runs_again(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished log for another revision cannot answer this measure."""
    _repo, _base, head = project
    first = _scheduler(
        monkeypatch,
        [
            _finished(),
            {**_interrupted(), "raise": RuntimeError("restarted")},
        ],
    )
    with pytest.raises(RuntimeError):
        _measure(project, tmp_path)
    assert len(_logs(first)) == 2, [path.name for path in _logs(first)]

    second = _scheduler(monkeypatch, [_finished(), _finished()])
    measured = _measure(project, tmp_path, base_sha=head)

    assert len(_logs(second)) == 2, [path.name for path in _logs(second)]
    assert measured.suite["base"]["reused"] is False, measured.suite["base"]
    assert measured.suite["head"]["reused"] is False, measured.suite["head"]


def test_a_finished_arm_whose_command_differs_runs_again(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished log for another command cannot answer this measure."""
    first = _scheduler(
        monkeypatch,
        [
            _finished(),
            {**_interrupted(), "raise": RuntimeError("restarted")},
        ],
    )
    with pytest.raises(RuntimeError):
        _measure(project, tmp_path)
    assert len(_logs(first)) == 2, [path.name for path in _logs(first)]

    changed = " ".join([*COMMAND.split(), "-x"])
    second = _scheduler(monkeypatch, [_finished(), _finished()])
    measured = _measure(project, tmp_path, command=changed)

    assert len(_logs(second)) == 2, [path.name for path in _logs(second)]
    assert measured.suite["base"]["reused"] is False, measured.suite["base"]
    assert measured.suite["head"]["reused"] is False, measured.suite["head"]


def test_a_second_interruption_reruns_only_the_isolated_arms_that_did_not_finish(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suite arms that finished before the second interruption are kept."""
    first = _scheduler(
        monkeypatch,
        [
            _finished(),
            _finished(FAILED_BODY, 1),
            _finished(GREEN_BODY, 0),
            {**_interrupted(), "raise": RuntimeError("restarted")},
        ],
    )
    with pytest.raises(RuntimeError):
        _measure(project, tmp_path)
    assert len(_logs(first)) == 4, [path.name for path in _logs(first)]

    second = _scheduler(
        monkeypatch,
        [
            _finished(GREEN_BODY, 0),
            _finished(GREEN_BODY, 1),
            _finished(FAILED_BODY, 1),
            _finished(FAILED_BODY, 1),
            _finished(FAILED_BODY, 1),
        ],
    )
    measured = _measure(project, tmp_path)

    assert measured.suite["base"]["reused"] is True, measured.suite["base"]
    assert measured.suite["head"]["reused"] is True, measured.suite["head"]
    # Three repeats at each revision: the base repeat the first attempt
    # finished is read back, and the five it did not finish are submitted.
    assert len(_logs(second)) == 5, [path.name for path in _logs(second)]
    assert all(path.parent.name == "isolated" for path in _logs(second)), [
        str(path) for path in _logs(second)
    ]
    assert TEST_ID in measured.isolated, measured.isolated


def test_a_measure_with_no_finished_arm_runs_both_arms_again(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is reused where no earlier attempt left a complete log."""
    state = _scheduler(monkeypatch, [_finished(), _finished()])
    measured = _measure(project, tmp_path)

    assert len(_logs(state)) == 2, [path.name for path in _logs(state)]
    assert measured.suite["base"]["reused"] is False, measured.suite["base"]
    assert measured.suite["head"]["reused"] is False, measured.suite["head"]


def test_every_arm_is_a_job_on_the_declared_partition(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _scheduler(monkeypatch, [_finished(), _finished()])
    _measure(project, tmp_path)

    assert state["submissions"]
    for entry in state["submissions"]:
        assert _partition_of(entry["argv"]) == "all_debug", entry["argv"]
        assert "SLURM_JOB_ID" not in entry["env"], entry["env"]
        assert "SLURM_JOBID" not in entry["env"], entry["env"]
