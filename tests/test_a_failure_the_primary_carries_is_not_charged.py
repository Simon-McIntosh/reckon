"""A failure the primary branch already carries is not charged to a delivery.

The landing measure runs the armed suite over the primary-branch head and over
the merge candidate. A primary branch that moved past a delivery's base and
gained a failing test makes the merged head red with a failure the delivery
never introduced. Charging it to the delivery refused landings for work that
was sound; the reading that matters is the three-way one: a failure is added
only when it fails at the merged head and passes at both the delivery's base
and the primary head the merge is built on.

The arms below hold their controls on one synthesised repository: a delivery
that does not touch the primary's failing test lands with that test recorded as
the primary's own, one that breaks a test passing at both base and primary head
is still refused, and one whose failing test already failed at its own base is
not charged.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path

import pytest

from reckon.crew import landing_measure, queue_landing

COMMAND = "PYTHONPATH=. .venv/bin/python -m pytest -q {node_test_files}"
TEST_FILE = "tests/test_contract.py"
INHERITED = f"{TEST_FILE}::test_inherited"
ADDED = f"{TEST_FILE}::test_added"
PRE_EXISTING = f"{TEST_FILE}::test_preexisting"

TEST_SOURCE = """\
from flags import added, inherited, pre_existing


def test_inherited():
    assert not inherited.BAD


def test_added():
    assert not added.BAD


def test_preexisting():
    assert not pre_existing.BAD
