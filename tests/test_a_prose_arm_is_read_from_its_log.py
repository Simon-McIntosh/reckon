"""A suite arm written as prose is read from the headed, terminated log it cites.

Workers recorded suite arms as sentences — "base arm at <rev>: 32 failed, 1137
passed, EXIT=1, log logs/base.log" — and the station refused each one as missing
evidence, re-filing it every few minutes, although the cited log already held
the revision, the command, the FAILED ids and the terminal EXIT= line a JSON arm
would have supplied. The prose form is read from that log; a prose arm whose log
is missing, unheaded or unterminated is refused naming the part; and a JSON arm
is read exactly as before.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew.promotion_records import _evaluate_suite_delta
from reckon.crew.runs import _write_json, pointer_path

RUN_ID = "r-prose-arm"
SUITE_TEMPLATE = (
    "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q {node_test_files}"
)
TEST_FILE = "tests/test_alpha.py"
BASE_FAILURE = "tests/test_alpha.py::test_alpha"
ADDED_FAILURE = "tests/test_alpha.py::test_added"


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _command() -> str:
    return SUITE_TEMPLATE.replace("{node_test_files}", TEST_FILE)


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    return config_home


@pytest.fixture()
def tree(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A run's worktree whose head moved from a base through one code commit."""
    main = tmp_path / "main"
    (main / "tests").mkdir(parents=True)
    (main / TEST_FILE).write_text("def test_observation():\n    assert True\n")
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "worker@example.invalid")
    _git(main, "config", "user.name", "Worker")
    _git(main, "add", "tests")
    _git(main, "commit", "-q", "-m", "base")
    base = _git(main, "rev-parse", "HEAD")
    worktree = tmp_path / "run-worktree"
    _git(main, "worktree", "add", "-q", "--detach", str(worktree), base)
    (worktree / "reckon").mkdir(parents=True, exist_ok=True)
    (worktree / "reckon" / "alpha.py").write_text("VALUE = 1\n")
    _git(worktree, "add", "reckon")
    _git(worktree, "commit", "-q", "-m", "code")
    head = _git(worktree, "rev-parse", "HEAD")
    return worktree, main, base, head


def _log(
    revision: str,
    *,
    failure_ids: list[str],
    command: str | None = None,
    headed: bool = True,
    terminated: bool = True,
) -> str:
    """A pytest capture in the convention a landing arm writes."""
    lines: list[str] = []
    if headed:
        lines.append(f"# revision: {revision}")
        lines.append(f"# command: {command or _command()}")
    lines.append(
        "============================= test session starts =============================="
    )
    lines.extend(f"FAILED {failure} - AssertionError: nope" for failure in failure_ids)
    passed = 3 if failure_ids else 4
    failed = len(failure_ids)
    lines.append(
        "=========================== short test summary info ============================"
    )
    lines.extend(f"FAILED {failure} - AssertionError: nope" for failure in failure_ids)
    lines.append(f"{failed} failed, {passed} passed in 0.10s")
    if terminated:
        lines.append(f"EXIT={1 if failure_ids else 0}")
    return "\n".join(lines) + "\n"


