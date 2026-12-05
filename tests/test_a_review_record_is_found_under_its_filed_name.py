"""A review record is read under whichever declared name it was filed.

A run review's dispatch declares two record paths, a plain name and one keyed
by the head the review reads, and a reviewer may write either. ``crew check
--review`` accepts a review record under either name, but ``crew complete``
read only the head-keyed path, so a plain-name record the check had approved
was refused with "record cannot be read" and sat unpromoted until a
coordinator copied it to the second name.

The delivery reader now takes the plain-name record its dispatch also declared
when no record sits at the head-keyed path, and judges it by the head it names:
a record describing the head the review read delivers, and the same record
describing another head is refused as stale.

At the base revision the plain-name case is refused with "record cannot be
read".
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from reckon import _plan_html, crew
from reckon.crew import review as review_module
from reckon.crew.node import CrewError
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.git import git as _git

PROJECT = "review-record-name-fixture"
PLAN = "review-record-name-target"
REVIEWED_RUN_ID = "r-20261019T214105811291-reviewed-run"
REVIEW_RUN_ID = "r-20261019T230558980003-review-of-reviewed-run"
REVIEW_NODE_ID = f"review-of-{REVIEWED_RUN_ID}"
DISPATCHED_HEAD = "a" * 40
OTHER_HEAD = "b" * 40
REVIEWED_BASE = "c" * 40
TOTAL = 20 * len(review_module.REVIEW_DIMENSIONS)
DISPATCH_TIME = "2026-10-19T23:05:58Z"


def _write_resource(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    bare = (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{state['slug']}</title>"
        '</head><body><main class="plan-doc"></main></body></html>\n'
    )
    path.write_text(_plan_html.write_state(bare, state), encoding="utf-8")


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A committed repository whose docs directory is the project's mount."""
    root = tmp_path / "repo"
    _write_resource(
        root / "docs" / "plans" / f"{PLAN}.html",
        {
            "type": "plan",
            "slug": PLAN,
            "title": "Review Record Name Target",
            "status": "active",
            "version": 0,
            "comments": {},
        },
    )
    (root / "docs" / "state" / "proj-placeholder").mkdir(parents=True, exist_ok=True)
    for arguments in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "worker@example.invalid"),
        ("config", "user.name", "Worker"),
    ):
        _git(root, *arguments)
    (root / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(root, "add", "seed.txt", "docs")
    _git(root, "commit", "-q", "-m", "chore: seed repository")
    (isolated_reckon_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
    )
    return root


def _record_directory() -> Path:
    return review_module.run_review_record_directory(Path(run_dir(REVIEWED_RUN_ID)))


def _plain_path() -> Path:
    return _record_directory() / f"{REVIEWED_RUN_ID}.json"


def _head_path() -> Path:
    return _record_directory() / f"{REVIEWED_RUN_ID}.at-{DISPATCHED_HEAD}.json"


def _declared_paths() -> list[str]:
    return review_module.run_review_record_paths(
        Path(run_dir(REVIEWED_RUN_ID)),
        REVIEWED_RUN_ID,
        reviewed_head_sha=DISPATCHED_HEAD,
    )


def _record(head: str) -> dict:
    return {
        "status": "parsed",
        "project": PROJECT,
        "reviewed_run_id": REVIEWED_RUN_ID,
        "review_run_id": REVIEW_RUN_ID,
        "reviewed_base_sha": REVIEWED_BASE,
        "reviewed_head_sha": head,
        "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        "added_failure_count": 0,
        "added_failure_ids": [],
        "findings": [],
        "timestamp": "2026-10-19T23:05:00Z",
        "total": TOTAL,
    }


def _write_record(path: Path, body: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    stamp = os.path.getmtime(path)
    os.utime(path, (stamp, stamp))
    return path


def _write_pointer(repository: Path, tmp_path: Path) -> None:
    manifest = tmp_path / "manifests" / f"{REVIEW_RUN_ID}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: review-of-reviewed-run\n"
        "status: complete\n"
        "checkpoint: the review record is stored\n",
        encoding="utf-8",
    )
    _write_json(
        pointer_path(REVIEW_RUN_ID),
        {
            "run_id": REVIEW_RUN_ID,
            "project": PROJECT,
            "repo": str(repository),
            "launch": "in-harness",
            "role": "review",
            "backend": "native",
            "created_at": DISPATCH_TIME,
            "manifest_path": str(manifest),
            "node": {
                "id": REVIEW_NODE_ID,
                "plan": PLAN,
                "section": "s1",
                "time_budget": "25m",
                "role": "review",
                "write_paths": _declared_paths(),
            },
        },
    )
    Path(run_dir(REVIEW_RUN_ID)).mkdir(parents=True, exist_ok=True)
    (Path(run_dir(REVIEW_RUN_ID)) / "exit.json").write_text(
        json.dumps({"run_id": REVIEW_RUN_ID, "exit_code": 0}), encoding="utf-8"
    )


def _check(record_path: Path) -> dict:
    from click.testing import CliRunner

    from reckon.cli import main

    result = CliRunner().invoke(
        main, ["crew", "check", "--review", "--record", str(record_path)]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_a_plain_name_record_is_accepted_by_check_and_complete(
    repository: Path, tmp_path: Path
) -> None:
    _write_pointer(repository, tmp_path)
    _write_record(_plain_path(), _record(DISPATCHED_HEAD))

    checked = _check(_plain_path())
    assert checked["ok"] is True, checked

    result = crew.complete(
        REVIEW_RUN_ID,
        gate="not-run",
        root=repository,
        promoted_by="review-self",
    )

    assert result["record"]["review"]["total"] == TOTAL
    assert not pointer_path(REVIEW_RUN_ID).exists()


def test_a_head_suffixed_record_is_still_accepted(
    repository: Path, tmp_path: Path
) -> None:
    _write_pointer(repository, tmp_path)
    _write_record(_head_path(), _record(DISPATCHED_HEAD))

    checked = _check(_head_path())
    assert checked["ok"] is True, checked

    result = crew.complete(
        REVIEW_RUN_ID,
        gate="not-run",
        root=repository,
        promoted_by="review-self",
    )

    assert result["record"]["review"]["total"] == TOTAL


def test_a_plain_name_record_naming_another_head_is_refused_as_stale(
    repository: Path, tmp_path: Path
) -> None:
    _write_pointer(repository, tmp_path)
    _write_record(_plain_path(), _record(OTHER_HEAD))

    with pytest.raises(CrewError) as raised:
        crew.complete(REVIEW_RUN_ID, gate="not-run", root=repository)

    refusal = str(raised.value)
    assert "stale" in refusal, refusal
    assert OTHER_HEAD in refusal, refusal
    assert DISPATCHED_HEAD in refusal, refusal
    assert pointer_path(REVIEW_RUN_ID).is_file()
