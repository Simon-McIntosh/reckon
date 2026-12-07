"""A launch waits while the node its reservation runs on is below its reserve.

A reservation is granted with no shell, so nothing of its own runs on the node
and nothing samples that node's scratch filesystem. The fleet node's reading
gates admission, but a launch that joins a reservation granted elsewhere puts
its scratch on the reservation's node, which nothing was reading. So the
reservation publishes its node's reading from the moment the allocation is
granted, before any worker joins it and without one, and a launch that would
step into it is held exactly as admission holds the fleet node: queued under
the existing node-disk verdict, naming the node, its free bytes and its reserve,
and launched once the node is back above it.

The cases here are the eight the section is measured by. They are driven
through the readers and the writers the production paths use — the reservation's
own publisher, the admission pass's hold reader, and the launch composition — so
a helper that reads correctly while the call site consults the wrong node still
fails. Two cases go further and drive a real dispatch, because "the request
stays queued rather than launching" is only observable on that path.

Every case is hermetic. ``RECKON_HOME`` is a temporary crew home, the fleet
state is a temporary directory, the scheduler is a recording stub on the PATH,
and the receiving fleet's reading and the reservation's are files this module
writes with the exact fields a reading carries. The dispatch cases substitute
the launcher, so no worker is spawned and no harness is reached.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reckon import crew
from reckon._backends import LaunchPlan
from reckon.crew import dispatch_launch, placement
from reckon.crew import fleet_supervisor as supervisor
from reckon.crew.admission import service as admission_service
from reckon.crew.dispatch_admission import LaneHeld

JOB = "88000001"
CREATED_JOB = "88000002"
RESERVATION_NODE = "reservation-node"
FLEET_NODE = "fleet-node"

GIB = 1024**3

# Every stub records its own argv, grants a job id for ``salloc`` and answers a
# queue probe. The ``%N`` probe is what tells the dispatch the node its new
# allocation was granted, so it answers with a node name rather than a state.
_RECORDING_SCHEDULER = """#!/bin/sh
name=${0##*/}
printf '%s\\t%s\\n' "$name" "$*" >> "$FAKE_SCHEDULER_LOG"
case "$name" in
  salloc)
    printf 'salloc: Granted job allocation %s\\n' "${FAKE_JOB:-88000002}"
    ;;
  squeue)
    case "$*" in
      *%N*) printf '%s\\n' "${FAKE_SQUEUE_NODE:-reservation-node}" ;;
      *) printf '%s\\n' RUNNING ;;
    esac
    ;;
esac
exit 0
"""


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Keep the crew home and the fleet state inside the test's own tree."""
    home = tmp_path / "config"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("FLEET_STATE_DIR", str(state))
    monkeypatch.setenv(supervisor.NODE_DISK_ROOT_ENV, str(tmp_path / "scratch"))
    (tmp_path / "scratch").mkdir()
    return {"home": home, "state": state}