def _manifest(
    path: Path,
    baseline: str,
    after: str,
) -> None:
    path.write_text(
        "\n".join(
            [
                "node: node-a",
                "status: complete",
                f"baseline_suite: {baseline}",
                f"after_suite: {after}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _record(
    tmp_path: Path,
    worktree: Path,
    repo: Path,
    base: str,
    *,
    manifest: Path,
) -> dict[str, object]:
    return {
        "run_id": RUN_ID,
        "suite_command": SUITE_TEMPLATE,
        "worktree": str(worktree),
        "repo": str(repo),
        "base_sha": base,
        "role": "implement",
        "manifest_path": str(manifest),
        "node": {"write_paths": [TEST_FILE]},
    }


@pytest.fixture(autouse=True)
def _live_pointer(crew_home: Path) -> None:
    """A refusal amends the run's live pointer, so the pointer must exist."""
    _write_json(
        pointer_path(RUN_ID),
        {"run_id": RUN_ID, "node": {"id": "node-a", "write_paths": [TEST_FILE]}},
    )


def _json_arm(revision: str, failure_ids: list[str]) -> dict[str, object]:
    return {
        "revision": revision,
        "command": _command(),
        "exit_status": 1 if failure_ids else 0,
        "log_path": f"/durable/{revision}.log",
        "completed": True,
        "failure_count": len(failure_ids),
        "failure_ids": list(failure_ids),
    }


def test_prose_arms_promote_with_the_same_delta_as_json_arms(
    tmp_path: Path, crew_home: Path, tree: tuple[Path, Path, str, str]
) -> None:
    """The prose pair is read from its logs and measures the JSON pair's delta."""
    worktree, repo, base, head = tree
    run_dir = tmp_path / "run"
    logs = run_dir / "logs"
    logs.mkdir(parents=True)
    (logs / "base.log").write_text(
        _log(base, failure_ids=[BASE_FAILURE]), encoding="utf-8"
    )
    (logs / "head.log").write_text(
        _log(head, failure_ids=[BASE_FAILURE]), encoding="utf-8"
    )
    manifest = run_dir / "manifest.md"
    _manifest(
        manifest,
        f"base arm at {base}: 1 failed, 3 passed, EXIT=1, log logs/base.log",
        f"head arm at {head}: 1 failed, 3 passed, EXIT=1, log logs/head.log",
    )
    prose = _evaluate_suite_delta(
        RUN_ID,
        _record(tmp_path, worktree, repo, base, manifest=manifest),
        waiver_reason="",
    )

    _manifest(
        manifest,
        json.dumps(_json_arm(base, [BASE_FAILURE])),
        json.dumps(_json_arm(head, [BASE_FAILURE])),
    )
    as_json = _evaluate_suite_delta(
        RUN_ID,
        _record(tmp_path, worktree, repo, base, manifest=manifest),
        waiver_reason="",
    )

    assert prose["status"] == "clean"
    assert prose["added_failure_ids"] == []
    assert prose["baseline_suite"]["revision"] == base
    assert prose["baseline_suite"]["command"] == _command()
    assert prose["after_suite"]["revision"] == head
    assert prose["after_suite"]["command"] == _command()
    assert prose["added_failure_ids"] == as_json["added_failure_ids"]
    assert (
        prose["baseline_suite"]["failure_ids"]
        == as_json["baseline_suite"]["failure_ids"]
    )


def test_a_prose_head_that_adds_a_failure_is_refused_from_its_log(
    tmp_path: Path, crew_home: Path, tree: tuple[Path, Path, str, str]
) -> None:
    """The prose pair keeps the JSON pair's refusal: the added id is named."""
    worktree, repo, base, head = tree
    run_dir = tmp_path / "run"
    logs = run_dir / "logs"
    logs.mkdir(parents=True)
    (logs / "base.log").write_text(
        _log(base, failure_ids=[BASE_FAILURE]), encoding="utf-8"
    )
    (logs / "head.log").write_text(
        _log(head, failure_ids=[BASE_FAILURE, ADDED_FAILURE]), encoding="utf-8"
    )
    manifest = run_dir / "manifest.md"
    _manifest(
        manifest,
        f"base arm at {base}: 1 failed, 3 passed, EXIT=1, log logs/base.log",
        f"head arm at {head}: 2 failed, 2 passed, EXIT=1, log logs/head.log",
    )

    with pytest.raises(ledger.SuiteDeltaError) as refused:
        _evaluate_suite_delta(
            RUN_ID,
            _record(tmp_path, worktree, repo, base, manifest=manifest),
            waiver_reason="",
        )

    assert ADDED_FAILURE in refused.value.added_failure_ids


@pytest.mark.parametrize(
    ("arm", "expected"),
    [
        ("a log that is not there: log logs/absent.log", "baseline_suite.log"),
        ("a log with no header: log logs/unheaded.log", "baseline_suite.log_revision"),
        ("a log cut short: log logs/unterminated.log", "baseline_suite.log_exit"),
    ],
)
def test_a_prose_arm_that_cannot_be_read_is_refused_naming_the_part(
    tmp_path: Path,
    crew_home: Path,
    tree: tuple[Path, Path, str, str],
    arm: str,
    expected: str,
) -> None:
    """A missing, unheaded or unterminated log is refused naming what is missing."""
    worktree, repo, base, head = tree
    run_dir = tmp_path / "run"
    logs = run_dir / "logs"
    (logs).mkdir(parents=True)
    (logs / "head.log").write_text(
        _log(head, failure_ids=[BASE_FAILURE]), encoding="utf-8"
    )
    (logs / "unheaded.log").write_text(
        _log(base, failure_ids=[BASE_FAILURE], headed=False), encoding="utf-8"
    )
    (logs / "unterminated.log").write_text(
        _log(base, failure_ids=[BASE_FAILURE], terminated=False), encoding="utf-8"
    )
    manifest = run_dir / "manifest.md"
    _manifest(
        manifest,
        arm,
        f"head arm at {head}: 1 failed, 3 passed, EXIT=1, log logs/head.log",
    )

    with pytest.raises(ledger.SuiteDeltaError) as refused:
        _evaluate_suite_delta(
            RUN_ID,
            _record(tmp_path, worktree, repo, base, manifest=manifest),
            waiver_reason="",
        )

    assert expected in refused.value.missing_fields


def test_a_json_arm_is_unaffected(
    tmp_path: Path, crew_home: Path, tree: tuple[Path, Path, str, str]
) -> None:
    """The JSON form is read exactly as it always was."""
    worktree, repo, base, head = tree
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    manifest = run_dir / "manifest.md"
    _manifest(
        manifest,
        json.dumps(_json_arm(base, [BASE_FAILURE])),
        json.dumps(_json_arm(head, [BASE_FAILURE])),
    )

    delta = _evaluate_suite_delta(
        RUN_ID,
        _record(tmp_path, worktree, repo, base, manifest=manifest),
        waiver_reason="",
    )

    assert delta["status"] == "clean"
    assert delta["added_failure_ids"] == []
