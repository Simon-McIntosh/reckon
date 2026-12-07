"""A run's scratch leaves with the run, on every host that holds a copy.

Node-local scratch is not shared between hosts: the crew home is, so a host can
see that a run ended, but the copy a worker made on its own node is invisible
from the host that promotes it. A release therefore removes only the copy on
the host that runs it, and every other copy needs a pass that runs on its own
host. These cases hold that division to its consequences in a temporary crew
home and a temporary scratch root:

* a release removes this host's copy and its timestamp-stem sibling, records
  that it removed them and names the host;
* a release on a host holding no copy reports nothing removed rather than a
  failure;
* a launch settles this host's copy of a finished run, and so does the hourly
  retention pass;
* a live pointer, or a process holding the directory, keeps the copy;
* a copy whose run has no pointer and no run directory waits for the orphan
  grace, and is removed once it passes;
* a step-placed worker settles the copy on the node it starts on;
* a review run's scratch is removed by its promotion, and its release receipt
  survives a landing commit that is refused;
* a delivered run whose worker has exited and whose copy is above the per-run
  budget is reclaimed while its live pointer remains, with the freed bytes
  recorded beside the run, and the next resume starts with a fresh tree;
* the same copy is kept when the worker is alive, when it is within the budget,
  and when no census has published its size.

The declared mutation: a settling pass that keeps the orphan sweep's age wait
leaves the fresh copy of a finished run in place, and the second-host case
fails.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reckon import _plan_html, _store, ledger
from reckon.crew import gc, promotion
from reckon.crew import promotion_release as release_module
from reckon.crew import review as review_module
from reckon.crew.gc import SCRATCH_GRACE_SECONDS, settle_run_scratch
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.git import git as _git

# `reckon.crew.dispatch` is shadowed by the dispatch function the package
# re-exports, so the module is reached by importlib rather than by attribute.
dispatch = importlib.import_module("reckon.crew.dispatch")
launch = importlib.import_module("reckon.crew.dispatch_launch")

PROJECT = "proj"


@pytest.fixture()
def scratch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch root under the test's own temp directory, never the host's."""
    root = (tmp_path / "scratch").resolve()
    monkeypatch.setenv(dispatch.WORKER_SCRATCH_ROOT_ENV, str(root))
    return root


@pytest.fixture()
def crew_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A crew home under the test's temp directory, shared by every "host"."""
    home = tmp_path / "config"
    monkeypatch.setenv("RECKON_HOME", str(home))
    # The settling pass reads this host's published scratch census. It belongs
    # under the test's own directory: a case that read the host's real fleet
    # state would be reporting on the machine rather than on the code.
    monkeypatch.setenv("FLEET_STATE_DIR", str(tmp_path / "fleet-state"))
    monkeypatch.delenv("RECKON_RUN_STORE", raising=False)
    home.mkdir()
    return home


def _run_copy(run_id: str) -> Path:
    """The scratch directory a worker on this host leaves for its run."""
    directory = dispatch.ensure_worker_scratch(run_id)
    (directory / "worker-temp.txt").write_text("scratch\n", encoding="utf-8")
    return directory