@pytest.fixture()
def scheduler(tmp_path, monkeypatch):
    """A recording scheduler first on the PATH, plus a backend command stub."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in ("salloc", "sbatch", "srun", "squeue", "scontrol"):
        stub = directory / name
        stub.write_text(_RECORDING_SCHEDULER, encoding="utf-8")
        stub.chmod(0o755)
    backend = directory / "codex"
    backend.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    backend.chmod(0o755)
    monkeypatch.setenv("FAKE_SCHEDULER_LOG", str(tmp_path / "scheduler.log"))
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(directory), os.environ.get("PATH", "")])
    )
    return directory


def _asked(name: str) -> list[str]:
    log = Path(os.environ["FAKE_SCHEDULER_LOG"])
    if not log.exists():
        return []
    return [
        line
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.startswith(name + "\t")
    ]


def _reserve() -> int:
    return supervisor.node_disk_reserve_bytes()


def _reading(
    path: Path,
    *,
    node: str,
    job: str,
    reserve: int,
    free: int,
    age_seconds: float = 0,
) -> dict:
    """Write a reading with every field a published sample carries."""
    moment = datetime.now(UTC) - timedelta(seconds=age_seconds)
    sample = {
        "utc": moment.isoformat(),
        "mount": str(Path(os.environ[supervisor.NODE_DISK_ROOT_ENV])),
        "total_bytes": 100 * reserve,
        "used_bytes": 100 * reserve - free,
        "free_bytes": free,
        "free_inodes": 1_000_000,
        "reserve_bytes": reserve,
        "under_reserve": free < reserve,
        "largest_entries": [],
        "entries_complete": True,
        "node": node,
        "job_id": job,
        "sampler_pid": os.getpid(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sample), encoding="utf-8")
    return sample


def _publish_fleet(node: str = FLEET_NODE, *, job: str = "777777") -> None:
    """Publish a fleet record and a fresh reading from the fleet node."""
    state = supervisor.state_directory()
    (state / supervisor.RECORD_NAME).write_text(
        json.dumps({"node": node, "job_id": job}), encoding="utf-8"
    )
    _reading(
        state / supervisor.NODE_DISK_RECORD,
        node=node,
        job=job,
        reserve=_reserve(),
        free=3 * _reserve(),
    )


def _reservation_record(node: str = RESERVATION_NODE, *, job: str = JOB) -> dict:
    return {
        "job_id": job,
        "node": node,
        "scheduler": placement.RESERVATION_SCHEDULER,
        "step_scheduler": placement.RESERVATION_STEP_SCHEDULER,
        "options": placement.reservation_options(
            partition=placement.RESERVATION_PARTITION,
            cores=placement.RESERVATION_CORES,
            memory_gb=placement.RESERVATION_MEMORY_GB,
        ),
        "size": {
            "cores": placement.RESERVATION_CORES,
            "memory_gb": placement.RESERVATION_MEMORY_GB,
        },
        "partition": placement.RESERVATION_PARTITION,
        "roster_limit": placement.RESERVATION_ROSTER_LIMIT,
        "roster_basis": placement.RESERVATION_ROSTER_BASIS,
    }


def _publish_reservation(*, free: int) -> dict:
    """Publish a reservation record and its node's reading at ``free`` bytes."""
    record = _reservation_record()
    placement.publish_reservation(record)
    _reading(
        placement.reservation_node_disk_path(JOB),
        node=RESERVATION_NODE,
        job=JOB,
        reserve=_reserve(),
        free=free,
    )
    return record


def _plan() -> LaunchPlan:
    return LaunchPlan(
        backend="alpha",
        dialect="codex",
        argv=["/opt/backends/bin/codex", "exec", "--task", "t"],
        cwd="/work/tree",
        stdin_text="",
        environment={"PATH": os.environ["PATH"]},
        final_message_path=None,
        resumed_session=None,
    )


def _placed_backend() -> dict:
    return {
        "launch": "cli",
        "command": "codex",
        "placement": {"scheduler": "srun", "options": ["--partition=all"]},
    }


def _resolve() -> LaunchPlan:
    return dispatch_launch.resolve_backend_placement(_plan(), _placed_backend(), "proj")


# ── 1. The reservation node publishes its own reading ───────────────────────


def test_the_reservation_node_publishes_a_reading_the_hold_reads(monkeypatch):
    """The reading names the node that wrote it and the job it was read for.

    A reservation publishes from its own node with no worker present, so the
    reading is the only thing that says where the step's scratch will land. The
    hold reads that reading: above the reserve it imposes nothing.
    """
    monkeypatch.setattr("socket.gethostname", lambda: RESERVATION_NODE)
    original = os.statvfs
    blocks = 3 * _reserve() // 4096
    monkeypatch.setattr(
        supervisor.os,
        "statvfs",
        lambda path: (
            os.statvfs_result(
                (4096, 4096, 10 * blocks, 7 * blocks, blocks, 10 * blocks, 5, 5, 0, 255)
            )
            if Path(path) == Path(os.environ[supervisor.NODE_DISK_ROOT_ENV])
            else original(path)
        ),
    )

    placement.publish_reservation_node_disk(JOB)

    sample = placement.reservation_node_disk_sample(
        {"job_id": JOB, "node": RESERVATION_NODE}
    )
    assert sample is not None
    assert sample["node"] == RESERVATION_NODE
    assert sample["job_id"] == JOB
    assert sample["free_bytes"] > sample["reserve_bytes"]
    assert (
        placement.reservation_node_disk_hold({"job_id": JOB, "node": RESERVATION_NODE})
        is None
    )


# ── 2. Fleet node above, reservation node below ─────────────────────────────


