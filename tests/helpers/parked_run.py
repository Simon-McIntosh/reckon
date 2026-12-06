"""A run parked on an external wait, as the liveness readers see it.

A parked run holds a live pointer that names its worktree while its phase reads
terminal-looking and its worker process is gone, and its manifest says what it
awaits. Every reader of worktree liveness has to answer that shape, so this is
the single place the shape is constructed: a reaped pid, phase ``complete``, and
a waiting manifest naming an external job.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from reckon.crew.runs import _write_json, pointer_path, run_dir

# The job a parked run awaits. It names an external reference rather than an
# exit code, so a manifest validator reads the wait as a real external wait,
# and the probe that answers it prints the job's state.
WAIT_CONDITION = "job 1280609 finishes the forward solve"
WAIT_PROBE = ["squeue", "-h", "-j", "1280609"]


def dead_pid() -> int:
    """A pid the kernel reports as gone: a reaped child."""
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


def park_run(
    repository: Path,
    run_id: str,
    tree: Path,
    *,
    project: str,
    node: str | Mapping[str, Any] | None = None,
) -> None:
    """Write the pointer and waiting manifest of a run parked mid-measure.

    ``node`` is the pointer's own node field: a name for a run whose node
    declares nothing, or the node mapping where a test needs the write paths a
    parked peer declares.
    """
    _write_json(
        Path(pointer_path(run_id)),
        {
            "run_id": run_id,
            "pid": dead_pid(),
            "phase": "complete",
            "worktree": str(tree),
            "repo": str(repository),
            "project": project,
            "node": node if node is not None else tree.name,
        },
    )
    directory = run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.md").write_text(
        "node: parked-node\n"
        "status: waiting\n"
        f"wait_condition: {WAIT_CONDITION}\n"
        f"wait_probe: {json.dumps(WAIT_PROBE)}\n"
        "wait_terminal: exit:0\n"
        "resume_brief: read the job log and continue\n",
        encoding="utf-8",
    )
