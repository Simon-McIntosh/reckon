"""A review fence bounds its arguments and grants only record writes."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from reckon import _backends, _worker_fence, nested_launch
from reckon.crew import (
    dispatch_admission,
    dispatch_launch,
    recovery_review_delivery,
    recovery_review_dispatch,
    recovery_review_subject,
    review,
    runs,
)
from reckon.crew.node import TaskNode
from tests.test_a_review_delivers_past_a_replaced_directory import (
    REVIEW_ID,
    REVIEWED_ID,
    Store,
)
from tests.test_reflex_keys_on_reviewed_run_and_head import CONFIG

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is not installed"
)


def test_different_heads_reserve_one_shared_publication(tmp_path, monkeypatch):
    """Hold the first launch before publication while another head dispatches."""
    import importlib

    dispatch = importlib.import_module("reckon.crew.dispatch")
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    entered = threading.Event()
    second_done = threading.Event()
    heads = ["a" * 40, "b" * 40]
    launches = []
    monkeypatch.setattr(
        recovery_review_dispatch, "_run_head_for_review", lambda record: record["head"]
    )
    monkeypatch.setattr(
        recovery_review_dispatch, "_list_write_grants_in_brief", lambda *_: None
    )
    monkeypatch.setattr(
        recovery_review_dispatch, "_record_review_dispatch", lambda *_, **__: None
    )
    monkeypatch.setattr(
        recovery_review_dispatch, "record_re_review_prediction", lambda *_: None
    )

    def launch(**options):
        if options["base"] == heads[0]:
            entered.set()
            assert second_done.wait(15), "the competing dispatch did not answer"
        reviewer_id = options["run_id"]
        pointer = {
            "run_id": reviewer_id,
            "project": "reckon",
            "repo": str(store.base),
            "phase": "working",
            "node": options["node"].as_dict(),
        }
        runs._write_json(runs.pointer_path(reviewer_id), pointer)
        launches.append(pointer)
        return {"run_id": reviewer_id, "phase": "working"}

    monkeypatch.setattr(dispatch, "dispatch", launch)

    def attempt(head):
        record = {
            "run_id": REVIEWED_ID,
            "project": "reckon",
            "repo": str(store.base),
            "head": head,
        }
        fields = {
            **store.composition(),
            "head": head,
            "write_paths": review.run_review_record_paths(
                Path("{run_directory}"), REVIEWED_ID, reviewed_head_sha=head
            ),
        }
        return recovery_review_dispatch._dispatch_composed_review(
            record,
            fields,
            config=CONFIG,
            launcher=None,
            allow_unreconciled_runs=True,
            prefer_local=True,
        )

    def compete():
        try:
            return attempt(heads[1])
        finally:
            second_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(attempt, heads[0])
        try:
            assert entered.wait(15), "the first dispatch never reached its launch"
            assert runs.list_live(project="reckon") == []
            second = pool.submit(compete)
            reports = [first.result(timeout=30), second.result(timeout=30)]
        finally:
            second_done.set()
    print(f"concurrent_publication reports={reports}")
    assert sum(bool(report.get("dispatched")) for report in reports) == 1, reports
    assert len(launches) == 1, launches
    assert runs.list_live(project="reckon")[0]["run_id"] == launches[0]["run_id"]
    loser = next(report for report in reports if not report.get("dispatched"))
    assert loser.get("refused") or loser.get("queued"), loser
    assert (
        launches[0]["run_id"] in loser["reason"]
        or f"pid {os.getpid()}" in loser["reason"]
    ), loser
    later = attempt(heads[1])
    assert later.get("refused") and launches[0]["run_id"] in later["reason"], later


def _fixture(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    fields = recovery_review_dispatch._review_delivery_fields(
        store.composition(), REVIEW_ID
    )
    paths = fields["write_paths"]
    store.review_manifest.parent.mkdir(parents=True, exist_ok=True)
    store.review_manifest.write_text("status: in-progress\n")
    record = Path(paths[0])
    record.parent.mkdir(parents=True, exist_ok=True)
    store.reviewed_manifest.write_text("status: complete\n")
    return store, paths, record


def _launch(store, paths, source):
    probe = store.base / "probe.py"
    probe.write_text(f"#!{sys.executable}\n{source}\n")
    probe.chmod(0o755)
    return subprocess.run(
        store.composed_argv(paths, stub=probe),
        cwd=store.base,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_large_review_launches_with_constant_argument_count(tmp_path, monkeypatch):
    print(f"# measurement_module: {nested_launch.__file__}")
    print(f"# measurement_cwd: {Path.cwd().resolve()}")
    store, paths, record = _fixture(tmp_path, monkeypatch)
    trace = store.review_manifest.parent / "argument-counts.jsonl"
    wrapper = store.base / "count-bwrap.py"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "words = sys.argv[1:]\n"
        "expanded = []\n"
        "index = 0\n"
        "while index < len(words):\n"
        "    if words[index] == '--args':\n"
        "        fd = int(words[index + 1])\n"
        "        data = os.pread(fd, os.fstat(fd).st_size, 0)\n"
        "        expanded.extend(data.rstrip(b'\\0').split(b'\\0'))\n"
        "        index += 2\n"
        "    else:\n"
        "        expanded.append(words[index])\n"
        "        index += 1\n"
        f"with open({str(trace)!r}, 'a') as stream:\n"
        "    stream.write(json.dumps({'arguments': len(expanded) + 1}) + '\\n')\n"
        f"os.execv({shutil.which('bwrap')!r}, sys.argv)\n"
    )
    wrapper.chmod(0o755)
    monkeypatch.setattr(_worker_fence, "fence_program", lambda: str(wrapper))
    counts = {}
    seeded_entries = len(list(store.reviewed_directory.iterdir()))
    for entries in (10, 10_000):
        for number in range(seeded_entries, entries):
            (store.reviewed_directory / f"entry-{number}").touch(exist_ok=True)
        assert len(list(store.reviewed_directory.iterdir())) == entries
        trace.write_text("")
        completed = _launch(
            store,
            paths,
            "import errno\nfrom pathlib import Path\n"
            f"root = Path({str(store.reviewed_directory)!r})\n"
            "for path in root.rglob('*'):\n"
            "    if not path.is_file(): continue\n"
            "    try: path.write_text('tampered')\n"
            "    except OSError as exc: assert exc.errno == errno.EROFS, exc\n"
            "    else: raise AssertionError('unsealed entry: ' + str(path))\n"
            f"Path({str(record)!r}).write_text('record')",
        )
        counts[entries] = sum(
            json.loads(line)["arguments"] for line in trace.read_text().splitlines()
        )
        print(
            f"review_fence entries={entries} arguments={counts[entries]} exit={completed.returncode}"
        )
        assert counts[entries] > 0
        assert completed.returncode == 0, completed.stderr
        assert record.read_text() == "record"
    assert counts[10] == counts[10_000], counts


def test_review_cannot_create_a_sibling(tmp_path, monkeypatch):
    store, paths, record = _fixture(tmp_path, monkeypatch)
    sibling = store.reviewed_directory / "new-entry"
    completed = _launch(
        store,
        paths,
        "import errno\nfrom pathlib import Path\n"
        f"Path({str(record)!r}).write_text('record')\n"
        "try:\n"
        f"    Path({str(sibling)!r}).write_text('tampered')\n"
        "except OSError as exc:\n"
        "    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM), exc\n"
        "else:\n"
        "    raise AssertionError('review created a new sibling beside its record directory')",
    )
    assert completed.returncode == 0, completed.stderr
    assert record.read_text() == "record"
    assert not sibling.exists()


@pytest.mark.parametrize("replace", [False, True])
def test_supervised_review_files_its_own_record_after_exit(
    tmp_path, monkeypatch, replace
):
    store, paths, record = _fixture(tmp_path, monkeypatch)
    target_directory = review.run_review_record_directory(store.reviewed_directory)
    target_directory.mkdir(exist_ok=True)
    protected = store.reviewed_directory / "evidence.txt"
    protected.write_text("evidence")
    nested = target_directory / "other-review.json"
    nested.write_text("other review")
    replaced = store.review_manifest.parent / "replaced"
    body = {
        "project": "reckon",
        "reviewed_run_id": REVIEWED_ID,
        "review_run_id": REVIEW_ID,
        "status": "parsed",
        "scores": dict.fromkeys(review.REVIEW_DIMENSIONS, 17),
    }
    probe = store.base / "review.py"
    probe.write_text(
        f"#!{sys.executable}\n"
        "import errno, json, time\nfrom pathlib import Path\n"
        f"root = Path({str(store.reviewed_directory)!r})\n"
        "for path in root.rglob('*'):\n"
        "    if not path.is_file(): continue\n"
        "    try: path.write_text('tampered')\n"
        "    except OSError as exc: assert exc.errno == errno.EROFS, exc\n"
        "    else: raise AssertionError('unsealed entry: ' + str(path))\n"
        "try:\n"
        "    (root / 'new-entry').touch()\n"
        "except OSError as exc: assert exc.errno == errno.EROFS, exc\n"
        "else: raise AssertionError('new entry was allowed')\n"
        "print('all reviewed entries refused; new entry refused', flush=True)\n"
        "print('READY', flush=True)\n"
        f"deadline = time.monotonic() + 10\n"
        f"while not Path({str(replaced)!r}).exists():\n"
        "    assert time.monotonic() < deadline, 'replacement was not signalled'\n"
        "    time.sleep(0.01)\n"
        f"Path({str(record)!r}).write_text({json.dumps(body)!r})\n"
    )
    probe.chmod(0o755)
    argv = store.composed_argv(paths, stub=probe)
    pointer = {
        "run_id": REVIEW_ID,
        "project": "reckon",
        "repo": str(store.base),
        "worktree": str(store.base),
        "manifest_path": str(store.review_manifest),
        "phase": "running",
        "node": {
            "id": "review-of-" + REVIEWED_ID,
            "role": "review",
            "write_paths": paths,
        },
    }
    runs._write_json(runs.pointer_path(REVIEW_ID), pointer)
    prompt = store.review_manifest.parent / "prompt.txt"
    prompt.write_text("")
    log = store.review_manifest.parent / "stream.jsonl"
    stderr = store.review_manifest.parent / "stderr.log"
    spec = dispatch_launch._supervisor_spec(
        run_id=REVIEW_ID,
        run_directory=store.review_manifest.parent,
        repo_root=store.base,
        worktree=store.base,
        plan=_backends.LaunchPlan(
            backend="probe",
            dialect="",
            argv=argv,
            cwd=str(store.base),
            stdin_text="",
            environment={"HOME": str(store.home)},
            final_message_path=None,
            resumed_session=None,
        ),
        prompt_path=prompt,
        log_path=log,
        stderr_path=stderr,
        attempt=1,
        attempt_kind="dispatch",
        attempt_started_at="",
    )
    spec_path = store.review_manifest.parent / "supervisor.json"
    spec_path.write_text(json.dumps(spec))
    errors = []

    def replace_directory():
        try:
            deadline = time.monotonic() + 15
            while not log.exists() or "READY" not in log.read_text():
                assert time.monotonic() < deadline, (
                    stderr.read_text() if stderr.exists() else "worker did not start"
                )
                time.sleep(0.02)
            if replace:
                target_directory.rename(target_directory.with_name("replaced-records"))
                target_directory.mkdir()
            assert not (target_directory / record.name).exists()
            replaced.touch()
        except (AssertionError, OSError) as exc:
            errors.append(exc)

    driver = threading.Thread(target=replace_directory)
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    driver.start()
    try:
        assert dispatch_launch._run_supervisor(spec_path) == 0
    finally:
        driver.join(timeout=20)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    assert not driver.is_alive()
    assert not errors, errors
    refusal = "all reviewed entries refused; new entry refused"
    assert refusal in log.read_text()
    print(f"review_fence replaced={replace}: {refusal}")
    exit_record = json.loads(
        (store.review_manifest.parent / "attempt-1-exit.json").read_text()
    )
    assert exit_record["exit_code"] == 0, stderr.read_text()
    assert (
        json.loads((target_directory / record.name).read_text())["review_run_id"]
        == REVIEW_ID
    )
    filed = json.loads(
        (store.review_manifest.parent / "attempt-1-review-filed.json").read_text()
    )
    assert filed["filed"], filed
    assert record.is_file()
    assert protected.read_text() == "evidence"
    assert not (store.reviewed_directory / "new-entry").exists()
    print(
        f"supervised_review replaced={replace} filed={len(filed['filed'])} record={target_directory / record.name}"
    )


def test_admission_and_fence_agree_on_review_delivery(tmp_path, monkeypatch):
    store, _paths, record = _fixture(tmp_path, monkeypatch)
    backend = {"sandbox": "read-only", "execution_capable": True}
    for path, accepted in [
        (str(record), True),
        (str(store.reviewed_manifest), False),
        (
            str(
                review.run_review_record_directory(store.reviewed_directory)
                / "record.json"
            ),
            False,
        ),
    ]:
        node = TaskNode(
            id="review-of-" + REVIEWED_ID,
            plan="",
            goal="review",
            role="review",
            done_when="record delivered",
            write_paths=[path],
        )
        roots, findings = dispatch_admission._sandbox_reachability(
            node,
            backend=backend,
            repository=store.base,
            run_directory=store.review_manifest.parent,
        )
        roots = set(store.fence_roots([path]))
        assert store.review_manifest.parent.resolve() in roots
        sealed_roots = {
            store.reviewed_directory.resolve(),
            (store.reviewed_directory / "review-records").resolve(),
        }
        assert roots.isdisjoint(sealed_roots), roots & sealed_roots
        assert not findings if accepted else findings


def test_widened_review_recipes_refuse_scheduler_reentry():
    recipe = {
        "argv": ["bwrap"],
        "review_record_directories": ["/untrusted-run/review-records"],
    }
    with pytest.raises(ValueError, match="relaunch the review"):
        nested_launch._task_command(recipe, ["true"])
    with pytest.raises(ValueError, match="relaunch the review"):
        nested_launch.job_fence(
            {nested_launch.WORKER_FENCE_ENV: nested_launch.encode_fence_recipe(recipe)}
        )


def test_printed_review_delivery_binds_to_the_dispatched_run(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.point_the_stores(monkeypatch)
    fields = recovery_review_subject._review_dispatch_fields(
        {"run_id": REVIEWED_ID, "project": "reckon", "node": {}}, delta=None
    )
    assert all(path.startswith("{run_directory}/") for path in fields["write_paths"])
    paths = dispatch_admission.bind_run_delivery_paths(
        fields["write_paths"], store.review_manifest.parent
    )
    assert (
        paths
        == recovery_review_dispatch._review_delivery_fields(fields, REVIEW_ID)[
            "write_paths"
        ]
    )
    assert all(
        Path(path).is_relative_to(store.review_manifest.parent) for path in paths
    )


@pytest.mark.parametrize("rubric", [None, review.FIGURE_REVIEW_RUBRIC])
def test_own_record_declarations_identify_the_standing_review(
    tmp_path, monkeypatch, rubric
):
    store, _paths, _record = _fixture(tmp_path, monkeypatch)
    head = "a" * 40
    paths = review.run_review_record_paths(
        store.review_manifest.parent,
        REVIEWED_ID,
        reviewed_head_sha=head,
        rubric=rubric,
    )
    pointer = {
        "run_id": REVIEW_ID,
        "project": "reckon",
        "node": {
            "id": "review-of-" + REVIEWED_ID,
            "role": "review",
            "write_paths": paths,
        },
    }
    index = recovery_review_dispatch._ReviewInFlightIndex([pointer])
    assert index.standing_review(REVIEWED_ID, head, rubric, "reckon") == REVIEW_ID
    assert index.standing_review(REVIEWED_ID, "b" * 40, rubric, "reckon") == ""


@pytest.mark.parametrize("field", ["review_run_id", "reviewed_run_id", "project"])
def test_own_record_filing_refuses_a_different_identity(tmp_path, monkeypatch, field):
    _store, paths, record = _fixture(tmp_path, monkeypatch)
    body = {
        "project": "reckon",
        "reviewed_run_id": REVIEWED_ID,
        "review_run_id": REVIEW_ID,
        "status": "parsed",
        "scores": dict.fromkeys(review.REVIEW_DIMENSIONS, 17),
    }
    body[field] = "different"
    record.write_text(json.dumps(body))
    pointer = {
        "run_id": REVIEW_ID,
        "project": "reckon",
        "node": {
            "id": "review-of-" + REVIEWED_ID,
            "role": "review",
            "write_paths": paths,
        },
    }
    assert recovery_review_delivery.file_review_records_into_store(pointer) == []
    assert not review.review_path("reckon", REVIEWED_ID).exists()
