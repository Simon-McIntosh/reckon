"""A closure synthesis keeps every anchor the landed record already holds.

A landed record written before appended sections carried a mark, or one whose
appended section the synthesis now renders, may hold headings an operator wrote
and a plan links to. The synthesis takes the old section's place; the checks
below hold that the headings nested inside it survive with their paragraphs,
that a link into one still resolves, and that an append cannot claim a
preserved id a second time. A record with no hand-written content is unchanged.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from reckon import _plan_html, evidence, ledger
from reckon import mcp as mcp_module
from reckon.mcp_edit_plan import _edit_plan_tool

PROJECT = "sample"
PLAN = "demo-plan"
TITLE = "Demo plan"

CAPABILITY = {
    "version": "1.0",
    "class": "general",
    "requirements": {"reasoning": "standard", "verification": "strict", "risk": "low"},
}

HEADINGS = ("s1", "s2", "s3")

#: The paragraphs the hand-written record carries beneath its nested anchors.
S2_TEXT = "The fence refused the launch before the worker started."
S3_TEXT = "The hand note keeps its paragraph."

#: The record this fixture synthesizes with no hand-written content in it,
#: captured from the code before the anchor carry existed. A record that holds
#: nothing for the carry to preserve must compose exactly this document.
_GOLDEN = (
    Path(__file__).parent
    / "fixtures"
    / "evidence_record_without_hand_written_content.html"
)


def _authored(comments: dict) -> str:
    links = (
        f'<p><a href="docs/evidence/archive/{PLAN}-landed.html#s2-launch-refused">'
        "launch</a> and "
        f'<a href="docs/evidence/archive/{PLAN}-landed.html#s3-hand-note">note</a>.</p>'
    )
    body = "".join(
        f'<h2 id="{section_id}">§{index} — {section_id} delivery</h2>'
        f"<p>{section_id} prose.</p>"
        for index, section_id in enumerate(HEADINGS, start=1)
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="docs-project" content="{PROJECT}">'
        '<meta name="reckon-type" content="plan">'
        f"<title>{TITLE}</title></head><body>"
        '<main class="plan-doc">'
        f"{body}{links}"
        "</main></body></html>"
    )


def _state(comments: dict) -> dict:
    declarations = dict.fromkeys(HEADINGS, "done")
    return {
        "project": PROJECT,
        "type": "plan",
        "slug": PLAN,
        "title": TITLE,
        "status": "active",
        "modified": "2026-12-17",
        "version": 0,
        "section_declarations": declarations,
        "sections": [
            {
                "id": section_id,
                "effort_hours": 1.0,
                "capability": deepcopy(CAPABILITY),
                "attempts": 0,
                "status": declarations[section_id],
                "links": [],
            }
            for section_id in HEADINGS
        ],
        "followups": [],
        "comments": dict(comments),
    }


def _comments() -> dict:
    return {
        "s2": [
            {
                "id": "comment-s2",
                "who": "worker-a",
                "when": "2026-12-17T10:00:00Z",
                "body": f'<p>§2 landed. <a href="docs/evidence/archive/{PLAN}-landed.html'
                '#s2-launch-refused">launch</a></p>',
            }
        ],
        "s3": [
            {
                "id": "comment-s3",
                "who": "worker-a",
                "when": "2026-12-17T11:00:00Z",
                "body": f'<p>§3 landed. <a href="docs/evidence/archive/{PLAN}-landed.html'
                '#s3-hand-note">note</a></p>',
            }
        ],
    }


def _plan_file(root: Path) -> Path:
    return root / "docs" / "plans" / f"{PLAN}.html"


def _write_plan(root: Path, comments: dict | None = None) -> Path:
    comments = _comments() if comments is None else comments
    path = _plan_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        _plan_html.write_state(_authored(comments), _state(comments)),
        encoding="utf-8",
    )
    return path


def _record_path(root: Path) -> Path:
    return root / "docs" / "evidence" / "archive" / f"{PLAN}-landed.html"


@pytest.fixture()
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("RECKON_HOME", str(tmp_path / "config"))
    root = tmp_path / "repo"
    _write_plan(root)
    ledger.write(PROJECT, {"members": [], "runs": [], "holds": []}, 0, root=root)
    mounts = tmp_path / "mounts.json"
    mounts.write_text(json.dumps({PROJECT: str(root / "docs")}), encoding="utf-8")
    monkeypatch.setenv("RECKON_MOUNTS_PATH", str(mounts))
    return root


def _synthesize(root: Path):
    return evidence.synthesize_landed_record(
        root / "docs", PROJECT, PLAN, require_runs=False
    )


def _insert_before_main(text: str, markup: str) -> str:
    boundary = text.index("</main>")
    return text[:boundary] + markup + "\n" + text[boundary:]


def _hand_written_record(root: Path) -> Path:
    """A synthesized record carrying the two hand-written sections."""
    result = _synthesize(root)
    path = result.path
    markup = (
        '<section id="s2">\n'
        "  <h2>§2 — written by hand</h2>\n"
        '  <h3 id="s2-launch-refused">The launch, measured</h3>\n'
        f"  <p>{S2_TEXT}</p>\n"
        "</section>\n"
        '<section id="s3" data-evidence-origin="append">\n'
        "  <h2>§3 — an append written by hand</h2>\n"
        '  <h3 id="s3-hand-note">A note written by hand</h3>\n'
        f"  <p>{S3_TEXT}</p>\n"
        "</section>\n"
    )
    path.write_text(
        _insert_before_main(path.read_text(encoding="utf-8"), markup),
        encoding="utf-8",
    )
    return path


def _close(root: Path) -> dict:
    from reckon import _store

    _data, version = _store.read_plan(PROJECT, PLAN, str(root))
    return _edit_plan_tool(
        PROJECT,
        PLAN,
        expected_version=version,
        ops=[
            {
                "op": "close",
                "status": "shipped",
                "outcome": "every section landed — no followup",
                "by": "reckon-build",
            }
        ],
        checkout_path=str(root),
    )


def _append(root: Path, anchor: str, body: str) -> dict:
    path = _plan_file(root)
    state = _plan_html.read_state(path.read_text(encoding="utf-8"))
    return mcp_module._edit_plan_tool(
        PROJECT,
        PLAN,
        expected_version=state["version"],
        checkout_path=str(root),
        doc_type="plan",
        mode="state",
        ops=[
            {
                "op": "append_evidence",
                "plan": PLAN,
                "anchor": anchor,
                "title": f"{anchor} evidence",
                "body": body,
            }
        ],
    )


def _soup(root: Path) -> BeautifulSoup:
    return BeautifulSoup(_record_path(root).read_text(encoding="utf-8"), "html.parser")


def _heading(soup: BeautifulSoup, element_id: str):
    return soup.find(id=element_id)


def test_a_close_keeps_an_unmarked_sections_nested_anchor_and_its_text(
    checkout: Path,
) -> None:
    _hand_written_record(checkout)

    result = _close(checkout)

    assert result.get("ok") is True, result
    soup = _soup(checkout)
    heading = _heading(soup, "s2-launch-refused")
    assert heading is not None, "the replaced section's nested anchor is gone"
    assert S2_TEXT in soup.get_text()
    section = soup.find("section", id="s2")
    assert section is not None and section.find(id="s2-launch-refused") is not None


def test_a_close_keeps_a_dropped_appends_nested_anchor_and_its_text(
    checkout: Path,
) -> None:
    _hand_written_record(checkout)

    result = _close(checkout)

    assert result.get("ok") is True, result
    soup = _soup(checkout)
    heading = _heading(soup, "s3-hand-note")
    assert heading is not None, "the dropped section's nested anchor is gone"
    assert S3_TEXT in soup.get_text()
    section = soup.find("section", id="s3")
    assert section is not None and section.find(id="s3-hand-note") is not None


def test_every_anchor_the_plan_links_to_resolves_in_the_closed_record(
    checkout: Path,
) -> None:
    _hand_written_record(checkout)
    assert _close(checkout).get("ok") is True

    plan_html = _plan_file(checkout).read_text(encoding="utf-8")
    anchors = sorted(
        {
            match.group(1)
            for match in re.finditer(
                rf"{re.escape(PLAN)}-landed\.html#([\w.-]+)", plan_html
            )
        }
    )
    assert "s2-launch-refused" in anchors and "s3-hand-note" in anchors, anchors
    soup = _soup(checkout)
    for anchor in anchors:
        assert soup.find(id=anchor) is not None, f"#{anchor} does not resolve"


def test_an_append_cannot_reclaim_a_preserved_anchor(checkout: Path) -> None:
    _hand_written_record(checkout)
    assert _close(checkout).get("ok") is True

    refused = _append(checkout, "s2-launch-refused", "<p>Should never land.</p>")

    assert refused.get("ok") is False, refused
    soup = _soup(checkout)
    assert len(soup.find_all(id="s2-launch-refused")) == 1
    assert "Should never land." not in soup.get_text()


def test_a_record_with_no_hand_written_content_matches_the_base_document(
    checkout: Path,
) -> None:
    text = _synthesize(checkout).path.read_text(encoding="utf-8")

    assert text == _GOLDEN.read_text(encoding="utf-8")


def test_a_preserved_block_never_carries_a_rendered_id() -> None:
    blocks = evidence._preserved_anchor_blocks(
        '<section id="s2"><h3 id="s2-hw">Hand</h3><p>t</p>'
        '<h3 id="s2-run">Run</h3></section>',
        {"s2", "s2-run"},
    )
    markup = "".join(blocks)

    assert 'id="s2-run"' not in markup
    assert "Hand" in markup and "t" in markup


def test_a_close_writes_every_id_exactly_once(checkout: Path) -> None:
    comments = _comments()
    comments["s2-run"] = [
        {
            "id": "comment-s2-run",
            "who": "worker-a",
            "when": "2026-12-17T12:00:00Z",
            "body": "<p>The run landed.</p>",
        }
    ]
    _write_plan(checkout, comments)
    path = _synthesize(checkout).path
    path.write_text(
        _insert_before_main(
            path.read_text(encoding="utf-8"),
            '<section id="s2">\n'
            "  <h2>§2 — written by hand</h2>\n"
            '  <h3 id="s2-hw">Hand</h3>\n'
            "  <p>a hand-written paragraph</p>\n"
            '  <h3 id="s2-run">Run</h3>\n'
            "  <p>a generated paragraph</p>\n"
            "</section>\n",
        ),
        encoding="utf-8",
    )

    assert _close(checkout).get("ok") is True

    soup = _soup(checkout)
    ids = [element["id"] for element in soup.find_all(id=True)]
    assert sorted({element for element in ids if ids.count(element) > 1}) == []
    assert len(soup.find_all(id="s2-run")) == 1
    assert soup.find(id="s2-hw") is not None


def test_control_base_handling_loses_the_nested_anchor(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declared mutation: dropping a replaced section loses its anchor."""
    _hand_written_record(checkout)

    monkeypatch.setattr(
        evidence, "_preserved_anchor_blocks", lambda *_a, **_k: [], raising=False
    )
    result = _close(checkout)

    assert result.get("ok") is True, result
    soup = _soup(checkout)
    assert soup.find(id="s2-launch-refused") is None
    assert S2_TEXT not in soup.get_text()
