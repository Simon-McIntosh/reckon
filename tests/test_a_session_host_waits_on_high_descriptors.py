"""A session host keeps waiting on its descriptors when they are numbered above 1023.

``select.select`` builds an ``fd_set`` bounded by ``FD_SETSIZE`` (1024), so a
descriptor numbered at or above that makes it raise ``ValueError: filedescriptor
out of range in select()``. A session host lives as long as its coordinator
session and its request FIFO and wake pipe are opened after that session has
already opened many descriptors, so a long-lived host reaches those numbers: its
wait raised, the host died, the pane stopped receiving rows, and only re-arming
it brought them back. The wait therefore uses ``poll``, which takes a list and
has no such bound.

The case runs in a subprocess. Raising the soft descriptor limit and holding a
thousand descriptors open is process-wide state that would leak into every later
test in the pytest process, so the subprocess raises its own limit, opens enough
descriptors that the next ones are numbered above 1023, runs the real supervising
loop against a temporary home, and sends it one request. Every crew path is
redirected under the temporary tree, so no real crew directory is read or
written.

Two things are shown beside the claim. The descriptor numbers the host waited on
are printed, so the case shows the wait was actually exercised above 1023 rather
than merely not failing below it. And the loop is shown still waiting after it
served the request, which is what the defect destroyed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Above 1100, as the field's reproduction was: the wait's range is what is under
# test, and the soft limit must be high enough to hold the filler descriptors.
SOFT_LIMIT_TARGET = 1200
# 1023 is the highest number an fd_set can carry, so the filler opens until a
# descriptor is numbered past it; the request and wake pipe are opened after.
FIRST_DESCRIPTOR_ABOVE_THE_LIMIT = 1030

SUBPROCESS_TIMEOUT_SECONDS = 120

PROGRAM = r'''
"""Drive one session host whose request and wake descriptors are numbered high.

