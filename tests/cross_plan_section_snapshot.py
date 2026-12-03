"""Build the snapshot a cross-plan section measure is taken against.

The measure asks whether a roadmap read answers what blocks a section, and the
only way that question has a deterministic answer is a project whose shape is
known in advance: the critical path crosses plans through a declared section
wait, and the plan that does the waiting carries an open followup whose prompt
names both the section that declares the edge and the section it waits on.

``build_snapshot`` writes that project into ``root`` in the store's own layout,
together with a ``mounts.json`` and a state directory, so a read can be driven
against it without touching a mounted project. ``build_without_edge`` writes the
same project with the one cross-plan edge removed, which is the copy the
removed-edge control reads: the critical path must move and ``undeclared-wait``
must be raised for the followup that still names the removed edge.

Nothing here asserts; the caller reads the answer and compares it.
"""

from __future__ import annotations

import html
import json
import shutil
from pathlib import Path

PROJECT = "snapshot-project"

# The upstream section, the section that waits on it, and the section that
# waits on that one. The hours are chosen so the summed chain is distinct from
# any single plan, and so dropping the middle edge leaves a shorter chain.
UPSTREAM = "upstream-plan"
WAITING = "waiting-plan"
DOWNSTREAM = "downstream-plan"

UPSTREAM_SECTION = "s2"
WAITING_SECTION = "s3"
DOWNSTREAM_SECTION = "s1"

UPSTREAM_HOURS = 3.0
WAITING_HOURS = 5.0
DOWNSTREAM_HOURS = 2.0
CHAIN_HOURS = UPSTREAM_HOURS + WAITING_HOURS + DOWNSTREAM_HOURS

# The one cross-plan edge the control removes.
EDGE_TARGET = f"{UPSTREAM}#{UPSTREAM_SECTION}"
EDGE_SOURCE = f"{WAITING}#{WAITING_SECTION}"

# The open followup on the waiting plan. Its prompt is a build invocation for
# the waiting section, and the same prompt text names the edge's target, which
# is the shape `undeclared-wait` attributes a mention by.
FOLLOWUP_ID = "f-consumes-upstream"
FOLLOWUP_PROMPT = (
    f"/reckon-build {WAITING} §{WAITING_SECTION[1:]} consuming {EDGE_TARGET}"
)


def _meta(name: str, value: str) -> str:
    return f'<meta name="{name}" content="{html.escape(value, quote=True)}">'


def _plan_html(
    slug: str,
    *,
    sections: dict[str, float],
    section_depends_on: dict[str, list[str]] | None = None,
    followups: tuple[tuple[str, str], ...] = (),
) -> str:
    declarations = json.dumps(
        dict.fromkeys(sections, "implementable"), separators=(",", ":")
    )
    head = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        _meta("docs-project", PROJECT),
        '<meta name="reckon-type" content="plan">',
        _meta("plan-slug", slug),
        _meta("plan-title", slug),
        '<meta name="plan-status" content="active">',
        _meta("plan-section-declarations", declarations),
    ]
    if section_depends_on:
        head.append(
            _meta(
                "plan-section-depends-on",
                json.dumps(section_depends_on, separators=(",", ":")),
            )
        )
    head.append(f"<title>{slug}</title></head>")
    body = ['<body><main class="plan-doc">']
    for name, hours in sorted(sections.items()):
        body.append(
            f'<h2 id="{name}">Section</h2>'
            '<section data-reckon="section"'
            f' data-id="{name}"'
            f' data-effort-hours="{hours}"'
            ' data-capability-version="1.0" data-capability-class="general"'
            ' data-capability-reasoning="standard"'
            ' data-capability-verification="standard"'
            ' data-capability-risk="low"'
            ' data-status="implementable" data-links=""></section>'
        )
    if followups:
        articles = "".join(
            f'<article class="r-fu" data-id="{fid}" data-status="open"'
            ' data-written-by="snapshot-builder" data-written-at="2026-12-03">'
            f'<h4 class="r-fu-title">{fid}</h4>'
            f'<div class="r-fu-body"><p>{fid}</p></div>'
            f'<pre class="r-fu-prompt">{html.escape(prompt)}</pre>'
            "</article>"
            for fid, prompt in followups
        )
        body.append(
            '<section data-reckon="followups" id="followups" class="r-followups">'
            f"<h2>§ Followups</h2>{articles}</section>"
        )
    body.append("</main></body></html>")
    return "".join(head) + "".join(body)


