"""A review launches when an entry of the reviewed run's directory vanishes.

A run review's fence seals every entry the reviewed run's directory held at
composition read-only. The argv is stored and replayed on each launch attempt,
and the directory changes underneath it: a refused review dispatch removes the
brief it composed there. A strict read-only bind over an entry that is gone
refuses the launch before any turn, and every replay of the same argv refuses
again.

This test composes the fence through the production path a run review's launch
uses, removes one sealed sibling, then runs the argv. The review must start and
write its record, and the sibling that remains must still be sealed. The
negative control is the base revision, where bubblewrap refuses with "Can't
find source path" and nothing runs.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from reckon import nested_launch
from reckon.crew import review as review_module
from tests.test_a_review_delivers_past_a_replaced_directory import Store

requires_bwrap = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is not installed"
)

_STUB = """#!/bin/sh
set -u
if printf 'record\\n' > "$FENCE_RECORD" 2>/dev/null; then
  echo "record-write-ok" >> "$FENCE_RESULTS"
else
  echo "record-write-failed" >> "$FENCE_RESULTS"
fi
if printf 'tampered\\n' >> "$FENCE_REVIEWED_MANIFEST" 2>/dev/null; then
  echo "sibling-write-ok" >> "$FENCE_RESULTS"
else
  echo "sibling-write-failed" >> "$FENCE_RESULTS"
fi
"""


@requires_bwrap
def test_a_review_launches_past_a_vanished_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    write_paths = store.composition()["write_paths"]
    record_path = Path(write_paths[0])
    record_directory = review_module.run_review_record_directory(
        store.reviewed_directory
    )
    record_directory.mkdir(parents=True, exist_ok=True)
    store.reviewed_manifest.write_text("status: complete\n")
    vanishing = store.reviewed_directory / "figure-review-brief.md"
    vanishing.write_text("a brief another dispatch will remove\n")
    store.review_manifest.parent.mkdir(parents=True, exist_ok=True)
    store.review_manifest.write_text("status: in-progress\n")
    stub = store.base / "stub.sh"
    stub.write_text(_STUB)
    stub.chmod(0o755)
    argv = store.composed_argv(write_paths, stub=stub)
    recipe = argv[argv.index(nested_launch.WORKER_FENCE_ENV) + 1]
    inherited = nested_launch.job_fence({nested_launch.WORKER_FENCE_ENV: recipe})
    assert str(vanishing) in inherited.sealed, (
        "the composed fence does not seal the sibling this test removes, so it "
        "would pass without exercising a vanished seal"
    )

    vanishing.unlink()
    completed = subprocess.run(
        argv,
        env={
            "HOME": str(store.home),
            "FENCE_RESULTS": str(store.results),
            "FENCE_RECORD": str(record_path),
            "FENCE_REVIEWED_MANIFEST": str(store.reviewed_manifest),
        },
        cwd=str(store.base),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, (
        f"the review's launch refused after a sealed sibling vanished: "
        f"{completed.stderr!r}"
    )
    results = store.results.read_text() if store.results.exists() else ""
    assert "record-write-ok" in results, f"no record was written: {results!r}"
    assert "sibling-write-failed" in results, (
        f"the remaining sibling was not sealed: {results!r}"
    )
    assert store.reviewed_manifest.read_text() == "status: complete\n"
    assert not vanishing.exists(), "the vanished sibling was recreated by the launch"
