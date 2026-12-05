"""Rehearsal harness for the lane-at-eighty measure.

Roles:
  worker   a resident stand-in worker: touches a stand-in footprint, then
           repeatedly takes one of the gate's ``width`` slot files, holds it,
           releases it and idles. A held slot is one request in flight.
  cohort   spawns one node's share of workers and republishes that node's live
           count and OOM counters to a shared state file.
  measure  builds a throwaway crew home and checkout, queues real requests
           through the crew's pointer store, publishes a stand-in router
           document of the given width, and drives the real admission pass
           (reckon.crew.queue_admission.admit_once) with a launcher that spawns
           workers. It samples in-flight, live workers per node, the OOM
           counters and the queue, and records every pass's own duration.

The router and the workers are stand-ins. The admission pass, the pointer
store, the gate arithmetic, the process count and the OOM accounting are real.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-a"
SECTION = "dispatch"

CONFIG = {
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "omp",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


def slot_path(gate, index):
    return gate / f"slot-{index:02d}.lock"


def try_acquire_slot(gate, width, wid):
    """Claim one free slot, starting from this worker's own index."""
    for offset in range(width):
        path = slot_path(gate, (wid + offset) % width)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except OSError:
            continue
        try:
            os.write(fd, str(os.getpid()).encode())
        finally:
            os.close(fd)
        return path
    return None


def held_slot_count(gate):
    return sum(1 for path in gate.glob("slot-*.lock") if path.exists())


def reap_stale_slots(gate, max_age):
    """Remove a slot whose holder died without releasing it."""
    now = time.time()
    reaped = 0
    for path in gate.glob("slot-*.lock"):
        try:
            if now - path.stat().st_mtime > max_age:
                path.unlink()
                reaped += 1
        except OSError:
            continue
    return reaped


def worker_main(args):
    gate = Path(args.gate)
    stop = Path(args.stop_file)
    pid_file = Path(args.pid_file)
    try:
        Path("/proc/self/oom_score_adj").write_text("1000", encoding="utf-8")
    except OSError:
        pass
    try:
        resident = bytearray(int(args.mem_mb) * 1024 * 1024)
    except MemoryError:
        return 3
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    held = None
    stopping = {"value": False}

    def stop_handler(_signum, _frame):
        stopping["value"] = True

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    hold = float(args.hold_ms) / 1000.0
    tool = float(args.tool_ms) / 1000.0
    poll = float(args.poll_ms) / 1000.0
    try:
        while not stop.exists() and not stopping["value"]:
            if held is None:
                held = try_acquire_slot(gate, int(args.width), int(args.wid))
                if held is None:
                    time.sleep(poll)
                    continue
            deadline = time.monotonic() + hold
            while (
                time.monotonic() < deadline
                and not stop.exists()
                and not stopping["value"]
            ):
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            try:
                held.unlink()
            except OSError:
                pass
            held = None
            deadline = time.monotonic() + tool
            while time.monotonic() < deadline:
                if stop.exists() or stopping["value"]:
                    break
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    finally:
        if held is not None:
            try:
                held.unlink()
            except OSError:
                pass
        try:
            pid_file.unlink()
        except OSError:
            pass
    return 0 if resident is None else 0


