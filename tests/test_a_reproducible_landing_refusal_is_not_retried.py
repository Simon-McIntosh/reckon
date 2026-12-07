"""A landing refused for a reason a retry would repeat is not measured again.

A measurement that cannot be read is judged again, which suits a timeout or a
base checkout that could not be built: another attempt can read those. It does
not suit a refusal the same head and command will always reproduce, such as a
delivered run whose armed command measures the node's own test files and the
node names none. A pass that measures such a run again spends a suite run and
refuses it the same way, and it did so after every change to the code stamp or
the review, because the hold the pass kept was keyed on those records rather
than on what the measurement depends on.

The three cases here are the deliverable's own: the run is refused once and not
measured again while its head, command and primary stand even as the code stamp
moves; the same run is measured again once its head moves; and a run refused
for a timed-out arm is still retried after its back-off, as today.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from reckon.crew import landing_measure, queue_landing, runs
from reckon.crew import review as review_module

PROJECT = "landing-fixture"
SESSION = "owner"
RUN = "r-refused-implementation"
SIBLING = "r-sibling-implementation"

SCOPED_COMMAND = "python -m pytest -q {node_test_files}"
REASON = "measures the node's own test files"


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    plan = repo / "docs" / "plans" / "delivery-plan.html"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        '<!doctype html><meta name="docs-project" content="landing-fixture">'
        '<meta name="reckon-type" content="plan">'
        '<meta name="plan-slug" content="delivery-plan">'
        '<meta name="plan-status" content="active">'
        '<h2 id="s2">Downstream</h2>\n',
        encoding="utf-8",
    )
    state = repo / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}),
        encoding="utf-8",
    )
    (home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repo / "docs")}), encoding="utf-8"
    )
    (repo / "marker.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "marker.txt", "docs")
    _git(repo, "commit", "-q", "-m", "chore: seed fixture")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "marker.txt").write_text("delivered\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "feat: deliver the work")
    head = _git(repo, "rev-parse", "HEAD")
    return {"repo": repo, "base": base, "head": head}


def _manifest(head: str, run: str = RUN) -> None:
    manifest = runs.run_dir(run) / runs.DEFAULT_MANIFEST_NAME
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "node: implementation\nstatus: complete\ncommits:\n" + f"  - {head}\n",
        encoding="utf-8",
    )


def _pointer(
    repo: Path,
    *,
    base: str,
    run: str = RUN,
    command: str = SCOPED_COMMAND,
    base_sha: str | None = None,
) -> None:
    manifest = runs.run_dir(run) / runs.DEFAULT_MANIFEST_NAME
    runs._write_json(
        runs.pointer_path(run),
        {
            "run_id": run,
            "project": PROJECT,
            "session": SESSION,
            "repo": str(repo),
            "worktree": str(repo),
            "base_sha": base if base_sha is None else base_sha,
            "suite_command": command,
            "process_alive": False,
            "launch": "in-harness",
            "role": "implement",
            "manifest_path": str(manifest),
            "node": {
                "id": "implementation",
                "write_paths": ["marker.txt"],
                "done_when": "Done when. tests/test_delivered.py passes.",
            },
        },
    )


def _review(head: str, *, base: str, run: str = RUN) -> None:
    parsed = review_module.parse_review(
        "\n".join(
            f"SCORE {dimension}: 20" for dimension in review_module.REVIEW_DIMENSIONS
        )
    )
    parsed.update(
        {
            "project": PROJECT,
            "reviewed_run_id": run,
            "review_run_id": f"review-of-{run}",
            "reviewed_base_sha": base,
            "reviewed_head_sha": head,
        }
    )
    review_module.store_review(parsed)


def _measure_counter(calls: list[str]):
    """Wrap the pass's own measurement so each take is recorded."""
    real = queue_landing._measure_delivery

    def counting(pointer, run_id, head, tree, stored=(), **kwargs):
        calls.append(head)
        return real(pointer, run_id, head, tree, stored, **kwargs)

    return counting


