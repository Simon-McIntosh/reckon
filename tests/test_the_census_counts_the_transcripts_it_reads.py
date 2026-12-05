"""The census counts a window's MCP calls, outcomes and Bash fallbacks exactly.

The fixture is a synthetic set of sessions whose every reckon call, view,
outcome, fallback class and day is known, so the expected figures are written
from the fixture, never from a run. A command that matches two classes is
counted once in each, a command that matches none is counted nowhere, a call from
another MCP server is not a reckon call, a sidechain record and a record
outside the window do not count, and a result whose call predates the window
still pairs, so the view it belongs to is not lost.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reckon import mcp_census
from reckon.project_maintenance_commands import _echo_mcp_census

WINDOW_START = "2026-10-01T00:00:00Z"
WINDOW_END = "2026-10-03T00:00:00Z"


def _record(
    kind: str, when: str, blocks: list[dict], *, sidechain: bool = False
) -> dict:
    return {
        "type": kind,
        "isSidechain": sidechain,
        "timestamp": when,
        "message": {"content": blocks},
    }


def _call(uid: str, name: str, **payload) -> dict:
    return {"type": "tool_use", "id": uid, "name": name, "input": payload}


def _bash(uid: str, command: str) -> dict:
    return {
        "type": "tool_use",
        "id": uid,
        "name": "Bash",
        "input": {"command": command},
    }


def _result(uid: str, payload: dict) -> dict:
    return {"type": "tool_result", "tool_use_id": uid, "content": json.dumps(payload)}


def _write(directory: Path, stem: str, records: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{stem}.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n"
    )


@pytest.fixture
def transcript_root(tmp_path: Path) -> Path:
    root = tmp_path / "projects"

    # Session A on the window's first day: one counted call, one command that
    # matches a fallback class, one that matches none, a call from another
    # server, a sidechain record and a record before the window.
    _write(
        root / "one",
        "session-a",
        [
            _record(
                "assistant",
                "2026-10-01T09:00:00.000Z",
                [_call("a1", "mcp__reckon__read_plan", view="summary")],
            ),
            _record("user", "2026-10-01T09:00:01.000Z", [_result("a1", {"ok": True})]),
            _record(
                "assistant",
                "2026-10-01T09:05:00.000Z",
                [_bash("a2", "grep -n x docs/plans/some-plan.html")],
            ),
            _record("assistant", "2026-10-01T09:06:00.000Z", [_bash("a3", "ls -la")]),
            _record(
                "assistant",
                "2026-10-01T09:07:00.000Z",
                [_call("x1", "mcp__imas-cx__ask_progress")],
            ),
            _record(
                "assistant",
                "2026-10-01T09:08:00.000Z",
                [_call("s1", "mcp__reckon__roadmap")],
                sidechain=True,
            ),
            _record(
                "assistant",
                "2026-09-30T23:59:00.000Z",
                [_call("o1", "mcp__reckon__crew", view="live")],
            ),
        ],
    )

    # The same session on the window's second day, in another project
    # directory: a roadmap call that is not ok and two fallback commands, one
    # of which matches two classes.
    _write(
        root / "two",
        "session-a",
        [
            _record(
                "assistant",
                "2026-10-02T10:00:00.000Z",
                [_call("a4", "mcp__reckon__roadmap", view="detail")],
            ),
            _record(
                "user",
                "2026-10-02T10:00:02.000Z",
                [_result("a4", {"error": "response_over_budget"})],
            ),
            _record(
                "assistant",
                "2026-10-02T10:01:00.000Z",
                [_bash("a5", "reckon roadmap --project x; reckon crew live")],
            ),
            _record(
                "assistant",
                "2026-10-02T10:02:00.000Z",
                [_bash("a6", "grep -n x docs/plans/p.html; cat crew/live/r1.json")],
            ),
        ],
    )

    # Session B: one call on the first day fits its own session-day, and a
    # plain Bash command with no class does not create one.
    _write(
        root / "two",
        "session-b",
        [
            _record(
                "assistant",
                "2026-10-01T11:00:00.000Z",
                [_call("b1", "mcp__reckon__crew", view="obligations")],
            ),
            _record("user", "2026-10-01T11:00:01.000Z", [_result("b1", {"ok": True})]),
            _record(
                "assistant", "2026-10-01T11:05:00.000Z", [_bash("b2", "git status")]
            ),
        ],
    )

    # Session C: the call precedes the window and its result lands inside it,
    # so the pair's view is still known.
    _write(
        root / "three",
        "session-c",
        [
            _record(
                "assistant",
                "2026-09-30T23:59:59.000Z",
                [_call("c1", "mcp__reckon__read_plan", view="raw")],
            ),
            _record("user", "2026-10-01T00:00:01.000Z", [_result("c1", {"ok": True})]),
        ],
    )
    return root


def _census(root: Path) -> dict:
    return mcp_census._transcripts(
        root,
        mcp_census._stamp(WINDOW_START),
        mcp_census._stamp(WINDOW_END),
    )


def test_calls_are_counted_by_tool_and_view(transcript_root):
    report = _census(transcript_root)
    rows = {(row["tool"], row["view"]): row for row in report["mcp"]["by_tool_view"]}

    assert rows[("read_plan", "summary")]["calls"] == 1
    assert rows[("roadmap", "detail")]["calls"] == 1
    assert rows[("crew", "obligations")]["calls"] == 1
    assert report["mcp"]["calls"] == 3
    # The other server's call, the sidechain call and the call before the
    # window are all absent as calls.
    assert not any(tool == "ask_progress" for tool, _view in rows)
    assert ("crew", "live") not in rows


def test_outcomes_are_counted_and_roadmap_not_ok_is_reported(transcript_root):
    report = _census(transcript_root)
    outcomes = {row["outcome"]: row["count"] for row in report["mcp"]["outcomes"]}

    assert outcomes == {"ok": 3, "response_over_budget": 1}
    assert report["roadmap"] == {
        "results": 1,
        "not_ok": 1,
        "not_ok_fraction": 1.0,
    }
    rows = {(row["tool"], row["view"]): row for row in report["mcp"]["by_tool_view"]}
    assert rows[("roadmap", "detail")]["not_ok"] == 1


def test_a_result_pairs_with_a_call_before_the_window(transcript_root):
    report = _census(transcript_root)
    rows = {(row["tool"], row["view"]): row for row in report["mcp"]["by_tool_view"]}
    # The call is outside the window, so it is not a call; its result still
    # lands under the view the call named.
    assert rows[("read_plan", "raw")]["calls"] == 0
    assert rows[("read_plan", "raw")]["results"] == 1


def test_every_fallback_class_is_counted_once_per_match(transcript_root):
    report = _census(transcript_root)
    counts = {row["class"]: row["count"] for row in report["fallbacks"]["classes"]}

    # ``a2`` matches plan HTML; ``a5`` matches both CLI classes; ``a6``
    # matches plan HTML and the pointer class.
    assert counts == {
        "read crew json/pointers": 1,
        "parse plan html": 2,
        "cli roadmap/status": 1,
        "cli crew read": 1,
    }
    assert report["fallbacks"]["total"] == 5


def test_session_days_are_pairs_of_session_and_day(transcript_root):
    report = _census(transcript_root)
    assert report["sessions"] == 2
    assert report["session_days"] == 3


def test_the_rate_divides_by_session_days(transcript_root):
    report = _census(transcript_root)
    classes = {row["class"]: row for row in report["fallbacks"]["classes"]}

    assert classes["parse plan html"]["per_session_day"] == round(2 / 3, 2)
    assert classes["read crew json/pointers"]["per_session_day"] == round(1 / 3, 2)
    assert report["fallbacks"]["pointer_and_plan_html"] == {
        "count": 3,
        "per_session_day": 1.0,
    }


def test_an_empty_window_reports_no_rate(transcript_root):
    report = mcp_census._transcripts(
        transcript_root,
        mcp_census._stamp("2026-11-01T00:00:00Z"),
        mcp_census._stamp("2026-11-02T00:00:00Z"),
    )
    assert report["session_days"] == 0
    assert report["fallbacks"]["classes"][0]["per_session_day"] is None


def test_a_session_day_missing_one_side_is_listed(tmp_path):
    root = tmp_path / "projects"
    # A session-day that carries a call and no Bash command, and another that
    # enters the divisor through a fallback command alone and so carries no
    # reckon call.
    _write(
        root / "one",
        "calls-only",
        [
            _record(
                "assistant",
                "2026-10-01T09:00:00.000Z",
                [_call("d1", "mcp__reckon__read_plan", view="summary")],
            ),
            _record("user", "2026-10-01T09:00:01.000Z", [_result("d1", {"ok": True})]),
        ],
    )
    _write(
        root / "one",
        "fallback-only",
        [
            _record(
                "assistant",
                "2026-10-01T10:00:00.000Z",
                [_bash("d2", "reckon crew live")],
            ),
        ],
    )

    report = mcp_census._transcripts(
        root,
        mcp_census._stamp(WINDOW_START),
        mcp_census._stamp(WINDOW_END),
    )

    assert report["session_days"] == 2
    assert report["controls"]["session_days_without_bash"] == [
        {"session": "calls-only", "day": "2026-10-01"}
    ]
    assert report["controls"]["session_days_without_mcp_call"] == [
        {"session": "fallback-only", "day": "2026-10-01"}
    ]


def test_the_walk_goes_through_the_shared_reader(transcript_root, monkeypatch):
    seen = []
    real = mcp_census.transcript_tool_blocks

    def recorder(path, **options):
        seen.append(options)
        return real(path, **options)

    monkeypatch.setattr(mcp_census, "transcript_tool_blocks", recorder)
    report = _census(transcript_root)

    assert seen, "the census walked the transcripts itself instead of the shared reader"
    assert all(options.get("whole_file") for options in seen)
    assert report["mcp"]["calls"] == 3


def test_census_reports_the_transcript_block(transcript_root, tmp_path):
    report = mcp_census.census(
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        log_root=tmp_path / "logs",
        transcript_root=transcript_root,
        temp_root=tmp_path,
    )
    block = report.get("transcripts") or {}

    assert block.get("session_days") == 3
    assert block["mcp"]["calls"] == 3
    assert block["fallbacks"]["total"] == 5


def test_the_doctor_print_reports_the_transcript_block(transcript_root, capsys):
    _echo_mcp_census(
        {"servers": {}, "storage_slow": {}, "transcripts": _census(transcript_root)}
    )
    out = capsys.readouterr().out

    assert "transcripts: 2 sessions, 3 coordinator session-days" in out
    assert "3 reckon MCP calls" in out
    assert "parse plan html  2  0.67 per session-day" in out
    assert "roadmap: 1 not ok of 1 results" in out