def build_snapshot(root: Path, *, with_edge: bool = True) -> Path:
    """Write the snapshot project under ``root`` and return its docs path.

    ``root`` is created if absent. ``with_edge`` controls whether the waiting
    plan declares its cross-plan section wait; the false form is the copy the
    removed-edge control reads.
    """

    docs = root / "docs"
    plans = docs / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(parents=True, exist_ok=True)

    (plans / f"{UPSTREAM}.html").write_text(
        _plan_html(UPSTREAM, sections={UPSTREAM_SECTION: UPSTREAM_HOURS}),
        encoding="utf-8",
    )
    waiting_wiring = {WAITING_SECTION: [EDGE_TARGET]} if with_edge else None
    (plans / f"{WAITING}.html").write_text(
        _plan_html(
            WAITING,
            sections={WAITING_SECTION: WAITING_HOURS},
            section_depends_on=waiting_wiring,
            followups=((FOLLOWUP_ID, FOLLOWUP_PROMPT),),
        ),
        encoding="utf-8",
    )
    (plans / f"{DOWNSTREAM}.html").write_text(
        _plan_html(
            DOWNSTREAM,
            sections={DOWNSTREAM_SECTION: DOWNSTREAM_HOURS},
            section_depends_on={DOWNSTREAM_SECTION: [EDGE_SOURCE]},
        ),
        encoding="utf-8",
    )

    (root / "mounts.json").write_text(
        json.dumps({PROJECT: str(docs)}), encoding="utf-8"
    )
    _init_repository(root)
    return docs


def _init_repository(root: Path) -> None:
    """Make the snapshot look like a mount, whose reads ask git for plan dates."""

    import os
    import subprocess

    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "snapshot builder",
            "GIT_AUTHOR_EMAIL": "snapshot@example.invalid",
            "GIT_COMMITTER_NAME": "snapshot builder",
            "GIT_COMMITTER_EMAIL": "snapshot@example.invalid",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
    )
    for args in (
        ("init", "--quiet"),
        ("add", "--", "docs", "mounts.json"),
        ("commit", "--quiet", "-m", "snapshot"),
    ):
        subprocess.run(
            ["git", "-C", str(root), *args], env=env, check=False, capture_output=True
        )


def build_without_edge(source_root: Path, target_root: Path) -> Path:
    """Copy a built snapshot to ``target_root`` with the cross-plan edge removed.

    The copy is a full copy rather than an edit of the source, so both arms of
    the control can be read in one run without rebuilding the source.
    """

    if target_root.exists():
        shutil.rmtree(target_root)
    shutil.copytree(source_root, target_root, ignore=shutil.ignore_patterns(".git"))
    return build_snapshot(target_root, with_edge=False)


# The reader runs in its own process, because the base arm imports a different
# revision of ``reckon`` and two revisions cannot share one process.
_READER = """
import asyncio, inspect, json, sys
from pathlib import Path
import reckon.mcp as mcp_module
from reckon.mcp_deadlines import _deadline_tool

root, project, slug, section = (Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4])

_SCOPED = "request_scope" in inspect.signature(_deadline_tool).parameters

def served(body, *, kind, path_hint=None, response_budget=False):
    extra = {"request_scope": True} if _SCOPED else {}
    return _deadline_tool(
        body,
        kind=kind,
        path_hint=path_hint,
        response_budget=response_budget,
        **extra,
    )

if hasattr(mcp_module, "_roadmap_deadline_tool"):
    roadmap = mcp_module._roadmap_deadline_tool()
else:
    roadmap = served(mcp_module._roadmap_tool, kind="read", response_budget=True)
brief = roadmap
why = served(
    mcp_module._read_plan_tool,
    kind="read",
    path_hint=mcp_module._plan_path_hint,
    response_budget=True,
)
scopes = served(mcp_module._crew, kind=mcp_module._crew_call_kind, response_budget=True)


async def call(question, fn, **kwargs):
    try:
        return question, await fn(**kwargs), None
    except Exception as exc:  # noqa: BLE001 - the reader records every outcome
        return question, None, f"{type(exc).__name__}: {exc}"


async def main():
    answers = {}
    for question, answer, error in await asyncio.gather(
        call("critical", roadmap, project=project, view="raw"),
        call("brief", brief, project=project, view="brief"),
        call("why", why, project=project, slug=slug, section=section, view="why"),
        call("file", scopes, project=project, view="scopes", path="README.md"),
    ):
        answers[question] = {"answer": answer, "error": error}
    return answers


answers = asyncio.run(main())
result = (answers["critical"]["answer"] or {})
data = result.get("data") or result
critical = data.get("critical_path") or {}
rows = {row.get("slug"): row for row in data.get("pending_work") or []}
brief_answer = answers["brief"]["answer"] or {}
brief_text = brief_answer.get("text") or ""
critical_line = next(
    (line for line in brief_text.splitlines() if line.startswith("Critical path:")),
    "",
)
why_answer = answers["why"]["answer"] or {}
waits = why_answer.get("waits_on")
file_answer = answers["file"]["answer"] or {}
claims = file_answer.get("claims") or []
print("ANSWER=" + json.dumps({
    "module_file": str(Path(mcp_module.__file__).resolve()),
    "critical_path": {
        "plans": critical.get("plans"),
        "sections": critical.get("sections"),
        "worker_hours": critical.get("worker_hours"),
    },
    "unlocks": {slug: row.get("unlocks") for slug, row in rows.items()},
    "undeclared_wait": [
        {
            "waiting": (finding.get("extra") or {}).get("waiting"),
            "ref": (finding.get("extra") or {}).get("ref"),
        }
        for finding in data.get("wiring_findings") or []
        if finding.get("code") == "undeclared-wait"
    ],
    "four_questions": {
        "critical": {
            "outcome": answers["critical"]["error"] or "answered",
            "critical_path": {
                "plans": critical.get("plans"),
                "sections": critical.get("sections"),
                "worker_hours": critical.get("worker_hours"),
            },
        },
        "brief": {
            "outcome": answers["brief"]["error"] or "answered",
            "critical_line": critical_line,
            "characters": len(brief_text),
        },
        "why": {
            "outcome": answers["why"]["error"] or "answered",
            "ref": why_answer.get("ref"),
            "waits_on": len(waits) if isinstance(waits, list) else waits,
        },
        "file": {
            "outcome": answers["file"]["error"] or "answered",
            "claims": len(claims),
        },
    },
}, sort_keys=True))
"""


