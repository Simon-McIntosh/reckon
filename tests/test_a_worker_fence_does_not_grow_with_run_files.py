"""A review's launch size is independent of its reviewed run's file count."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess

import pytest

from reckon import nested_launch
from tests.test_a_review_delivers_past_a_replaced_directory import Store

NEGATIVE_CONTROL_MUTATION = (
    "at the base revision the 2,000-file launch is longer than the 20-file "
    "one and carries an argument over 128 KiB"
)


def _composition(tmp_path, monkeypatch, files):
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    paths = store.composition()["write_paths"]
    store.review_manifest.parent.mkdir(parents=True, exist_ok=True)
    store.review_manifest.write_text("status: in-progress\n")
    store.reviewed_manifest.write_text("status: complete\n")
    for number in range(files - 1):
        (store.reviewed_directory / f"log-{number:04d}.txt").write_text("readable\n")
    stub = store.base / "probe.py"
    stub.write_text(
        "#!/usr/bin/python3\n"
        "import errno, json, os\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['REVIEWED_DIRECTORY'])\n"
        "files = [p for p in root.iterdir() if p.is_file()]\n"
        "for path in files: path.read_text()\n"
        "refused = 0\n"
        "for path in (root / 'manifest.md', root / 'log-0000.txt'):\n"
        "    try: path.write_text('tampered')\n"
        "    except OSError as exc:\n"
        "        assert exc.errno == errno.EROFS, exc\n"
        "        refused += 1\n"
        "Path(os.environ['REVIEW_RECORD']).write_text('delivered')\n"
        "print(json.dumps({'read': len(files), 'refused': refused}))\n"
    )
    stub.chmod(0o755)
    return store, paths, store.composed_argv(paths, stub=stub)


def _metrics(argv):
    return {
        "total": sum(len(word.encode()) + 1 for word in argv),
        "longest": max(len(word.encode()) for word in argv),
    }


def test_a_worker_fence_does_not_grow_with_run_files(tmp_path, monkeypatch):
    store, paths, small = _composition(tmp_path, monkeypatch, 20)
    for number in range(19, 1999):
        (store.reviewed_directory / f"log-{number:04d}.txt").write_text("readable\n")
    large = store.composed_argv(paths, stub=store.base / "probe.py")
    pairs = {"worker": (small, large)}
    recipes = [
        json.loads(
            base64.urlsafe_b64decode(
                argv[argv.index(nested_launch.WORKER_FENCE_ENV) + 1]
            )
        )
        for argv in (small, large)
    ]
    pairs["scheduler"] = tuple(
        nested_launch._task_command(recipe, ["true"]) for recipe in recipes
    )
    measurements = {kind: tuple(map(_metrics, pair)) for kind, pair in pairs.items()}
    for kind, (before, after) in measurements.items():
        print(f"launch_metrics {kind} files=20 {before} files=2000 {after}")
    for kind, (before, after) in measurements.items():
        assert before["total"] == after["total"], (kind, before, after)
        assert after["longest"] < 128 * 1024, (kind, after)


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
def test_the_large_review_reads_run_files_and_cannot_write_them(tmp_path, monkeypatch):
    store, paths, argv = _composition(tmp_path, monkeypatch, 2000)
    completed = subprocess.run(
        argv,
        env={
            "HOME": str(store.home),
            "REVIEWED_DIRECTORY": str(store.reviewed_directory),
            "REVIEW_RECORD": paths[0],
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    print(f"fence_access {result}")
    assert result == {"read": 2000, "refused": 2}
    assert store.reviewed_manifest.read_text() == "status: complete\n"
    assert store.reviewed_directory.joinpath("log-0000.txt").read_text() == "readable\n"
    assert (
        store.reviewed_directory.joinpath("review-records")
        .joinpath(paths[0].split("/")[-1])
        .read_text()
        == "delivered"
    )
