"""A stalled wait reaches the session that owns the request, naming its sections.

A request stored ``awaiting-upstream`` waits on four sections of one plan. Two
have landed and two are untouched: the plan holds those two behind an open
decision, so the queue read refuses them and nothing builds them until the
session that queued the waiter takes them. That session is the only party who
can, so the condition reaches it as one obligation naming exactly the sections
nobody has taken, one watch-stream row when the condition starts, and the queue
view's fault naming the same sections. A section that has landed is named by
none of them, because the wait it stood for is over.

The clearing half is the same fact read backwards: once the two sections are
somebody's work, every surface stops naming them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from reckon.crew import queue_admission, queue_view, runs
from reckon.crew.node import TaskNode
from reckon.crew.obligations import obligations
from reckon.crew.run_paths import watch_stream_path

PROJECT = "proj"
SESSION = "coordinator-a"
PLAN = "plan-a"

LANDED = [f"{PLAN}#s1", f"{PLAN}#s2"]
UNBUILT = [f"{PLAN}#s3", f"{PLAN}#s4"]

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


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _json_attribute(value: dict) -> str:
    return json.dumps(value).replace('"', "&quot;")


def _plan_html(*, decision_sections: tuple[str, ...]) -> str:
    """One plan: two sections landed, two held by a decision, one waiting on all.

    The open decision is the authored state that keeps the queue read from
    filing the two held sections, which is the condition a stalled wait is made
    of: work nobody's queue will take until the session that owes the answer
    settles what holds it.
    """
    quote = '"'
    declarations = {
        "s1": "done",
        "s2": "done",
        "s3": "implementable",
        "s4": "implementable",
        "s5": "implementable",
    }
    depends_on = {"s5": list(LANDED) + list(UNBUILT)}
    decisions = ""
    if decision_sections:
        scoped = ",".join(decision_sections)
        decisions = (
            f"<section data-reckon={quote}decisions{quote} "
            f"id={quote}decisions{quote} class={quote}r-decisions{quote}>\n"
            f"<div class={quote}r-dec{quote} data-key={quote}route{quote} "
            f"data-choice={quote}{quote} data-sections={quote}{scoped}{quote}>\n"
            f"<p class={quote}r-dec-q{quote}>which route?</p>\n"
            f"<p class={quote}r-dec-ctx{quote}>"
            f"the two sections take whichever way this goes</p>\n"
            f"<p class={quote}r-dec-rat{quote}></p>\n"
            f"</div>\n</section>\n"
        )
    headings = "\n".join(
        f"<h2 id={quote}s{index}{quote}>§{index}</h2>" for index in range(1, 6)
    )
    return (
        "<!doctype html>\n"
        f"<meta name={quote}docs-project{quote} content={quote}{PROJECT}{quote}>\n"
        f"<meta name={quote}reckon-type{quote} content={quote}plan{quote}>\n"
        f"<meta name={quote}plan-slug{quote} content={quote}{PLAN}{quote}>\n"
        f"<meta name={quote}plan-status{quote} content={quote}active{quote}>\n"
        f"<meta name={quote}plan-section-declarations{quote} "
        f"content={quote}{_json_attribute(declarations)}{quote}>\n"
        f"<meta name={quote}plan-section-depends-on{quote} "
        f"content={quote}{_json_attribute(depends_on)}{quote}>\n"
        f"{headings}\n{decisions}"
    )


def _write_plan(repository: Path, *, decision_sections: tuple[str, ...]) -> Path:
    path = repository / "docs" / "plans" / f"{PLAN}.html"
    path.write_text(_plan_html(decision_sections=decision_sections), encoding="utf-8")
    return path


@pytest.fixture()
def stalled_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("RECKON_HOME", str(config_home))
    repository = tmp_path / "checkout"
    scripts = repository / "skills" / "reckon-build" / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "skills" / "reckon-build" / "scripts"
    (scripts / "worktree_fleet.py").write_text(
        (source / "worktree_fleet.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    state = repository / "docs" / "state" / PROJECT
    state.mkdir(parents=True)
    (state / "index.json").write_text(
        json.dumps({"project": PROJECT, "data": {"_version": 0}}) + "\n",
        encoding="utf-8",
    )
    (repository / "docs" / "plans").mkdir(parents=True)
    _write_plan(repository, decision_sections=("s3", "s4"))
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "worker@example.invalid")
    _git(repository, "config", "user.name", "Worker")
    _git(repository, "add", "--", "docs")
    _git(repository, "add", "--", "skills")
    _git(repository, "commit", "-q", "-m", "chore: seed checkout")
    (config_home / "mounts.json").write_text(
        json.dumps({PROJECT: str(repository / "docs")}), encoding="utf-8"
    )
    return repository


def _config_for():
    import copy

    config = copy.deepcopy(CONFIG)

    def resolve(_pointer):
        return config

    return resolve


def _node(node_id: str, section: str) -> TaskNode:
    return TaskNode(
        id=node_id,
        goal=f"build {section}",
        plan=PLAN,
        section=section,
        done_when=f"pytest reports passed for {section}",
        write_paths=[f"{section}.txt"],
        time_budget="20m",
        spec_level="exact",
    )


def _launcher(recorded: list[str]):
    def launch(plan, *, log_path, stderr_path, prompt_path):
        recorded.append(Path(str(prompt_path)).name)
        return 4242

    return launch


def _queue_waiter(repository: Path) -> dict[str, dict]:
    return queue_admission.queue_requests(
        [_node("n5", "s5")],
        project=PROJECT,
        session=SESSION,
        repo_root=repository,
        config=CONFIG,
        run_ids={"n5": "r-wait"},
    )


def _launch() -> list[str]:
    launched: list[str] = []
    queue_admission.admit_once(config_for=_config_for(), launcher=_launcher(launched))
    return launched


def _phase_of(section: str) -> str:
    for pointer in runs.list_live(project=PROJECT):
        node = pointer.get("node") or {}
        if str(node.get("section") or "") == section:
            return str(pointer.get("phase") or "")
    return ""


def _unbuilt_items(session: str = SESSION) -> list[dict]:
    payload = obligations(PROJECT, session)
    return [
        row
        for row in payload.get("obligations") or ()
        if row.get("kind") == "wait-unbuilt"
    ]


def _stream_rows() -> list[dict]:
    path = watch_stream_path(PROJECT)
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_the_wait_reaches_the_obligations_of_the_session_that_queued_it(
    stalled_repo: Path,
) -> None:
    stored = _queue_waiter(stalled_repo)
    assert stored["r-wait"]["phase"] == queue_admission.AWAITING_UPSTREAM_PHASE
    assert _launch() == [], "nothing builds while the two sections are held"
    assert _phase_of("s5") == queue_admission.AWAITING_UPSTREAM_PHASE

    items = _unbuilt_items()
    assert len(items) == 1, "the wait is told once, by the sections nobody took"
    item = items[0]
    assert item["run_id"] == "r-wait"
    assert item["sections"] == UNBUILT
    assert not set(LANDED) & set(item["sections"]), "a landed section is not owed"
    assert "plan-a#s3" in item["next_command"]
    assert "plan-a#s4" in item["next_command"]
    assert "r-wait" in item["next_command"]

    assert _unbuilt_items("someone-else") == [], "only the owner is told"


def test_one_stream_row_announces_the_wait(stalled_repo: Path) -> None:
    _queue_waiter(stalled_repo)
    _launch()
    _launch()

    rows = [row for row in _stream_rows() if row.get("kind") == "wait-unbuilt"]
    assert len(rows) == 1
    row = rows[0]
    assert row["session"] == SESSION
    assert row["run_id"] == "r-wait"
    assert row["sections"] == UNBUILT
    assert not set(LANDED) & set(row["sections"])


def test_the_queue_view_fault_names_the_same_two_sections(stalled_repo: Path) -> None:
    _queue_waiter(stalled_repo)
    _launch()

    document = queue_view.queue_view(PROJECT, session=SESSION)
    fault = document["fault"]
    assert fault is not None
    assert fault["unbuilt_sections"] == UNBUILT
    assert fault["upstream_plans"] == [PLAN]

    row = next(row for row in document["requests"] if row["run_id"] == "r-wait")
    assert row["unbuilt"] == UNBUILT
    assert "plan-a#s3" in document["pane"]
    assert "plan-a#s4" in document["pane"]


def test_queuing_the_two_sections_clears_the_item(stalled_repo: Path) -> None:
    _queue_waiter(stalled_repo)
    _launch()
    assert _unbuilt_items(), "the condition stands before the sections are taken"

    _write_plan(stalled_repo, decision_sections=())
    _git(stalled_repo, "add", "--", "docs/plans/plan-a.html")
    _git(stalled_repo, "commit", "-q", "-m", "chore: settle the route decision")
    queue_admission.queue_requests(
        [_node("n3", "s3"), _node("n4", "s4")],
        project=PROJECT,
        session=SESSION,
        repo_root=stalled_repo,
        config=CONFIG,
        run_ids={"n3": "r-n3", "n4": "r-n4"},
    )

    assert _unbuilt_items() == [], "the sections are somebody's work now"
    _launch()
    assert _unbuilt_items() == []
    assert runs.read_pointer("r-wait")["upstream_unbuilt"] == []


def test_one_reader_owns_the_section_ref_grammar() -> None:
    from reckon.crew import stranded_wait
    from reckon.crew.admission import release

    assert stranded_wait.section_key(f"{PLAN}#s3", PROJECT) == (
        PROJECT,
        PLAN,
        "\u00a73",
    )
    assert stranded_wait.section_key(f"{PROJECT}:{PLAN}#s3", PROJECT) == (
        PROJECT,
        PLAN,
        "\u00a73",
    )
    for other in (
        "gate:plan-a#s1",
        "run:r-1",
        "readiness:plan-a#s1",
        "plan-a#s3@x",
        PLAN,
    ):
        assert stranded_wait.section_key(other, PROJECT) is None

    assert not hasattr(release, "_release_section_key"), (
        "the release trigger calls the one owner rather than keeping its own copy"
    )


def test_the_section_reader_is_the_admission_passes_own(monkeypatch) -> None:
    from reckon.crew import stranded_wait
    from reckon.crew.admission import readiness

    seen: list[str] = []

    def _named(ref: str) -> tuple[str, str]:
        seen.append(ref)
        return "plan-z", "\u00a79"

    monkeypatch.setattr(readiness, "_section_ref", _named)
    assert stranded_wait.section_key(f"{PLAN}#s3", PROJECT) == (
        PROJECT,
        "plan-z",
        "\u00a79",
    )
    assert seen == [f"{PLAN}#s3"], "the projection is the admission reader's"
