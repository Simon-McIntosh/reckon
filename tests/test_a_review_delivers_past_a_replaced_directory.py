"""A review's record reaches its grant after that directory is replaced.

A run review is granted its record inside ``review-records/`` in the directory
of the run it reviews. The fence binds that directory at launch, and bubblewrap
pins a bind to the destination inode in the mount namespace: once the directory
is replaced while the review runs, every write to the path fails ``read-only
file system``.

The fence now binds the reviewed run's directory — the inode that stays — and
seals every entry it already held read-only after the grant. The record lands in
whatever ``review-records/`` stands at the granted path when the write happens,
and the run under review still cannot be rewritten by its reviewer.

This test composes the fence through the production path a run review's launch
uses, runs it, replaces the record directory while the fenced command is alive,
and then lets the command write. The negative control is the base revision,
where the write after the replacement is refused and no record reaches the
granted path.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from reckon import _worker_fence
from reckon.crew import dispatch_admission, recovery_review_subject
from reckon.crew import review as review_module
from reckon.crew import runs

PROJECT = "reckon"
REVIEWED_ID = "r-20261201T030000000000-reviewed-run"
REVIEW_ID = "r-20261201T031000000000-review-of-reviewed-run"
HEAD = "a" * 7

requires_bwrap = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is not installed"
)

# The work a review's fenced command reduces to: report itself up, wait for the
# test to replace the record directory, write the record at the first granted
# path, write its own manifest, then try to append to the *reviewed* run's
# manifest. The sibling attempt exists so the seal is exercised, not assumed: a
# grant that widened to the whole run directory would let it through.
_STUB = """#!/bin/sh
set -u
: > "$FENCE_READY"
while [ ! -e "$FENCE_REPLACED" ]; do sleep 0.05; done
if printf '%s\\n' "$FENCE_BODY" > "$FENCE_RECORD" 2>/dev/null; then
  printf 'status: complete\\n' > "$FENCE_MANIFEST"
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


def _record_body() -> str:
    """A complete review record, as a reviewer writes one."""
    return json.dumps(
        {
            "project": PROJECT,
            "reviewed_run_id": REVIEWED_ID,
            "review_run_id": REVIEW_ID,
            "reviewed_base_sha": "b" * 7,
            "reviewed_head_sha": HEAD,
            "status": "parsed",
            "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 4),
            "total": 4 * len(review_module.REVIEW_DIMENSIONS),
        }
    )


class Store:
    """A synthetic crew home holding a reviewed run and its review's run."""

    def __init__(self, root: Path) -> None:
        self.base = root
        self.home = root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
    def point_the_stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RECKON_HOME", str(self.base))
        # The run directories resolve through the configured crew home, so they
        # are read only once that home points at this tree.
        self.review_directory = Path(runs.run_dir(REVIEW_ID))
        self.review_manifest = self.review_directory / "manifest.md"
        self.results = self.review_directory / "results.txt"
        self.ready = self.review_directory / "ready"
        self.replaced = self.review_directory / "replaced"
        self.reviewed_directory = Path(runs.run_dir(REVIEWED_ID))
        self.reviewed_manifest = self.reviewed_directory / "manifest.md"
        scratch = self.base / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(scratch))
        # The run's own scratch directory is granted by construction, so the
        # fence refuses to launch while it is absent.
        (scratch / REVIEW_ID).mkdir(parents=True, exist_ok=True)
        # The fence seals the node tmp, so a synthetic crew home under a host tmp
        # would read as broken rather than as sealed and the stub would never
        # execute. Pin it inside this tree, as the sibling fence suites do.
        node_tmp = self.base / "node-tmp"
        node_tmp.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(_worker_fence, "NODE_TMP_ROOT", node_tmp)
        monkeypatch.setattr(
            _worker_fence,
            "node_tmp_runtime_paths",
            lambda: [node_tmp / "fleet", node_tmp / ".codex"],
        )

    def composition(self) -> dict:
        """The run review's dispatch fields, composed through the production path."""
        return recovery_review_subject._review_dispatch_fields(
            {
                "run_id": REVIEWED_ID,
                "project": PROJECT,
                "node": {"id": "reviewed-run", "time_budget": "20m"},
            },
            delta=None,
        )

    def fence_roots(self, write_paths) -> tuple:
        return dispatch_admission._fence_write_roots(
            backend={"launch": "cli", "command": "true", "sandbox": "worktree-full"},
            repository=str(self.base / "repo"),
            run_directory=str(self.review_manifest.parent),
            manifest_path=str(self.review_manifest),
            worktree=None,
            declared_write_paths=tuple(write_paths),
        )

    def composed_argv(self, write_paths, *, stub: Path) -> list[str]:
        return _worker_fence.fence_argv(
            [str(stub)],
            writable_directories=self.fence_roots(write_paths),
            manifest_path=str(self.review_manifest),
            home=str(self.home),
        )

    def write_stub(self) -> Path:
        stub = self.base / "stub.sh"
        stub.write_text(_STUB)
        stub.chmod(0o755)
        return stub

