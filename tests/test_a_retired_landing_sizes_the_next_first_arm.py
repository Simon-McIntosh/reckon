"""A landing's first population arm is sized from the project's history.

A landing prices every bound above its floor from how long this project's
populations take to read. That history used to be the measurement records of
the project's live runs alone, so it vanished with the run: the first landing
after a project's measured runs had been retired read no rate, priced its
population arm at zero and submitted it under the floor, where the scheduler
cancelled it part way through.

A landing therefore leaves the rate its population arms measured in a record
keyed by project, and every path that measures a landing reads that record, so
the first arm of a later run is submitted with a worker count and bound whose
estimated cost fits the bound. A project whose landings have left no rate keeps
the floor.

The earlier run here is measured and retired through the landing pass itself,
and neither run under measurement has a measurement record of its own. The only
history either can be sized from is what the retired landing left, which is
what these cases read.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reckon import _plan_html, flight
from reckon.crew import landing_measure, promotion_requests, queue_landing, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
    in_place_scheduler,
)

FRESH_PROJECT = "a-project-that-has-never-landed"

#: The floor every arm runs above when no history prices its population.
FLOOR_SECONDS = 1.0

#: Files importing the module a delivery changes: the importer population.
POPULATION_FILES = 220

#: What one of those files costs on its own in the recording scheduler. At the
#: importer population's worker count it prices the population above the floor,
#: which is the reading the earlier landing must leave behind.
SECONDS_PER_FILE = 0.1

CONFIG = {"landing": {"measure_timeout_seconds": FLOOR_SECONDS}}

MODULE = "src/subject.py"
ARMED_TEST = "tests/test_armed.py"

IMPORTER_SOURCE = (
    "from src.subject import VALUE\n\n\ndef test_importer():\n    assert VALUE >= 0\n"
)


def _importer(name: str) -> str:
    return f"tests/test_importer_{name}.py"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _is_an_arm(argv) -> bool:
    tokens = [str(token) for token in argv]
    return "pytest" in tokens and Path(tokens[0]).name != "sbatch"


class _RecordingArms:
    """A runner standing in for the population's reads, recording every arm.

    A population arm is reported as taking a per-file time: the stand-in sleeps
    the wall clock the population costs at its own worker count, so the
    measurement it produces carries a rate a later bound is sized from.
    Everything the landing submits that is not an arm — the scheduler verbs a
    merged-head gate is driven through, and the git calls the measure makes —
    goes to the in-place transport the landing tests already use.
    """

    def __init__(self) -> None:
        self.arms: list[dict] = []

    def __call__(self, argv, **options):
        tokens = [str(token) for token in argv]
        if not _is_an_arm(tokens):
            return self._transport(tokens, **options)
        files = [token for token in tokens if token.endswith(".py")]
        workers = int(tokens[tokens.index("-n") + 1]) if "-n" in tokens else 1
        population = any("/test_importer_" in token for token in files)
        cost = SECONDS_PER_FILE * len(files) / max(1, workers) if population else 0.0
        self.arms.append(
            {
                "files": len(files),
                "workers": workers,
                "bound_seconds": float(options.get("timeout") or 0.0),
                "population": population,
            }
        )
        if cost:
            time.sleep(cost)
        return subprocess.CompletedProcess(tokens, 0, f"{len(files)} passed\n", "")

    def populations(self) -> list[dict]:
        return [arm for arm in self.arms if arm["population"]]

    def _transport(self, tokens, **options):
        return _transport(tokens, **options)


_transport = in_place_scheduler()


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository, its plan, and the recording scheduler in the way."""
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    origin, repository = _write_origin_and_checkout(tmp_path)
    (home / "mounts.json").write_text(
        json.dumps(
            {
                PROJECT: str(repository / "docs"),
                # A second name for one checkout: the project's own record, not
                # the checkout, is what makes a run's history.
                FRESH_PROJECT: str(repository / "docs"),
            }
        ),
        encoding="utf-8",
    )
    state_home = home / "state"
    state_home.mkdir()
    (state_home / PROJECT).symlink_to(repository / "docs" / "state" / PROJECT)
    (repository / ".venv").symlink_to(Path(sys.executable).parent.parent)
    plan = repository / "docs" / "plans" / f"{PLAN}.html"
    state = _plan_html.read_state_file(plan)
    state["section_declarations"] = {"s1": "implementable"}
    plan.write_text(
        _plan_html.write_state(
            plan.read_text().replace(
                "</main>", '<h2 id="s1">Delivered behavior</h2><p>Land it.</p></main>'
            ),
            state,
        )
    )
    _write(repository / MODULE, "VALUE = 0\n")
    _write(repository / ARMED_TEST, IMPORTER_SOURCE)
    for index in range(POPULATION_FILES):
        _write(repository / _importer(f"{index:03d}"), IMPORTER_SOURCE)
    _git(repository, "add", "docs", "src", "tests")
    _git(repository, "commit", "-q", "-m", "test: seed the measured repository")
    _git(repository, "push", "-q", "origin", "main")
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: type("C", (), {"config": CONFIG})()
    )
    recorder = _RecordingArms()
    monkeypatch.setattr(landing_measure, "_RUN", recorder)
    monkeypatch.setattr(landing_measure, "_SCHEDULER_RUN", recorder)
    return {"home": home, "repo": repository, "origin": origin, "recorder": recorder}


