"""A delivery its coordinator deferred is never landed by an automatic pass.

A coordinator can leave a delivered run unmerged on purpose and record the
deferral two ways: an acknowledgement of the run's landing obligation
(``crew ack --run`` with an ``--until`` instant) or a delivery hold
(``crew hold``). Neither is a judgement a landing pass may retry; both defer
the landing until they are released or expire.

These cases drive a promoted run whose landing is pending against both
automatic doors — the pending-landing pass and the admission landing pass — on
a temporary crew home and repository:

* an acknowledged run is merged by neither pass, and each pass reports it
  skipped, naming the acknowledgement;
* a promoted run keeps no live pointer once promotion deletes it, so its
  deferral filed under the crew home is the only record left, and the pass
  must read that file or the delivery lands anyway;
* a held run is merged by neither pass; releasing the hold lets the next pass
  merge it;
* once the acknowledgement's ``--until`` instant passes, the next pass merges
  the run.

The negative control is the first case at the base revision: the acknowledged
run is merged by the pending-landing pass, because that pass reads the hold but
not the acknowledgement.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import _plan_html, ledger
from reckon.crew import (
    landing_measure,
    obligations,
    pending_landing,
    queue_landing,
    resume,
    runs,
)
from reckon.crew import (
    review as review_module,
)

PROJECT = "deferred-fixture"
PLAN = "delivery-plan"
SESSION = "owner"
RUN = "r-deferred-delivery"
SUITE = "python -m pytest -q tests/test_alpha.py"


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _write_plan(repo: Path) -> None:
    path = repo / "docs" / "plans" / f"{PLAN}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    authored = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        '<title>Delivery plan</title></head><body><main class="plan-doc">'
        '<h2 id="s1">One section</h2><p>The section body.</p>'
        "</main></body></html>"
    )
    path.write_text(
        _plan_html.write_state(
            authored,
            {
                "project": PROJECT,
                "type": "plan",
                "slug": PLAN,
                "title": "Delivery plan",
                "status": "active",
                "modified": "2026-11-13",
                "version": 0,
                "section_declarations": {"s1": "implementable"},
                "sections": [
                    {
                        "id": "s1",
                        "effort_hours": 1.0,
                        "capability": {
                            "version": "1.0",
                            "class": "general",
                            "requirements": {
                                "reasoning": "standard",
                                "verification": "strict",
                                "risk": "low",
                            },
                        },
                        "attempts": 1,
                        "status": "implementable",
                        "links": [],
                    }
                ],
            },
        ),
        encoding="utf-8",
    )


class _Yield:
    def __init__(self, tree: Path) -> None:
        self._tree = tree

    def __enter__(self) -> Path:
        return self._tree

    def __exit__(self, *_exc) -> None:
        return None


def _completed(argv, code: int = 0, output: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, code, output, "")


def _store_review(*, base: str, head: str) -> dict:
    text = "\n".join(
        f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
    )
    parsed = review_module.parse_review(text)
    parsed.update(
        {
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": "review-of-delivery",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(parsed)
    return parsed


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    scratch_root = tmp_path / "scratch-root"
    scratch_root.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    _write_plan(repo)
    state = repo / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}), encoding="utf-8"
    )
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_alpha.py").write_text(
        "def test_real():\n    pass\n", encoding="utf-8"
    )
    module = repo / "reckon" / "crew"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("", encoding="utf-8")
    (module / "queue_landing.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "docs", "tests", "reckon")
    _git(repo, "commit", "-q", "-m", "chore: seed fixture")
    base = _git(repo, "rev-parse", "HEAD")
    worktree = tmp_path / "worker"
    _git(repo, "worktree", "add", "--detach", str(worktree), base)
    (worktree / "reckon" / "crew" / "queue_landing.py").write_text(
        "VALUE = 2\n", encoding="utf-8"
    )
    _git(worktree, "add", "reckon")
    _git(worktree, "commit", "-q", "-m", "feat: change the module")
    head = _git(worktree, "rev-parse", "HEAD")
    manifest = runs.run_dir(RUN) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        "\n".join(
            (
                "node: implementation",
                "status: complete",
                f"commits: [{head}]",
                "baseline_suite: "
                + json.dumps(
                    {
                        "revision": base,
                        "command": SUITE,
                        "exit_status": 0,
                        "completed": True,
                        "failure_ids": [],
                    }
                ),
                "after_suite: "
                + json.dumps(
                    {
                        "revision": head,
                        "command": SUITE,
                        "exit_status": 0,
                        "completed": True,
                        "failure_ids": [],
                    }
                ),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    # The node names no plan section, so a finished landing declares nothing;
    # this case is about whether the merge happens at all.
    pointer = {
        "run_id": RUN,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repo),
        "worktree": str(worktree),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "phase": "complete",
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": PLAN,
            "section": "",
            "role": "implement",
            "write_paths": ["reckon/crew/queue_landing.py"],
        },
        "dispatched_at": datetime.now(UTC).isoformat(),
        "base_sha": base,
        "suite_command": SUITE,
    }
    runs._write_json(runs.pointer_path(RUN), pointer)
    # A promoted run: its ledger row names the delivered head, and its landing
    # is still pending, which is the record the pending pass finishes.
    runs._write_json(
        ledger.run_path(PROJECT, RUN, repo),
        {
            "run_id": RUN,
            "project": PROJECT,
            "repo": str(repo),
            "promoted_revision": head,
            "commits": [head],
        },
    )
    pending_landing.write_pending(RUN, PROJECT, pointer=pointer, head=head)
    base_tree = tmp_path / "base-tree"
    base_tree.mkdir()
    monkeypatch.setattr(
        landing_measure,
        "base_checkout",
        lambda repo, sha, timeout=0.0, **_: _Yield(base_tree),
    )
    monkeypatch.setattr(
        landing_measure,
        "_RUN",
        lambda argv, **_options: _completed(argv, 0, "3 passed\n"),
    )

    landed: list[str] = []

    def record_land(run_id: str) -> tuple[bool, str]:
        landed.append(run_id)
        return True, ""

    monkeypatch.setattr(queue_landing, "_land", record_land)
    _store_review(base=base, head=head)
    return {"repo": repo, "base": base, "head": head, "landed": landed}


def _merge_recorder(delivery, attempts: list[str]):
    def land(repository, *, head, **kwargs):
        attempts.append(head)
        return {"commit": head}

    return land


def _skipped(result: dict | list, status: str) -> list[dict]:
    rows = result.get("skipped", result) if isinstance(result, dict) else result
    return [
        row for row in rows if row.get("run_id") == RUN and row.get("status") == status
    ]


def test_an_acknowledged_delivery_is_not_landed_by_the_pending_pass(delivery) -> None:
    """The pending-landing pass leaves an acknowledged delivery unmerged."""
    until = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    runs.record_run_acknowledgement(
        RUN, "awaiting the lead's verdict on the 14 MB log", until, project=PROJECT
    )
    attempts: list[str] = []

    rows = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )

    assert attempts == [], rows
    assert delivery["landed"] == [], delivery["landed"]
    acknowledged = _skipped(rows, "acknowledged")
    assert acknowledged, rows
    assert "awaiting the lead's verdict" in acknowledged[0]["reason"], acknowledged


def test_an_acknowledged_delivery_is_not_landed_by_the_admission_pass(
    delivery,
) -> None:
    """The admission landing pass skips an acknowledged delivery, naming it."""
    until = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    runs.record_run_acknowledgement(
        RUN, "awaiting the lead's verdict on the 14 MB log", until, project=PROJECT
    )

    result = queue_landing.land_once()

    assert result["landed"] == [], result
    assert delivery["landed"] == [], delivery["landed"]
    acknowledged = _skipped(result, "acknowledged")
    assert acknowledged, result
    assert "awaiting the lead's verdict" in acknowledged[0]["reason"], acknowledged


def test_a_promoted_delivery_with_no_pointer_honours_its_own_record(delivery) -> None:
    """A promoted run keeps no pointer, so its own filed record must defer it.

    Promotion deletes the live pointer, and the pending record's copy predates
    the acknowledgement the coordinator filed afterwards, so the run's own file
    under the crew home is the only place the deferral exists. This is the
    shape the incident took, and it must be read or the delivery lands anyway.
    """
    runs.pointer_path(RUN).unlink()
    until = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    runs.record_run_acknowledgement(
        RUN, "awaiting the lead's verdict on the 14 MB log", until, project=PROJECT
    )
    assert runs.acknowledgement_path(RUN).is_file(), "the deferral was not filed"
    attempts: list[str] = []

    rows = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )

    assert attempts == [], rows
    assert delivery["landed"] == [], delivery["landed"]
    acknowledged = _skipped(rows, "acknowledged")
    assert acknowledged, rows
    assert "awaiting the lead's verdict" in acknowledged[0]["reason"], acknowledged


def test_a_held_delivery_is_not_landed_until_the_hold_is_released(delivery) -> None:
    """A delivery hold defers both passes; releasing it frees the landing."""
    resume.hold_delivery(RUN, "the coordinator decides this result")
    attempts: list[str] = []

    rows = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )

    assert attempts == [], rows
    held = _skipped(rows, "held")
    assert held, rows
    assert "the coordinator decides this result" in held[0]["reason"], held

    result = queue_landing.land_once()
    assert result["landed"] == [], result
    assert delivery["landed"] == [], delivery["landed"]

    resume.release_hold(RUN, "the coordinator judged the result and it stands")
    merged = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )

    assert attempts == [delivery["head"]], merged
    assert any(
        row.get("run_id") == RUN and row.get("status") == "finished" for row in merged
    ), merged


def test_an_acknowledgement_lands_once_its_instant_passes(
    delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferral ends at its ``--until`` instant and the next pass lands."""
    deadline = datetime.now(UTC) + timedelta(hours=6)
    runs.record_run_acknowledgement(
        RUN, "awaiting the lead's verdict", deadline.isoformat(), project=PROJECT
    )
    attempts: list[str] = []

    rows = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )
    assert attempts == [], rows

    monkeypatch.setattr(
        obligations,
        "_utc_now",
        lambda: deadline + timedelta(minutes=1),
    )
    merged = pending_landing.finish_pending_landings(
        only_run=RUN, land=_merge_recorder(delivery, attempts)
    )

    assert attempts == [delivery["head"]], merged
    assert any(
        row.get("run_id") == RUN and row.get("status") == "finished" for row in merged
    ), merged