def _read_root(tree: Path, snapshot_root: Path, workdir: Path) -> dict:
    """Put the four questions to ``snapshot_root`` through ``tree``'s reckon."""

    import os
    import subprocess
    import sys

    reader = workdir / "snapshot_reader.py"
    reader.write_text(_READER, encoding="utf-8")
    home = workdir / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tree)
    env["RECKON_HOME"] = str(home)
    env["RECKON_MOUNTS_PATH"] = str(snapshot_root / "mounts.json")
    env["RECKON_STATE_ROOT"] = str(snapshot_root / "state")
    output = subprocess.run(
        [
            sys.executable,
            str(reader),
            str(snapshot_root),
            PROJECT,
            WAITING,
            WAITING_SECTION,
        ],
        env=env,
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    line = next(
        (row for row in output.stdout.splitlines() if row.startswith("ANSWER=")),
        None,
    )
    if line is None:
        raise RuntimeError("snapshot read produced no answer: " + output.stderr[-2000:])
    return json.loads(line.split("=", 1)[1])


def run_controls(head_tree: Path, base_tree: Path, workdir: Path) -> dict:
    """Run both controls and return their readings.

    ``head_tree`` and ``base_tree`` are checkout roots; ``base_tree`` is the
    revision before the section edges were lifted into the critical path.
    Returns the four readings the controls compare: the head and base critical
    paths on the snapshot, and the head critical path and wiring findings on the
    copy with the cross-plan edge removed.
    """

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    with_edge = workdir / "snapshot-with-edge"
    without_edge = workdir / "snapshot-without-edge"
    build_snapshot(with_edge)
    build_without_edge(with_edge, without_edge)
    return {
        "head_with_edge": _read_root(head_tree, with_edge, workdir),
        "base_with_edge": _read_root(base_tree, with_edge, workdir),
        "head_without_edge": _read_root(head_tree, without_edge, workdir),
    }


def _extract_revision(head: Path, revision: str, target: Path) -> Path:
    """Write the tree at ``revision`` to ``target`` and return it."""

    import io
    import subprocess
    import tarfile

    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(head), "archive", revision],
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:
        raise RuntimeError(
            "git archive failed for "
            + revision
            + ": "
            + archive.stderr.decode()[-2000:]
        )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
        bundle.extractall(target, filter="data")
    return target


def _revision_of(tree: Path) -> str:
    import subprocess

    head = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return head.stdout.strip() if head.returncode == 0 else "unknown"


if __name__ == "__main__":
    import sys

    argv = sys.argv[1:]
    head_root = Path.cwd()
    base_sha = "bab5944999df49e880a1de9758dc6441270f8c48"
    run_dir = Path(".snapshot-controls")
    index = 0
    while index < len(argv):
        name, value = argv[index], argv[index + 1] if index + 1 < len(argv) else ""
        if name == "--head":
            head_root = Path(value).resolve()
        elif name == "--base-sha":
            base_sha = value
        elif name == "--workdir":
            run_dir = Path(value).resolve()
        else:
            raise SystemExit(f"unknown argument {name}")
        index += 2
    base_root = _extract_revision(head_root, base_sha, run_dir / "base-tree")
    print(f"# revision: {_revision_of(head_root)}")
    print(f"# base revision: {base_sha}")
    print(f"# tree: {head_root}")
    print(f"# workdir: {run_dir}")
    print(
        "# command: "
        + sys.executable
        + " -m tests.cross_plan_section_snapshot "
        + " ".join(argv)
    )
    print(
        "CONTROLS="
        + json.dumps(
            run_controls(head_root, base_root, run_dir), indent=2, sort_keys=True
        )
    )
    print("EXIT=0")
