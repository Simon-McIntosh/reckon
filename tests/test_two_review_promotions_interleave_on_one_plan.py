"""Two review promotions that interleave on one plan both finish.

Each review promotion writes its plan comment and its stored review record,
then commits both with its ledger row. Two promotions of runs on different
sections of one plan can interleave: the second takes its plan snapshot, the
first commits its comment, and only then does the second write its own comment
onto the bytes the first just committed.

That document holds the committed plan's content, every comment the committed
plan carried, and the second promotion's own comment — but it is not the
committed plan with a comment appended. The comment section renders its groups
in its own order, and a body's entity spelling is not carried by the parsed
state, so neither raw byte equality with the committed plan nor a byte-for-byte
re-render of it. A promotion that adopts only those shapes refuses, leaves its
comment and record uncommitted and its pointer live, and the coordinator has to
finish the landing by hand.

The promotion instead finishes when the document parses equal to the committed
plan outside its comments, keeps every comment that plan carried, and adds only
its own. A plan whose prose carries an authored change no writer recorded still
refuses.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from reckon import _plan_html, crew
from reckon.crew import promotion
from reckon.crew import review as review_module
from reckon.crew.node import CrewError
from reckon.crew.promotion_scope import _landing_comment_update
from reckon.crew.runs import _write_json, pointer_path, run_dir
from tests.helpers.git import git as _git

PROJECT = "review-interleave-fixture"
PLAN = "review-interleave-target"
PLAN_PATH = f"docs/plans/{PLAN}.html"
PEER_SECTION = "s2"
OWN_SECTION = "s1"
DISPATCHED_HEAD = "a" * 40
REVIEWED_BASE = "c" * 40
TOTAL = 20 * len(review_module.REVIEW_DIMENSIONS)
DISPATCH_TIME = "2026-12-10T06:01:00Z"
AUTHORED_TEXT = "The authored text."
PEER_TEXT = "review scored 120, 0 finding(s)"
OWN_LANDING = "The run's own verdict lands on section one."
OWN_WHEN = "2026-12-10T06:07:00Z"
REFUSAL = "plan content changed after the snapshot; preserving the other writer's plan"


def _run_names(reviewed: str) -> dict[str, str]:
    review = f"r-20261210T060100000000-review-of-{reviewed}-0123456789ab"
    return {"reviewed": reviewed, "review": review, "node": f"review-of-{reviewed}"}


PEER = _run_names("reviewed-peer-run")
OWN = _run_names("reviewed-own-run")


def _plan_document(*, paragraph: str) -> str:
    section = (
        '<h2 id="{sid}">Section {sid}</h2>'
        '<section data-reckon="section" data-id="{sid}" '
        'data-effort-hours="1.0" data-capability-version="1.0" '
        'data-capability-class="general" data-capability-reasoning="standard" '
        'data-capability-verification="strict" '
        'data-capability-risk="moderate" data-status="implementable" '
        'data-links=""></section>'
    )
    return (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{PROJECT}">'
        f"<title>{PLAN}</title>"
        '</head><body><main class="plan-doc">'
        + section.format(sid=OWN_SECTION)
        + section.format(sid=PEER_SECTION)
        + f"<p>{paragraph}</p></main></body></html>\n"
    )


def _write_plan(root: Path, *, paragraph: str) -> None:
    (root / PLAN_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / PLAN_PATH).write_text(
        _plan_html.write_state(
            _plan_document(paragraph=paragraph),
            {
                "type": "plan",
                "slug": PLAN,
                "title": "Two reviews interleave on one plan",
                "status": "active",
                "version": 0,
                "comments": {},
            },
        ),
        encoding="utf-8",
    )


def _record_directory(run: dict[str, str]) -> Path:
    return review_module.run_review_record_directory(Path(run_dir(run["reviewed"])))


def _record_path(run: dict[str, str]) -> Path:
    return _record_directory(run) / f"{run['reviewed']}.at-{DISPATCHED_HEAD}.json"


def _declared_paths(run: dict[str, str]) -> list[str]:
    return review_module.run_review_record_paths(
        Path(run_dir(run["reviewed"])),
        run["reviewed"],
        reviewed_head_sha=DISPATCHED_HEAD,
    )


def _round(run: dict[str, str]) -> dict[str, Any]:
    return {
        "status": "parsed",
        "project": PROJECT,
        "reviewed_run_id": run["reviewed"],
        "review_run_id": run["review"],
        "reviewed_base_sha": REVIEWED_BASE,
        "reviewed_head_sha": DISPATCHED_HEAD,
        "scores": dict.fromkeys(review_module.REVIEW_DIMENSIONS, 20),
        "findings": [],
        "total": TOTAL,
        "timestamp": DISPATCH_TIME,
    }


def _deliver(
    repository: Path, tmp_path: Path, run: dict[str, str], *, landing: str = ""
) -> None:
    manifest = tmp_path / "manifests" / f"{run['review']}.md"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    text = f"node: {run['node']}\nstatus: complete\n"
    text += "checkpoint: the review record is stored\n"
    if landing:
        text += f"landing: {landing}\n"
    manifest.write_text(text, encoding="utf-8")
    _write_json(
        pointer_path(run["review"]),
        {
            "run_id": run["review"],
            "project": PROJECT,
            "repo": str(repository),
            "launch": "in-harness",
            "role": "review",
            "backend": "native",
            "created_at": DISPATCH_TIME,
            "manifest_path": str(manifest),
            "node": {
                "id": run["node"],
                "plan": PLAN,
                "section": OWN_SECTION if run is OWN else PEER_SECTION,
                "time_budget": "25m",
                "role": "review",
                "write_paths": _declared_paths(run),
            },
        },
    )
    _record_path(run).parent.mkdir(parents=True, exist_ok=True)
    _record_path(run).write_text(json.dumps(_round(run)), encoding="utf-8")
    run_root = Path(run_dir(run["review"]))
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "exit.json").write_text(
        json.dumps({"run_id": run["review"], "exit_code": 0}), encoding="utf-8"
    )


def _own_comment_bytes(root: Path, *, narrative: str) -> str:
    """Write this promotion's comment onto the committed plan, as the store would.

    The writer escapes the narrative into the comment body and renders the
    comment section from the state it holds. Rendering the groups in anchor
    order is enough to place the peer's committed comment elsewhere than the
    first promotion left it, which is the shape the promotion has to adopt.
    """
    text = (root / PLAN_PATH).read_text(encoding="utf-8")
    state = _plan_html.read_state(text)
    payload, _anchor, _comment, _existing = _landing_comment_update(
        state,
        section=OWN_SECTION,
        run_id=OWN["review"],
        narrative=narrative,
        author="reckon coordinator",
        when=OWN_WHEN,
    )
    payload = {**payload, "version": int(state.get("version") or 0) + 1}
    payload["comments"] = {
        anchor: payload["comments"][anchor] for anchor in sorted(payload["comments"])
    }
    rendered = _plan_html.write_state(text, payload, drop_authored_impl_meta=True)
    (root / PLAN_PATH).write_text(rendered, encoding="utf-8")
    return rendered


def _interleave(
    monkeypatch: pytest.MonkeyPatch,
    repository: Path,
    *,
    authored_change: bool = False,
    whitespace_change: bool = False,
) -> None:
    """Let the peer promotion commit, then write our comment over its bytes.

    The peer's promotion runs in the window between our snapshot and our
    comment write, which is exactly where the two promotions met.
    """
    real = promotion._record_comment_with_snapshot

    def wrapper(snapshot, **kwargs):
        if snapshot is not None and str(kwargs.get("run_id") or "") == OWN["review"]:
            crew.complete(PEER["review"], gate="not-run", root=repository)
            rendered = _own_comment_bytes(repository, narrative=OWN_LANDING)
            if authored_change:
                edited = rendered.replace(AUTHORED_TEXT, "An authored change.")
                assert edited != rendered
                (repository / PLAN_PATH).write_text(edited, encoding="utf-8")
            if whitespace_change:
                spaced = rendered.replace("\n</main>", "</main>", 1)
                assert spaced != rendered
                (repository / PLAN_PATH).write_text(spaced, encoding="utf-8")
        return real(snapshot, **kwargs)

    monkeypatch.setattr(promotion, "_record_comment_with_snapshot", wrapper)


def _assert_both_landed(repository: Path, result: dict[str, Any]) -> None:
    assert result["pointer_removed"] is True
    assert not pointer_path(OWN["review"]).exists(), "the review left its pointer live"
    assert not pointer_path(PEER["review"]).exists(), "the peer left its pointer live"

    head_plan = _git(repository, "show", f"HEAD:{PLAN_PATH}")
    assert "c-run-" + OWN["review"] in head_plan, (
        "the second review's own comment is missing from the committed plan"
    )
    assert PEER_TEXT in head_plan, (
        "the first writer's plan comment was dropped from the committed plan"
    )

    tracked = _git(repository, "ls-files", "--", "docs/state")
    assert OWN["review"] in tracked, "the second review's record is uncommitted"
    status = _git(repository, "status", "--porcelain").strip()
    assert status == "", f"the promotion left modified files: {status!r}"


@pytest.fixture()
def repository(isolated_reckon_home: Path, tmp_path: Path) -> Path:
    """A committed repository whose docs directory is the project's mount."""
    root = tmp_path / "repo"
    _write_plan(root, paragraph=AUTHORED_TEXT)
    (root / "docs" / "state" / PROJECT).mkdir(parents=True, exist_ok=True)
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


