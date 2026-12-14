"""A gate line that reports a result is never replayed as a command.

A manifest's ``tests:`` line is the command the merged-head gate re-executes.
A worker that writes the check's *outcome* there instead of the command — a
sentence such as ``focused tests/a/test_x.py 60 passed at …`` — leaves a line a
shell will start by running its first word as a program. Measured on three
runs, the merged-head gate did exactly that, exited non-zero, and recorded a
failure the merge never caused, so each landing had to be measured again by
hand.

The repair has two halves, and this file pins both. At delivery the sentence is
named as a manifest defect, quoting the line and asking for the command, so the
worker can state it before any gate runs. At the merged head the landing never
starts a process with the sentence: it reports that the run records no runnable
gate. A real command, a plain pytest command and one that changes directory
before running pytest included, is replayed exactly as before.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from reckon import _plan_html, crew
from reckon.crew import (
    landing_measure,
    manifest_faults,
    promotion,
    reports,
    review_landing,
)
from reckon.crew.node import TaskNode
from tests.helpers.git import git as _git

PROJECT = "proj"
PLAN = "plan-a"
RUN = "r-sentence-gate"

SENTENCE = "focused tests/a/test_x.py 60 passed at 2026-12-10T03:00Z"
PLAIN = f"{shlex.quote(sys.executable)} -m pytest -q tests/a/test_x.py"

# A findings paragraph a run actually delivered as its gate line: the count sits
# in parentheses at the end of a sentence, so a classifier that treats brackets
# as command syntax replays it as a command.
FINDINGS_PARAGRAPH = (
    "Focused gate at 0895a2c814 over the landing measure, bound, retry, split, "
    "lander-width, partitioned-landing, large-population and population-share "
    "dispatch cases (47 passed)."
)
# The same report written the other way round: it opens with the revision and
# sets the count in parentheses.
REVISION_AND_COUNT = "0895a2c814: focused gate over the landing measure (47 passed)"
NEW_SENTENCES = pytest.mark.parametrize(
    "sentence",
    [FINDINGS_PARAGRAPH, REVISION_AND_COUNT],
    ids=["findings-paragraph", "revision-and-count"],
)


def _repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    _write_plan(root / "docs" / "plans" / f"{PLAN}.html")
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt", "docs")
    _git(root, "commit", "-q", "-m", "test: seed repository")
    return root


def _write_plan(path: Path) -> None:
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    path.write_text(
        _plan_html.write_state(
            bare,
            {
                "type": "plan",
                "slug": PLAN,
                "title": "Plan A",
                "status": "active",
                "version": 0,
                "comments": {},
            },
        ),
        encoding="utf-8",
    )


class _RecordingRun:
    """A stand-in for ``subprocess.run`` that records the argv it is handed."""

    def __init__(self, exit_status: int = 0) -> None:
        self.exit_status = exit_status
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, self.exit_status, stdout="1 passed\n", stderr=""
        )


def _replay(repository: Path, command: str, run: _RecordingRun, log: Path):
    return promotion.rerun_gate_at_integrated_revision(
        repository=repository,
        gate_check={"command": command, "exit_status": 0, "log_digest": "x"},
        integrated_revision=_git(repository, "rev-parse", "HEAD"),
        replay_log_path=log,
        run=run,
    )


def test_the_classifier_reads_a_sentence_and_admits_a_command() -> None:
    """The sentence is recognised by the result it reports; every command shape
    the plan names is left alone, including the shell forms that carry a claim
    inside an operator or a quoted argument."""
    assert manifest_faults.gate_command_sentence(SENTENCE) == SENTENCE
    assert manifest_faults.gate_command_sentence(PLAIN) is None
    assert (
        manifest_faults.gate_command_sentence("cd /scratch/tree && pytest tests/a.py")
        is None
    )
    assert (
        manifest_faults.gate_command_sentence(
            "/repo/.venv/bin/python -m pytest -q -k '60 passed' tests/a.py"
        )
        is None
    )
    assert (
        manifest_faults.gate_command_sentence(
            "/repo/.venv/bin/python -m pytest -q tests/a.py > logs/gate.log 2>&1"
        )
        is None
    )


@NEW_SENTENCES
def test_the_classifier_reads_a_findings_paragraph_as_a_sentence(sentence: str) -> None:
    """A report whose count sits in parentheses is still a report, and every
    shape the classifier already decided keeps its verdict."""
    assert manifest_faults.gate_command_sentence(sentence) == sentence
    assert manifest_faults.gate_command_sentence(SENTENCE) == SENTENCE
    assert manifest_faults.gate_command_sentence(PLAIN) is None
    assert (
        manifest_faults.gate_command_sentence("cd /scratch/tree && pytest tests/a.py")
        is None
    )


@NEW_SENTENCES
def test_delivery_names_a_findings_paragraph_as_a_manifest_defect(
    tmp_path: Path, sentence: str
) -> None:
    """The delivery check refuses the paragraph as a sentence, quoting the line."""
    repository = _repository(tmp_path)
    text = (
        f"node: sentence-gate\nstatus: complete\n"
        f"commits: {_git(repository, 'rev-parse', 'HEAD')}\n"
        "changed_paths: seed.txt\n"
        f"tests: {sentence}\n"
    )
    manifest_path = tmp_path / "manifest.md"
    manifest_path.write_text(text, encoding="utf-8")
    node = TaskNode(
        id="sentence-gate",
        goal="A findings paragraph is not a gate line",
        plan=PLAN,
        role="implement",
        write_paths=["seed.txt"],
    )

    audit = reports.audit_manifest(
        text,
        node,
        worktree=repository,
        repository=repository,
        manifest_path=manifest_path,
    )

    findings = " ".join(audit["findings"])
    assert sentence in findings, audit["findings"]
    assert "sentence rather than a command" in findings


@NEW_SENTENCES
def test_the_merged_head_never_starts_a_process_for_a_findings_paragraph(
    tmp_path: Path, sentence: str
) -> None:
    """The replay hands nothing to a shell for either new sentence."""
    repository = _repository(tmp_path)
    run = _RecordingRun()

    report = _replay(repository, sentence, run, tmp_path / "findings.log")

    assert run.calls == [], "a findings paragraph must not reach the shell"
    assert report["ran"] is False
    assert report["integrated_verdict"] == "not-run"
    assert "no runnable gate" in str(report["reason"])
    assert sentence in str(report["reason"])


def test_delivery_names_the_sentence_as_a_manifest_defect(tmp_path: Path) -> None:
    """The delivery check quotes the line and asks for the command, so the
    worker can be resumed to state it before any gate runs."""
    repository = _repository(tmp_path)
    text = (
        f"node: sentence-gate\nstatus: complete\n"
        f"commits: {_git(repository, 'rev-parse', 'HEAD')}\n"
        "changed_paths: seed.txt\n"
        f"tests: {SENTENCE}\n"
    )
    manifest_path = tmp_path / "manifest.md"
    manifest_path.write_text(text, encoding="utf-8")
    node = TaskNode(
        id="sentence-gate",
        goal="A sentence is not a gate",
        plan=PLAN,
        role="implement",
        write_paths=["seed.txt"],
    )

    audit = reports.audit_manifest(
        text,
        node,
        worktree=repository,
        repository=repository,
        manifest_path=manifest_path,
    )

    findings = " ".join(audit["findings"])
    assert SENTENCE in findings, audit["findings"]
    assert "sentence rather than a command" in findings
    assert "literal command" in findings


def test_the_merged_head_never_starts_a_process_for_the_sentence(
    tmp_path: Path,
) -> None:
    """The replay hands nothing to a shell: it reports that the run records no
    runnable gate, quoting the line, rather than a failed gate."""
    repository = _repository(tmp_path)
    run = _RecordingRun()

    report = _replay(repository, SENTENCE, run, tmp_path / "sentence.log")

    assert run.calls == [], "a sentence must not reach the shell"
    assert report["ran"] is False
    assert report["exit_status"] is None
    assert report["integrated_verdict"] == "not-run"
    assert "no runnable gate" in str(report["reason"])
    assert SENTENCE in str(report["reason"])


def test_a_promotion_refuses_a_sentence_as_no_runnable_gate() -> None:
    """The landing refuses the sentence before any store is written, and says
    the run records no runnable gate while quoting the line."""
    with pytest.raises(crew.CrewError, match="no runnable gate") as refused:
        promotion._require_runnable_gate_command(
            RUN, {"command": SENTENCE, "exit_status": 0}
        )

    assert SENTENCE in str(refused.value)


def test_the_landing_gate_never_starts_a_process_for_the_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The landing's own merged-head gate refuses before it builds a runner or
    an arm, so neither a process nor a batch job can be started from it."""
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "config"))
    repository = _repository(tmp_path)

    def refuse(*_args, **_kwargs):
        raise AssertionError("a sentence must not be measured at the merge")

    monkeypatch.setattr(landing_measure, "_arm", refuse)
    monkeypatch.setattr(landing_measure, "_partition_runner", refuse)

    pointer = {
        "run_id": RUN,
        "project": PROJECT,
        "repo": str(repository),
        "worktree": str(repository),
    }
    report = review_landing.replay_candidate(
        pointer,
        _git(repository, "rev-parse", "HEAD"),
        {"command": SENTENCE},
        config={"landing": {}},
    )

    assert report["ran"] is False
    assert report["ok"] is False
    assert "no runnable gate" in str(report["reason"])
    assert SENTENCE in str(report["reason"])


