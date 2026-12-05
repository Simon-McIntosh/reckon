"""A landing group follows its members instead of freezing the heads it saved.

The group journal is written once and read by every later pass, so a member
that moves after it was saved -- re-reviewed at a new head, refused its review
-- used to strand the whole group: every pass refused it at the member that had
moved, and that member could neither land alone nor be regrouped. These cases
pin the repair: the group is dissolved before anything is promoted, each member
it has not promoted is judged again on its own from its current head, and a
group that had already promoted a member still lands that member.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from reckon import crew_run_commands, ledger
from reckon.crew import pending_landing, promotion_requests, queue_landing, runs
from tests.helpers.git import git


@pytest.fixture
def landing(tmp_path, monkeypatch):
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "seed").write_text("seed\n", encoding="utf-8")
    git(repo, "add", "seed")
    git(repo, "commit", "-qm", "test: seed repository")
    base = git(repo, "rev-parse", "HEAD")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--bare", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    project = "landing-fixture"
    config = runs.crew_home().parent
    config.mkdir(parents=True, exist_ok=True)
    (config / "mounts.json").write_text(
        json.dumps({project: str(repo / "docs")}), encoding="utf-8"
    )
    trees = {}
    heads = {}
    pointers = {}
    for name in ("first", "second"):
        run_id = "r-" + name
        tree = tmp_path / name
        git(repo, "worktree", "add", "--detach", str(tree), base)
        (tree / name).write_text(name + "\n", encoding="utf-8")
        git(tree, "add", name)
        git(tree, "commit", "-qm", f"test: deliver {name}")
        head = git(tree, "rev-parse", "HEAD")
        pointer = {
            "run_id": run_id,
            "project": project,
            "repo": str(repo),
            "worktree": str(tree),
            "landing_group": "r-first",
            "node": {},
        }
        runs._write_json(runs.pointer_path(run_id), pointer)
        trees[run_id] = tree
        heads[run_id] = head
        pointers[run_id] = pointer
    request = {
        "run_id": "r-first",
        "kind": "landing-group",
        "options": {"members": []},
    }
    landing = SimpleNamespace(
        repo=repo,
        project=project,
        trees=trees,
        heads=heads,
        pointers=pointers,
        request=request,
        refused=set(),
        landed=[],
        measured=[],
    )
    landing.save = lambda run_ids: _save(landing, run_ids)

    def execute(options):
        run_id = str(options["run_id"])
        if options.get("dry_run"):
            return {"would_promote": run_id not in landing.refused, "run_id": run_id}
        group = pending_landing.LANDING_GROUP.get()
        member = group["members"][run_id]
        member["promotion"] = {
            "project": landing.project,
            "record": {
                "run_id": run_id,
                "promoted_revision": member["head"],
                "gate": "passed",
            },
        }
        return {"ok": True, "promoted": True, "run_id": run_id}

    def land(promoted, *, run_id, gate, checkout_path, pointer, candidate=None):
        head = candidate or str(promoted["record"]["promoted_revision"])
        landing.landed.append((run_id, head))
        git(landing.repo, "merge", "--no-ff", "-m", f"test: integrate {run_id}", head)
        return {"ok": True, "merged": True, "run_id": run_id}, 0

    def measure(group):
        members = list(group["members"])
        landing.measured.append(members)
        group["head"] = group["members"][members[0]]["head"]
        group["primary"] = git(landing.repo, "rev-parse", "HEAD")
        return {"head": group["head"]}

    monkeypatch.setattr(promotion_requests, "_execute_command", execute)
    monkeypatch.setattr(crew_run_commands, "_land_a_promoted_run", land)
    monkeypatch.setattr(queue_landing, "measure_landing_group", measure)
    return landing


def _save(landing, run_ids):
    members = {}
    for run_id in run_ids:
        members[run_id] = {
            "pointer": dict(landing.pointers[run_id]),
            "head": landing.heads[run_id],
            "options": {"run_id": run_id},
        }
    journal = {
        "run_id": "r-first",
        "request": landing.request,
        "members": members,
    }
    pending_landing.save_group(journal)
    landing.request["options"]["members"] = list(members.values())
    return journal


def _deliver(landing, run_id, contents):
    tree = landing.trees[run_id]
    (tree / run_id.removeprefix("r-")).write_text(contents, encoding="utf-8")
    git(tree, "add", run_id.removeprefix("r-"))
    git(tree, "commit", "-qm", f"test: redeliver {run_id}")
    return git(tree, "rev-parse", "HEAD")


def _promote(landing, run_id):
    path = ledger.run_path(landing.project, run_id, landing.repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "promoted_revision": landing.heads[run_id],
                "gate": "passed",
            }
        ),
        encoding="utf-8",
    )


def _complete(landing):
    return crew_run_commands._complete_landing_group(landing.request)


def _group_claims(*run_ids):
    return {
        run_id: runs.read_pointer(run_id).get("landing_group") for run_id in run_ids
    }


def test_a_group_dissolves_when_a_member_is_rereviewed_at_a_new_head(landing):
    landing.save(["r-first", "r-second"])
    assert pending_landing.group_path("r-first").exists()
    new_head = _deliver(landing, "r-first", "re-reviewed\n")
    assert new_head != landing.heads["r-first"]

    outcome = _complete(landing)

    assert outcome["ok"] is False, outcome
    assert outcome["dissolved"] is True
    assert set(outcome["released"]) == {"r-first", "r-second"}
    assert "not the reviewed head" in outcome["error"]
    assert not pending_landing.group_path("r-first").exists()
    assert landing.landed == [], "a dissolved group must not promote a member"
    assert _group_claims("r-first", "r-second") == {
        "r-first": None,
        "r-second": None,
    }

    # The moved member is judged again on its own, from the head it stands at.
    landing.heads["r-first"] = new_head
    landing.save(["r-first"])
    landed = _complete(landing)

    assert landed["ok"] is True
    assert landing.landed == [("r-first", new_head)], (
        "the member must land at the head it stands at now, not the saved one"
    )
    git(landing.repo, "merge-base", "--is-ancestor", new_head, "HEAD")
    assert git(landing.repo, "show", f"{new_head}:first").strip() == "re-reviewed"


def test_a_group_releases_a_member_when_its_partner_is_refused_its_review(landing):
    landing.save(["r-first", "r-second"])
    landing.refused.add("r-second")

    outcome = _complete(landing)

    assert outcome["ok"] is False, outcome
    assert outcome["dissolved"] is True
    assert set(outcome["released"]) == {"r-first", "r-second"}
    assert "no longer eligible" in outcome["error"]
    assert not pending_landing.group_path("r-first").exists()
    assert landing.landed == []
    assert _group_claims("r-first", "r-second") == {
        "r-first": None,
        "r-second": None,
    }

    # The first member was held for nothing: it lands on its own next pass.
    landing.save(["r-first"])
    landed = _complete(landing)

    assert landed["ok"] is True
    assert landing.landed == [("r-first", landing.heads["r-first"])]


def test_a_group_finishes_a_promoted_member_and_releases_a_moved_one(landing):
    landing.save(["r-first", "r-second"])
    _promote(landing, "r-second")
    new_head = _deliver(landing, "r-first", "moved after promotion\n")

    outcome = _complete(landing)

    assert outcome["ok"] is True, outcome
    assert outcome["released"] == ["r-first"]
    assert _group_claims("r-first") == {"r-first": None}
    assert landing.landed == [("r-second", landing.heads["r-second"])], (
        "the promoted member must still land"
    )
    assert not pending_landing.group_path("r-first").exists()

    # The released member is judged on its own and lands at the head it stands at.
    landing.heads["r-first"] = new_head
    landing.save(["r-first"])
    landed = _complete(landing)

    assert landed["ok"] is True
    assert landing.landed[-1] == ("r-first", new_head)
    git(landing.repo, "merge-base", "--is-ancestor", new_head, "HEAD")