Written to a scratch directory by the test and run as a subprocess, because the
limit it raises and the descriptors it opens are process-wide.
"""

import json
import os
import resource
import sys
import threading
import time

TARGET_SOFT = int(sys.argv[1])
ABOVE = int(sys.argv[2])
HOME = sys.argv[3]


def report(**payload):
    print(json.dumps(payload))
    raise SystemExit(0)


def main():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < TARGET_SOFT:
        report(
            skipped=(
                "the hard descriptor limit is %d, below the %d this case needs"
                % (hard, TARGET_SOFT)
            )
        )
    # Raised only where the host's own soft limit is lower: the reproduction
    # needs a limit above 1100, and a host that already grants more keeps it.
    if soft < TARGET_SOFT:
        resource.setrlimit(resource.RLIMIT_NOFILE, (TARGET_SOFT, hard))
    raised_soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]

    filler = []
    try:
        while True:
            descriptor = os.open(os.devnull, os.O_RDONLY)
            filler.append(descriptor)
            if descriptor >= ABOVE:
                break
    except OSError as exc:
        report(error="could not open a descriptor above %d: %s" % (ABOVE, exc))

    os.environ["RECKON_HOME"] = os.path.join(HOME, "config")
    os.environ["RECKON_SESSION_HOST_STATE_DIR"] = os.path.join(HOME, "state")
    os.environ["RECKON_SESSION_HOST_LOG_DIR"] = os.path.join(HOME, "logs")
    os.environ["RECKON_SESSION_HOST_POLL_SECONDS"] = "0.05"
    os.environ["RECKON_SESSION_HOST_BACKOFF"] = "0.0"
    os.environ["XDG_RUNTIME_DIR"] = os.path.join(HOME, "run")

    from reckon.crew import session_host as module

    start = module.process_start_time(os.getpid()) or "0"
    owner = {"pid": os.getpid(), "start_time": start}
    fifo = module._fifo_path(owner)
    if fifo is None:
        report(error="the owner pair resolved no request FIFO path")
    fifo.parent.mkdir(parents=True, exist_ok=True)
    if fifo.exists():
        fifo.unlink()
    os.mkfifo(fifo)

    writer = os.open(fifo, os.O_RDWR)
    requests = os.fdopen(os.open(fifo, os.O_RDWR), "r", errors="replace")
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    os.set_blocking(wake_write, False)

    spawned = []

    class StubHost(module.SessionHost):
        """A host whose follower is a recorded pid, so no process is started."""

        def _spawn(self, child):
            spawned.append(1)
            return 900000 + len(spawned)

        def _poll_exit(self, child):
            return None

        def _stop_child(self, child):
            child.pid = None

    host = StubHost(
        owner=owner,
        follower_argv=["a-stub-follower"],
        environ=dict(os.environ),
        live_view=lambda _project, _session: None,
    )
    returned = []
    errors = []

    def _supervise():
        try:
            returned.append(host.supervise(requests, wake_read))
        except BaseException as exc:
            errors.append("%s: %s" % (type(exc).__name__, exc))

    worker = threading.Thread(target=_supervise, daemon=True)
    worker.start()
    request = json.dumps(
        {"project": "alpha", "session": "high-descriptor", "owner_checked": True}
    )
    os.write(writer, (request + "\n").encode())

    deadline = time.monotonic() + 60.0
    while not spawned and worker.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    still_waiting = worker.is_alive()
    handled = list(spawned)
    # Read the census while the child is still recorded as running: a stop
    # clears the child's pid, and a pid-less unsettled child is not published.
    children = [entry["project"] for entry in host.record()["children"]]

    host.request_stop()
    os.write(wake_write, b"x")
    worker.join(timeout=30.0)

    report(
        soft_before=soft,
        raised_soft=raised_soft,
        hard=hard,
        request_fd=requests.fileno(),
        wake_fd=wake_read,
        above=min(requests.fileno(), wake_read) > 1023,
        spawned=handled,
        still_waiting=still_waiting,
        returned=returned,
        errors=errors,
        joined=not worker.is_alive(),
        children=children,
        state_dir=os.environ["RECKON_SESSION_HOST_STATE_DIR"],
    )


main()
'''


def _run_case(tmp_path: Path) -> dict:
    harness = tmp_path / "harness"
    harness.mkdir()
    script = harness / "drive_the_host.py"
    script.write_text(PROGRAM, encoding="utf-8")

    for name in ("run", "cache", "config"):
        (tmp_path / name).mkdir(exist_ok=True)

    environ = dict(os.environ)
    environ.update(
        {
            "RECKON_HOME": str(tmp_path / "config"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            str(SOFT_LIMIT_TARGET),
            str(FIRST_DESCRIPTOR_ABOVE_THE_LIMIT),
            str(tmp_path),
        ],
        cwd=str(REPO_ROOT),
        env=environ,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert lines, (
        "the driver printed no result: "
        f"returncode={completed.returncode} stderr={completed.stderr[-2000:]}"
    )
    return json.loads(lines[-1])


def test_the_host_serves_a_request_whose_descriptors_are_above_1023(
    tmp_path: Path,
) -> None:
    """The loop waits past 1023, serves one request, and is still waiting after."""
    result = _run_case(tmp_path)

    if "skipped" in result:
        pytest.skip(result["skipped"])

    # The instrument first: the case must show it really waited on numbers the
    # fd_set cannot hold, or a pass here would say nothing about the defect.
    assert result["raised_soft"] > 1100, (
        "the soft descriptor limit in force is not above 1100: "
        f"before={result['soft_before']} after={result['raised_soft']}"
    )
    assert result["above"] is True, (
        f"the host did not wait on a descriptor above 1023: "
        f"request={result['request_fd']} wake={result['wake_fd']}"
    )
    assert not result["errors"], (
        f"the supervising loop raised where it must keep waiting: {result['errors']}"
    )

    assert result["spawned"] == [1], (
        f"the request was not served: spawned={result['spawned']!r}"
    )
    assert result["children"] == ["alpha"], (
        f"the census does not name the served pair: {result['children']!r}"
    )
    assert result["still_waiting"] is True, (
        "the loop was not still waiting after serving the request"
    )
    assert result["returned"] == [0], (
        f"the loop did not return cleanly after a stop: {result['returned']!r}"
    )
    assert result["joined"] is True, "the loop did not end after a stop request"

    # No real crew directory is read or written: every path the host resolved
    # sits under the temporary tree the case built.
    assert result["state_dir"].startswith(str(tmp_path)), (
        f"the host recorded outside the temporary tree: {result['state_dir']}"
    )