def _finished_run_directory(run_id: str) -> Path:
    """A run directory recording that its run ended, as a supervisor leaves."""
    directory = run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "exit.json").write_text(
        json.dumps({"run_id": run_id, "exited_at": "2026-10-24T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    return directory


def _live_pointer(run_id: str) -> Path:
    """A run still in flight: its pointer exists and nothing may be removed."""
    path = pointer_path(run_id)
    _write_json(
        path,
        {
            "run_id": run_id,
            "project": PROJECT,
            "role": "implement",
            "repair": None,
            "scratch": str(dispatch.worker_scratch_dir(run_id)),
        },
    )
    return path


def _repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repository"
    (repo / "docs" / "state" / PROJECT).mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt", "docs")
    _git(repo, "commit", "-q", "-m", "seed repository")
    return repo


RUN = "r-20261024T000000000000-settled-run"

REVIEW_PLAN = "review-scratch-target"
REVIEWED_RUN = "r-20261024T000000000002-reviewed-run"
REVIEW_RUN = "r-20261024T000000000003-review-of-reviewed-run"
REVIEW_BASE = "b" * 40
REVIEW_HEAD = "a" * 40


def _review_repository(crew_home: Path, tmp_path: Path) -> Path:
    """A committed repository mounted as the project, holding the plan it reads."""
    repo = _repository(tmp_path)
    plan = repo / "docs" / "plans" / f"{REVIEW_PLAN}.html"
    plan.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{REVIEW_PLAN}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    plan.write_text(
        _plan_html.write_state(
            bare,
            {
                "type": "plan",
                "slug": REVIEW_PLAN,
                "title": "Review Scratch Target",
                "status": "active",
                "version": 0,
                "comments": {},
            },
        ),
        encoding="utf-8",
    )
    _git(repo, "add", "docs")
    _git(repo, "commit", "-q", "-m", "add the plan the review reads")
    (crew_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    return repo


def _review_record_path() -> Path:
    """The head-keyed review-store path the reviewer was dispatched to write."""
    return review_module.review_path(
        PROJECT, REVIEWED_RUN, reviewed_head_sha=REVIEW_HEAD
    )


def _store_review_record() -> Path:
    record = {
        "status": "parsed",
        "project": PROJECT,
        "reviewed_run_id": REVIEWED_RUN,
        "review_run_id": REVIEW_RUN,
        "reviewed_base_sha": REVIEW_BASE,
        "reviewed_head_sha": REVIEW_HEAD,
        "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        "total": 20 * len(review_module.REVIEW_DIMENSIONS),
        "findings": [],
        "timestamp": "2026-10-24T00:10:00Z",
    }
    path = _review_record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _review_pointer(repository: Path, tmp_path: Path) -> Path:
    """A finished review run's pointer, as its launch left it."""
    manifest = tmp_path / "manifests" / f"{REVIEW_RUN}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: review-of-reviewed-run\n"
        "status: complete\n"
        "checkpoint: the review record is stored\n",
        encoding="utf-8",
    )
    node = {
        "id": f"review-of-{REVIEWED_RUN}",
        "plan": REVIEW_PLAN,
        "section": "s2",
        "time_budget": "25m",
        "role": "review",
        "write_paths": [str(_review_record_path())],
    }
    pointer = {
        "run_id": REVIEW_RUN,
        "project": PROJECT,
        "repo": str(repository),
        "launch": "in-harness",
        "role": "review",
        "backend": "native",
        "created_at": "2026-10-24T00:00:00Z",
        "manifest_path": str(manifest),
        "node": node,
        "scratch": str(dispatch.worker_scratch_dir(REVIEW_RUN)),
    }
    return _write_json(pointer_path(REVIEW_RUN), pointer)


def test_a_release_removes_this_hosts_copy_and_its_stem_sibling(
    scratch_root: Path, crew_home: Path
) -> None:
    copy = _run_copy(RUN)
    sibling = scratch_root / (
        re.match(r"r-\d{8}T\d{12}", RUN).group(0) + "-second-tree"
    )
    sibling.mkdir()
    (sibling / "left-behind.txt").write_text("x\n", encoding="utf-8")

    result = dispatch.remove_worker_scratch(RUN)

    assert result["scratch_removed"] is True
    assert result["scratch_removed_paths"]
    assert result["scratch_host"] == socket.gethostname()
    assert not copy.exists()
    assert not sibling.exists()


def test_a_release_on_a_host_holding_no_copy_reports_nothing_removed(
    scratch_root: Path, crew_home: Path
) -> None:
    result = dispatch.remove_worker_scratch(RUN)

    assert result["scratch_removed"] is False
    assert result["scratch_absent"] is True
    assert result["scratch_removed_paths"] == []
    assert result["scratch_host"] == socket.gethostname()


def test_a_launch_settles_a_finished_runs_copy_on_this_host(
    scratch_root: Path, crew_home: Path
) -> None:
    """The second host: a launch removes a finished run's copy, whatever its age."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    fresh = time.time() - copy.stat().st_ctime
    assert fresh < SCRATCH_GRACE_SECONDS

    dispatch.ensure_worker_scratch("r-20261024T000000000001-another-run")

    assert not copy.exists()


def test_a_retention_sweep_settles_a_finished_runs_copy(
    scratch_root: Path,
    crew_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    (crew_home / "mounts.json").write_text("{}", encoding="utf-8")
    log = tmp_path / "retention.log"

    report = gc.retention_sweep(apply=True, log=log)

    assert not copy.exists()
    assert str(copy) in report["scratch_removed"]
    assert str(copy) in log.read_text(encoding="utf-8")


def test_a_live_pointer_keeps_its_copy(scratch_root: Path, crew_home: Path) -> None:
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    _live_pointer(RUN)

    settle_run_scratch(apply=True)

    assert copy.exists()


def test_settling_never_walks_a_live_runs_copy(
    scratch_root: Path, crew_home: Path, monkeypatch
) -> None:
    """A copy the pass keeps is not sized, so a launch never pays for walking it.

    The pass runs ahead of every launch and resume. Sizing walks every file in a
    copy, and a live run's scratch can hold tens of thousands: walking each live
    copy on every resume held one resume's reservation past the bound that
    reclaims it, so the run was reserved again and never launched. Only a copy
    about to be removed is sized, because its size is recorded as it dies.
    """
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    _live_pointer(RUN)
    dispatch = importlib.import_module("reckon.crew.dispatch")

    walked: list[str] = []
    real = dispatch.tree_size_bytes

    def counting(path, *args, **kwargs):
        walked.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(dispatch, "tree_size_bytes", counting)

    result = settle_run_scratch(apply=True)

    assert copy.exists()
    assert walked == []
    assert [entry["bytes"] for entry in result["entries"]] == [None]


def test_a_copy_a_process_holds_is_left(scratch_root: Path, crew_home: Path) -> None:
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    held = copy / "open.bin"
    held.write_text("held\n", encoding="utf-8")

    with held.open("r"):
        settle_run_scratch(apply=True)

    assert copy.exists()


def test_a_private_home_never_settles_the_host_wide_scratch(
    scratch_root: Path, crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A home that cannot see the live pointers must not delete their copies."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    # The private home stays; only the declaration that pairs it with a scratch
    # root is withdrawn, as a caller that sets RECKON_HOME alone leaves it.
    monkeypatch.delenv(dispatch.WORKER_SCRATCH_ROOT_ENV)
    monkeypatch.setattr(dispatch, "worker_scratch_root", lambda: scratch_root)

    result = settle_run_scratch(apply=True)

    assert result["withheld"] == "state and scratch roots differ"
    assert result["removed"] == []
    assert copy.exists()
    assert copy.is_dir()


def test_naming_only_the_scratch_root_withholds(
    scratch_root: Path, crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scratch root named alone is still paired with an unnamed state home."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    monkeypatch.delenv(dispatch.WORKER_SCRATCH_ROOT_ENV)

    result = settle_run_scratch(apply=True, root=scratch_root)

    assert result["withheld"] == "state and scratch roots differ"
    assert result["removed"] == []
    assert copy.exists()


def test_naming_only_the_state_tree_withholds(
    scratch_root: Path, crew_home: Path
) -> None:
    """The symmetric half: a runs root named alone is still an unnamed pair."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)

    result = settle_run_scratch(apply=True, runs_root=run_dir(RUN).parent)

    assert result["withheld"] == "state and scratch roots differ"
    assert result["removed"] == []
    assert copy.exists()


def test_naming_both_trees_lets_the_pass_remove(
    scratch_root: Path, crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that relocates both declares both and is settled as usual."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    monkeypatch.delenv(dispatch.WORKER_SCRATCH_ROOT_ENV)

    result = settle_run_scratch(
        apply=True, root=scratch_root, runs_root=run_dir(RUN).parent
    )

    assert "withheld" not in result
    assert str(copy) in result["removed"]
    assert not copy.exists()


def test_an_orphan_copy_waits_for_the_grace(
    scratch_root: Path, crew_home: Path
) -> None:
    """No pointer and no run directory: the age rule alone decides."""
    copy = _run_copy(RUN)
    now = time.time()

    settle_run_scratch(apply=True, now=now)
    assert copy.exists()

    settle_run_scratch(apply=True, now=now + SCRATCH_GRACE_SECONDS + 1)
    assert not copy.exists()


def test_a_step_on_a_third_host_settles_its_copy(
    scratch_root: Path, crew_home: Path, tmp_path: Path
) -> None:
    """A node that only runs steps never launches, so the step start settles."""
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    environment = dict(os.environ)
    environment.update(
        {
            launch.STEP_NODE_DIRS_ENV: "",
            "RECKON_STEP_RECORD": str(tmp_path / "step-record"),
            "SLURM_JOB_ID": "1",
            "SLURM_STEP_ID": "1",
        }
    )

    completed = subprocess.run(
        ["bash", "-c", launch._STEP_TASK_WRAPPER, "step", "/bin/true"],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert not copy.exists()


def test_a_promoted_review_runs_scratch_is_removed_by_its_promotion(
    scratch_root: Path, crew_home: Path
) -> None:
    copy = _run_copy(RUN)
    _finished_run_directory(RUN)
    record = {
        "run_id": RUN,
        "project": PROJECT,
        "role": "review",
        "scratch": str(copy),
        "worktree": None,
        "pid": None,
    }

    release = release_module._release_after_promotion(RUN, record, gate="not-run")

    assert release["scratch_removed"] is True
    assert release["scratch_host"] == socket.gethostname()
    assert not copy.exists()


def test_a_review_promoted_through_the_complete_route_removes_its_scratch(
    scratch_root: Path, crew_home: Path, tmp_path: Path
) -> None:
    """The production entry point, not the release function behind it.

    A review run is promoted by the same route every other run takes: the crew
    complete verb calls ``promotion.complete``, which folds the record, releases
    the workspace and records the release on the ledger row.
    """
    repository = _review_repository(crew_home, tmp_path)
    _store_review_record()
    _review_pointer(repository, tmp_path)
    _finished_run_directory(REVIEW_RUN)
    copy = _run_copy(REVIEW_RUN)

    promotion.complete(
        REVIEW_RUN, gate="not-run", root=repository, promoted_by="review-self"
    )

    assert not copy.exists()
    [row] = ledger.runs(PROJECT, root=repository)
    release = row["release"]
    assert release["scratch_removed"] is True
    assert release["scratch_host"] == socket.gethostname()
    # The receipt also lands beside the run's own record, so it survives a
    # landing commit that is rolled back, and it names the same host.
    receipt = json.loads(
        (run_dir(REVIEW_RUN) / release_module.RELEASE_RECEIPT_NAME).read_text(
            encoding="utf-8"
        )
    )
    assert receipt["scratch_removed"] is True
    assert receipt["scratch_host"] == socket.gethostname()


def test_the_receipt_is_written_through_the_atomic_writer(
    scratch_root: Path, crew_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain write_text would leave a reader able to see half a receipt."""
    written: list[Path] = []
    original = _store.write_json_atomically

    def record(path: str | Path, payload: object, **kwargs: object) -> Path:
        written.append(Path(path))
        return original(path, payload, **kwargs)

    monkeypatch.setattr(_store, "write_json_atomically", record)
    _run_copy(RUN)
    _finished_run_directory(RUN)
    repo = _repository(tmp_path)
    (repo / "docs" / "state" / PROJECT / "runs").mkdir(parents=True, exist_ok=True)
    ledger.write_run_file(PROJECT, {"run_id": RUN, "project": PROJECT}, repo)
    release = release_module._release_after_promotion(
        RUN,
        {"run_id": RUN, "project": PROJECT, "role": "review", "worktree": None},
        gate="not-run",
    )
    release_module._record_release_on_ledger(
        project=PROJECT, root=repo, run_id=RUN, release=release, checkout=repo
    )

    receipt = run_dir(RUN) / release_module.RELEASE_RECEIPT_NAME
    assert receipt in written
    assert json.loads(receipt.read_text(encoding="utf-8"))["scratch_removed"] is True
    assert release["scratch_removed"] is True


def test_a_release_receipt_survives_a_refused_landing_commit(
    scratch_root: Path,
    crew_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route that lost the receipt: a landing commit restores its own write.

    A release whose ledger commit cannot stage is rolled back to HEAD, taking
    the receipt with it, so the receipt also lands beside the run's own record.
    """
    _run_copy(RUN)
    _finished_run_directory(RUN)
    record = {"run_id": RUN, "project": PROJECT, "role": "review", "worktree": None}
    release = release_module._release_after_promotion(RUN, record, gate="not-run")
    repo = _repository(tmp_path)
    (repo / "docs" / "state" / PROJECT / "runs").mkdir(parents=True, exist_ok=True)
    ledger.write_run_file(PROJECT, {"run_id": RUN, "project": PROJECT}, repo)

    def refused(*args: object, **kwargs: object) -> dict[str, object]:
        raise RuntimeError("the landing commit could not stage its writes")

    monkeypatch.setattr(release_module, "_commit_landing_writes", refused)
    with pytest.raises(RuntimeError):
        release_module._record_release_on_ledger(
            project=PROJECT,
            root=repo,
            run_id=RUN,
            release=release,
            checkout=repo,
        )

    receipt = json.loads(
        (run_dir(RUN) / release_module.RELEASE_RECEIPT_NAME).read_text(encoding="utf-8")
    )
    assert receipt["scratch_removed"] is True
    assert receipt["scratch_host"] == socket.gethostname()


DELIVERED = "r-20261024T000000000004-delivered-run"


def _pointer_with_process(run_id: str, *, pid: int, start: str | None) -> Path:
    """A delivered run's live pointer, naming the process that could still work it."""
    return _write_json(
        pointer_path(run_id),
        {
            "run_id": run_id,
            "project": PROJECT,
            "role": "implement",
            "repair": None,
            "scratch": str(dispatch.worker_scratch_dir(run_id)),
            "launcher_host": socket.gethostname(),
            "pid": pid,
            "pid_start_time": start,
        },
    )


def _exited_pid() -> int:
    """A pid whose process has exited and been reaped."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _publish_census(copy: Path, size: int, *, node: str | None = None) -> Path:
    """Publish this host's scratch census naming one run copy and its size."""
    state = Path(os.environ["FLEET_STATE_DIR"])
    state.mkdir(parents=True, exist_ok=True)
    return _write_json(
        state / "node-disk.json",
        {
            "utc": "2026-12-07T03:00:00Z",
            "node": node or socket.gethostname().split(".")[0],
            "crew_scratch": {
                "root": str(dispatch.worker_scratch_root()),
                "entries": [
                    {
                        "path": str(copy),
                        "bytes": size,
                        "removed": False,
                        "withheld": "live pointer",
                    }
                ],
            },
        },
    )


def _worked_bytes() -> int:
    """The shipped per-run scratch budget the pass compares a census against."""
    return dispatch.WORKER_SCRATCH_BUDGET_BYTES


def test_a_delivered_over_budget_copy_is_reclaimed_with_its_pointer_kept(
    scratch_root: Path, crew_home: Path
) -> None:
    """The incident: the worker is gone and the tree is large, the pointer stays."""
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    _pointer_with_process(DELIVERED, pid=_exited_pid(), start=None)
    _publish_census(copy, _worked_bytes() + 1)

    result = settle_run_scratch(apply=True, now=time.time())

    assert not copy.exists()
    [entry] = result["entries"]
    assert entry["state"] == gc.RUN_SCRATCH_RECLAIMED
    assert entry["bytes"] == _worked_bytes() + 1
    assert result["bytes_freed"] == _worked_bytes() + 1
    # The record rides the run's own directory, which every host shares, and
    # names the bytes freed and the census reading they were taken from.
    receipt = json.loads(
        (run_dir(DELIVERED) / gc.SCRATCH_REMOVAL_RECEIPT).read_text(encoding="utf-8")
    )
    assert receipt["scratch_removed"] is True
    assert receipt["scratch_removed_paths"] == [
        {"path": str(copy), "bytes": _worked_bytes() + 1}
    ]
    assert receipt["scratch_bytes"] == _worked_bytes() + 1
    assert receipt["budget_bytes"] == _worked_bytes()
    assert receipt["census_utc"] == "2026-12-07T03:00:00Z"
    assert receipt["scratch_host"] == socket.gethostname()
    # The pointer is what the plan says must survive, and what a resume reads.
    assert pointer_path(DELIVERED).exists()


def test_a_live_workers_copy_is_never_reclaimed(
    scratch_root: Path, crew_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However large the census says it is, a copy a live worker holds is kept."""
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    pid = os.getpid()
    _pointer_with_process(DELIVERED, pid=pid, start=dispatch._process_start_time(pid))
    _publish_census(copy, (_worked_bytes() + 1) * 10)
    walked: list[str] = []
    real = dispatch.tree_size_bytes

    def counting(path, *args, **kwargs):
        walked.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(dispatch, "tree_size_bytes", counting)

    result = settle_run_scratch(apply=True)

    assert copy.exists()
    [entry] = result["entries"]
    assert entry["state"] == gc.RUN_SCRATCH_LIVE
    assert entry["withheld"] == "live pointer; worker not proven exited"
    assert result["bytes_freed"] == 0
    # The size came from the census: a live tree is never walked here.
    assert walked == []


def test_an_exited_workers_copy_within_the_budget_is_kept(
    scratch_root: Path, crew_home: Path
) -> None:
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    _pointer_with_process(DELIVERED, pid=_exited_pid(), start=None)
    _publish_census(copy, _worked_bytes() - 1)

    result = settle_run_scratch(apply=True)

    assert copy.exists()
    [entry] = result["entries"]
    assert entry["state"] == gc.RUN_SCRATCH_LIVE
    assert entry["withheld"] == "live pointer; within the per-run budget"


def test_a_copy_no_census_sizes_is_kept(scratch_root: Path, crew_home: Path) -> None:
    """No published size is not a size of zero: the copy is left alone."""
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    _pointer_with_process(DELIVERED, pid=_exited_pid(), start=None)

    result = settle_run_scratch(apply=True)

    assert copy.exists()
    [entry] = result["entries"]
    assert entry["state"] == gc.RUN_SCRATCH_LIVE
    assert entry["withheld"] == "live pointer; no published size"


def test_a_census_from_another_node_is_not_read(
    scratch_root: Path, crew_home: Path
) -> None:
    """Another host's reading says nothing about this host's copies."""
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    _pointer_with_process(DELIVERED, pid=_exited_pid(), start=None)
    _publish_census(copy, _worked_bytes() + 1, node="some-other-node")

    settle_run_scratch(apply=True)

    assert copy.exists()


def test_the_census_publishes_a_live_runs_size(
    scratch_root: Path, crew_home: Path
) -> None:
    """The settle pass reads a size it never walks for; this is where it is read."""
    copy = _run_copy(DELIVERED)
    _live_pointer(DELIVERED)

    report = gc.garbage_collect_orphan_scratch(apply=False, inspect_activity=True)

    [entry] = [row for row in report["entries"] if row["path"] == str(copy)]
    assert entry["withheld"] == "live pointer"
    assert entry["bytes"] == (copy / "worker-temp.txt").stat().st_size


def test_a_resume_after_reclaiming_starts_with_a_fresh_tree(
    scratch_root: Path, crew_home: Path
) -> None:
    copy = _run_copy(DELIVERED)
    _finished_run_directory(DELIVERED)
    _pointer_with_process(DELIVERED, pid=_exited_pid(), start=None)
    _publish_census(copy, _worked_bytes() + 1)
    settle_run_scratch(apply=True)
    assert not copy.exists()

    resumed = dispatch.ensure_worker_scratch(DELIVERED)

    assert resumed.exists()
    assert list(resumed.iterdir()) == []