def test_a_reproducible_measurement_refusal_is_measured_once(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = str(delivery["head"])
    base = str(delivery["base"])
    _manifest(head)
    _pointer(Path(delivery["repo"]), base=base)
    _review(head, base=base)

    stamp = {"value": "rule-one"}
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: stamp["value"])

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    first = queue_landing.land_once()
    refused = runs.read_pointer(RUN)["admission_landing"]

    assert calls == [head]
    assert first["landed"] == []
    assert refused["guard"].startswith("landing measure unreadable: ")
    assert REASON in refused["guard"]
    assert len(first["obligations"]) == 1
    assert first["obligations"][0]["guard"] == refused["guard"]

    # A plain later pass with the same stamps already holds. The defect is the
    # pass that follows a code change, which is every merge and deploy: the
    # refusal was keyed on the code stamp, so a new stamp released it and the
    # same unmeasurable head was measured again and the same obligation raised.
    stamp["value"] = "rule-two"
    second = queue_landing.land_once()

    assert calls == [head], "a reproducible refusal was measured a second time"
    assert second == {
        "landed": [],
        "obligations": [],
        "deferred": [],
        "measurements_in_flight": 0,
    }


def test_a_reproducible_refusal_is_measured_again_once_its_head_moves(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Path(delivery["repo"])
    base = str(delivery["base"])
    head = str(delivery["head"])
    _manifest(head)
    _pointer(repo, base=base)
    _review(head, base=base)
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: "rule")

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    queue_landing.land_once()
    assert calls == [head]

    (repo / "marker.txt").write_text("delivered again\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "feat: deliver a second revision")
    moved = _git(repo, "rev-parse", "HEAD")
    _manifest(moved)
    _review(moved, base=base)

    third = queue_landing.land_once()

    assert calls == [head, moved], "a moved head was not measured again"
    assert third["obligations"], third
    assert third["obligations"][0]["guard"].startswith("landing measure unreadable: ")


def test_a_timed_out_arm_is_measured_again_after_its_back_off(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = str(delivery["head"])
    base = str(delivery["base"])
    _manifest(head)
    _pointer(Path(delivery["repo"]), base=base)
    _review(head, base=base)
    review = review_module.read_review(PROJECT, RUN, reviewed_head_sha=head)
    assert review is not None
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: "rule")

    guard = (
        "landing measure unreadable: the population of 40 files exceeded its 120s bound"
    )
    review_stamp = queue_landing._owed_review_stamp(
        {queue_landing.CODE_REVIEW_TIER: review}
    )
    queue_landing._record_attempt(
        RUN,
        head=head,
        guard=guard,
        status="refused",
        code_stamp="rule",
        review_stamp=review_stamp,
        previous=None,
        now=time.time() - 10 * 3600,
    )

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    result = queue_landing.land_once()

    assert calls == [head], "a timed-out arm was not retried after its back-off"
    assert result["obligations"], result


def test_a_run_that_armed_no_command_is_held(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-command refusal is held from a real refused attempt.

    A run that armed no command has an empty command, and the refusal record
    must keep that empty command (and its empty primary) so the hold can match
    the very refusal it raised; an omitted field would leave the next pass
    measuring the same run again.
    """
    head = str(delivery["head"])
    base = str(delivery["base"])
    _manifest(head)
    _pointer(Path(delivery["repo"]), base=base, command="")
    _review(head, base=base)
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: "rule")

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    first = queue_landing.land_once()
    assert calls == [head], first
    refused = runs.read_pointer(RUN)["admission_landing"]
    assert refused["guard"].startswith("landing measure unreadable: ")
    assert landing_measure.REASON_ARMED_NO_SUITE_COMMAND in refused["guard"]
    assert refused["command"] == ""
    assert len(first["obligations"]) == 1

    second = queue_landing.land_once()

    assert calls == [head], "a no-command refusal was measured a second time"
    assert second == {
        "landed": [],
        "obligations": [],
        "deferred": [],
        "measurements_in_flight": 0,
    }


def test_a_no_base_revision_refusal_is_measured_again_once_a_base_is_recorded(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal that names no base is released the moment a base is recorded.

    The no-base-revision refusal depends on the base the pointer carries, so it
    is the one kind whose hold reads the base as well as the head and command.
    Recording a base the run previously lacked makes the refusal readable at
    last, so the run is measured again.
    """
    repo = Path(delivery["repo"])
    head = str(delivery["head"])
    base = str(delivery["base"])
    _manifest(head)
    _pointer(repo, base=base, base_sha="")
    _review(head, base=base)
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: "rule")

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    first = queue_landing.land_once()
    assert calls == [head], first
    refused = runs.read_pointer(RUN)["admission_landing"]
    assert landing_measure.REASON_NO_BASE_REVISION in refused["guard"]
    assert refused["base"] == ""
    assert len(first["obligations"]) == 1

    # The base revision is now recorded, so the refusal's reason no longer holds.
    _pointer(repo, base=base)
    second = queue_landing.land_once()

    assert calls == [head, head], (
        "a no-base refusal was not measured once a base was recorded"
    )
    assert second is not None


def test_an_environmental_refusal_is_not_held() -> None:
    """A refusal another attempt could read keeps its retry, not the hold."""
    guard = (
        "landing measure unreadable: the population of 40 files exceeded its 120s bound"
    )
    assert not queue_landing._is_reproducible_measurement_refusal(guard)
    assert not queue_landing._reproducible_refusal_holds(
        {
            "status": "refused",
            "guard": guard,
            "head": "a" * 40,
            "command": "cmd",
            "primary": "b" * 40,
            "base": "c" * 40,
        },
        head="a" * 40,
        command="cmd",
        primary="b" * 40,
        base="c" * 40,
    )


def test_a_held_run_grouped_with_a_sibling_is_not_measured(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reproducibly-refused run is held before grouping, not measured as a group.

    A run a sibling's delivery makes group-compatible would otherwise be taken
    by the grouper and measured on the grouped path, spending the suite run the
    hold exists to save. The hold is applied before grouping, so the refused run
    is never offered to the grouper.
    """
    repo = Path(delivery["repo"])
    base = str(delivery["base"])
    head = str(delivery["head"])
    _manifest(head)
    _pointer(repo, base=base)
    _review(head, base=base)
    monkeypatch.setattr(queue_landing, "_landing_code_stamp", lambda: "rule")

    calls: list[str] = []
    monkeypatch.setattr(queue_landing, "_measure_delivery", _measure_counter(calls))

    # The first pass measures the run once and records its reproducible refusal.
    queue_landing.land_once()
    assert calls == [head]

    # A sibling delivery in the same repo and project, at its own head, would
    # group with the refused run once the refused run were eligible.
    (repo / "marker.txt").write_text("sibling\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "feat: deliver a sibling revision")
    sibling_head = _git(repo, "rev-parse", "HEAD")
    _manifest(sibling_head, SIBLING)
    _pointer(repo, base=base, run=SIBLING)
    _review(sibling_head, base=base, run=SIBLING)

    offered: list[list[str]] = []

    def grouping(eligible):
        offered.append([entry[1] for entry in eligible])
        return [entry[1] for entry in eligible]

    monkeypatch.setattr(queue_landing, "_queue_landing_groups", grouping)

    result = queue_landing.land_once()

    offered_ids = offered[-1] if offered else []
    assert RUN not in offered_ids, "a reproducibly-refused run was offered to grouping"
    requested = [str(entry) for entry in result.get("promotion_requested", [])]
    assert RUN not in requested, requested
    assert calls.count(head) == 1, "the held run was measured again"
