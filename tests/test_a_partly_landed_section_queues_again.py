"""A section still declared implementable is open work after a partial landing.

The declaration, not a past landing, is the authority on whether a run covers a
section. A section whose only run has landed is queued again while it is still
declared implementable, and the row names the landed run so a reader sees the
node the section already carries. A run still in flight — queued, waiting
upstream, working, delivered or held — covers its section, because a second
request would duplicate work already under way. A section declared done is
skipped, whether or not a run of it landed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from reckon import crew, ledger
from reckon.crew import dispatch_batch, runs
from reckon.crew.runs import pointer_path

PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-a"

CONFIG = {
    "default_backend": "clive",
    "local_backend": "clive",
    "backends": {
        "clive": {
            "launch": "cli",
            "command": "codex",
            "model": "local-model",
            "effort": "medium",
            "sandbox": "worktree-full",
            "time_budget": "25m",
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}

FIXTURE_WAIVER = "fixture: the queue decision is the subject"


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "--no-pager", *arguments],
        cwd=repository,
        check=True,
        capture_output=True,
    )


def _plan_html(
    slug: str, declarations: dict[str, str], *, hyphen_measure: bool = False
) -> str:
    quote = '"'
    declared = json.dumps(declarations).replace(quote, "&quot;")
    measure = "Done-when:" if hyphen_measure else "Done when"
    body = "".join(
        f"<h2 id={quote}{name}{quote}>§{name[1:]}</h2>"
        f"<p>Build {name}.</p>"
        f"<p><strong>{measure}</strong> the {name} check passes.</p>"
        for name in declarations
    )
    return (
        "<!doctype html>\n"
        f"<meta name={quote}docs-project{quote} content={quote}{PROJECT}{quote}>\n"
        f"<meta name={quote}reckon-type{quote} content={quote}plan{quote}>\n"
        f"<meta name={quote}plan-slug{quote} content={quote}{slug}{quote}>\n"
        f"<meta name={quote}plan-status{quote} content={quote}active{quote}>\n"
        f"<meta name={quote}plan-section-declarations"
        f"{quote} content={quote}{declared}{quote}>\n"
        f"{body}\n"
    )


@pytest.fixture()
def make_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A checkout whose single plan names each section's declaration."""

    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    def build(declarations: dict[str, str], *, hyphen_measure: bool = False) -> Path:
        root = tmp_path / "checkout"
        scripts = root / "skills" / "reckon-build" / "scripts"
        scripts.mkdir(parents=True)
        source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
        (scripts / "worktree_fleet.py").write_text(
            (source / "worktree_fleet.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (root / "docs" / "state" / PROJECT).mkdir(parents=True)
        (root / "docs" / "state" / PROJECT / "index.json").write_text(
            json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
            encoding="utf-8",
        )
        plans = root / "docs" / "plans"
        plans.mkdir(parents=True)
        (plans / f"{PLAN}.html").write_text(
            _plan_html(PLAN, declarations, hyphen_measure=hyphen_measure),
            encoding="utf-8",
        )
        _git(root, "init", "-q", "-b", "main")
        _git(root, "config", "user.email", "worker@example.invalid")
        _git(root, "config", "user.name", "Worker")
        _git(root, "add", "--", "docs", "skills")
        _git(root, "commit", "-q", "-m", "chore: seed checkout")
        (config_home / "mounts.json").write_text(
            json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8"
        )
        return root

    return build


def _config_for(_project: str) -> dict:
    return json.loads(json.dumps(CONFIG))


def _whole_plan(repository: Path, *, dry_run: bool = False) -> dict:
    return dispatch_batch.queue_plan(
        PROJECT,
        PLAN,
        session=SESSION,
        config_for=_config_for,
        repo_root=repository,
        dry_run=dry_run,
    )


def _queue_section(repository: Path, section: str) -> str:
    result = dispatch_batch.queue_batch(
        [
            {
                "project": PROJECT,
                "plan": PLAN,
                "section": section,
                "node": f"a-node-named-for-{section}",
                "goal": f"build {section}",
                "spec_level": "exact",
                "time_budget": "20m",
            }
        ],
        session=SESSION,
        config_for=_config_for,
        repo_root=repository,
    )
    assert result["results"][0]["status"] == "queued", result
    return str(result["results"][0]["run_id"])


def _gate_check(log: Path) -> dict:
    log.write_text("the check ran\nEXIT=0\n", encoding="utf-8")
    return {"command": "true", "exit_status": 0, "log_path": str(log)}


def _complete(
    repository: Path,
    run_id: str,
    outcome: str,
    *,
    gate: str = "passed",
    failure_classification: str = "",
) -> None:
    """Take a stored request through the completion its worker reports."""
    pointer = runs.read_pointer(run_id)
    pointer.update({"phase": "complete", "argv": ["codex", "exec"]})
    runs._write_json(pointer_path(run_id), pointer)
    manifest = Path(
        str(
            pointer.get("manifest_path")
            or (pointer.get("node") or {}).get("manifest_path")
        )
    )
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        f"node: {run_id}\nstatus: complete\ncommits: none\n", encoding="utf-8"
    )
    crew.complete(
        run_id,
        gate=gate,
        failure_classification=failure_classification,
        outcome=outcome,
        root=repository,
        gate_check=_gate_check(Path(manifest.parent) / "gate.log"),
        no_impl_change=FIXTURE_WAIVER,
    )


def _deliver_live(run_id: str) -> None:
    """Leave a run delivered but not promoted: its pointer still names it."""
    pointer = runs.read_pointer(run_id)
    pointer.update({"phase": "complete", "argv": ["codex", "exec"]})
    runs._write_json(pointer_path(run_id), pointer)


def _retire_documents(repository: Path) -> None:
    """Leave a landed run's record where production keeps it: in the store."""
    state = ledger.ledger_path(PROJECT, repository).parent
    documents = state / "runs"
    if documents.exists():
        shutil.rmtree(documents)
    aggregate = ledger.ledger_path(PROJECT, repository)
    if aggregate.exists():
        aggregate.unlink()


def test_an_implementable_section_whose_only_run_landed_queues_again(
    make_repository,
) -> None:
    """A landed run does not cover a section still declared implementable."""
    repository = make_repository({"s1": "implementable", "s2": "implementable"})
    landed_run = _queue_section(repository, "s1")
    _complete(repository, landed_run, "the section landed")
    _retire_documents(repository)
    # The landing retired the pointer and put the run in the store, which is
    # the only place a landed run is recorded.
    assert landed_run not in {row.get("run_id") for row in runs.list_live()}
    assert landed_run in {str(row.get("run_id")) for row in ledger.picker_runs(PROJECT)}

    second = _whole_plan(repository)
    rows = {row["section"]: row for row in second["results"]}
    assert rows["s1"]["status"] == "queued", second
    assert landed_run in str(rows["s1"].get("reason") or ""), second
    assert rows["s1"].get("prior_run_id") == landed_run, second
    assert rows["s2"]["status"] == "queued", second


def test_an_implementable_section_with_a_live_delivered_run_is_skipped(
    make_repository,
) -> None:
    """A delivered run still in the live set covers its section."""
    repository = make_repository({"s1": "implementable", "s2": "implementable"})
    delivered_run = _queue_section(repository, "s1")
    _deliver_live(delivered_run)
    assert delivered_run in {row.get("run_id") for row in runs.list_live()}

    second = _whole_plan(repository)
    rows = {row["section"]: row for row in second["results"]}
    assert rows["s1"]["status"] == "skipped", second
    assert delivered_run in str(rows["s1"].get("reason") or ""), second
    assert rows["s2"]["status"] == "queued", second


def test_a_section_declared_done_is_skipped(make_repository) -> None:
    """A done declaration covers its section, even after a landed run."""
    repository = make_repository({"s1": "done", "s2": "implementable"})
    landed_run = _queue_section(repository, "s1")
    _complete(repository, landed_run, "the section landed")
    _retire_documents(repository)

    second = _whole_plan(repository)
    rows = {row["section"]: row for row in second["results"]}
    assert rows["s1"]["status"] == "skipped", second
    assert rows["s1"]["reason"] == "done", second
    assert rows["s2"]["status"] == "queued", second


def test_a_partly_landed_section_reads_as_would_queue_in_a_dry_run(
    make_repository,
) -> None:
    """The preview names the same decision the real dispatch makes."""
    repository = make_repository({"s1": "implementable", "s2": "implementable"})
    landed_run = _queue_section(repository, "s1")
    _complete(repository, landed_run, "the section landed")
    _retire_documents(repository)

    preview = _whole_plan(repository, dry_run=True)
    rows = {row["section"]: row for row in preview["results"]}
    assert rows["s1"]["status"] == "would-queue", preview
    assert landed_run in str(rows["s1"].get("reason") or ""), preview


def test_a_section_that_spells_its_measure_with_a_hyphen_is_dispatchable(
    make_repository,
) -> None:
    """A hyphenated measure is read as the done-when it states."""
    repository = make_repository({"s1": "implementable"}, hyphen_measure=True)

    preview = _whole_plan(repository, dry_run=True)
    rows = {row["section"]: row for row in preview["results"]}
    assert rows["s1"]["status"] == "would-queue", preview