def _delivered_run(world: dict, run_id: str, *, project: str = PROJECT, value: int = 1):
    """A complete, reviewed implementation run delivered on top of primary."""
    repository = world["repo"]
    base = _git(repository, "rev-parse", "main")
    worktree = repository.parent / f"worker-{run_id}"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    _write(worktree / MODULE, f"VALUE = {value}\n")
    _git(worktree, "add", MODULE)
    _git(worktree, "commit", "-q", "-m", "feat: deliver the subject")
    head = _git(worktree, "rev-parse", "HEAD")
    gate_log = repository.parent / f"gate-{run_id}.log"
    gate_log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
    manifest = repository.parent / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: implementation\nstatus: complete\ncommits: [{head}]\n"
        f'changed_paths: ["{MODULE}"]\ntests: "true"\n'
        f"test_logs: [{gate_log}]\n",
        encoding="utf-8",
    )
    pointer = {
        "run_id": run_id,
        "project": project,
        "session": "owner",
        "repo": str(repository),
        "worktree": str(worktree),
        "process_alive": False,
        "launch": "in-harness",
        "role": "implement",
        "backend": "native",
        "base_sha": base,
        "suite_command": (
            f"PYTHONPATH=. {shlex.quote(sys.executable)} -m pytest "
            f"-p no:cacheprovider -q {ARMED_TEST}"
        ),
        "manifest_path": str(manifest),
        "node": {
            "id": "implementation",
            "plan": PLAN,
            "section": "s1",
            "role": "implement",
            "write_paths": [ARMED_TEST],
        },
    }
    runs._write_json(runs.pointer_path(run_id), pointer)
    if project == PROJECT:
        review = review_module.parse_review(
            "\n".join(
                [
                    *(
                        f"SCORE {dimension}: 20"
                        for dimension in review_module.REVIEW_DIMENSIONS
                    ),
                    (
                        "REDERIVED: the manifest's gate count, re-derived as 1 "
                        "passed from its log"
                    ),
                    "GATE_RERUN: the recorded gate at the reviewed head: passed",
                    "CONTROL_CHECK: the declared mutation: reddened 1 test, as declared",
                ]
            )
        )
        review.update(
            {
                "project": project,
                "reviewed_run_id": run_id,
                "review_run_id": f"review-of-{run_id}",
                "reviewed_base_sha": base,
                "reviewed_head_sha": head,
            }
        )
        review_module.store_review(review)
    return {"run_id": run_id, "pointer": pointer, "head": head, "base": base}


