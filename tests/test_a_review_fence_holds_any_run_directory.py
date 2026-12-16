"""A review fence bounds its arguments and grants only record writes."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from reckon import _worker_fence
from tests.test_a_review_delivers_past_a_replaced_directory import Store

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is not installed"
)


def _fixture(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    paths = store.composition()["write_paths"]
    store.review_manifest.parent.mkdir(parents=True, exist_ok=True)
    store.review_manifest.write_text("status: in-progress\n")
    record = Path(paths[0])
    record.parent.mkdir(parents=True, exist_ok=True)
    store.reviewed_manifest.write_text("status: complete\n")
    return store, paths, record


def _launch(store, paths, source):
    probe = store.base / "probe.py"
    probe.write_text(f"#!{sys.executable}\n{source}\n")
    probe.chmod(0o755)
    return subprocess.run(
        store.composed_argv(paths, stub=probe),
        cwd=store.base,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_large_review_launches_with_constant_argument_count(tmp_path, monkeypatch):
    store, paths, record = _fixture(tmp_path, monkeypatch)
    trace = store.review_manifest.parent / "argument-counts.jsonl"
    wrapper = store.base / "count-bwrap.py"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "words = sys.argv[1:]\n"
        "expanded = []\n"
        "index = 0\n"
        "while index < len(words):\n"
        "    if words[index] == '--args':\n"
        "        fd = int(words[index + 1])\n"
        "        data = os.pread(fd, os.fstat(fd).st_size, 0)\n"
        "        expanded.extend(data.rstrip(b'\\0').split(b'\\0'))\n"
        "        index += 2\n"
        "    else:\n"
        "        expanded.append(words[index])\n"
        "        index += 1\n"
        f"with open({str(trace)!r}, 'a') as stream:\n"
        "    stream.write(json.dumps({'arguments': len(expanded) + 1}) + '\\n')\n"
        f"os.execv({shutil.which('bwrap')!r}, sys.argv)\n"
    )
    wrapper.chmod(0o755)
    monkeypatch.setattr(_worker_fence, "fence_program", lambda: str(wrapper))
    counts = {}
    seeded_entries = len(list(store.reviewed_directory.iterdir()))
    for entries in (10, 10_000):
        for number in range(seeded_entries, entries):
            (store.reviewed_directory / f"entry-{number}").touch(exist_ok=True)
        assert len(list(store.reviewed_directory.iterdir())) == entries
        trace.write_text("")
        completed = _launch(
            store,
            paths,
            f"from pathlib import Path\nPath({str(record)!r}).write_text('record')",
        )
        counts[entries] = sum(
            json.loads(line)["arguments"] for line in trace.read_text().splitlines()
        )
        print(
            f"review_fence entries={entries} arguments={counts[entries]} exit={completed.returncode}"
        )
        assert completed.returncode == 0, completed.stderr
        assert record.read_text() == "record"
    assert counts[10] == counts[10_000], counts


def test_review_cannot_create_a_sibling(tmp_path, monkeypatch):
    store, paths, record = _fixture(tmp_path, monkeypatch)
    sibling = store.reviewed_directory / "new-entry"
    completed = _launch(
        store,
        paths,
        "import errno\nfrom pathlib import Path\n"
        f"Path({str(record)!r}).write_text('record')\n"
        "try:\n"
        f"    Path({str(sibling)!r}).write_text('tampered')\n"
        "except OSError as exc:\n"
        "    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM), exc\n"
        "else:\n"
        "    raise AssertionError('review created a new sibling beside its record directory')",
    )
    assert completed.returncode == 0, completed.stderr
    assert record.read_text() == "record"
    assert not sibling.exists()
