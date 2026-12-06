"""A delivery that changes no code lands without a suite delta.

The landing guard refuses a delivered run whose manifest carries no readable
``after_suite`` observation, on the sound rule that a run states no gate result
when its arms state none. A delivery whose commits change only documentation
cannot change what a suite pair would measure, so that rule has nothing to
protect: the arms describe a pair that could only run one suite twice over an
unchanged product. Such a delivery lands without baseline or after arms,
whatever its manifest records there, and its record says the delta does not
apply and why.

A delivery that changes anything a pair can see — a source module, the
dependency pins, a Python file under the docs tree, a data file — keeps the
arms it would otherwise be judged on, and is refused exactly as today.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import (
    landing_measure,
    promotion_records,
    promotion_requests,
    queue_landing,
    runs,
)
from reckon.crew import review as review_module
from tests.helpers.git import git as fixture_git
from tests.helpers.landing_repository import PLAN as LANDING_PLAN
from tests.helpers.landing_repository import PROJECT as LANDING_PROJECT
from tests.helpers.landing_repository import (
    _write_origin_and_checkout,
    install_in_place_scheduler,
)

DOCUMENT = "docs/evidence/fragments/one-plan/evidence.html"
README = "README.md"
SOURCE = "reckon/example_module.py"
PIN = "pyproject.toml"
DOCS_PYTHON = "docs/example_plot.py"
DATA_FILE = "fixtures/sample.json"

ARMED = (
    "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q {node_test_files}"
)

NO_OBSERVATION = (
    "red-suite: the manifest records no after_suite observation of the delivered "
    "head, so the run states no gate result"
)


def _observation(revision: str, exit_status: int = 0) -> dict[str, object]:
    return {
        "revision": revision,
        "command": "pytest -q tests/test_alpha.py",
        "exit_status": exit_status,
        "log_path": "",
        "log_digest": "sha256:0f1e2d3c",
        "completed": True,
        "failure_count": 0 if exit_status == 0 else 1,
        "failure_ids": [] if exit_status == 0 else ["tests/test_alpha.py::test_one"],
    }


def _delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: list[str],
    *,
    after_suite: object = None,
    merge_primary: bool = False,
) -> dict:
    """A delivered run whose own commit changes exactly ``changed``.

    ``merge_primary`` advances the primary branch after dispatch with a source
    commit and merges it into the worktree before the delivery's own commit,
    which is what a run that carried the primary forward looks like: its diff
    from the dispatch revision holds a source change it did not make.
    """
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
    if merge_primary:
        (repository / SOURCE).parent.mkdir(parents=True, exist_ok=True)
        (repository / SOURCE).write_text("# primary moves on\n", encoding="utf-8")
        fixture_git(repository, "add", SOURCE)
        fixture_git(repository, "commit", "-q", "-m", "feat: primary moves on")
        fixture_git(worktree, "merge", "-q", "--no-edit", "main")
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
    arm = json.dumps(after_suite) if isinstance(after_suite, dict) else str(after_suite)
    manifest = tmp_path / "manifest.md"
    manifest.write_text(
        f"node: implementation\nstatus: complete\ncommits: [{head}]\n"
        f'changed_paths: {json.dumps(changed)}\ntests: "true"\n'
        f"test_logs: [{gate_log}]\n"
        f"baseline_suite: {json.dumps(_observation(base))}\n"
        f"after_suite: {arm}\n",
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
        "suite_command": ARMED,
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": LANDING_PLAN,
            "section": "s1",
            "write_paths": [],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    review = review_module.parse_review(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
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


def _landed_message(delivery: dict) -> dict:
    result = queue_landing.land_once()

    assert result["promotion_requested"] == [delivery["run_id"]], result
    receipt = delivery["drain"]()
    assert receipt["phase"] == promotion_requests.PROMOTED, (
        receipt,
        delivery["receipts"],
    )
    assert fixture_git(delivery["repo"], "rev-parse", "HEAD") == fixture_git(
        delivery["repo"], "rev-parse", "main"
    )
    return result


def test_the_classifier_places_only_documentation_outside_the_pair() -> None:
    assert landing_measure.changes_no_measured_input([DOCUMENT]) is True
    assert landing_measure.changes_no_measured_input(["docs/notes.md"]) is True
    # A prose file at the repository root is documentation too.
    assert landing_measure.changes_no_measured_input([README]) is True
    assert landing_measure.changes_no_measured_input(["CHANGELOG.rst"]) is True
    assert landing_measure.changes_no_measured_input([DOCUMENT, README]) is True
    # Everything a pair can see, or that this code cannot place, is measured.
    assert landing_measure.changes_no_measured_input([SOURCE]) is False
    assert landing_measure.changes_no_measured_input([PIN]) is False
    assert landing_measure.changes_no_measured_input(["uv.lock"]) is False
    assert landing_measure.changes_no_measured_input([DOCS_PYTHON]) is False
    assert landing_measure.changes_no_measured_input([DATA_FILE]) is False
    assert landing_measure.changes_no_measured_input(["work.txt"]) is False
    assert landing_measure.changes_no_measured_input([DOCUMENT, SOURCE]) is False
    assert landing_measure.changes_no_measured_input([]) is False


def test_a_docs_only_delivery_with_no_observation_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest states no gate result, and the delivery lands anyway."""
    delivery = _delivery(
        tmp_path,
        monkeypatch,
        [DOCUMENT],
        after_suite="the suite was not run: this delivery changes only documentation",
    )

    _landed_message(delivery)

    assert fixture_git(delivery["repo"], "show", f"main:{DOCUMENT}") == (
        f"delivered {DOCUMENT}"
    )
    record = queue_landing._measurement_record(delivery["run_id"])
    assert record is not None
    assert record["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )
    assert record["suite"]["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )
    measure_dir = runs.run_dir(delivery["run_id"]) / "landing-measure"
    assert not (measure_dir / "base-arm").exists()
    assert not (measure_dir / "head-arm").exists()
    assert not runs.pointer_path(delivery["run_id"]).exists()


def test_a_docs_only_delivery_with_a_red_arm_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed arm with a non-zero exit states nothing the landing needs."""
    delivery = _delivery(
        tmp_path,
        monkeypatch,
        [DOCUMENT],
        after_suite=_observation("a9f8e7d6" * 5, exit_status=1),
    )

    _landed_message(delivery)

    record = queue_landing._measurement_record(delivery["run_id"])
    assert record is not None
    assert record["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )


def test_a_root_readme_delivery_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A documentation file outside the docs tree is documentation too."""
    delivery = _delivery(
        tmp_path,
        monkeypatch,
        [README],
        after_suite="not run",
    )

    _landed_message(delivery)

    assert (
        fixture_git(delivery["repo"], "show", f"main:{README}") == f"delivered {README}"
    )
    record = queue_landing._measurement_record(delivery["run_id"])
    assert record is not None
    assert record["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )


def test_a_delivery_that_merged_primary_reads_the_same_at_the_guard_and_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The primary revision is part of the classification, not of one caller.

    A run that merged the primary branch carries commits it did not make, so a
    diff from the dispatch revision classifies it as a measured input. Both
    readers pass the primary they resolved, so the landing guard and promotion
    agree and the delivery lands rather than being refused at promotion for the
    arms the guard skipped.
    """
    delivery = _delivery(
        tmp_path,
        monkeypatch,
        [DOCUMENT],
        after_suite="the suite was not run: this delivery changes only documentation",
        merge_primary=True,
    )
    primary = fixture_git(delivery["repo"], "rev-parse", "HEAD")
    assert promotion_records._delivery_changes_no_measured_input(
        delivery["pointer"], delivery["head"], primary
    )
    # Without the primary revision the same delivery reads as a source change:
    # this is the divergence that made the classification caller-dependent.
    assert not promotion_records._delivery_changes_no_measured_input(
        delivery["pointer"], delivery["head"]
    )

    _landed_message(delivery)

    record = queue_landing._measurement_record(delivery["run_id"])
    assert record is not None
    assert record["no_measured_input_changed"] == (
        landing_measure.NO_MEASURED_INPUT_REASON
    )


# A Python file under docs that no test imports or names lands as documentation;
# test_an_unimported_docs_script_lands_as_documentation covers the docs script
# a test does reach.
@pytest.mark.parametrize("changed", [[SOURCE], [PIN], [DATA_FILE]])
def test_a_delivery_changing_a_measured_input_is_refused_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: list[str]
) -> None:
    """A pair can see this change, so an arm that states nothing still refuses."""
    delivery = _delivery(
        tmp_path,
        monkeypatch,
        changed,
        after_suite="the suite was not run",
    )

    result = queue_landing.land_once()

    assert not result.get("promotion_requested"), result
    assert delivery["receipts"] == []
    landing = runs.read_pointer(delivery["run_id"])["admission_landing"]
    assert landing["status"] == "refused", landing
    assert landing["guard"] == NO_OBSERVATION, landing["guard"]
    assert fixture_git(delivery["repo"], "rev-parse", "HEAD") == delivery["base"]
