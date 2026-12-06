"""A promotion verdict whose inputs have not changed is not judged again.

A refill pass comes round every couple of seconds, so a refusal or a deferral
whose verdict still stands would otherwise be taken again on every pass: the
executor recomposes a review, re-runs a gate, or re-reads a branch for an answer
that cannot have changed. Each verdict records the inputs it was taken on — the
run's head, its manifest, the stored review, the judging code and, for a
conflict, the primary it met — and the drain takes the verdict again only when
one of them has moved.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest

from reckon.crew import promotion_requests as requests
from reckon.crew import review as review_module
from reckon.crew import runs
from reckon.crew.node import CrewError
from reckon.crew.promotion_checks import MISSING_REVIEW_REFUSAL
from reckon.crew.recovery_review_acceptance import INPUTS_MOVED_REASON

PROJECT = "repeating-verdict-fixture"
SESSION = "owner"
RUN = "r-repeating-verdict"
REVIEW_RUN = f"review-of-{RUN}"
TICKS = 20

# A gate refusal, carrying nothing a transient-retry or a queued-review rule
# would park: the verdict must stand until an input it was taken on moves.
GATE_REFUSAL = "the gate did not pass"


def _git(tree: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(tree), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture()
def delivery(tmp_path: Path) -> dict[str, Path]:
    """A primary repository and a separate run worktree of the same store.

    They are separate trees so a commit on the primary moves the branch a
    worktree of the same store.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    (repo / "marker.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "chore: seed the tree")
    worktree = tmp_path / "run-tree"
    _git(repo, "worktree", "add", "-q", "-b", "delivery", str(worktree))
    return {"repo": repo, "worktree": worktree}


def _advance(tree: Path, text: str) -> str:
    (tree / "marker.txt").write_text(f"{text}\n", encoding="utf-8")
    _git(tree, "add", "marker.txt")
    _git(tree, "commit", "-q", "-m", f"feat: deliver {text}")
    return _git(tree, "rev-parse", "HEAD")


def _queue(
    delivery: dict[str, Path],
    run_id: str = RUN,
    *,
    node: str = "implementation",
) -> dict:
    manifest = runs.run_dir(run_id) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("node: implementation\nstatus: complete\n", encoding="utf-8")
    runs._write_json(
        runs.pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(delivery["repo"]),
            "worktree": str(delivery["worktree"]),
            "manifest_path": str(manifest),
            "base_sha": _git(delivery["repo"], "rev-parse", "HEAD"),
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "node": {"id": node, "write_paths": ["marker.txt"]},
        },
    )
    return requests.request_promotion(run_id)


def _stub(verdicts: dict, calls: list[str]):
    """One executor answering each run from a callable per run."""
    guard = threading.Lock()

    def execute(request):
        run_id = str(request["run_id"])
        with guard:
            calls.append(run_id)
            answer = verdicts[run_id]
        return answer(request) if callable(answer) else answer

    return execute


def _drain(service, ticks: int = TICKS) -> list[str]:
    launched: list[str] = []
    for _ in range(ticks):
        launched.extend(service.tick())
        service.settle(timeout=30)
    return launched


def _judged(run_id: str = RUN) -> dict:
    return requests.read_promotion(run_id)


def _assert_inputs_recorded(run_id: str, *, worktree: Path) -> dict:
    recorded = _judged(run_id).get("judged_inputs")
    assert isinstance(recorded, dict), _judged(run_id)
    assert recorded["head"] == _git(worktree, "rev-parse", "HEAD")
    for key in ("manifest", "review", "code"):
        assert key in recorded, recorded
    return recorded


