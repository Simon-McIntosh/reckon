"""A held plan keeps the reason its review is owed between passes.

The owed-plan-review pass weighs one plan per pass, so the rotation and the
one-plan limit leave most held plans unweighed on any given pass. A reason the
pass recorded for a plan it does not weigh is not a reason that has cleared: it
belongs to the request still held on the plan's review. These cases pin:

* a reason recorded for a plan on one pass is still the reason read after a
  pass that weighs another plan;
* the reason clears when the plan stops holding a request;
* the reflex and the obligations view read one rule, so they name the same
  requests as held on their plan's review;
* one pass over a held plan reads its coverage once, rather than walking the
  review store once for the skip check and again for the reason.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from reckon import file_memo
from reckon.crew import obligations, plan_review

PROJECT = "held-reviews-fixture"
START = datetime(2030, 1, 1, 12, tzinfo=UTC)
NOW = START.timestamp()
# Past the quiet period and inside the authoring burst, so a plan is weighed
# rather than filed away. The two plans differ only in how fresh the edit is,
# which is what makes the freshest one the pass's first choice.
PLAN_AGE = 900.0
OLDER_PLAN_AGE = 1000.0
AUTHOR_AGE = 120.0
HOLD_AGE = 60.0
REFUSAL = "a unit at its review cap: s2 has had its two reviews of this edit"


def _plan_document(slug: str) -> str:
    return (
        "<html><head>"
        f"<title>{slug}</title>"
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f'<meta name="plan-slug" content="{slug}">'
        '<meta name="plan-status" content="active">'
        '<meta name="plan-version" content="3">'
        "</head><body>"
        '<h2 id="work">Work</h2>'
        "<p>Deliver the behaviour.</p>"
        "</body></html>"
    )


def _write_plan(path: Path, slug: str, age: float) -> None:
    path.write_text(_plan_document(slug))
    stamp = NOW - age
    os.utime(path, (stamp, stamp))


def _forget_change_detection() -> None:
    """Drop the memories that would carry one pass's answer into the next."""
    file_memo.clear()
    for name in ("_PLAN_LISTINGS", "_PLAN_FACTS", "_RECORD_SUMMARIES"):
        held = getattr(plan_review, name, None)
        if isinstance(held, dict):
            held.clear()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A temporary project of two authored plans, and the home the pass records
    its state under."""
    home = tmp_path / "home"
    docs = tmp_path / "repo" / "docs"
    (docs / "plans").mkdir(parents=True)
    home.mkdir()
    (home / "mounts.json").write_text(json.dumps({PROJECT: str(docs)}))
    monkeypatch.setenv("RECKON_HOME", str(home))
    monkeypatch.setenv("RECKON_RUN_STORE", str(home / "runs.db"))
    paths = {}
    for slug, age in (
        ("topic-00", PLAN_AGE),
        ("topic-01", OLDER_PLAN_AGE),
    ):
        path = docs / "plans" / f"{slug}.html"
        _write_plan(path, slug, age)
        paths[slug] = path
    _forget_change_detection()
    yield SimpleNamespace(home=home, docs=docs, paths=paths)
    _forget_change_detection()


def _author(slug: str) -> dict:
    """The run that names the plan's author, so the pass will weigh it."""
    return {
        "run_id": f"author-{slug}",
        "session": "coordinator",
        "plan": slug,
        "phase": "running",
        "created_at": (START - timedelta(seconds=AUTHOR_AGE)).isoformat(),
        "node": {"id": f"author-of-{slug}", "plan": slug},
    }


def _held(slug: str, *, session: str = "coordinator", run_id: str = "r-held") -> dict:
    """A request the admission pass held on the plan's review."""
    return {
        "run_id": run_id,
        "session": session,
        "plan": slug,
        "phase": "held",
        "queue_hold": {
            "automatic": True,
            "reason": "plan-review-owed",
            "started_at": (START - timedelta(seconds=HOLD_AGE)).isoformat(),
        },
        "node": {"id": f"build-{slug}", "plan": slug},
    }


