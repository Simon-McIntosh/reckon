"""A review's launch size is independent of its reviewed run's file count."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path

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
    fixture_contents = {"manifest.md": "status: complete\n"}
    fixture_contents.update(
        (f"log-{number:04d}.txt", "readable\n") for number in range(files - 1)
    )
    for name, content in fixture_contents.items():
        (store.reviewed_directory / name).write_text(content)
    inventory = store.base / "fixture-files.json"
    inventory.write_text(json.dumps(fixture_contents))
    stub = store.base / "probe.py"
    stub.write_text(
        "#!/usr/bin/python3\n"
        "import errno, json, os\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['REVIEWED_DIRECTORY'])\n"
        "expected = json.loads(Path(os.environ['FIXTURE_INVENTORY']).read_text())\n"
        "files = sorted(p for p in root.iterdir() if p.is_file())\n"
        "read, refused = [], []\n"
        "for path in files:\n"
        "    content = path.read_text()\n"
        "    if path.name in expected: assert content == expected[path.name], path\n"
        "    read.append(path.name)\n"
        "    try: path.write_text('tampered')\n"
        "    except OSError as exc:\n"
        "        assert exc.errno == errno.EROFS, exc\n"
        "        refused.append(path.name)\n"
        "    else: raise AssertionError('write permitted: ' + str(path))\n"
        "assert set(expected) <= set(read), set(expected) - set(read)\n"
        "Path(os.environ['REVIEW_RECORD']).write_text('delivered')\n"
        "print(json.dumps({'read': read, 'refused': refused}))\n"
    )
    stub.chmod(0o755)
    return store, paths, store.composed_argv(paths, stub=stub), fixture_contents


def _metrics(argv):
    return {
        "total": sum(len(word.encode()) + 1 for word in argv),
        "longest": max(len(word.encode()) for word in argv),
    }


def test_a_worker_fence_does_not_grow_with_run_files(tmp_path, monkeypatch):
    store, paths, small, _fixture_contents = _composition(tmp_path, monkeypatch, 20)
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
    store, paths, argv, fixture_contents = _composition(tmp_path, monkeypatch, 2000)
    completed = subprocess.run(
        argv,
        env={
            "HOME": str(store.home),
            "REVIEWED_DIRECTORY": str(store.reviewed_directory),
            "REVIEW_RECORD": paths[0],
            "FIXTURE_INVENTORY": str(store.base / "fixture-files.json"),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    readable, refused = set(result["read"]), set(result["refused"])
    print(
        f"fence_access fixture_files={len(fixture_contents)} "
        f"read={len(readable)} refused={len(refused)} "
        f"extra_entries={sorted(readable - fixture_contents.keys())}"
    )
    assert fixture_contents.keys() <= readable
    assert readable == refused
    for name, expected in fixture_contents.items():
        assert (store.reviewed_directory / name).read_text() == expected
    assert Path(paths[0]).read_text() == "delivered"
