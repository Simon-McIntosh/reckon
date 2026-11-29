"""A landing measures what the run changed, not the primary commits it merged.

A worker that merges the primary branch into its worktree carries every primary
commit it took in. Diffed from the revision the run was dispatched at, those
commits read as the run's own change: on 29 November two deliveries that changed
four paths each were charged two hundred, their importer population grew to
1,906 test files, and both landings were refused when that population ran past
its arm's time limit. The diff now starts at the head's common ancestor with
the primary revision, so only the run's own paths are measured.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from reckon.crew import landing_measure


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "user.name", "tester")
    base = _commit(repo, "seed.py", "SEED = 0\n")
    return repo, base


def test_a_run_that_merged_the_primary_is_charged_only_its_own_paths(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "run", base)
    _commit(repo, "pkg/own.py", "OWN = 1\n")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "pkg/landed_elsewhere.py", "ELSEWHERE = 1\n")
    _git(repo, "checkout", "-q", "run")
    _git(repo, "merge", "-q", "--no-edit", "main")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "pkg/later.py", "LATER = 1\n")
    primary = _git(repo, "rev-parse", "HEAD")

    charged = landing_measure.delivered_paths(repo, base, head)
    own = landing_measure.delivered_paths(repo, base, head, primary=primary)

    assert charged == ["pkg/landed_elsewhere.py", "pkg/own.py"]
    assert own == ["pkg/own.py"]


def test_a_run_that_never_merged_the_primary_keeps_its_base(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "run", base)
    _commit(repo, "pkg/own.py", "OWN = 1\n")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "pkg/later.py", "LATER = 1\n")
    primary = _git(repo, "rev-parse", "HEAD")

    assert landing_measure.delivered_paths(repo, base, head, primary=primary) == [
        "pkg/own.py"
    ]


def test_a_base_off_the_primary_history_is_kept(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side", base)
    side = _commit(repo, "pkg/side.py", "SIDE = 1\n")
    _git(repo, "checkout", "-q", "-b", "run", side)
    _commit(repo, "pkg/own.py", "OWN = 1\n")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    primary = _commit(repo, "pkg/later.py", "LATER = 1\n")

    # The common ancestor lies behind the run's base, so the base stands.
    assert landing_measure.delivered_paths(repo, side, head, primary=primary) == [
        "pkg/own.py"
    ]


def test_the_sweep_names_its_node_by_the_short_name(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class Finished:
        returncode = 0
        stdout = "4242\n"
        stderr = ""

    def runner(argv, **_options):
        calls.append(list(argv))
        return Finished()

    log = tmp_path / "arm.log"
    log.write_text("", encoding="utf-8")
    landing_measure._submit_delayed_sweep(
        "98dci4-clu-3141.iter.org",
        limit_seconds=1800,
        partition="all_debug",
        source=tmp_path,
        log_path=log,
        runner=runner,
        env={},
    )
    assert "--nodelist=98dci4-clu-3141" in calls[0]
    assert "scheduled as job 4242" in log.read_text(encoding="utf-8")