def _read_oom_counter(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return -1
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill" and value.strip().isdigit():
            return int(value.strip())
    return -1


def step_oom_kills():
    try:
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return -1
    for line in text.splitlines():
        if "::" in line:
            path = line.split("::")[1]
            return _read_oom_counter(
                "/sys/fs/cgroup/" + path.lstrip("/") + "/memory.events"
            )
    return -1


def job_oom_kills():
    """The scheduler job cgroup's oom_kill counter, or -1 when unreadable."""
    job = os.environ.get("SLURM_JOB_ID") or ""
    if not job:
        return -1
    return _read_oom_counter(
        "/sys/fs/cgroup/system.slice/slurmstepd.scope/job_" + job + "/memory.events"
    )


def oom_readings():
    return {"job": job_oom_kills(), "step": step_oom_kills()}


def mem_available_kb():
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return -1
    return -1


def cohort_main(args):
    gate = Path(args.gate)
    state = Path(args.state)
    stop = Path(args.stop_file)
    node = args.node
    pid_dir = state / "pids" / node
    pid_dir.mkdir(parents=True, exist_ok=True)
    script = str(Path(__file__).resolve())
    children = []
    for index in range(int(args.workers)):
        children.append(
            subprocess.Popen(
                [
                    sys.executable,
                    script,
                    "worker",
                    "--gate",
                    str(gate),
                    "--stop-file",
                    str(stop),
                    "--pid-file",
                    str(pid_dir / ("w-%03d.pid" % index)),
                    "--mem-mb",
                    str(args.mem_mb),
                    "--hold-ms",
                    str(args.hold_ms),
                    "--tool-ms",
                    str(args.tool_ms),
                    "--poll-ms",
                    str(args.poll_ms),
                    "--width",
                    str(args.width),
                    "--wid",
                    str(index),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
    baseline = oom_readings()
    alive_file = state / "alive" / (node + ".json")
    alive_file.parent.mkdir(parents=True, exist_ok=True)

    def write_alive():
        live = [child.pid for child in children if child.poll() is None]
        readings = oom_readings()
        alive_file.write_text(
            json.dumps(
                {
                    "node": node,
                    "at": datetime.now(UTC).isoformat(),
                    "count": len(live),
                    "oom_kill_job": readings["job"],
                    "oom_kill_step": readings["step"],
                    "oom_kill_baseline": baseline,
                }
            )
            + "\n",
            encoding="utf-8",
        )

    try:
        while not stop.exists():
            write_alive()
            time.sleep(2.0)
    finally:
        for child in children:
            if child.poll() is None:
                child.send_signal(signal.SIGTERM)
        for child in children:
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
        write_alive()
    return 0


def _run(repository, *arguments):
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def build_checkout(repository):
    scripts = repository / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1] / "skills" / "reckon-build" / "scripts"
    for name in ("worktree_fleet.py",):
        if (source / name).exists():
            (scripts / name).write_text(
                (source / name).read_text(encoding="utf-8"), encoding="utf-8"
            )
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    plan = repository / "docs" / "plans" / (PLAN + ".html")
    plan.parent.mkdir(parents=True, exist_ok=True)
    quote = '"'
    plan.write_text(
        "\n".join(
            [
                "<!doctype html>",
                '<meta name="docs-project" content="' + PROJECT + '">',
                '<meta name="reckon-type" content="plan">',
                '<meta name="plan-slug" content="' + PLAN + '">',
                '<h2 id="' + SECTION + '">Dispatch</h2>',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _run(repository, "init", "-q", "-b", "main")
    _run(repository, "config", "user.email", "worker@example.invalid")
    _run(repository, "config", "user.name", "Worker")
    _run(repository, "add", "--", "docs", "skills")
    _run(repository, "commit", "--allow-empty", "-q", "-m", "chore: seed checkout")


def queue_request(repository, index):
    from reckon.crew.node import TaskNode

    run_id = "r-eighty-%04d" % index
    node = TaskNode(
        id="eighty-node-%04d" % index,
        goal="hold this request at the lane's width",
        plan=PLAN,
        section=SECTION,
        done_when="pytest tests/test_a_queued_run_is_admitted.py reports 1 passed",
        write_paths=["eighty-%04d.txt" % index],
        time_budget="20m",
        spec_level="exact",
    )
    joined = datetime.now(UTC).isoformat()
    return {
        "run_id": run_id,
        "project": PROJECT,
        "session": SESSION,
        "repo": str(repository),
        "node": node.as_dict(),
        "backend": "clive",
        "launch": "cli",
        "local": True,
        "phase": "queued",
        "queued_at": joined,
        "created_at": joined,
        "hold": {"held": True},
        "dispatch_options": {
            "project": PROJECT,
            "plan_slug": PLAN,
            "section": SECTION,
            "session": SESSION,
            "local": True,
            "no_watch": True,
            "overrides": [],
        },
    }


def publish_router(lane, width, in_flight, waiting, worker_slots):
    lane.write_text(
        json.dumps(
            {
                "headroom": max(0, width - in_flight),
                "running": in_flight,
                "waiting": waiting,
                "router_generation_gate": {
                    "enabled": True,
                    "width": width,
                    "effective_width": width,
                    "in_flight": in_flight,
                    "waiting": waiting,
                    "paused": False,
                    "reason": None,
                    "config_path": str(lane.with_suffix(".gate.json")),
                },
                "admission": {
                    "worker_slots": worker_slots,
                    "new_session_worker_slots": 0,
                    "observed_seconds": 900,
                    "sessions": {SESSION: {"worker_slots": worker_slots}},
                    "verdict": "full" if worker_slots <= 0 else "open",
                },
            }
        ),
        encoding="utf-8",
    )


def live_worker_count(pids):
    live = 0
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            live += 1
        else:
            live += 1
    return live


def read_alive(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"count": 0, "oom_kill_job": -1, "oom_kill_step": -1}


def measure_main(args):
    """Ramp the lane, then sample it across the window."""
    from reckon.crew import queue_admission, runs

    run_dir = Path(args.run_dir)
    artifacts = run_dir / "artifacts"
    state = run_dir / "state"
    gate = state / "gate"
    stop = state / "stop"
    crew_home = run_dir / "crew-home"
    repository = run_dir / "checkout"
    lane = run_dir / "lane.json"
    for path in (artifacts, state, gate, stop, crew_home):
        path.mkdir(parents=True, exist_ok=True)
    for stale in gate.glob("slot-*.lock"):
        stale.unlink(missing_ok=True)
    for stale in stop.glob("*"):
        if stale.is_file():
            stale.unlink(missing_ok=True)

    os.environ["RECKON_HOME"] = str(crew_home)
    flight_dir = run_dir / "flight"
    flight_dir.mkdir(parents=True, exist_ok=True)
    flight_file = flight_dir / "flight.yaml"
    flight_file.write_text(
        "admission:\n  pass_budget_seconds: %r\n" % float(args.pass_budget_seconds),
        encoding="utf-8",
    )
    os.environ["RECKON_FLIGHT_CONFIG"] = str(flight_file)
    build_checkout(repository)
    (crew_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    config = json.loads(json.dumps(CONFIG))
    config["backends"]["clive"]["lane_document"] = str(lane)

    def resolve(_pointer):
        return config

    requests = int(args.requests)
    for index in range(requests):
        runs.queue_dispatch(queue_request(repository, index))
    publish_router(lane, args.width, 0, 0, min(args.max_launches_per_pass, args.width))

    script = str(Path(__file__).resolve())
    logs = run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handles = []
    local = []
    local_pid_dir = state / "pids" / args.local_node
    local_pid_dir.mkdir(parents=True, exist_ok=True)

    def launcher(plan, log_path, stderr_path, prompt_path):
        index = len(local)
        handle = open(logs / ("%s-worker-%03d.log" % (args.local_node, index)), "ab")
        child = subprocess.Popen(
            [
                sys.executable,
                script,
                "worker",
                "--gate",
                str(gate),
                "--stop-file",
                str(stop / "all.stop"),
                "--pid-file",
                str(local_pid_dir / ("w-%03d.pid" % index)),
                "--mem-mb",
                str(args.mem_mb),
                "--hold-ms",
                str(args.hold_ms),
                "--tool-ms",
                str(args.tool_ms),
                "--poll-ms",
                str(args.poll_ms),
                "--width",
                str(args.width),
                "--wid",
                str(index),
            ],
            stdout=handle,
            stderr=handle,
        )
        local.append(child)
        handles.append(handle)
        return child.pid

    remote_processes = []
    remote_nodes = [n for n in args.remote_nodes.split(",") if n]
    for node in remote_nodes:
        cohort_log = open(logs / (node + "-cohort.log"), "ab")
        handles.append(cohort_log)
        remote_processes.append(
            subprocess.Popen(
                [
                    "srun",
                    "--nodes=1",
                    "--nodelist=" + node,
                    "--ntasks=1",
                    "--cpus-per-task=1",
                    "--cpu-bind=none",
                    sys.executable,
                    script,
                    "cohort",
                    "--gate",
                    str(gate),
                    "--state",
                    str(state),
                    "--stop-file",
                    str(stop / "all.stop"),
                    "--node",
                    node,
                    "--workers",
                    str(args.remote_workers),
                    "--mem-mb",
                    str(args.mem_mb),
                    "--hold-ms",
                    str(args.hold_ms),
                    "--tool-ms",
                    str(args.tool_ms),
                    "--poll-ms",
                    str(args.poll_ms),
                    "--width",
                    str(args.width),
                ],
                cwd=str(repository),
                stdout=cohort_log,
                stderr=cohort_log,
            )
        )

    for node, process in zip(remote_nodes, remote_processes):
        deadline = time.monotonic() + 60.0
        alive = state / "alive" / (node + ".json")
        while time.monotonic() < deadline and not alive.exists():
            if process.poll() is not None:
                break
            time.sleep(2.0)
        if not alive.exists():
            raise RuntimeError(
                "cohort on %s never reported alive; see logs/%s-cohort.log"
                % (node, node)
            )

    oom_baseline = oom_readings()
    passes = []
    samples = []
    stop_reason = []
    passes_path = artifacts / "passes.json"
    samples_path = artifacts / "samples.json"

    def remote_alive():
        total = 0
        oom = -1
        for node in remote_nodes:
            reading = read_alive(state / "alive" / (node + ".json"))
            total += int(reading.get("count") or 0)
            value = int(reading.get("oom_kill_job", -1))
            oom = value if oom < 0 else max(oom, value)
        return {"count": total, "oom_kill_job": oom}

    def publish(live_now):
        in_flight = held_slot_count(gate)
        total_live = live_now + int(remote_alive().get("count") or 0)
        if args.ignore_allowance:
            slots = requests
        else:
            duty = args.hold_ms / float(args.hold_ms + args.tool_ms)
            capacity = int(round(args.width / duty))
            slots = max(0, min(capacity - total_live, args.target - total_live))
            slots = min(slots, args.max_launches_per_pass)
        waiting = max(0, total_live - in_flight)
        publish_router(lane, args.width, in_flight, waiting, slots)
        return in_flight, slots

    def oom_moved():
        current = oom_readings()
        return any(
            oom_baseline.get(key, -1) >= 0 and current.get(key, -1) > oom_baseline[key]
            for key in ("job", "step")
        )

    def one_pass(note):
        live = live_worker_count([child.pid for child in local])
        in_flight, slots = publish(live)
        started = time.monotonic()
        result = queue_admission.admit_once(config_for=resolve, launcher=launcher)
        seconds = time.monotonic() - started
        readings = oom_readings()
        reads = result.get("reads") if isinstance(result.get("reads"), dict) else {}
        record = {
            "at": datetime.now(UTC).isoformat(),
            "note": note,
            "seconds": round(seconds, 3),
            "queue_seconds": result.get("queue_seconds"),
            "waits_seconds": result.get("waits_seconds"),
            "gate": result.get("gate"),
            "stage_reads": {
                str(stage): len(entries or ()) for stage, entries in reads.items()
            },
            "launched": len(result["launched"]),
            "failed": len(result["failed"]),
            "live_before": live,
            "remote_before": int(remote_alive().get("count") or 0),
            "in_flight_before": in_flight,
            "slots_published": slots,
            "budget_exhausted": bool(result.get("launch_budget_exhausted")),
            "oom_job": readings["job"],
            "oom_step": readings["step"],
        }
        passes.append(record)
        passes_path.write_text(json.dumps(passes, indent=1) + "\n", encoding="utf-8")
        return record

    def sample(note):
        live_local = live_worker_count([child.pid for child in local])
        remote = remote_alive()
        in_flight = held_slot_count(gate)
        readings = oom_readings()
        all_live = runs.list_live(project=PROJECT)
        queued = sum(1 for p in all_live if str(p.get("phase") or "") == "queued")
        record = {
            "at": datetime.now(UTC).isoformat(),
            "note": note,
            "in_flight": in_flight,
            "live_local": live_local,
            "live_remote": int(remote.get("count") or 0),
            "live_total": live_local + int(remote.get("count") or 0),
            "waiting": max(0, live_local + int(remote.get("count") or 0) - in_flight),
            "queued": queued,
            "present": len(all_live),
            "oom_kill_job": readings["job"],
            "oom_kill_step": readings["step"],
            "oom_kill_remote": int(remote.get("oom_kill_job", -1)),
            "mem_available_kb": mem_available_kb(),
        }
        samples.append(record)
        samples_path.write_text(json.dumps(samples, indent=1) + "\n", encoding="utf-8")
        return record

    def sleep_while_passes(seconds, note):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            one_pass(note)
            if args.stop_on_oom and oom_moved():
                stop_reason.append("oom")
                return
            time.sleep(max(0.0, min(20.0, deadline - time.monotonic())))

    try:
        ramp_deadline = time.monotonic() + args.ramp_seconds
        while time.monotonic() < ramp_deadline:
            one_pass("ramp")
            if args.stop_on_oom:
                if oom_moved():
                    stop_reason.append("oom")
                    break
            total_live = live_worker_count([child.pid for child in local]) + int(
                remote_alive().get("count") or 0
            )
            if total_live >= args.target:
                break
            time.sleep(2.0)
        settle = time.monotonic() + args.settle_seconds
        while time.monotonic() < settle:
            one_pass("settle")
            if args.stop_on_oom and oom_moved():
                stop_reason.append("oom")
                break
            time.sleep(5.0)
        window_start = time.monotonic()
        sample("window-open")
        for index in range(1, args.window_samples):
            if stop_reason:
                break
            target_at = window_start + index * args.sample_seconds
            sleep_while_passes(
                max(0.0, target_at - time.monotonic()), "window-%02d" % index
            )
            if stop_reason:
                break
            reap_stale_slots(gate, args.hold_ms / 1000.0 * 4 + 30.0)
            sample("window-%02d" % index)
        if not stop_reason:
            sample("window-close")
    finally:
        (stop / "all.stop").touch()
        for child in local:
            if child.poll() is None:
                child.send_signal(signal.SIGTERM)
        for child in local:
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
        for handle in handles:
            handle.close()
        for process in remote_processes:
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()

    final_live = runs.list_live(project=PROJECT)
    final_queued = sum(1 for p in final_live if str(p.get("phase") or "") == "queued")
    final_oom = oom_readings()
    oom_delta = {}
    for key in ("job", "step"):
        if final_oom[key] >= 0 and oom_baseline[key] >= 0:
            oom_delta[key] = final_oom[key] - oom_baseline[key]
        else:
            oom_delta[key] = None
    all_seconds = [p["seconds"] for p in passes]
    window_passes = [p for p in passes if p["note"].startswith("window")]
    ramp_passes = [p for p in passes if p["note"] == "ramp"]
    window_samples = [s for s in samples if s["note"].startswith("window")]
    in_flights = [s["in_flight"] for s in window_samples]
    totals = [s["live_total"] for s in window_samples]
    window_max = max([p["seconds"] for p in window_passes], default=0.0)
    ramp_max = max([p["seconds"] for p in ramp_passes], default=0.0)
    oom_readable = any(value is not None for value in oom_delta.values())
    verdict = {
        "in_flight_median_ok": bool(in_flights)
        and statistics.median(in_flights) >= args.min_in_flight,
        "live_min_ok": bool(totals) and min(totals) >= args.min_live,
        "window_passes_ok": window_max < args.max_pass_seconds,
        "ramp_passes_ok": ramp_max < args.max_pass_seconds,
        "zero_oom": oom_readable and all(value == 0 for value in oom_delta.values()),
        "queue_ok": len(final_live) == requests,
        "stop_reason": "".join(stop_reason) or None,
    }
    verdict["all"] = all(
        [
            verdict["in_flight_median_ok"],
            verdict["live_min_ok"],
            verdict["window_passes_ok"],
            verdict["ramp_passes_ok"],
            verdict["zero_oom"],
            verdict["queue_ok"],
        ]
    )
    report = {
        "width": args.width,
        "target_local": args.target,
        "remote_workers": args.remote_workers,
        "remote_nodes": remote_nodes,
        "worker_capacity": int(
            round(args.width / (args.hold_ms / float(args.hold_ms + args.tool_ms)))
        ),
        "requests": requests,
        "max_launches_per_pass": args.max_launches_per_pass,
        "pass_budget_seconds": args.pass_budget_seconds,
        "ignore_allowance": bool(args.ignore_allowance),
        "window_seconds": args.window_seconds,
        "samples": samples,
        "in_flight": {
            "median": statistics.median(in_flights) if in_flights else 0,
            "min": min(in_flights) if in_flights else 0,
            "max": max(in_flights) if in_flights else 0,
            "readings": len(in_flights),
        },
        "live_total": {
            "min": min(totals) if totals else 0,
            "max": max(totals) if totals else 0,
            "readings": len(totals),
        },
        "admission_passes": {
            "count": len(passes),
            "max_seconds": round(max(all_seconds), 3) if all_seconds else 0,
            "median_seconds": round(statistics.median(all_seconds), 3)
            if all_seconds
            else 0,
            "window_count": len(window_passes),
            "window_max_seconds": round(window_max, 3),
            "ramp_count": len(ramp_passes),
            "ramp_max_seconds": round(ramp_max, 3),
            "over_bound": [
                {"note": p["note"], "seconds": p["seconds"], "launched": p["launched"]}
                for p in passes
                if p["seconds"] >= args.max_pass_seconds
            ],
        },
        "oom": {"baseline": oom_baseline, "final": final_oom, "delta": oom_delta},
        "queue_end": {
            "present": len(final_live),
            "queued": final_queued,
            "launched": len(final_live) - final_queued,
            "all_created": len(final_live) == requests,
        },
        "verdict": verdict,
    }
    (artifacts / "report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"verdict": verdict, "in_flight": report["in_flight"]}))
    print(json.dumps({"live_total": report["live_total"]}))
    print(json.dumps({"admission_passes": report["admission_passes"]}))
    print(json.dumps({"oom": report["oom"]}))
    print(json.dumps({"queue_end": report["queue_end"]}))
    return 0 if verdict["all"] else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    worker = sub.add_parser("worker")
    worker.add_argument("--gate", required=True)
    worker.add_argument("--stop-file", required=True)
    worker.add_argument("--pid-file", required=True)
    worker.add_argument("--mem-mb", type=int, default=250)
    worker.add_argument("--hold-ms", type=int, default=470)
    worker.add_argument("--tool-ms", type=int, default=530)
    worker.add_argument("--poll-ms", type=int, default=20)
    worker.add_argument("--width", type=int, default=80)
    worker.add_argument("--wid", type=int, default=0)
    worker.set_defaults(func=worker_main)

    cohort = sub.add_parser("cohort")
    cohort.add_argument("--gate", required=True)
    cohort.add_argument("--state", required=True)
    cohort.add_argument("--stop-file", required=True)
    cohort.add_argument("--node", required=True)
    cohort.add_argument("--workers", type=int, default=50)
    cohort.add_argument("--mem-mb", type=int, default=250)
    cohort.add_argument("--hold-ms", type=int, default=470)
    cohort.add_argument("--tool-ms", type=int, default=530)
    cohort.add_argument("--poll-ms", type=int, default=20)
    cohort.add_argument("--width", type=int, default=80)
    cohort.set_defaults(func=cohort_main)

    measure = sub.add_parser("measure")
    measure.add_argument("--run-dir", required=True)
    measure.add_argument("--width", type=int, default=80)
    measure.add_argument("--target", type=int, default=135)
    measure.add_argument("--remote-nodes", default="")
    measure.add_argument("--remote-workers", type=int, default=50)
    measure.add_argument("--start-remote", action="store_true")
    measure.add_argument("--requests", type=int, default=600)
    measure.add_argument("--max-launches-per-pass", type=int, default=24)
    measure.add_argument("--ignore-allowance", action="store_true")
    measure.add_argument("--mem-mb", type=int, default=250)
    measure.add_argument("--hold-ms", type=int, default=470)
    measure.add_argument("--tool-ms", type=int, default=530)
    measure.add_argument("--poll-ms", type=int, default=20)
    measure.add_argument("--ramp-seconds", type=int, default=600)
    measure.add_argument("--settle-seconds", type=int, default=60)
    measure.add_argument("--window-seconds", type=int, default=3600)
    measure.add_argument("--window-samples", type=int, default=13)
    measure.add_argument("--sample-seconds", type=int, default=300)
    measure.add_argument("--min-in-flight", type=int, default=72)
    measure.add_argument("--min-live", type=int, default=175)
    measure.add_argument("--max-pass-seconds", type=float, default=30.0)
    measure.add_argument("--pass-budget-seconds", type=float, default=20.0)
    measure.add_argument("--stop-on-oom", action="store_true")
    measure.add_argument("--local-node", default="local")
    measure.set_defaults(func=measure_main)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