def test_a_full_reservation_node_holds_a_launch_while_the_fleet_node_has_room(
    scheduler,
):
    """The fleet node has room and the reservation node does not, so it holds.

    This is the case that was invisible: admission reads the fleet node and
    admits, while the step's scratch lands on the reservation's node. The hold
    is the existing reserve verdict, naming that node, its free bytes and the
    reserve, and the step is never composed.
    """
    _publish_fleet()
    _publish_reservation(free=_reserve() // 4)

    hold = admission_service.node_disk_admission_hold("proj")

    assert hold is not None
    assert hold["kind"] == "node-disk-reserve"
    assert f"Reservation node {RESERVATION_NODE}" in hold["reason"]
    assert str(_reserve() // 4) in hold["reason"]
    assert str(_reserve()) in hold["reason"]
    with pytest.raises(placement.ReservationDiskHeld) as raised:
        _resolve()
    assert raised.value.hold["reason"] == hold["reason"]
    # Nothing was placed: the launch composition refused before composing argv.
    assert _asked("srun") == []


# ── 3. The same request launches once the reservation node has room ─────────


def test_the_same_request_launches_once_the_reservation_node_has_room(scheduler):
    """A later reading above the reserve releases the hold and the step runs."""
    _publish_fleet()
    _publish_reservation(free=_reserve() // 4)
    assert admission_service.node_disk_admission_hold("proj") is not None

    _reading(
        placement.reservation_node_disk_path(JOB),
        node=RESERVATION_NODE,
        job=JOB,
        reserve=_reserve(),
        free=3 * _reserve(),
    )

    assert admission_service.node_disk_admission_hold("proj") is None
    placed = _resolve()
    assert "--overlap" in placed.argv
    assert f"--jobid={JOB}" in placed.argv


# ── 4. A direct dispatch with room on its lane is queued, not launched ──────


CONFIG = {
    "default_backend": "alpha",
    "backends": {
        "alpha": {
            "launch": "cli",
            "command": "codex",
            "model": "some-model",
            "effort": "high",
            "sandbox": "worktree-full",
            "session_reuse": True,
            "time_budget": "25m",
            "placement": {
                "scheduler": "srun",
                "options": ["--partition=all"],
                "state_query": ["squeue", "-h", "-j", "{job}", "-o", "%T"],
                "reason_query": ["squeue", "-h", "-j", "{job}", "-o", "%r"],
            },
        },
    },
    "roles": {"implement": {}, "review": {"sandbox": "read-only"}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


@pytest.fixture()
def repo(tmp_path, _isolated_state):
    """A throwaway git repository carrying the worktree fleet script."""
    root = tmp_path / "repo"
    (root / "skills" / "reckon-build" / "scripts").mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    source = (
        Path(__file__).absolute().parents[1]
        / "skills"
        / "reckon-build"
        / "scripts"
        / "worktree_fleet.py"
    )
    (root / "skills" / "reckon-build" / "scripts" / "worktree_fleet.py").write_text(
        source.read_text()
    )
    (root / "docs" / "plans" / "plan-a.html").write_text(
        """<!doctype html>
<html><head>
<meta name="docs-project" content="proj">
<meta name="reckon-type" content="plan">
<meta name="plan-slug" content="plan-a">
</head><body><h2 id="s3">§3 — Dispatch</h2></body></html>
"""
    )
    (root / "seed.txt").write_text("seed\n")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "worker@example.invalid"],
        ["config", "user.name", "Worker"],
        ["add", "seed.txt", "skills", "docs/plans/plan-a.html"],
        ["commit", "-q", "-m", "chore: dispatch fixture"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    (_isolated_state["home"] / "mounts.json").write_text(
        json.dumps({"proj": str(root / "docs")})
    )
    return root


def _node(tmp_path) -> crew.TaskNode:
    return crew.TaskNode(
        id="node-reservation-disk",
        goal="land one worker on a backend",
        plan="plan-a",
        section="§3",
        done_when="uv run pytest -q reports passed",
        write_paths=["reckon/_backends.py"],
        time_budget="20m",
        spec_level="guided",
    )


def _dispatch(repo: Path, tmp_path: Path) -> dict:
    launch_calls: list = []

    def launcher(*args, **kwargs):
        launch_calls.append((args, kwargs))
        return 1

    with pytest.raises(LaneHeld) as raised:
        crew.dispatch(
            node=_node(tmp_path),
            project="proj",
            repo=repo,
            config=CONFIG,
            session="sess",
            launcher=launcher,
        )
    assert launch_calls == []
    return raised.value


def test_a_direct_dispatch_with_room_on_its_lane_is_queued_under_the_hold(
    scheduler, repo, tmp_path
):
    """A dispatch that would join a full reservation node stores a request.

    The lane has room and the reservation is live; the only thing wrong is the
    node the step would run on. Rather than start a worker there, the dispatch
    keeps its run id as a queued request under the hold, so the admission
    service launches it when the node frees space.
    """
    _publish_fleet()
    _publish_reservation(free=_reserve() // 4)

    held = _dispatch(repo, tmp_path)

    assert held.queued["run_id"]
    assert f"Reservation node {RESERVATION_NODE}" in str(held.queued["reason"])
    pointer = crew.pointer_path(held.queued["run_id"])
    assert json.loads(pointer.read_text())["phase"] == "queued"
    assert _asked("srun") == []


# ── 5. A stale reservation reading holds under the stale verdict ────────────


def test_a_stale_reservation_reading_holds_under_the_stale_verdict(scheduler):
    """An aged reading cannot stand in for room, and the hold names its node.

    A sampler that stopped publishing is reported as the stale reading it is,
    against the reservation node, so a reader knows which node's sampler to
    restore rather than seeing a made-up space measurement.
    """
    _publish_fleet()
    record = _reservation_record()
    placement.publish_reservation(record)
    _reading(
        placement.reservation_node_disk_path(JOB),
        node=RESERVATION_NODE,
        job=JOB,
        reserve=_reserve(),
        free=3 * _reserve(),
        age_seconds=supervisor.node_disk_sample_max_age_seconds() * 4,
    )

    hold = placement.reservation_node_disk_hold(record)

    assert hold is not None
    assert hold["kind"] == "node-disk-stale"
    assert f"Reservation node {RESERVATION_NODE}" in hold["reason"]


# ── 6. A dispatch that creates the reservation waits for its first reading ──


def test_a_creating_dispatch_queues_until_its_granted_node_publishes(
    scheduler, repo, tmp_path
):
    """A dispatch that mints the allocation reads the node it was granted.

    The allocation is asked for and its job id published, but the node it was
    granted has published no reading yet, so the request waits under the
    unreadable verdict naming that node rather than starting on an unmeasured
    disk. Once the node publishes above the reserve, the hold clears and the
    step is composed into the same job.
    """
    _publish_fleet()

    held = _dispatch(repo, tmp_path)

    assert held.queued["run_id"]
    reason = str(held.queued["reason"])
    assert "has not been published" in reason
    assert RESERVATION_NODE in reason
    record = placement.read_reservation("proj")
    assert record is not None
    assert record["job_id"] == CREATED_JOB
    assert record["node"] == RESERVATION_NODE
    assert not placement.reservation_node_disk_path(CREATED_JOB).exists()

    _reading(
        placement.reservation_node_disk_path(CREATED_JOB),
        node=RESERVATION_NODE,
        job=CREATED_JOB,
        reserve=_reserve(),
        free=3 * _reserve(),
    )

    assert placement.reservation_node_disk_hold(record) is None
    placed = _resolve()
    assert f"--jobid={CREATED_JOB}" in placed.argv


# ── 7. A reservation node above the reserve from the start ──────────────────


def test_a_reservation_with_room_launches_its_step(scheduler):
    """With a current reading above the reserve the step is placed, unheld."""
    _publish_fleet()
    _publish_reservation(free=3 * _reserve())

    assert admission_service.node_disk_admission_hold("proj") is None
    placed = _resolve()
    assert "--overlap" in placed.argv
    assert f"--jobid={JOB}" in placed.argv
    assert _asked("salloc") == []


# ── 8. The reserve is the existing node tmp reserve setting ─────────────────


def test_the_hold_reads_the_existing_node_tmp_reserve(scheduler):
    """No new floor: the reserve is the shipped node tmp reserve setting.

    Both the reading and the hold use the one setting the fleet node already
    uses, so the reservation node is held against the same floor and a new
    knob was not introduced for it.
    """
    from reckon import flight

    shipped = supervisor.DEFAULT_NODE_DISK_RESERVE_BYTES
    configured = (
        flight.resolve()
        .config.get("worktree", {})
        .get("node_tmp_reserve_bytes", shipped)
    )
    assert _reserve() == int(configured) == shipped == 8 * GIB

    _publish_fleet()
    record = _publish_reservation(free=shipped // 2)
    hold = placement.reservation_node_disk_hold(record)

    assert hold is not None
    assert hold["kind"] == "node-disk-reserve"
    assert hold["disk"]["reserve_bytes"] == shipped
    assert str(shipped) in hold["reason"]