def _stub_review_reads(monkeypatch) -> None:
    """Isolate the pass's own decision from the judge and the review cap.

    Coverage answers "one unit uncovered", so the pass reaches its reason; the
    burst refusal answers a cap, so a held plan records a reason rather than
    composing.
    """
    monkeypatch.setattr(
        plan_review, "review_coverage", lambda *_a, **_k: ([], {"work"}, {})
    )
    monkeypatch.setattr(plan_review, "compose_burst_refusal", lambda *_a, **_k: REFUSAL)


def _pass(pointers) -> dict:
    return plan_review.compose_owed_plan_reviews(
        PROJECT, dry_run=False, now_seconds=NOW, pointers=list(pointers)
    )


def _recorded() -> dict:
    return plan_review._reflex_obligations(PROJECT)


def test_a_held_plans_reason_survives_a_pass_that_weighs_another_plan(
    project, monkeypatch
):
    """The reason recorded on one pass is still shown after the next pass."""
    _stub_review_reads(monkeypatch)
    pointers = [_author("topic-00"), _author("topic-01"), _held("topic-00")]

    first = _pass(pointers)
    assert first["read"] == ["topic-00"], f"the pass weighed {first['read']}"
    assert _recorded()["topic-00"]["reason"] == "a unit at its review cap"

    second = _pass(pointers)
    assert second["read"] == ["topic-01"], (
        f"the rotation did not weigh the other plan: {second['read']}"
    )
    after = _recorded().get("topic-00")
    assert after is not None, "the unweighed held plan lost its recorded reason"
    assert after["reason"] == "a unit at its review cap"


def test_the_reason_clears_when_the_plans_hold_ends(project, monkeypatch):
    """A plan no longer held on its review keeps no reason."""
    _stub_review_reads(monkeypatch)
    held = [_author("topic-00"), _author("topic-01"), _held("topic-00")]
    _pass(held)
    assert "topic-00" in _recorded()

    # The request is released: the plan's pointers no longer carry the hold.
    released = [_author("topic-00"), _author("topic-01")]
    _pass(released)
    assert _recorded() == {}, "a plan whose hold ended kept its reason"


def test_the_reflex_and_the_view_read_one_hold_rule():
    """Both readers select the held request and neither selects the queued one."""
    held = _held("topic-00")
    queued = _author("topic-01")
    pointers = [held, queued]
    reflex = plan_review._plan_review_holds(pointers)
    view = obligations.held_plan_review_requests(
        pointers, session="coordinator", project=PROJECT
    )
    assert set(reflex) == {"topic-00"}, reflex
    assert set(view) == {(PROJECT, "topic-00")}, view
    assert reflex["topic-00"]["run_id"] == view[(PROJECT, "topic-00")][0]["run_id"]

    # A hold a coordinator wrote carries no automatic mark, and neither reader
    # treats it as this hold.
    manual = dict(_held("topic-00"))
    manual["queue_hold"] = {**_held("topic-00")["queue_hold"]}
    manual["queue_hold"].pop("automatic")
    assert plan_review._plan_review_holds([manual]) == {}
    assert (
        obligations.held_plan_review_requests(
            [manual], session="coordinator", project=PROJECT
        )
        == {}
    )


def test_one_pass_over_a_held_plan_reads_its_coverage_once(project, monkeypatch):
    """The skip check and the held-plan reason share one coverage walk."""
    reads: list[tuple] = []

    def counting(*args, **kwargs):
        reads.append((args, kwargs))
        return [], {"work"}, {}

    monkeypatch.setattr(plan_review, "review_coverage", counting)
    monkeypatch.setattr(plan_review, "compose_burst_refusal", lambda *_a, **_k: REFUSAL)

    _pass([_author("topic-00"), _held("topic-00")])
    assert len(reads) == 1, (
        f"one pass over a held plan read its coverage {len(reads)} times"
    )