def _land_and_retire(run: dict) -> None:
    """Land one run through the landing pass, then settle its promotion."""
    result = queue_landing.land_once()
    assert run["run_id"] in (result.get("promotion_requested") or []), result
    service = promotion_requests.PromotionService()
    service.tick()
    service.settle(timeout=120)
    receipt = promotion_requests.read_promotion(run["run_id"])
    assert receipt["phase"] == promotion_requests.PROMOTED, (
        receipt.get("error") or receipt
    )
    assert not runs.pointer_path(run["run_id"]).exists(), "the run was not retired"


def _first_population_arm(recorder: _RecordingArms) -> dict:
    arms = recorder.populations()
    assert arms, "the measurement submitted no population arm"
    return arms[0]


def test_a_retired_landing_leaves_the_rate_a_later_run_is_sized_from(world):
    """Earlier landings price the first arm of a later run above the floor."""
    assert (
        POPULATION_FILES * SECONDS_PER_FILE / landing_measure.POPULATION_WORKERS
        > FLOOR_SECONDS
    )

    earlier = _delivered_run(world, "r-earlier-landing", value=1)
    _land_and_retire(earlier)

    # One new run through the landing pass, with no measurement of its own.
    world["recorder"].arms.clear()
    through_the_pass = _delivered_run(world, "r-measured-by-the-pass", value=2)
    assert not (runs.run_dir(through_the_pass["run_id"]) / "landing-measure").exists()
    result = queue_landing.land_once()
    assert through_the_pass["run_id"] in (result.get("promotion_requested") or []), (
        result
    )
    arm = _first_population_arm(world["recorder"])
    assert arm["workers"] == landing_measure.POPULATION_WORKERS, arm
    assert arm["bound_seconds"] > FLOOR_SECONDS, arm
    measured = landing_measure.Measurement.from_dict(
        json.loads(
            (
                runs.run_dir(through_the_pass["run_id"])
                / "landing-measure"
                / "measurement.json"
            ).read_text(encoding="utf-8")
        )
    )
    estimated = float(measured.population["base"]["estimated_seconds"])
    assert 0.0 < estimated <= arm["bound_seconds"], (estimated, arm)

    # And one through a coordinator's hand landing, likewise with no record.
    world["recorder"].arms.clear()
    by_hand = _delivered_run(world, "r-landed-by-hand", value=3)
    assert not (runs.run_dir(by_hand["run_id"]) / "landing-measure").exists()
    measured = queue_landing.measure_a_coordinator_landing(by_hand["run_id"])
    assert measured is not None and not measured.unreadable, measured
    arm = _first_population_arm(world["recorder"])
    assert arm["workers"] == landing_measure.POPULATION_WORKERS, arm
    assert arm["bound_seconds"] > FLOOR_SECONDS, arm
    estimated = float(measured.population["base"]["estimated_seconds"])
    assert 0.0 < estimated <= arm["bound_seconds"], (estimated, arm)

    # What priced both is the record the retired landing left, not any live run.
    from reckon.crew import measurement_history

    history = measurement_history.stored(PROJECT)
    rates = measurement_history.rates(history)
    assert rates, history
    assert (
        POPULATION_FILES * max(rates) / landing_measure.POPULATION_WORKERS
        > FLOOR_SECONDS
    ), rates
    assert measurement_history.history_path(PROJECT).is_relative_to(world["home"])


def test_a_project_that_has_never_landed_keeps_the_floor(world):
    """A project whose landings left no rate submits its first arm at the floor."""
    fresh = _delivered_run(world, "r-fresh-project", project=FRESH_PROJECT, value=1)
    measured = queue_landing.measure_a_coordinator_landing(fresh["run_id"])
    assert measured is not None and not measured.unreadable, measured
    arm = _first_population_arm(world["recorder"])
    assert arm["workers"] == landing_measure.POPULATION_WORKERS, arm
    assert arm["bound_seconds"] == FLOOR_SECONDS, arm
    assert float(measured.population["base"]["estimated_seconds"]) == 0.0, (
        measured.population["base"]
    )