def test_two_review_promotions_interleave_on_one_plan(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deliver(repository, tmp_path, PEER)
    _deliver(repository, tmp_path, OWN, landing=OWN_LANDING)
    _interleave(monkeypatch, repository)

    result = crew.complete(OWN["review"], gate="not-run", root=repository)

    _assert_both_landed(repository, result)


def test_a_whitespace_only_difference_still_adopts(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whitespace between tags outside the comment records is not authorship.

    Removing a store record leaves the gap that held it, and a writer may leave
    a blank line where it rendered no element. That is not a prose change, so
    the document is still the committed plan plus this run's own comment.
    """
    _deliver(repository, tmp_path, PEER)
    _deliver(repository, tmp_path, OWN, landing=OWN_LANDING)
    _interleave(monkeypatch, repository, whitespace_change=True)

    result = crew.complete(OWN["review"], gate="not-run", root=repository)

    _assert_both_landed(repository, result)


def test_an_unrecorded_authored_change_is_still_refused(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deliver(repository, tmp_path, PEER)
    _deliver(repository, tmp_path, OWN, landing=OWN_LANDING)
    _interleave(monkeypatch, repository, authored_change=True)

    with pytest.raises(CrewError) as refused:
        crew.complete(OWN["review"], gate="not-run", root=repository)

    assert REFUSAL in str(refused.value)


def test_adopting_only_the_plain_byte_shapes_still_refuses(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a message stranded by an interleaved plan write."""
    real_adopt = promotion._adopt_a_plan_edited_after_the_snapshot

    def adopt_only_plain_shapes(snapshot, current):
        head_bytes = promotion._the_plan_at_head(snapshot)
        if head_bytes is None or snapshot.expected_content is None:
            return None
        appended = head_bytes.decode("utf-8")
        own = _plan_html.write_state(
            appended,
            _plan_html.read_state(snapshot.expected_content.decode("utf-8")),
            drop_authored_impl_meta=True,
        )
        if current not in (head_bytes, own.encode("utf-8")):
            return None
        return real_adopt(snapshot, current)

    monkeypatch.setattr(
        promotion,
        "_adopt_a_plan_edited_after_the_snapshot",
        adopt_only_plain_shapes,
    )
    _deliver(repository, tmp_path, PEER)
    _deliver(repository, tmp_path, OWN, landing=OWN_LANDING)
    _interleave(monkeypatch, repository)

    with pytest.raises(CrewError) as refused:
        crew.complete(OWN["review"], gate="not-run", root=repository)

    assert REFUSAL in str(refused.value)