@pytest.mark.parametrize(
    "command",
    [
        PLAIN,
        f"cd {shlex.quote('/scratch/tree')} && pytest tests/a/test_x.py",
    ],
    ids=["plain-pytest", "cd-then-pytest"],
)
def test_a_real_command_is_replayed_unchanged(tmp_path: Path, command: str) -> None:
    """The two command shapes the plan names still reach the shell as they did
    before, and their verdict is the command's own."""
    repository = _repository(tmp_path)
    run = _RecordingRun(exit_status=0)

    report = _replay(repository, command, run, tmp_path / "gate.log")

    assert len(run.calls) == 1, "a real command reaches the shell exactly once"
    argv = run.calls[0]
    assert argv[:2] == ["sh", "-c"]
    # The replay resolves the program's path against the tree before handing
    # the line to the shell; the rest of the line, operators included, is the
    # worker's own text.
    assert report["gate_program"] is not None
    assert argv[2].endswith(command.split(" ", 1)[1]) or command in argv[2]
    assert report["ran"] is True
    assert report["exit_status"] == 0
    assert report["integrated_verdict"] == "passed"


def test_a_json_object_on_the_tests_line_is_not_read_as_a_sentence() -> None:
    """The classifier judges the line's words, so a line that is already a
    command in another language is left to the rules that read it."""
    assert manifest_faults.gate_command_sentence('{"command": "pytest"}') is None
