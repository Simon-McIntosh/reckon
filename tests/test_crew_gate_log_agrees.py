"""A promoted passing gate's cited log must agree with its asserted verdict.

A promotion asserting a passing gate is refused
when the cited log is empty, when the log's own recorded exit status
contradicts the asserted one, or when the log contains no evidence the command
ran; the refusal names which of the three it found and the resolving verb; a
promotion whose log and command agree lands unchanged; and a non-passing
verdict is unaffected, since it already carries its failure.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from reckon.cli import main as cli_main
from reckon.crew.runs import _write_json, pointer_path, resolve_run_path, run_dir

PROJECT = "proj"
PLAN = "plan-a"

_COMMAND = "uv run pytest tests/test_crew_gate_log_agrees.py"
_EXIT_ZERO = 0

_BASE_SHA = "08a0bfbe5d1c2a7e9f3b4c6d8e0a1b2c3d4e5f60"
_HEAD_SHA = "9b92f6fe5d1c2a7e9f3b4c6d8e0a1b2c3d4e5f60"
_BASE_FAILURE = "tests/test_crew_gate_log_agrees.py::test_the_guard_refuses"


@pytest.fixture()
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    root = tmp_path / "repo"
    (root / "docs" / "state" / PROJECT).mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "docs" / "plans" / f"{PLAN}.html").write_text(
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{PLAN}">'
        '<meta name="plan-effort-hours" content="4">'
        f"<title>{PLAN}</title></head><body></body></html>"
    )
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        subprocess.run(
            ["git", *arguments],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
    subprocess.run(
        ["git", "add", "docs"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "commit",
            "-q",
            "-m",
            "test: seed repository",
            "-m",
            "Create the tracked plan store that promotion commits into.",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return root


def _write_pointer(run_id: str, repository: Path, manifest: str | None = None) -> None:
    manifest_path = "/durable/manifest.md"
    if manifest is not None:
        directory = run_dir(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "manifest.md"
        path.write_text(manifest, encoding="utf-8")
        manifest_path = str(path)
    _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "repo": str(repository),
            "launch": "in-harness",
            "role": "implement",
            "member": "worker-a",
            "backend": "native",
            "created_at": "2026-09-08T12:00:00Z",
            "manifest_path": manifest_path,
            "base_sha": "",
            "node": {
                "id": "gate-log-agreement",
                "plan": PLAN,
                "section": "gate-log-agreement",
                "time_budget": "20m",
                "write_paths": [],
            },
        },
    )


def _red_base_manifest(base_log: str) -> str:
    """A manifest recording a red baseline and a head arm complete on it.

    Both arms declare their runs complete and the baseline fails the one id the
    head log also fails, so the head added nothing and its non-zero exit is the
    delta verdict rather than a failure.
    """
    baseline = {
        "revision": _BASE_SHA,
        "command": _COMMAND,
        "exit_status": 1,
        "log_path": base_log,
        "log_digest": "",
        "completed": True,
        "failure_count": 1,
        "failure_ids": [_BASE_FAILURE],
    }
    after = {
        "revision": _HEAD_SHA,
        "command": _COMMAND,
        "exit_status": 1,
        "log_path": "",
        "log_digest": "sha256:head-suite",
        "completed": True,
        "failure_count": 1,
        "failure_ids": [_BASE_FAILURE],
    }
    return (
        "node: gate-log-agreement\n"
        "status: complete\n"
        f"baseline_suite: {json.dumps(baseline)}\n"
        f"after_suite: {json.dumps(after)}\n"
    )


def _complete_arguments(
    run_id: str,
    repository: Path,
    log_path: str,
    *,
    exit_status: int = _EXIT_ZERO,
    waive_review: bool = False,
) -> list[str]:
    arguments = [
        "crew",
        "complete",
        # Completion queues a promotion request by default; --wait carries it
        # out in this call, which is what makes the verdict and its refusal
        # observable to the assertion below.
        "--wait",
        "--run",
        run_id,
        "--gate",
        "passed",
        "--checkout-path",
        str(repository),
        "--no-commit",
        "report-only fixture",
        "--gate-command",
        _COMMAND,
        "--gate-exit-status",
        str(exit_status),
        "--gate-log-path",
        log_path,
    ]
    if waive_review:
        # A run whose fresh manifest makes the row scoreable owes a stored
        # review; these cases measure the gate log, not the review.
        arguments += [
            "--waive-unreviewed-promotion",
            "a report-only fixture with no review store",
        ]
    return arguments


def _cited_payload(result) -> dict:
    """The outcome a completion receipt cites, read back from its record file.

    A completion reply is bounded: it carries the outcome's link rather than the
    whole document, and an outcome too large for the reply budget is written to
    the file the link names instead of being cut. The assertions below are about
    the gate and its log, so they read the payload the receipt cites — resolved
    through the run's archive, where a completed promotion moves the directory
    the file was written into.
    """
    receipt = json.loads(result.output)
    cited = resolve_run_path(receipt["record_path"])
    return json.loads(cited.read_text(encoding="utf-8"))


def _refusal_text(result) -> str:
    """The refusal a completion receipt carries whole, wherever the reply puts it."""
    payload = _cited_payload(result)
    for key in ("detail", "error", "reason"):
        if payload.get(key):
            return str(payload[key])
    raise AssertionError(f"receipt carries no refusal: {payload}")


def _assert_cites_the_recorded_copy(
    record: dict, run_id: str, source: Path
) -> None:
    """The row cites a log inside the run directory whose bytes equal the source.

    Promotion copies the cited log into the run directory so the row names a
    path that outlives the worktree and the reaper, rather than the citation the
    caller supplied. The durable claim is both halves together: the path lies
    inside that directory, and the bytes at it are the ones that were cited.

    A completed promotion archives the run's own directory, so the stored
    citation names the live directory the copy was written into while that
    directory now sits under ``archive/runs``. ``resolve_run_path`` is how every
    reader follows that move, so the citation is resolved that way here before
    the directory it names is compared.
    """
    citation = Path(record["gate_check"]["log_path"])
    resolved = resolve_run_path(citation)
    assert resolved.parent == run_dir(run_id)
    assert resolved.name == "gate.log"
    assert resolved.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


# ── An empty cited log refuses a passing gate ───────────────────────────────


def test_promotion_refuses_a_passing_gate_whose_cited_log_is_empty(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120000000000-empty"
    _write_pointer(run_id, repository)
    empty_log = tmp_path / "empty-gate.log"
    empty_log.write_text("", encoding="utf-8")

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(empty_log))
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "is empty" in refusal
    # The refusal names which of the three shapes it found.
    assert "Found: an empty log" in refusal
    # ... and the resolving verb.
    assert "Re-run the check and cite its full captured output" in refusal
    # A refusal must not have consumed the pointer.
    assert pointer_path(run_id).is_file()


def test_empty_log_of_whitespace_only_refuses_like_no_content(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120100000000-whitespace"
    _write_pointer(run_id, repository)
    blank_log = tmp_path / "blank-gate.log"
    blank_log.write_text("  \n\t\n  \n", encoding="utf-8")

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(blank_log))
    )

    assert result.exit_code != 0
    assert "Found: an empty log" in _refusal_text(result)


# ── A recorded exit status that contradicts the asserted one refuses ──────────


def test_promotion_refuses_a_recorded_exit_status_that_contradicts_the_assertion(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120200000000-exit-mismatch"
    _write_pointer(run_id, repository)
    failing_log = tmp_path / "failing-gate.log"
    failing_log.write_text(
        "payload before the shell's own record\nEXIT=2\n", encoding="utf-8"
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(run_id, repository, str(failing_log), exit_status=0),
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "records EXIT=2" in refusal
    assert "Found: a recorded exit status that contradicts the asserted one" in refusal
    assert "Re-run the check and cite its log" in refusal
    assert pointer_path(run_id).is_file()


def test_an_agreeing_recorded_exit_status_does_not_refuse(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120300000000-exit-agree"
    _write_pointer(run_id, repository)
    passing_log = tmp_path / "passing-gate.log"
    passing_log.write_text("36 passed in 1.0s\nEXIT=0\n", encoding="utf-8")

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(passing_log))
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    stored = record["gate_check"]
    assert stored["exit_status"] == 0
    _assert_cites_the_recorded_copy(record, run_id, passing_log)


# ── The captured exit sentinel is read by value, not by presence ────────────


def test_a_recorded_executed_exit_beside_a_quoted_diagnostic_is_accepted(
    repository: Path, tmp_path: Path
) -> None:
    # A terminal EXIT=<n> capture record is positive evidence the cited command
    # executed, because writing it means the shell returned from the command.
    # A quoted "command not found" diagnostic beside such a record is fixture
    # text — a test printing the shell's diagnostic into captured output — not
    # proof the cited command never ran, and a passing verdict beside a zero
    # status is the pair the record agrees with, so the promotion is accepted.
    run_id = "r-20260919T120300000000-executed-exit"
    _write_pointer(run_id, repository)
    executed_log = tmp_path / "executed-exit-gate.log"
    executed_log.write_text(
        "tests/test_crew_gate_log_agrees.py::test_a_command_that_is_missing\n"
        "bash: line 1: rekon crew frobnicate: command not found\n"
        "1 passed in 0.4s\n"
        "EXIT=0\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(run_id, repository, str(executed_log), exit_status=0),
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
    assert record["gate_check"]["exit_status"] == 0
    _assert_cites_the_recorded_copy(record, run_id, executed_log)
    # The accepted promotion consumed the pointer as usual.
    assert not pointer_path(run_id).exists()


@pytest.mark.parametrize(
    ("run_id", "unexecuted_exit"),
    [
        ("r-20260919T120400000000-exit-126", 126),
        ("r-20260919T120500000000-exit-127", 127),
    ],
    ids=["found-but-cannot-run", "not-found"],
)
def test_a_recorded_unexecuted_exit_beside_a_quoted_diagnostic_is_refused(
    repository: Path, tmp_path: Path, run_id: str, unexecuted_exit: int
) -> None:
    # 126 and 127 are the statuses that assert the shell could not execute the
    # cited command at all — 126 for one it found but could not run, 127 for a
    # command it could not find. A terminal record carrying either is a
    # statement that the command never ran rather than a record that it did, so
    # the diagnostic is the whole evidence and the refusal must stand, naming
    # the matched line and its one-based line number.
    _write_pointer(run_id, repository)
    never_ran_log = tmp_path / "unexecuted-exit-gate.log"
    never_ran_log.write_text(
        "bash: line 1: rekon crew frobnicate: command not found\n"
        f"EXIT={unexecuted_exit}\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(
            run_id, repository, str(never_ran_log), exit_status=unexecuted_exit
        ),
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "Found: no evidence the command ran" in refusal
    assert "diagnostic at line 1" in refusal
    assert "bash: line 1: rekon crew frobnicate: command not found" in refusal
    assert pointer_path(run_id).is_file()


# ── A log showing the command never ran refuses ─────────────────────────────


def test_promotion_refuses_a_log_showing_the_command_never_ran(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120400000000-not-found"
    _write_pointer(run_id, repository)
    not_found_log = tmp_path / "not-found-gate.log"
    not_found_log.write_text(
        "bash: line 1: rekon crew frobnicate: command not found\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(not_found_log))
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "command not found" in refusal
    assert "Found: no evidence the command ran" in refusal
    assert "Re-run the check and cite its log" in refusal
    assert pointer_path(run_id).is_file()


def test_recorded_pair_of_exit_zero_beside_a_command_not_found_log_is_refused(
    repository: Path, tmp_path: Path
) -> None:
    # A bare shell diagnostic cannot evidence success merely because the
    # promotion call asserts an exit status of zero.
    run_id = "r-20260908T120500000000-recorded-pair"
    _write_pointer(run_id, repository)
    contradictory_log = tmp_path / "recorded-pair-gate.log"
    contradictory_log.write_text(
        "bash: line 1: crew complete --gate passed: command not found\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(run_id, repository, str(contradictory_log), exit_status=0),
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "command not found" in refusal
    assert "Found: no evidence the command ran" in refusal


def test_command_not_found_at_the_head_without_a_summary_names_the_line(
    repository: Path, tmp_path: Path
) -> None:
    # The diagnostic is the log's only content, so it is the whole evidence and
    # the command never ran. The refusal must point at the matched line so the
    # author does not have to search the log for it.
    run_id = "r-20260919T120000000000-head-line"
    _write_pointer(run_id, repository)
    not_found_log = tmp_path / "head-line-gate.log"
    not_found_log.write_text(
        "bash: line 1: rekon crew frobnicate: command not found\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(not_found_log))
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "Found: no evidence the command ran" in refusal
    assert "diagnostic at line 1" in refusal
    assert "bash: line 1: rekon crew frobnicate: command not found" in refusal
    assert pointer_path(run_id).is_file()


def test_a_capture_recording_exit_127_for_the_diagnostic_is_still_refused(
    repository: Path, tmp_path: Path
) -> None:
    # The capture convention writes the shell's own status after the command.
    # A status of 127 says the shell could not find the command to execute it,
    # so a worker honestly recording it and still asserting a pass has no
    # positive record and the refusal must still stand.
    run_id = "r-20260919T120200000000-exit-127"
    _write_pointer(run_id, repository)
    never_ran_log = tmp_path / "exit-127-gate.log"
    never_ran_log.write_text(
        "bash: line 1: rekon crew frobnicate: command not found\nEXIT=127\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(run_id, repository, str(never_ran_log), exit_status=127),
    )

    assert result.exit_code != 0
    refusal = _refusal_text(result)
    assert "Found: no evidence the command ran" in refusal
    assert "diagnostic at line 1" in refusal
    assert pointer_path(run_id).is_file()


def test_fixture_command_not_found_beside_a_passing_summary_is_accepted(
    repository: Path, tmp_path: Path
) -> None:
    # A test fixture that deliberately runs a misspelled command prints the
    # shell's diagnostic into captured stdout. The log's own runner summary is
    # positive evidence the check executed, so the quoted diagnostic in the
    # middle of a real run must not refuse the promotion.
    run_id = "r-20260919T120100000000-fixture-summary"
    _write_pointer(run_id, repository)
    captured_log = tmp_path / "fixture-summary-gate.log"
    captured_log.write_text(
        "tests/test_crew_gate_log_agrees.py::test_a_command_that_is_missing\n"
        "bash: line 1: rekon crew frobnicate: command not found\n"
        "=== 518 passed, 20 failed, 2 skipped in 91.2s ===\n"
        "EXIT=0\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(captured_log))
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
    _assert_cites_the_recorded_copy(record, run_id, captured_log)
    # The agreeing promotion consumed the pointer as usual.
    assert not pointer_path(run_id).exists()


def test_a_delta_judged_pass_with_a_quoted_diagnostic_is_accepted(
    repository: Path, tmp_path: Path
) -> None:
    # A gate judged by its delta against a red base legitimately records a
    # non-zero exit: the base already fails, and the head adds nothing to it.
    # Its captured log quotes the shell's own "command not found" diagnostic
    # from a fixture, so both conjuncts of the old negative-signature check
    # hold on a run that passed. The runner's own summary and the delta receipt
    # are positive records that the command ran and measured zero added, so the
    # promotion is accepted.
    run_id = "r-20260919T121000000000-delta-pass-with-diagnostic"
    base_log = tmp_path / "delta-base.log"
    _write_pointer(run_id, repository, _red_base_manifest(str(base_log)))
    head_log = tmp_path / "delta-head-with-diagnostic.log"
    head_log.write_text(
        f"FAILED {_BASE_FAILURE} - AssertionError: boom\n"
        "tests/test_crew_gate_log_agrees.py::test_a_command_that_is_missing\n"
        "bash: line 1: rekon crew frobnicate: command not found\n"
        "1 failed, 31 passed in 12.4s\n"
        "EXIT=1\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        _complete_arguments(
            run_id,
            repository,
            str(head_log),
            exit_status=1,
            waive_review=True,
        ),
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
    assert record["gate_check"]["exit_status"] == 1
    _assert_cites_the_recorded_copy(record, run_id, head_log)


@pytest.mark.parametrize(
    "later_content",
    [
        'assert "command not found" in result.output',
        'diagnostic_fixture = "bash: missing-command: command not found"',
    ],
    ids=["quoted-assertion", "fixture-content"],
)
def test_positive_exit_record_outranks_command_not_found_text_in_runner_output(
    repository: Path, tmp_path: Path, later_content: str
) -> None:
    run_id = "r-20260915T100000000000-positive-record"
    _write_pointer(run_id, repository)
    passing_log = tmp_path / "passing-with-quoted-diagnostic.log"
    passing_log.write_text(
        "tests/test_crew_gate_log_agrees.py 13 passed in 0.4s\n"
        f"{later_content}\n"
        "EXIT=0\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(passing_log))
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
    assert record["gate_check"]["exit_status"] == 0


# ── An agreeing log and command land unchanged ─────────────────────────────


def test_promotion_whose_log_and_command_agree_lands_unchanged(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120600000000-agree"
    _write_pointer(run_id, repository)
    passing_log = tmp_path / "agreeing-gate.log"
    passing_log.write_text(
        "tests/test_crew_gate_log_agrees.py 12 passed in 0.4s\nEXIT=0\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(passing_log))
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
    assert record["gate_check"]["command"] == _COMMAND
    assert record["gate_check"]["exit_status"] == 0
    _assert_cites_the_recorded_copy(record, run_id, passing_log)
    # The agreeing promotion consumed the pointer as usual.
    assert not pointer_path(run_id).exists()


# ── A non-passing verdict is unaffected ─────────────────────────────────────


def test_a_non_passing_verdict_beside_a_contradictory_log_is_unaffected(
    repository: Path, tmp_path: Path
) -> None:
    run_id = "r-20260908T120700000000-not-passed"
    _write_pointer(run_id, repository)
    contradictory_log = tmp_path / "non-passing-gate.log"
    contradictory_log.write_text(
        "bash: line 1: rekon crew frobnicate: command not found\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        cli_main,
        [
            "crew",
            "complete",
            "--wait",
            "--run",
            run_id,
            "--gate",
            "failed",
            "--failure-classification",
            "work-rejected",
            "--outcome",
            "the check could not run; the gate is failed",
            "--checkout-path",
            str(repository),
            "--gate-command",
            _COMMAND,
            "--gate-exit-status",
            "2",
            "--gate-log-path",
            str(contradictory_log),
        ],
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "failed"
    # A failing verdict already carries its failure in its outcome, so the
    # contradictory log adds no new information to refuse on.
    assert record["gate_check"]["exit_status"] == 2


# ── A log path that cannot be read is not this check's refusal ─────────────


def test_a_cited_log_path_that_cannot_be_read_is_left_to_the_promotion(
    repository: Path, tmp_path: Path
) -> None:
    # Promotion may run from a machine the worker's log never reached, so a
    # log path that does not resolve here has no text to contradict the
    # verdict and must not turn a passing promotion into a refusal.
    run_id = "r-20260908T120800000000-missing-log"
    _write_pointer(run_id, repository)
    missing_log = tmp_path / "never-written-gate.log"

    result = CliRunner().invoke(
        cli_main, _complete_arguments(run_id, repository, str(missing_log))
    )

    assert result.exit_code == 0, result.output
    record = _cited_payload(result)["record"]
    assert record["gate"] == "passed"