"""


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str, *paths: str) -> str:
    _git(repo, "add", *paths)
    _git(repo, "commit", "-q", "-m", "test: move the fixture", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    monkeypatch.setenv("RECKON_WORKER_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "worker@example.invalid")
    _git(repo, "config", "user.name", "Worker")
    (repo / ".venv").symlink_to(Path(sys.prefix))
    (repo / "flags" / "__init__.py").parent.mkdir(parents=True)
    (repo / "flags" / "__init__.py").write_text("", encoding="utf-8")
    _write(repo, "flags/inherited.py", "BAD = False\n\n\nclass _Base:\n    pass\n")
    _write(repo, "flags/added.py", "BAD = False\n")
    # The delivery's own base already carries this failure, which the primary
    # branch then repairs.
    _write(repo, "flags/pre_existing.py", "BAD = True\n")
    _write(repo, TEST_FILE, TEST_SOURCE)
    _git(repo, "add", "flags", TEST_FILE)
    _git(repo, "commit", "-q", "-m", "test: seed the fixture")
    delivery_base = _git(repo, "rev-parse", "HEAD")
    _write(repo, "flags/inherited.py", "BAD = True\n\n\nclass _Base:\n    pass\n")
    _write(repo, "flags/pre_existing.py", "BAD = False\n")
    primary = _commit(repo, "fix: move the primary branch past the base", "flags")
    return {
        "repo": repo,
        "delivery_base": delivery_base,
        "primary": primary,
        "logs": tmp_path / "logs",
    }


def _head(repo: Path, message: str, relative: str, text: str) -> str:
    """A commit on top of the primary head, standing for the merge outcome."""
    _write(repo, relative, text)
    return _commit(repo, message, relative)


def _measure(
    delivery: dict[str, object], head_sha: str, monkeypatch: pytest.MonkeyPatch
) -> landing_measure.Measurement:
    repo = Path(str(delivery["repo"]))
    monkeypatch.setenv("PYTHONPATH", str(repo))
    _git(repo, "checkout", "-q", "main")
    logs = Path(str(delivery["logs"])) / head_sha[:8]
    with (
        landing_measure.base_checkout(
            repo, str(delivery["primary"]), timeout=120
        ) as primary_tree,
        landing_measure.base_checkout(repo, head_sha, timeout=120) as head_tree,
    ):
        return landing_measure.measure_run(
            command=COMMAND,
            tree=head_tree,
            base_sha=str(delivery["primary"]),
            head_sha=head_sha,
            base_tree=primary_tree,
            delivery_base_sha=str(delivery["delivery_base"]),
            logs_dir=logs,
            test_files=[TEST_FILE],
            changed=[],
            repeats=1,
            timeout=180,
            project="",
            repo=repo,
        )


def test_a_delivery_that_does_not_touch_the_primary_failure_lands_as_carried(
    delivery, monkeypatch
) -> None:
    repo = Path(str(delivery["repo"]))
    head = _head(repo, "feat: deliver a note", "notes.txt", "note\n")
    measured = _measure(delivery, head, monkeypatch)
    assert measured.unreadable == "", measured.as_dict()
    assert measured.real == (), measured.as_dict()
    assert set(measured.inherited_failure_ids) == {INHERITED}, measured.as_dict()
    assert measured.inherited_failure_ids[INHERITED] == delivery["primary"], (
        measured.as_dict()
    )
    assert queue_landing._measure_guard(measured) == "", measured.as_dict()


def test_a_delivery_that_breaks_a_clean_test_is_refused_with_the_primary_named(
    delivery, monkeypatch
) -> None:
    repo = Path(str(delivery["repo"]))
    head = _head(repo, "feat: break a test", "flags/added.py", "BAD = True\n")
    measured = _measure(delivery, head, monkeypatch)
    assert measured.unreadable == "", measured.as_dict()
    assert measured.real == (ADDED,), measured.as_dict()
    assert ADDED not in measured.inherited_failure_ids, measured.as_dict()
    assert set(measured.inherited_failure_ids) == {INHERITED}, measured.as_dict()
    assert measured.inherited_failure_ids[INHERITED] == delivery["primary"], (
        measured.as_dict()
    )
    guard = queue_landing._measure_guard(measured)
    assert guard.startswith("added suite regression: ")
    assert ADDED in guard
    assert "the primary's own: " + INHERITED in guard


def test_a_failure_the_delivery_base_already_carried_is_not_charged(
    delivery, monkeypatch
) -> None:
    repo = Path(str(delivery["repo"]))
    head = _head(
        repo, "feat: restore the broken state", "flags/pre_existing.py", "BAD = True\n"
    )
    measured = _measure(delivery, head, monkeypatch)
    assert measured.unreadable == "", measured.as_dict()
    assert measured.real == (), measured.as_dict()
    # The primary head repaired this failure, so it carries none of it: a
    # reading that attributes every head failure to the primary would name it.
    assert PRE_EXISTING not in measured.inherited_failure_ids, measured.as_dict()
    assert set(measured.inherited_failure_ids) == {INHERITED}, measured.as_dict()
    assert measured.delivery_base_isolated.get(PRE_EXISTING) == [True]
    assert queue_landing._measure_guard(measured) == "", measured.as_dict()


def test_the_lander_arms_the_delivery_base_beside_the_primary_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production caller hands the measure both revisions it needs.

    The three-arm reading is only taken when the landing pass supplies the
    delivery's own base beside the primary head; the arms above call the
    measure directly, so this holds the wiring itself.
    """
    seen: list[dict[str, object]] = []
    primary = "a" * 40
    delivery_base = "b" * 40
    head = "c" * 40

    def measure_run(**kwargs):
        seen.append(kwargs)
        return landing_measure.Measurement(
            command=str(kwargs.get("command") or ""),
            suite={},
            population={},
            head=str(kwargs.get("head_sha") or ""),
            project=str(kwargs.get("project") or ""),
        )

    @contextlib.contextmanager
    def scratch(*args, **kwargs):
        arm = tmp_path / "arm"
        arm.mkdir(exist_ok=True)
        yield arm

    @contextlib.contextmanager
    def candidate(*args, **kwargs):
        arm = tmp_path / "candidate"
        arm.mkdir(exist_ok=True)
        yield head, arm

    from reckon.crew import delivery_scope

    monkeypatch.setattr(landing_measure, "measure_run", measure_run)
    monkeypatch.setattr(landing_measure, "base_tree_for_measure", scratch)
    monkeypatch.setattr(landing_measure, "candidate_checkout", candidate)
    monkeypatch.setattr(
        landing_measure, "delivered_paths", lambda *args, **kwargs: [TEST_FILE]
    )
    monkeypatch.setattr(landing_measure, "measures_on_partition", lambda config: False)
    monkeypatch.setattr(queue_landing, "_primary_revision", lambda pointer: primary)
    monkeypatch.setattr(queue_landing, "_measure_config", lambda pointer: {})
    monkeypatch.setattr(queue_landing, "_measure_timeout", lambda pointer: 900.0)
    monkeypatch.setattr(queue_landing, "_landed_elsewhere", lambda *a, **k: False)
    monkeypatch.setattr(queue_landing, "_record_suite_evidence", lambda *a, **k: None)
    monkeypatch.setattr(queue_landing, "_measurement_record", lambda run_id: None)
    monkeypatch.setattr(queue_landing.runs, "run_dir", lambda run_id: tmp_path / "run")
    monkeypatch.setattr(
        delivery_scope,
        "derive",
        lambda pointer, **kwargs: {"test_files": [TEST_FILE]},
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    pointer = {
        "run_id": "r-wiring",
        "project": "proj",
        "repo": str(repo),
        "base_sha": delivery_base,
        "suite_command": COMMAND,
    }
    measured = queue_landing._measure_delivery(pointer, "r-wiring", head, str(repo))

    assert measured.unreadable == "", measured.as_dict()
    assert seen, measured.as_dict()
    assert seen[0]["base_sha"] == primary
    assert seen[0]["delivery_base_sha"] == delivery_base
