"""Gate output may change while the run and its verdict hold still."""

from __future__ import annotations

import json
import shlex
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from reckon import ledger
from reckon.crew import promotion, recovery_memo, review
from reckon.crew import recovery_review_acceptance as acceptance
from reckon.crew.runs import _write_json, pointer_path, read_pointer, run_dir
from tests import test_review_acceptance_promotes as fixture
from tests.helpers.git import git


@pytest.fixture()
def delivered(isolated_reckon_home: Path, tmp_path: Path):
    repository = fixture.repository.__wrapped__(isolated_reckon_home, tmp_path)
    directory = run_dir(fixture.RUN_ID)
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "self-written.log"
    (repository / "gate.sh").write_text(
        "#!/bin/sh\n"
        f"date +%s%N > {shlex.quote(str(log))}\n"
        f"printf '1 passed in 0.01s\\nEXIT=0\\n' >> {shlex.quote(str(log))}\n"
    )
    git(repository, "add", "gate.sh")
    git(
        repository,
        "commit",
        "-qm",
        "test: seed a self-logging gate",
        "-m",
        "Rewrite a fixed evidence path on each gate execution.",
    )
    git(repository, "push", "-q", "origin", "main")
    subprocess.run(["sh", "gate.sh"], cwd=repository, check=True)
    fixture._land_and_review(repository, tmp_path)
    pointer = read_pointer(fixture.RUN_ID)
    manifest = directory / "manifest.md"
    text = Path(pointer["manifest_path"]).read_text()
    text = text.replace(str(tmp_path / "gate.log"), str(log))
    # Both the gate and the review's arm annotation read this fixed path.
    text += f'baseline_suite: {{"log_path": "{log}"}}\n'
    text += f'after_suite: {{"log_path": "{log}"}}\n'
    manifest.write_text(text)
    pointer["manifest_path"] = str(manifest)
    _write_json(pointer_path(fixture.RUN_ID), pointer)
    real_pointer = (
        Path.home() / ".config/reckon/crew/live" / pointer_path(fixture.RUN_ID).name
    )
    assert not real_pointer.exists()
    yield repository, pointer, log, manifest
    assert not real_pointer.exists()


def _decide(pointer):
    results = []
    for _ in range(acceptance.INPUTS_MOVED_ATTEMPTS):
        result = acceptance.accept_clean_review(pointer)
        results.append(result)
        if not result or not result.get("retry"):
            break
    print(f"acceptance receipts: {json.dumps(results, default=str)}")
    return results[-1]


def test_a_gate_rewriting_its_fixed_log_is_accepted(delivered):
    repository, pointer, log, _manifest = delivered
    before = log.read_text()
    result = _decide(pointer)
    assert log.read_text() != before, "the gate must actually rewrite its cited log"
    assert result and result["accepted"], result
    assert not pointer_path(fixture.RUN_ID).exists()
    assert [row["run_id"] for row in ledger.runs(fixture.PROJECT, root=repository)] == [
        fixture.RUN_ID
    ]


@pytest.mark.parametrize("reader", ["review", "classification"])
def test_service_replay_keeps_readings_stable_but_external_rewrites_do_not(
    delivered, reader, monkeypatch
):
    repository, pointer, log, _manifest = delivered

    def inputs():
        if reader == "review":
            return recovery_memo._review_read_inputs(pointer)
        return recovery_memo._classification_inputs(
            pointer, run_dir(fixture.RUN_ID) / "stream.jsonl"
        )

    before = inputs()
    observed = []
    original = promotion._promotion_host_lease

    @contextmanager
    def observing_lease(run_id):
        with original(run_id):
            observed.append(inputs())
            yield

    monkeypatch.setattr(promotion, "_promotion_host_lease", observing_lease)
    result = _decide(pointer)
    assert result and result["accepted"], result
    assert observed and observed[0] == before, (
        f"{reader} treated replay output as moved"
    )
    # The same command outside acceptance is an external evidence rewrite.
    after = inputs()
    subprocess.run(["sh", "gate.sh"], cwd=repository, check=True)
    external = inputs()
    assert external != after, f"{reader} ignored an external same-verdict rewrite"
    log.write_text(
        "FAILED tests/test_gate.py::test_contract\n1 failed in 0.02s\nEXIT=1\n"
    )
    assert inputs() != external, f"{reader} missed a changed gate verdict"


@pytest.mark.parametrize("moved", ["head", "manifest", "review", "gate"])
def test_changed_acceptance_inputs_are_still_refused(delivered, monkeypatch, moved):
    repository, pointer, log, manifest = delivered
    original = promotion.rerun_gate_at_integrated_revision
    changes = []

    def moving(*args, **kwargs):
        report = original(*args, **kwargs)
        changes.append(moved)
        if moved == "head":
            git(
                repository,
                "commit",
                "--allow-empty",
                "-qm",
                "test: advance the delivered head",
                "-m",
                "Move the reviewed revision during its acceptance judgement.",
            )
            git(repository, "push", "-q", "origin", "main")
            fixture._store_review(
                dict.fromkeys(review.REVIEW_DIMENSIONS, 20),
                base=pointer["base_sha"],
                head=git(repository, "rev-parse", "HEAD"),
            )
        elif moved == "manifest":
            with manifest.open("a") as stream:
                stream.write("checkpoint: changed during judgement\n")
        elif moved == "review":
            fixture._store_review(
                dict.fromkeys(review.REVIEW_DIMENSIONS, 20 - len(changes)),
                base=pointer["base_sha"],
                head=git(repository, "rev-parse", "HEAD"),
            )
        else:
            log.write_text("1 failed in 0.02s\nEXIT=1\n")
        return report

    monkeypatch.setattr(promotion, "rerun_gate_at_integrated_revision", moving)
    result = _decide(pointer)
    assert changes, "the gate seam must exercise the guarded input change"
    assert result and not result["accepted"], result
    if moved != "gate":
        assert "not settling" in result["reason"], result
        assert len(changes) == acceptance.INPUTS_MOVED_ATTEMPTS
    else:
        assert result.get("moved") or "no passing gate" in result["reason"], result
    assert pointer_path(fixture.RUN_ID).exists()
    assert ledger.runs(fixture.PROJECT, root=repository) == []
