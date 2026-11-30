"""A job the fence re-applies on a GPU node still reaches the node's GPUs.

The fence mounts a fresh devtmpfs over /dev, and since 23 November the fence a
worker's job carries to its compute node does the same, so the job saw none of
the node's GPU device nodes: on 29 November a fenced nova worker's job on an
H200 failed with CUDA_ERROR_NO_DEVICE, and a probe on another GPU partition
listed only a CPU device. The fence now binds the GPU nodes back by name with
the optional bind, so a node that has them shows them and a node that lacks
them runs the task as before.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from reckon import _worker_fence
from tests.test_a_gate_run_starts_inside_the_sandbox import _bwrap, _run_task


def test_the_fence_binds_every_gpu_node_back_after_its_devtmpfs(
    tmp_path: Path,
) -> None:
    (tmp_path / "home").mkdir()
    (tmp_path / "run").mkdir()
    argv = _worker_fence.fence_argv(
        ["/bin/true"],
        writable_directories=[str(tmp_path / "run")],
        home=str(tmp_path / "home"),
        manifest_path=str(tmp_path / "run" / "manifest.md"),
    )
    dev = argv.index("--dev")
    assert argv[dev + 1] == "/dev"
    for node in _worker_fence.GPU_DEVICE_NODES:
        triple = ["--dev-bind-try", node, node]
        positions = [
            index for index in range(len(argv) - 2) if argv[index : index + 3] == triple
        ]
        assert positions, f"{node} is not bound back"
        assert positions[0] > dev, f"{node} is bound before the devtmpfs hides it"
    assert "/dev/nvidia0" in _worker_fence.GPU_DEVICE_NODES
    assert "/dev/nvidiactl" in _worker_fence.GPU_DEVICE_NODES
    assert "/dev/nvidia-uvm" in _worker_fence.GPU_DEVICE_NODES


def test_a_job_on_a_node_without_the_device_still_runs(tmp_path: Path) -> None:
    """An optional device node absent on the job's node never refuses the task."""
    absent = tmp_path / "no-such-gpu-node"
    recipe = {
        "argv": [
            _bwrap(),
            "--dev-bind",
            "/",
            "/",
            "--dev-bind-try",
            str(absent),
            str(absent),
        ],
        "program": _bwrap(),
        "carried_program": None,
        "directories": [],
        "directory_sources": [],
        "scratch": str(tmp_path),
        "limit": "test composition",
    }

    result = _run_task(tmp_path, recipe, ["/bin/sh", "-c", "echo RAN"])

    assert result.returncode == 0, result.stderr
    assert "RAN" in result.stdout
    assert "cannot bind" not in result.stderr


def test_a_present_device_node_is_visible_inside_the_fence(tmp_path: Path) -> None:
    """A node the fence binds by name is the host's node inside the fence."""
    present = Path(tempfile.mkdtemp(dir=tmp_path)) / "device-stand-in"
    present.write_text("host node\n")
    recipe = {
        "argv": [
            _bwrap(),
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--dev-bind-try",
            str(present),
            str(present),
        ],
        "program": _bwrap(),
        "carried_program": None,
        "directories": [],
        "directory_sources": [],
        "scratch": str(tmp_path),
        "limit": "test composition",
    }
    if not os.access(_bwrap(), os.X_OK):
        pytest.skip("no fence program on this host")

    result = _run_task(tmp_path, recipe, ["/bin/cat", str(present)])

    assert result.returncode == 0, result.stderr
    assert "host node" in result.stdout
