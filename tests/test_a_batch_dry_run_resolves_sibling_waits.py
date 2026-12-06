"""A batch dry run resolves a wait on a sibling entry as the dispatch does.

A coordinator previewing a batch was told the file was broken when it was not:
an entry whose ``after`` names another entry of the same file was refused with
``wait names missing request`` by the preview, while the dispatch of the same
file queued both, because only the dispatch had stored the sibling's request by
the time the wait was read.

The preview is the same read as the dispatch, so the sibling's request the
preview has not written is treated as known to it: the waiting entry reads
``awaiting-upstream`` in both, on the sibling's run id.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon.crew import dispatch_batch, runs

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
            "execution_capable": True,
        }
    },
    "roles": {"implement": {}},
    "fences": {"time_budget": "25m", "needs_help_after_failures": 2},
}


def _plan(slug: str, sections: dict[str, str]) -> str:
    quote = '"'
    body = "".join(
        f"<h2 id={quote}{name}{quote}>§{name[1:]}</h2>{prose}"
        for name, prose in sections.items()
    )
    declarations = dict.fromkeys(sections, "implementable")
    return (
        "<!doctype html>\n"
        f"<meta name={quote}docs-project{quote} content={quote}{PROJECT}{quote}>\n"
        f"<meta name={quote}reckon-type{quote} content={quote}plan{quote}>\n"
        f"<meta name={quote}plan-slug{quote} content={quote}{slug}{quote}>\n"
        f"<meta name={quote}plan-status{quote} content={quote}active{quote}>\n"
        f"<meta name={quote}plan-section-declarations{quote} content={quote}"
        f"{json.dumps(declarations).replace(quote, '&quot;')}{quote}>\n"
        f"{body}\n"
    )


def _section(title: str, path: str) -> str:
    return (
        f"<p>{title}.</p>"
        f"<p>Write paths: <code>{path}</code>.</p>"
        f"<p><strong>Done when</strong> the {title.lower()} check passes.</p>"
    )


def _entry(section: str, node: str, **extra) -> dict:
    return {
        "project": PROJECT,
        "plan": PLAN,
        "section": section,
        "node": node,
        "goal": f"build {node}",
        "time_budget": "20m",
        "spec_level": "exact",
        **extra,
    }


def _run_git(repository: Path, *arguments: str) -> None:
    import subprocess

    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


@pytest.fixture()
def batch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))

    repository = tmp_path / "checkout"
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    plans = repository / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / f"{PLAN}.html").write_text(
        _plan(
            PLAN,
            {
                "s1": _section("One", "one.py"),
                "s2": _section("Two", "two.py"),
            },
        ),
        encoding="utf-8",
    )
    _run_git(repository, "init", "-q", "-b", "main")
    _run_git(repository, "config", "user.email", "worker@example.invalid")
    _run_git(repository, "config", "user.name", "Worker")
    _run_git(repository, "add", "--", "docs")
    _run_git(repository, "commit", "-q", "-m", "chore: seed checkout")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    return repository


def _queue(repository: Path, entries: list[dict], *, dry_run: bool) -> dict:
    def config_for(_project: str) -> dict:
        return json.loads(json.dumps(CONFIG))

    return dispatch_batch.queue_batch(
        entries,
        session=SESSION,
        config_for=config_for,
        repo_root=repository,
        dry_run=dry_run,
    )


def test_a_dry_run_holds_a_sibling_wait_as_the_dispatch_does(
    batch_repo: Path,
) -> None:
    entries = [
        _entry("s1", "n-first"),
        _entry("s2", "n-second", after=["n-first"]),
    ]

    preview = _queue(batch_repo, entries, dry_run=True)
    preview_rows = {row["node"]: row for row in preview["results"]}

    assert preview["refused"] == 0, preview["results"]
    assert preview_rows["n-first"]["status"] == "would-queue"
    assert preview_rows["n-second"]["status"] == "would-queue"
    # The wait on the sibling is resolved, naming the run id the preview gave
    # that sibling, so the preview reads the phase the dispatch would record.
    assert preview_rows["n-second"]["waits"] == [
        f"run:{preview_rows['n-first']['run_id']}"
    ]
    assert preview_rows["n-second"]["would_phase"] == "awaiting-upstream"

    live = batch_repo.parent / "config" / "crew" / "live"
    assert not live.exists() or not any(live.iterdir()), "a preview writes no pointer"

    stored = _queue(batch_repo, entries, dry_run=False)
    stored_rows = {row["node"]: row for row in stored["results"]}

    assert stored["refused"] == 0, stored["results"]
    assert stored_rows["n-first"]["status"] == "queued"
    assert stored_rows["n-second"]["status"] == "awaiting-upstream"
    assert stored_rows["n-second"]["waits"] == [
        f"run:{stored_rows['n-first']['run_id']}"
    ]
    # The statuses agree: what the preview promised is what the dispatch stored.
    assert preview_rows["n-second"]["would_phase"] == stored_rows["n-second"]["status"]
    assert preview_rows["n-second"]["status"] == "would-queue"


def test_a_wait_on_an_id_nobody_names_is_refused_by_both(batch_repo: Path) -> None:
    entries = [
        _entry("s1", "n-first"),
        _entry("s2", "n-second", after=["n-ghost"]),
    ]

    preview = _queue(batch_repo, entries, dry_run=True)
    preview_rows = {row["node"]: row for row in preview["results"]}
    assert preview["refused"] == 1
    assert preview_rows["n-second"]["status"] == "refused"
    preview_reason = preview_rows["n-second"]["reason"]
    assert "wait names missing request" in preview_reason

    stored = _queue(batch_repo, entries, dry_run=False)
    stored_rows = {row["node"]: row for row in stored["results"]}
    assert stored["refused"] == 1
    assert stored_rows["n-second"]["status"] == "refused"
    assert stored_rows["n-second"]["reason"] == preview_reason, (
        "a preview and the dispatch refuse the same wait for the same reason"
    )


def test_a_preview_writes_no_pointer_for_a_sibling_wait(batch_repo: Path) -> None:
    entries = [
        _entry("s1", "n-first"),
        _entry("s2", "n-second", after=["n-first"]),
    ]
    _queue(batch_repo, entries, dry_run=True)
    assert runs.list_live(project=PROJECT) == []