def _store_review(head: str, *, base: str, note: str) -> None:
    parsed = review_module.parse_review(
        "\n".join(
            (
                f"NOTE {note}",
                *(
                    f"SCORE {dimension}: 20"
                    for dimension in review_module.REVIEW_DIMENSIONS
                ),
            )
        )
    )
    parsed.update(
        {
            "project": PROJECT,
            "reviewed_run_id": RUN,
            "review_run_id": "review-of-repeating",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(parsed)


def test_a_deferred_run_is_judged_once_until_its_review_settles(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    _queue(delivery, REVIEW_RUN, node=REVIEW_RUN)

    def review_verdict(request):
        # The review's own inputs are still moving, so it parks without ever
        # settling: the deferred run waits on the queue, not on a slot.
        return {"ok": False, "reason": INPUTS_MOVED_REASON}

    calls: list[str] = []
    service = requests.PromotionService(
        width=2,
        execute=_stub(
            {
                # The gate refuses only for the absent review the queued review
                # request in this same queue is about to supply.
                RUN: {"ok": False, "reason": MISSING_REVIEW_REFUSAL},
                REVIEW_RUN: review_verdict,
            },
            calls,
        ),
    )
    _drain(service)

    assert calls.count(RUN) == 1, calls
    deferred = _judged(RUN)
    assert deferred["phase"] == requests.WAITING, deferred
    assert deferred["deferred_to_review"]["run_id"] == REVIEW_RUN
    _assert_inputs_recorded(RUN, worktree=delivery["worktree"])

    # The review's request settles: its file leaves the queue.
    requests._request_path(REVIEW_RUN).unlink()
    promoted = {"ok": True, "run_id": RUN, "record": {"commits": []}}
    service = requests.PromotionService(
        width=2, execute=_stub({RUN: promoted, REVIEW_RUN: review_verdict}, calls)
    )
    _drain(service)

    assert calls.count(RUN) == 2, calls
    assert _judged(RUN)["phase"] == requests.PROMOTED


def test_a_refusal_whose_inputs_hold_is_judged_once(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    calls: list[str] = []
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    launched = _drain(service)

    assert launched == [RUN], launched
    assert calls.count(RUN) == 1, calls
    refused = _judged(RUN)
    assert refused["phase"] == requests.REFUSED, refused
    recorded = _assert_inputs_recorded(RUN, worktree=delivery["worktree"])
    assert "primary" not in recorded


def test_a_refusal_is_judged_again_when_the_head_moves(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    calls: list[str] = []
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)
    assert calls.count(RUN) == 1, calls
    before = _judged(RUN)["judged_inputs"]["head"]

    _advance(delivery["worktree"], "second")
    _drain(service)

    assert calls.count(RUN) == 2, calls
    after = _assert_inputs_recorded(RUN, worktree=delivery["worktree"])
    assert after["head"] != before
    assert _judged(RUN)["phase"] == requests.REFUSED


def test_a_refusal_is_judged_again_when_the_code_stamp_changes(
    delivery: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(requests, "_JUDGING_CODE_REVISION", "a" * 40)
    _queue(delivery)
    calls: list[str] = []
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)
    assert calls.count(RUN) == 1, calls
    assert _judged(RUN)["judged_inputs"]["code"] == "a" * 40

    monkeypatch.setattr(requests, "_JUDGING_CODE_REVISION", "b" * 40)
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)

    assert calls.count(RUN) == 2, calls
    assert _judged(RUN)["judged_inputs"]["code"] == "b" * 40


def test_a_refusal_is_judged_again_when_the_manifest_is_rewritten(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    calls: list[str] = []
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)
    assert calls.count(RUN) == 1, calls
    before = _judged(RUN)["judged_inputs"]["manifest"]
    assert before

    manifest = runs.run_dir(RUN) / runs.DEFAULT_MANIFEST_NAME
    manifest.write_text(
        "node: implementation\nstatus: complete\ncommits:\n  - abc\n",
        encoding="utf-8",
    )
    _drain(service)

    assert calls.count(RUN) == 2, calls
    after = _judged(RUN)["judged_inputs"]["manifest"]
    assert after != before


def test_a_refusal_is_judged_again_when_the_review_record_is_rewritten(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    head = _git(delivery["worktree"], "rev-parse", "HEAD")
    base = _git(delivery["repo"], "rev-list", "--max-parents=0", "HEAD")
    _store_review(head, base=base, note="the first reading")
    calls: list[str] = []

    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)
    assert calls.count(RUN) == 1, calls
    before = _judged(RUN)["judged_inputs"]["review"]
    assert before

    _store_review(head, base=base, note="the reviewer answered the finding")
    _drain(service)

    assert _git(delivery["worktree"], "rev-parse", "HEAD") == head
    assert calls.count(RUN) == 2, calls
    after = _judged(RUN)["judged_inputs"]["review"]
    assert after != before


def test_a_conflict_refusal_is_judged_again_when_the_primary_moves(
    delivery: dict[str, Path],
) -> None:
    _queue(delivery)
    calls: list[str] = []

    def conflict(request):
        detail = {
            "ok": False,
            "run_id": RUN,
            "steps": {
                "land": {
                    "ok": False,
                    "outcome": "merge-conflict",
                    "main_revision": _git(delivery["repo"], "rev-parse", "HEAD"),
                }
            },
        }
        raise CrewError(json.dumps(detail))

    service = requests.PromotionService(width=1, execute=_stub({RUN: conflict}, calls))
    _drain(service)
    assert calls.count(RUN) == 1, calls
    recorded = _assert_inputs_recorded(RUN, worktree=delivery["worktree"])
    assert recorded["primary"] == _git(delivery["repo"], "rev-parse", "HEAD")

    _advance(delivery["repo"], "landed elsewhere")
    _drain(service)

    assert calls.count(RUN) == 2, calls
    after = _judged(RUN)["judged_inputs"]
    assert after["primary"] == _git(delivery["repo"], "rev-parse", "HEAD")
    assert after["primary"] != recorded["primary"]


def test_a_refusal_of_another_kind_ignores_movement_of_the_primary(
    delivery: dict[str, Path],
) -> None:
    """Only a conflict verdict is about the branch it met.

    A gate refusal is about the run's own head, and the primary publishing is
    ordinary traffic. Recording the primary for every refusal would take the
    same verdict again on every publish even though the run had moved nowhere.
    The inputs a non-conflict refusal records therefore carry no primary at all,
    and the primary advancing changes nothing it compares.
    """
    _queue(delivery)
    calls: list[str] = []
    service = requests.PromotionService(
        width=1, execute=_stub({RUN: {"ok": False, "reason": GATE_REFUSAL}}, calls)
    )
    _drain(service)
    assert calls.count(RUN) == 1, calls
    recorded = _assert_inputs_recorded(RUN, worktree=delivery["worktree"])
    primary = _git(delivery["repo"], "rev-parse", "HEAD")
    _advance(delivery["repo"], "landed elsewhere")
    assert _git(delivery["repo"], "rev-parse", "HEAD") != primary
    assert _git(delivery["worktree"], "rev-parse", "HEAD") == recorded["head"]
    _drain(service)

    assert calls.count(RUN) == 1, calls
    after = _assert_inputs_recorded(RUN, worktree=delivery["worktree"])
    assert "primary" not in recorded
    assert "primary" not in after
    assert _judged(RUN)["phase"] == requests.REFUSED
