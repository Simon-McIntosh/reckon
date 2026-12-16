"""A measurement retried after a timed-out attempt is sized from that attempt.

A population measurement submitted as one scheduler job writes its record only
when the job returns. A job the scheduler ends at its time limit therefore takes
the whole reading with it: the next attempt is priced from nothing, runs its
arms under the measure floor again, and is ended there inside a job whose bound
admits far more, however long that job is given. That is the state a population
measured on a short partition leaves behind when it is moved to the long one.

The attempt now notes the population and worker count of the arm it is about to
run, and the landing pass records the note together with the job's own bound as
that arm's reading. The retry's arms are sized from it, so they run above the
floor that ended the first attempt and finish inside the retry's job bound.

The scheduler is replaced by a recorder that runs each submitted arm against a
clock in which every file costs a fixed rate. The first job is ended during its
base population arm, as a time-limited job is ended; the retry's job runs to
completion. The population costs the short floor several times over, so only a
bound sized from the first attempt lets both of the retry's arms finish.

Holding every arm to the short limit inside the retry's longer job is the
negative control, applied with ``HOLD_ARMS_TO_FLOOR=1``: the retry times out
again and this module's first case fails.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from reckon import _plan_html, flight
from reckon.crew import landing_measure, queue_landing, runs
from reckon.crew import review as review_module
from tests.helpers.git import git as _git
from tests.helpers.landing_repository import (
    PLAN,
    PROJECT,
    _write_origin_and_checkout,
    in_place_scheduler,
)

#: The measure floor: the bound every arm runs under while nothing prices its
#: population. It is also the limit the timed-out attempt's arms died under.
FLOOR_SECONDS = 300.0

#: Files importing the module a delivery changes: the importer population.
#: The run's own test file imports it too, so the seeded importers are one
#: fewer.
POPULATION_FILES = 235

#: The files a population arm reads. The run's own test file is one of the
#: importers, and the armed command already names it, so the population arm
#: leaves it to the suite arm rather than running it twice.
ARM_FILES = POPULATION_FILES - 1

#: What one file costs on its own in the recording clock. At the population's
#: worker count the population costs the floor several times over, which no arm
#: bound at the floor can admit.
SECONDS_PER_FILE = 100.0

#: The population's cost at the pass's worker count, above the floor.
POPULATION_COST = ARM_FILES * SECONDS_PER_FILE / landing_measure.POPULATION_WORKERS

CONFIG = {
    "landing": {
        "measure_partition": "all_debug",
        "measure_long_partition": "rigel",
        "measure_timeout_seconds": FLOOR_SECONDS,
        # The first job's bound is ten floors, which this ceiling admits; the
        # retry's bound is twice the recorded attempt, which only the long
        # partition admits.
        "partition_max_seconds": {"all_debug": FLOOR_SECONDS * 10, "rigel": None},
    }
}

MODULE = "src/subject.py"
SMALL_MODULE = "src/other.py"
ARMED_TEST = "tests/test_armed.py"
SMALL_IMPORTERS = 3

IMPORTER_SOURCE = (
    "from src.subject import VALUE\n\n\ndef test_importer():\n    assert VALUE >= 0\n"
)
SMALL_IMPORTER_SOURCE = (
    "from src.other import OTHER\n\n\ndef test_other():\n    assert OTHER >= 0\n"
)

#: The negative control: every arm is held to the short limit inside the
#: retry's longer job, which is a retry that was not sized from the attempt.
HOLD_ARMS_TO_FLOOR = "HOLD_ARMS_TO_FLOOR"


def _importer(name: str) -> str:
    return f"tests/test_importer_{name}.py"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _option(argv: list[str], name: str) -> str | None:
    for index, argument in enumerate(argv):
        if argument == name and index + 1 < len(argv):
            return argv[index + 1]
        if argument.startswith(name + "="):
            return argument.split("=", 1)[1]
    return None


class _JobEndedError(Exception):
    """The scheduler ended the job that was running, as a time limit does."""


class _Recorder:
    """The scheduler, with every submitted arm run against a cost clock.

    The first measurement job is ended during its base population arm, which is
    what a job overrunning its time limit looks like from the landing pass. Its
    jobs run in this process, so the measurement the pass receives is the
    product's own. Everything the landing submits that is not a measurement goes
    to the in-place transport the landing tests already use.
    """

    def __init__(self, *, end_first_job: bool = False) -> None:
        self.end_first_job = end_first_job
        self.hold_to_floor = bool(os.environ.get(HOLD_ARMS_TO_FLOOR))
        self.jobs: list[dict] = []
        self.arms: list[dict] = []
        self._states: dict[str, str] = {}
        self._current: dict | None = None
        self._transport = in_place_scheduler()

    def __call__(self, argv, **options):
        options.pop("check", None)
        tokens = [str(token) for token in argv]
        verb = Path(tokens[0]).name
        if verb in {"squeue", "sacct"}:
            job_id = _option(tokens, "-j") or ""
            if verb == "squeue":
                # The job ran to its end in this process, so the queue no
                # longer holds it and the accounting row is what answers.
                return subprocess.CompletedProcess(tokens, 1, "", "")
            return subprocess.CompletedProcess(
                tokens, 0, f"{self._states.get(job_id, 'COMPLETED')}\n", ""
            )
        if verb == "scancel":
            return subprocess.CompletedProcess(tokens, 0, "", "")
        if verb == "sbatch":
            return self._submit(tokens, options)
        if verb == "git":
            return subprocess.run(tokens, check=False, **options)
        return self._arm(tokens, options)

    def _submit(self, tokens: list[str], options):
        script = tokens[tokens.index("--wrap") + 1]
        submitted = re.search(r"(\S+request\.json)", script)
        if submitted is None:
            # A population too long to pass inline travels as a script file.
            carrier = re.search(r"bash (\S+\.sh)\b", script)
            if carrier is not None:
                submitted = re.search(
                    r"(\S+request\.json)", Path(carrier.group(1)).read_text()
                )
        if submitted is None:
            return self._transport(tokens, **options)
        request = submitted.group(1)
        log = (_option(tokens, "--output") or "").removesuffix(".scheduler")
        job = {
            "id": str(43000 + len(self.jobs)),
            "partition": _option(tokens, "--partition") or "",
            "bound": _option(tokens, "--time") or "",
        }
        self.jobs.append(job)
        self._current = job
        inherited = os.environ.get("PYTHONPATH")
        try:
            queue_landing.run_measurement_request(Path(request))
        except _JobEndedError:
            self._states[job["id"]] = "TIMEOUT"
        else:
            self._states[job["id"]] = "COMPLETED"
            with Path(log).open("a", encoding="utf-8") as stream:
                stream.write("EXIT=0\n")
        finally:
            self._current = None
            # The request points PYTHONPATH at the tree it believes it owns.
            if inherited is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = inherited
        return subprocess.CompletedProcess(tokens, 0, f"{job['id']}\n", "")

    def _arm(self, tokens: list[str], options):
        files = [
            token
            for token in tokens
            if "/test_importer_" in token or "/test_other_" in token
        ]
        workers = int(tokens[tokens.index("-n") + 1]) if "-n" in tokens else 1
        population = bool(files)
        bound = float(options.get("timeout") or 0.0)
        if self.hold_to_floor:
            bound = min(bound, FLOOR_SECONDS)
        cost = SECONDS_PER_FILE * len(files) / max(1, workers) if population else 0.01
        self.arms.append(
            {
                "files": len(files),
                "workers": workers,
                "bound_seconds": bound,
                "cost": cost,
                "population": population,
                "job": str((self._current or {}).get("id") or ""),
            }
        )
        job = self._current
        if (
            population
            and self.end_first_job
            and job is not None
            and job is self.jobs[0]
            and not job.get("ended")
        ):
            # The job's own time limit ended it, before the arm could finish.
            job["ended"] = True
            raise _JobEndedError()
        if cost > bound:
            raise subprocess.TimeoutExpired(tokens, bound)
        return subprocess.CompletedProcess(tokens, 0, f"{len(files)} passed\n", "")

    def populations(self, job: str | None = None) -> list[dict]:
        return [
            arm
            for arm in self.arms
            if arm["population"] and (job is None or arm["job"] == job)
        ]


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository, its plan, and the recording scheduler in the way."""
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    origin, repository = _write_origin_and_checkout(tmp_path)
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}),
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
    _write(repository / SMALL_MODULE, "OTHER = 0\n")
    _write(repository / ARMED_TEST, IMPORTER_SOURCE)
    for index in range(POPULATION_FILES - 1):
        _write(repository / _importer(f"{index:03d}"), IMPORTER_SOURCE)
    for index in range(SMALL_IMPORTERS):
        _write(repository / f"tests/test_other_{index}.py", SMALL_IMPORTER_SOURCE)
    _git(repository, "add", "docs", "src", "tests")
    _git(repository, "commit", "-q", "-m", "test: seed the measured repository")
    _git(repository, "push", "-q", "origin", "main")
    monkeypatch.setattr(
        flight, "resolve", lambda *a, **k: type("C", (), {"config": CONFIG})()
    )
    # The wait between two attempts is a scheduling delay, not part of what a
    # retry is sized from, so these cases do not spend it.
    monkeypatch.setattr(queue_landing, "RETRY_BACKOFF_SECONDS", 0.0)
    return {"home": home, "repo": repository, "origin": origin}


