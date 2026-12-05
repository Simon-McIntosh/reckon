"""One refused landing owes one item, however many readings report it.

A refused landing is recorded twice: the lander writes ``admission_landing`` on
the promotion request records the same attempt as failed. Both readings used to
reach the session as separate duties, so a coordinator answering one fact spent
an action on it twice. The station's own sweep failure is a different cause and
keeps its own row.

The negative control is this module against the base revision, where the
refused landing is listed twice.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reckon.crew import (
    obligations,
    promotion_requests,
    runs,
    station_obligations,
    station_store,
)

PROJECT = "one-item-fixture"
SESSION = "owner"
RUN = "r-refused-landing"
GUARD = "promote: missing exit_status"
REMEDY = "write a terminal EXIT record into the gate log"
ERROR = "the delivered head's own suite fails"
NOW = datetime(2026, 12, 5, 2, 0, tzinfo=UTC)


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path | str]:
    """A delivered run whose landing the lander refused, still unmerged."""
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    plan = repo / "docs" / "plans" / "delivery-plan.html"
    plan.parent.mkdir(parents=True)
    state = repo / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}})
    )
    scripts = repo / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    (repo / "marker.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "marker.txt", "docs", "skills")
    _git(repo, "commit", "-q", "-m", "chore: seed fixture")
    base = _git(repo, "rev-parse", "HEAD")
    # The delivery is a commit on the run's own branch, so the run's tree
    # carries the head while the primary branch does not.
    worktree = tmp_path / "run-worktree"
    _git(repo, "worktree", "add", "-q", "-b", "delivery", str(worktree))
    (worktree / "marker.txt").write_text("delivered\n", encoding="utf-8")
    _git(worktree, "add", "marker.txt")
    _git(worktree, "commit", "-q", "-m", "feat: deliver marker")
    head = _git(worktree, "rev-parse", "HEAD")
    manifest = runs.run_dir(RUN) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        "\n".join(
            (
                "node: implementation",
                "status: complete",
                f"commits: [{head}]",
                "",
            )
        ),
        encoding="utf-8",
    )
    runs._write_json(
        runs.pointer_path(RUN),
        {
            "run_id": RUN,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repo),
            "worktree": str(worktree),
            "base_sha": base,
            "suite_command": "true",
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "manifest_path": str(manifest),
            "node": {"id": "implementation", "write_paths": ["marker.txt"]},
        },
    )
    return {"repo": repo, "worktree": worktree, "head": head, "base": base}


def _refuse_the_landing(head: str) -> None:
    """Record the lander's refusal exactly as ``land_once`` writes it."""
    runs._mutate_pointer(
        RUN,
        lambda pointer: {
            **pointer,
            "admission_landing": {
                "status": "refused",
                "head": head,
                "guard": GUARD,
                "remedy": REMEDY,
            },
        },
    )


def _record_a_failed_promotion(error: str = ERROR) -> None:
    """Record the promotion reading of the same attempt as failed."""
    path = promotion_requests._request_path(RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": RUN,
                "project": PROJECT,
                "session": SESSION,
                "phase": promotion_requests.FAILED,
                "error": error,
                "finished_at": "2026-12-05T01:55:00+00:00",
            }
        ),
        encoding="utf-8",
    )


def _landing_cause_rows(view: dict) -> list[dict]:
    return [
        item
        for item in view["obligations"]
        if item.get("run_id") == RUN
        and item.get("kind") in {"landing-refused", "promotion-failed"}
    ]


def test_the_landing_and_promotion_readings_are_one_item(
    delivery: dict[str, Path | str],
) -> None:
    _refuse_the_landing(str(delivery["head"]))
    _record_a_failed_promotion()

    view = obligations.obligations(PROJECT, SESSION)

    rows = _landing_cause_rows(view)
    assert [row["kind"] for row in rows] == ["landing-refused"], rows
    assert GUARD in rows[0]["reason"]
    assert REMEDY in rows[0]["reason"]


def test_a_promotion_reading_alone_keeps_its_own_item(
    delivery: dict[str, Path | str],
) -> None:
    """The fold drops a duplicate, never the only duty that names the run."""
    _record_a_failed_promotion()

    view = obligations.obligations(PROJECT, SESSION)

    rows = _landing_cause_rows(view)
    assert [row["kind"] for row in rows] == ["promotion-failed"], rows
    assert ERROR in rows[0]["reason"]


def test_the_published_slice_folds_the_sweep_separately_and_keeps_the_row(
    delivery: dict[str, Path | str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The published slice matches the derivation, and the sweep row stands."""
    _refuse_the_landing(str(delivery["head"]))
    _record_a_failed_promotion()
    monkeypatch.setattr(
        station_obligations,
        "follower_rows",
        lambda project: [{"session": SESSION, "live": True}],
    )
    store = station_store.StationStore(tmp_path / "runtime")
    store.connect()
    try:
        station_obligations.refresh(
            store,
            project=PROJECT,
            changed=True,
            now=NOW,
            sweep_failures={
                SESSION: [{"run_id": RUN, "error": "sweep could not read the run"}]
            },
        )
        stored = store.read_obligation(SESSION)
        assert stored is not None
        document = station_obligations.stored_document(stored) or {}
        rows = [
            row for row in document.get("obligations") or () if row.get("run_id") == RUN
        ]
    finally:
        store.close()

    kinds = sorted(str(row.get("kind") or "") for row in rows)
    assert kinds == ["landing-refused", "sweep-failed"], kinds
    landing = next(row for row in rows if row["kind"] == "landing-refused")
    assert GUARD in str(landing.get("reason") or "")
