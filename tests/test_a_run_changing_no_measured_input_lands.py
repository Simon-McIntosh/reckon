"""A delivery that changes no measured input lands without a suite pair.

The landing's suite pair measures the product's source, the tests that exercise
it and the dependency pins the environment is built from. A delivery touching
none of those, such as an evidence document under ``docs/``, cannot change what
the pair would measure, so it lands without one and its record names why. A
delivery that changes any of them is measured exactly as before, and a
docs-only delivery still waits for its review like any other.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import landing_measure, promotion_requests, queue_landing, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as fixture_git
from tests.helpers.landing_repository import PLAN as LANDING_PLAN
from tests.helpers.landing_repository import PROJECT as LANDING_PROJECT
from tests.helpers.landing_repository import (
    _write_origin_and_checkout,
    install_in_place_scheduler,
)
from tests.helpers.review import with_positive_control

DOCUMENT = "docs/evidence/fragments/one-plan/evidence.html"
SOURCE = "reckon/example_module.py"
TEST_FILE = "tests/test_only_change.py"
PIN = "pyproject.toml"

ARMED = (
    "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q {node_test_files}"
)


def _delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: list[str],
    *,
    suite_command: str = ARMED,
    with_review: bool = True,
) -> dict:
    """A delivered run whose one commit changes exactly ``changed``."""
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    origin, repository = _write_origin_and_checkout(tmp_path)
    (home / "mounts.json").write_text(
        json.dumps({LANDING_PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    base = fixture_git(repository, "rev-parse", "HEAD")
    worktree = tmp_path / "worker-tree"
    fixture_git(repository, "worktree", "add", "--detach", str(worktree), "HEAD")
    for name in changed:
        path = worktree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"delivered {name}\n", encoding="utf-8")
        fixture_git(worktree, "add", name)
    fixture_git(worktree, "commit", "-q", "-m", "docs: deliver the node's change")
    head = fixture_git(worktree, "rev-parse", "HEAD")
    gate_log = tmp_path / "gate.log"
    gate_log.write_text(
        f"# revision: {head}\n# tree: {worktree}\n# command: true\nEXIT=0\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.md"
    manifest.write_text(
        f"node: implementation\nstatus: complete\ncommits: [{head}]\n"
        f'changed_paths: {json.dumps(changed)}\ntests: "true"\n'
        f"test_logs: [{gate_log}]\n",
        encoding="utf-8",
    )
    run_id = "r-a-delivery-of-the-docs-only-fragment"
    pointer = {
        "run_id": run_id,
        "project": LANDING_PROJECT,
        "session": "owner",
        "repo": str(repository),
        "worktree": str(worktree),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "backend": "native",
        "created_at": "2026-11-30T09:20:00Z",
        "base_sha": base,
        "suite_command": suite_command,
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": LANDING_PLAN,
            "section": "s1",
            "write_paths": [],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    if with_review:
        review = review_module.parse_review(
            with_positive_control(
                "\n".join(
                    f"SCORE {dimension}: 20"
                    for dimension in review_module.REVIEW_DIMENSIONS
                )
            )
        )
        review.update(
            {
                "project": LANDING_PROJECT,
                "reviewed_run_id": run_id,
                "review_run_id": "review-of-the-docs-only-fragment",
                "reviewed_base_sha": base,
                "reviewed_head_sha": head,
            }
        )
        review_module.store_review(review)
    # A lander-composed landing re-runs the run's recorded gate at the merged
    # head as a submission to the project's partition. The delivery records
    # ``true`` as its gate, so the in-place transport runs that submission here
    # rather than reaching a real scheduler client; the landing here is driven
    # exactly as a real one, and the transport is the only thing replaced.
    install_in_place_scheduler(monkeypatch)
    receipts: list[dict] = []

    def drain() -> dict:
        service = promotion_requests.PromotionService()
        service.tick()
        service.settle(timeout=120)
        receipt = promotion_requests.read_promotion(run_id)
        receipts.append(receipt)
        return receipt

    return {
        "repo": repository,
        "origin": origin,
        "worktree": worktree,
        "base": base,
        "head": head,
        "run_id": run_id,
        "pointer": pointer,
        "manifest": manifest,
        "receipts": receipts,
        "drain": drain,
    }


def test_only_a_documentation_delivery_is_left_out_of_the_suite_pair() -> None:
    assert landing_measure.changes_no_measured_input([DOCUMENT]) is True
    assert landing_measure.changes_no_measured_input(["docs/notes.md"]) is True
    assert landing_measure.changes_no_measured_input([DOCUMENT, SOURCE]) is False
    assert landing_measure.changes_no_measured_input([TEST_FILE]) is False
    assert landing_measure.changes_no_measured_input([PIN]) is False
    assert landing_measure.changes_no_measured_input(["uv.lock"]) is False
    # A path this code cannot place outside the product is measured as before.
    assert landing_measure.changes_no_measured_input(["work.txt"]) is False
    assert landing_measure.changes_no_measured_input(["docs/helper.py"]) is False
    assert landing_measure.changes_no_measured_input([]) is False


def test_a_docs_only_delivery_lands_and_its_record_names_no_measured_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery = _delivery(tmp_path, monkeypatch, [DOCUMENT])

    result = queue_landing.land_once()

    assert result["promotion_requested"] == [delivery["run_id"]], result
    receipt = delivery["drain"]()
    assert receipt["phase"] == promotion_requests.PROMOTED, (
        receipt,
        delivery["receipts"],
    )
    assert (
        fixture_git(delivery["repo"], "show", f"main:{DOCUMENT}")
        == f"delivered {DOCUMENT}"
    )
    record = queue_landing._measurement_record(delivery["run_id"])
    assert record is not None
    assert record["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )
    assert record["suite"]["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )
    # No base and after arm was taken for a change the pair cannot see.
    measure_dir = runs.run_dir(delivery["run_id"]) / "landing-measure"
    assert not (measure_dir / "base-arm").exists()
    assert not (measure_dir / "head-arm").exists()
    assert not runs.pointer_path(delivery["run_id"]).exists()


@pytest.mark.parametrize("changed", [[DOCUMENT, SOURCE], [TEST_FILE], [PIN]])
def test_a_delivery_changing_a_measured_input_is_measured_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: list[str]
) -> None:
    delivery = _delivery(tmp_path, monkeypatch, changed, suite_command="true")

    measured = queue_landing._measure_delivery(
        delivery["pointer"],
        delivery["run_id"],
        delivery["head"],
        str(delivery["worktree"]),
    )

    assert measured.unreadable == ""
    assert measured.no_measured_input_changed == ""
    # The base and after arms were taken: this is the ordinary measurement.
    assert isinstance(measured.suite.get("base"), dict)
    assert isinstance(measured.suite.get("head"), dict)
    assert measured.population["main_sha"] == delivery["base"]


def test_a_docs_only_delivery_still_waits_for_its_missing_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery = _delivery(tmp_path, monkeypatch, [DOCUMENT], with_review=False)

    result = queue_landing.land_once()

    assert result["landed"] == [], result
    assert not result.get("promotion_requested"), result
    assert delivery["receipts"] == []
    assert runs.read_pointer(delivery["run_id"])["admission_landing"]["status"] == (
        "awaiting-review"
    )
    assert fixture_git(delivery["repo"], "rev-parse", "HEAD") == delivery["base"]