def _delivered_run(world: dict, run_id: str, *, module: str = MODULE, value: int = 1):
    """A complete, reviewed implementation run delivered on top of primary."""
    repository = world["repo"]
    base = _git(repository, "rev-parse", "main")
    worktree = repository.parent / f"worker-{run_id}"
    _git(repository, "worktree", "add", "-q", "--detach", str(worktree), base)
    _write(worktree / module, f"{Path(module).stem.upper()} = {value}\n")
    _git(worktree, "add", module)
    _git(worktree, "commit", "-q", "-m", "feat: deliver the module")
    head = _git(worktree, "rev-parse", "HEAD")
    gate_log = repository.parent / f"gate-{run_id}.log"
    gate_log.write_text("1 passed\nEXIT=0\n", encoding="utf-8")
    manifest = repository.parent / "manifests" / f"{run_id}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: implementation\nstatus: complete\ncommits: [{head}]\n"
        f'changed_paths: ["{module}"]\ntests: "true"\n'
        f"test_logs: [{gate_log}]\n",
        encoding="utf-8",
    )
    pointer = {
        "run_id": run_id,
        "project": PROJECT,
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
            "project": PROJECT,
            "reviewed_run_id": run_id,
            "review_run_id": f"review-of-{run_id}",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(review)
    return {"run_id": run_id, "pointer": pointer, "head": head, "base": base}


def _measurement(run_id: str) -> dict:
    path = runs.run_dir(run_id) / "landing-measure" / "measurement.json"
    assert path.exists(), f"the run recorded no measurement at {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _promoted_by(passes: int, run_id: str) -> list[str]:
    promoted: list[str] = []
    for _ in range(passes):
        result = queue_landing.land_once()
        promoted.extend(result.get("promotion_requested") or [])
        if run_id in promoted:
            break
    return promoted


def test_a_job_the_scheduler_ended_prices_the_retry(world, monkeypatch):
    """The retry is sized from the attempt whose job the scheduler ended."""
    assert POPULATION_COST > FLOOR_SECONDS, POPULATION_COST

    recorder = _Recorder(end_first_job=True)
    monkeypatch.setattr(landing_measure, "_RUN", recorder)
    monkeypatch.setattr(landing_measure, "_SCHEDULER_RUN", recorder)

    run = _delivered_run(world, "r-timed-out-measurement")

    # The pass submits the measurement, then observes that the scheduler ended
    # it. Nothing the job computed survives, so the note its arm left is all a
    # retry can be sized from.
    _promoted_by(1, run["run_id"])
    assert len(recorder.jobs) == 1, recorder.jobs
    _promoted_by(1, run["run_id"])
    attempt = _measurement(run["run_id"])["population"]["base"]
    assert attempt["timed_out"] is True, attempt
    assert attempt["file_count"] == ARM_FILES, attempt
    assert attempt["workers"] == landing_measure.POPULATION_WORKERS, attempt
    assert attempt["elapsed_seconds"] == FLOOR_SECONDS * 10, attempt

    promoted = _promoted_by(4, run["run_id"])
    assert run["run_id"] in promoted, "the retry did not land the delivery"

    # The first attempt ran on the short partition, and its job was ended
    # there; the retry's bound outgrew that ceiling, so it went long.
    assert len(recorder.jobs) == 2, recorder.jobs
    first, retry = recorder.jobs
    assert first["partition"] == "all_debug", first
    assert first.get("ended") is True, first
    assert retry["partition"] == "rigel", retry

    # The retry's population arms were bounded above the floor that ended the
    # first attempt, and above what the population costs.
    retry_arms = recorder.populations(job=retry["id"])
    assert retry_arms, recorder.arms
    for arm in retry_arms:
        assert arm["files"] == ARM_FILES, arm
        assert arm["bound_seconds"] > FLOOR_SECONDS, arm
        assert arm["bound_seconds"] >= POPULATION_COST, arm
        assert arm["cost"] <= arm["bound_seconds"], arm

    # What the retry recorded is a measurement, not a refusal: the run landed
    # on evidence rather than on a bound it never reached.
    record = _measurement(run["run_id"])
    assert not record.get("unreadable"), record
    assert len(record["population"]["files"]) == POPULATION_FILES, record["population"]
    assert record["population"]["base"]["estimated_seconds"] > 0.0, record


def test_a_population_the_floor_covers_lands_from_its_first_attempt(world, monkeypatch):
    """A population that fits the floor lands on one job, with no retry."""
    recorder = _Recorder()
    monkeypatch.setattr(landing_measure, "_RUN", recorder)
    monkeypatch.setattr(landing_measure, "_SCHEDULER_RUN", recorder)

    assert (
        SMALL_IMPORTERS * SECONDS_PER_FILE / landing_measure.POPULATION_WORKERS
        < FLOOR_SECONDS
    )
    run = _delivered_run(world, "r-covered-population", module=SMALL_MODULE)
    promoted = _promoted_by(3, run["run_id"])
    assert run["run_id"] in promoted, "the covered population did not land"
    assert len(recorder.jobs) == 1, recorder.jobs
    assert recorder.jobs[0]["partition"] == "all_debug", recorder.jobs
    assert not recorder.jobs[0].get("ended"), recorder.jobs
    assert not _measurement(run["run_id"]).get("unreadable"), run["run_id"]