def _wait_for(path: Path, *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"the fenced command did not signal {path}")


@requires_bwrap
def test_a_review_delivers_past_a_replaced_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    write_paths = store.composition()["write_paths"]
    record_directory = review_module.run_review_record_directory(
        store.reviewed_directory
    )
    record_path = Path(write_paths[0])
    assert record_path.parent == record_directory, (
        f"the review's first granted path {record_path} is not inside the "
        f"record directory {record_directory}"
    )
    # Both entries exist before the fence is composed, so the grant and its
    # seals are decided against the real run directory rather than an empty one.
    record_directory.mkdir(parents=True, exist_ok=True)
    store.reviewed_manifest.write_text("status: complete\n")
    # The review's own run directory holds its manifest from the moment it is
    # launched, which is what makes that directory a granted root.
    store.review_manifest.parent.mkdir(parents=True, exist_ok=True)
    store.review_manifest.write_text("status: in-progress\n")
    argv = store.composed_argv(write_paths, stub=store.write_stub())

    environment = {
        "HOME": str(store.home),
        "FENCE_READY": str(store.ready),
        "FENCE_REPLACED": str(store.replaced),
        "FENCE_RESULTS": str(store.results),
        "FENCE_RECORD": str(record_path),
        "FENCE_BODY": _record_body(),
        "FENCE_MANIFEST": str(store.review_manifest),
        "FENCE_REVIEWED_MANIFEST": str(store.reviewed_manifest),
    }

    process = subprocess.Popen(
        argv,
        env=environment,
        cwd=str(store.base),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(store.ready)
        replacement = record_directory.with_name("review-records.replaced")
        record_directory.rename(replacement)
        record_directory.mkdir()
        store.replaced.touch()
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()

    results = store.results.read_text() if store.results.exists() else ""
    assert "record-write-ok" in results, (
        "the review could not write its record after the record directory was "
        f"replaced: {results!r} stdout={stdout!r} stderr={stderr!r}"
    )
    assert record_path.is_file(), (
        f"no record reached the granted path {record_path}; the replacement "
        "directory holds "
        f"{sorted(entry.name for entry in record_path.parent.iterdir())}"
    )
    stored = json.loads(record_path.read_text())
    assert stored["reviewed_run_id"] == REVIEWED_ID
    assert "sibling-write-failed" in results, (
        "the grant reached the run under review's own manifest, so a repaired "
        f"grant widened past the record directory: {results!r}"
    )
    assert store.reviewed_manifest.read_text() == "status: complete\n", (
        "the run under review's manifest was modified by its review"
    )
    assert process.returncode == 0, (
        f"the fenced command exited {process.returncode}: {stderr!r}"
    )
    manifest = store.review_manifest.read_text().strip()
    assert manifest == "status: complete", (
        f"the review did not end complete, it ended {manifest!r}"
    )
