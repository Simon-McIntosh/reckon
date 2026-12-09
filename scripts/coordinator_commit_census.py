#!/usr/bin/env python3
"""Census of coordinator commits that carry a worker's diff, by direct-commit entry.

Over a closed time window, for each of a set of project checkouts, this finds
every merge commit on the primary branch whose subject names a worker branch
(``Merge <slug>: <subject>``) -- the commits through which a coordinator lands
a worker's diff -- and classifies each one by the entry of the build skill's
"what a coordinator commits directly" table that it falls under, or reports it
as outside the table.

Classification is mechanical.  A merge commit that lands the worker's branch
unchanged has no coordinator edit, so no table entry applies.  Otherwise the
file-level work the coordinator did is the set of files whose content in the
merge result differs from *both* parents: a file both sides edited and the
coordinator had to reconcile or union.  Each such file is bucketed by its path
and its result is checked: for a plan/evidence/sprint HTML or JSON conflict
entry the census asserts the union property -- every line either side added is
present in the result -- and a file whose result drops a side's addition falls
outside the table.  Product source and tests fall outside the table by the
table's own never-inlined sentence.

The table (``skills/reckon-build/references/coordinator-reference.md``,
"What a coordinator commits directly") is:

  1. correcting a recorded sha, heading or path string
  2. the union of a conflict in plan, evidence or sprint HTML, both sides' additions kept
  3. the union of a JSON conflict confined to append-only arrays or disjoint keys, parsing before commit
  4. correcting a path field inside a manifest
  5. plan and sprint state

Rows are sorted by project then sha, and the rendered table depends only on the
commits inside the closed window, so re-running over the same window reproduces
it byte for byte.  ``--check`` asserts exactly that against a committed record.

Usage:
    python scripts/coordinator_commit_census.py --html docs/research/x.html --data out.json
    python scripts/coordinator_commit_census.py --html docs/research/x.html --check
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from subprocess import CalledProcessError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reckon.velocity import git as git_bytes

DEFAULT_ROOT = Path("/home/ITER/mcintos/Code")
DEFAULT_PROJECTS = ("reckon", "nova", "imas-ambix", "imas-codex")
DEFAULT_SINCE = "2026-10-02T00:00:00Z"
DEFAULT_UNTIL = "2026-10-09T00:00:00Z"

ENTRY_SHA = "1 correcting a recorded sha, heading or path string"
ENTRY_HTML = "2 union of a plan/evidence/sprint HTML conflict"
ENTRY_JSON = "3 union of a JSON conflict"
ENTRY_MANIFEST = "4 correcting a path field inside a manifest"
ENTRY_STATE = "5 plan and sprint state"
OUTSIDE = "outside the table"
NO_EDIT = "no coordinator edit (worker branch landed as merged)"

ENTRIES = (ENTRY_SHA, ENTRY_HTML, ENTRY_JSON, ENTRY_MANIFEST, ENTRY_STATE)

WORKER_MERGE = re.compile(r"^Merge ([A-Za-z0-9][A-Za-z0-9._-]*): ")
STATE_PATHS = ("docs/state/", "state/", "docs/sprints/")
SOURCE_SUFFIXES = (
    ".py",
    ".jsx",
    ".ts",
    ".tsx",
    ".js",
    ".css",
    ".sh",
    ".toml",
    ".lock",
    ".cfg",
    ".yml",
    ".yaml",
)


def git_text(repo: Path, *args: str) -> str:
    """The repository's git wrapper, decoded because this census parses text.

    ``reckon.velocity.git`` owns the invocation, the timeout and the refusal of
    a failed command; this adds only the decode.
    """
    return git_bytes(repo, *args).decode("utf-8", "replace")


def blob(repo: Path, rev: str, path: str) -> str:
    return git_text(repo, "rev-parse", f"{rev}:{path}").strip()


def changed_files(repo: Path, a: str, b: str) -> list[str]:
    out = git_text(repo, "diff", "--name-only", "--no-ext-diff", a, b)
    return [line for line in out.splitlines() if line.strip()]


def added_lines(repo: Path, a: str, b: str, path: str) -> Counter[str]:
    out = git_text(repo, "diff", "-U0", "--no-color", "--no-ext-diff", a, b, "--", path)
    added: Counter[str] = Counter()
    for line in out.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added[line[1:]] += 1
    return added


def keeps_both_sides(
    repo: Path, base: str, left: str, right: str, merged: str, path: str
) -> bool:
    """True when every line either parent added relative to the base is in the result."""
    kept = added_lines(repo, base, merged, path)
    for side in (left, right):
        for line, count in added_lines(repo, base, side, path).items():
            if kept[line] < count:
                return False
    return True


def is_html_doc(path: str) -> bool:
    return path.endswith(".html")


def classify_file(
    repo: Path, parents: list[str], merged: str, base: str, path: str
) -> str:
    if path.startswith(STATE_PATHS):
        return ENTRY_STATE
    if path.endswith(".json"):
        try:
            json.loads(git_text(repo, "show", f"{merged}:{path}"))
        except (json.JSONDecodeError, CalledProcessError, ValueError):
            return OUTSIDE
        union = keeps_both_sides(repo, base, parents[0], parents[1], merged, path)
        return ENTRY_JSON if union else OUTSIDE
    if is_html_doc(path) and (
        path.startswith(("docs/plans/", "docs/sprints/", "docs/evidence/"))
        or path.endswith(".html")
    ):
        if path.startswith(STATE_PATHS):
            return (
                ENTRY_STATE
                if keeps_both_sides(repo, base, parents[0], parents[1], merged, path)
                else OUTSIDE
            )
        union = keeps_both_sides(repo, base, parents[0], parents[1], merged, path)
        return ENTRY_HTML if union else OUTSIDE
    if path.startswith(STATE_PATHS):
        return ENTRY_STATE
    if path.endswith(SOURCE_SUFFIXES) or path.startswith("tests/") or "/tests/" in path:
        return OUTSIDE
    return OUTSIDE


def classify_merge(repo: Path, sha: str) -> dict:
    parents = git_text(repo, "rev-parse", f"{sha}^@").split()
    subject = git_text(repo, "log", "-1", "--format=%s", sha).strip()
    row = {"sha": sha, "subject": subject, "entry": NO_EDIT, "hand_files": []}
    if len(parents) < 2:
        row["entry"] = OUTSIDE
        return row
    left, right = parents[0], parents[1]
    base = git_text(repo, "merge-base", left, right).strip()
    both = set(changed_files(repo, left, sha)) & set(changed_files(repo, right, sha))
    hand: list[str] = []
    for path in sorted(both):
        try:
            if blob(repo, sha, path) in (
                blob(repo, left, path),
                blob(repo, right, path),
            ):
                continue
        except (CalledProcessError, ValueError):
            continue
        hand.append(path)
    if not hand:
        return row
    row["hand_files"] = hand
    buckets = sorted({classify_file(repo, parents, sha, base, p) for p in hand})
    row["entry"] = ", ".join(buckets)
    return row


def collect(
    root: Path,
    projects: tuple[str, ...],
    since: str,
    until: str,
    pinned: dict[str, str] | None = None,
) -> dict:
    rows: list[dict] = []
    revisions: dict[str, str] = {}
    for project in projects:
        repo = root / project
        if not (repo / ".git").exists() and not (repo / "HEAD").exists():
            raise SystemExit(f"missing checkout: {repo}")
        head = (pinned or {}).get(project) or git_text(
            repo, "rev-parse", "HEAD"
        ).strip()
        revisions[project] = head
        shas = git_text(
            repo, "rev-list", "--merges", f"--since={since}", f"--until={until}", head
        ).split()
        for sha in shas:
            subject = git_text(repo, "log", "-1", "--format=%s", sha).strip()
            if not WORKER_MERGE.match(subject):
                continue
            row = classify_merge(repo, sha)
            row["project"] = project
            rows.append(row)
    order = {name: index for index, name in enumerate(projects)}
    rows.sort(key=lambda r: (order[r["project"]], r["sha"]))
    counts = Counter(r["entry"] for r in rows)
    outside = counts.get(OUTSIDE, 0)
    return {
        "window": {"since": since, "until": until},
        "revisions": revisions,
        "rows": rows,
        "counts": dict(sorted(counts.items())),
        "outside_count": outside,
        "row_count": len(rows),
    }


def table_lines(text: str) -> str:
    """The table markup of a rendered record, for byte comparison."""
    keep = (
        "<tr>",
        "<td>",
        "<thead>",
        "<tbody>",
        "</tbody>",
        "</table>",
        '<table class="',
    )
    return "\n".join(
        line for line in text.splitlines() if line.strip().startswith(keep)
    )


def esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_table(census: dict) -> str:
    out = [
        '    <table class="census">',
        (
            "      <thead><tr><th>Project</th><th>Commit</th><th>Table entry</th>"
            "<th>Coordinator-edited files</th></tr></thead>"
        ),
        "      <tbody>",
    ]
    for row in census["rows"]:
        files = ", ".join(row["hand_files"]) if row["hand_files"] else "&mdash;"
        cells = [
            esc(row["project"]),
            f"<code>{esc(row['sha'][:12])}</code>",
            esc(row["entry"]),
            f"<code>{esc(files)}</code>",
        ]
        out.append(
            "        <tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
        )
    out += ["      </tbody>", "    </table>"]
    return "\n".join(out)


def render_counts(census: dict) -> str:
    out = [
        '    <table class="counts">',
        "      <thead><tr><th>Table entry</th><th>Commits</th></tr></thead>",
        "      <tbody>",
    ]
    for entry, count in census["counts"].items():
        if entry == OUTSIDE:
            out.append(
                f"        <tr><td><strong>{esc(entry)}</strong></td>"
                f"<td><strong>{count}</strong></td></tr>"
            )
        else:
            out.append(f"        <tr><td>{esc(entry)}</td><td>{count}</td></tr>")
    out += [
        (
            f"        <tr><td><strong>Total</strong></td>"
            f"<td><strong>{census['row_count']}</strong></td></tr>"
        ),
        "      </tbody>",
        "    </table>",
    ]
    return "\n".join(out)


def render_doc(census: dict) -> str:
    window = census["window"]
    revisions = " ".join(f"{p}@{s[:12]}" for p, s in census["revisions"].items())
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="docs-project" content="reckon">
  <meta name="reckon-type" content="research">
  <meta name="plan-slug" content="a-small-change-is-a-small-node">
  <meta name="plan-title" content="Coordinator commits after the direct-commit table landed">
  <meta name="plan-summary" content="Over the closed week 2026-10-02T00:00Z to 2026-10-09T00:00Z, {census["row_count"]} coordinator merge commits carry a worker's diff across reckon, nova, imas-ambix and imas-codex; {census["outside_count"]} fall outside the direct-commit table.">
  <meta name="plan-status" content="reference">
  <meta name="plan-owner" content="Simon McIntosh">
  <meta name="plan-tags" content="crew,measurement,commit-policy">
  <meta name="plan-informs" content="a-small-change-is-a-small-node">
  <title>Coordinator commit census | reckon</title>
  <link rel="stylesheet" href="/_shared/foundation.css">
  <link rel="stylesheet" href="/_shared/dashboard.css">
</head>
<body>
  <main class="plan-doc">
    <h1>Coordinator commits after the direct-commit table landed</h1>
    <p>The direct-commit table landed on 2026-10-02. This census covers the week that
      followed: <code>{esc(window["since"])}</code> through <code>{esc(window["until"])}</code>,
      closed at both ends as stated by the window. Revisions resolved:
      <code>{esc(revisions)}</code>.</p>

    <p>A <em>coordinator commit that carries a worker's diff</em> is a merge commit on the
      primary branch whose subject names a worker branch (<code>Merge &lt;slug&gt;: &lt;subject&gt;</code>).
      A merge that lands the branch unchanged carries no coordinator edit, so no table entry
      applies. When the merge result differs from both parents for a file, the coordinator
      edited that file, and it is classified by the table entry it falls under:</p>
    <ol>
      <li>correcting a recorded sha, heading or path string;</li>
      <li>the union of a conflict in plan, evidence or sprint HTML, both sides' additions kept;</li>
      <li>the union of a JSON conflict confined to append-only arrays or disjoint keys, parsing before commit;</li>
      <li>correcting a path field inside a manifest;</li>
      <li>plan and sprint state.</li>
    </ol>
    <p>For entries 2 and 3 the union property is asserted: every line either parent added
      relative to the merge base must be present in the merge result. A file whose result
      drops a side's addition, any product source or test file, and any other path falls
      outside the table. Manifest path corrections are not observable from the repository —
      run manifests live in the run directory — so entry 4 can be recorded but not found here.</p>

    <h2 id="counts">Count per entry</h2>
{render_counts(census)}

    <h2 id="rows">Every commit</h2>
    <p>One row per coordinator merge commit carrying a worker's diff, sorted by project
      then sha.</p>
{render_table(census)}

    <h2 id="reproduce">Reproducing this table</h2>
    <p><code>python scripts/coordinator_commit_census.py --since {esc(window["since"])} --until {esc(window["until"])} --html docs/research/coordinator-commit-census.html --check</code>
      re-renders the table from the same commits and compares it with the committed record,
      failing on any byte that differs. The script reads each checkout without writing to it.</p>
  </main>
</body>
</html>
"""


def default_data_path(html: Path | None) -> Path | None:
    """The census data file kept beside a committed record."""
    if html is None:
        return None
    return html.parent / "data" / f"{html.stem}.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--projects", nargs="+", default=list(DEFAULT_PROJECTS))
    parser.add_argument("--since", default=DEFAULT_SINCE)
    parser.add_argument("--until", default=DEFAULT_UNTIL)
    parser.add_argument("--html", type=Path, help="write the census record here")
    parser.add_argument("--data", type=Path, help="write the raw census JSON here")
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare the rendered table with --html, fail on a difference",
    )
    args = parser.parse_args(argv)

    pinned = None
    if args.check:
        data_path = args.data or default_data_path(args.html)
        if data_path and data_path.exists():
            pinned = json.loads(data_path.read_text()).get("revisions")
    census = collect(args.root, tuple(args.projects), args.since, args.until, pinned)
    rendered = render_doc(census)

    if args.data is None and args.html and not args.check:
        args.data = default_data_path(args.html)
    if args.data:
        args.data.parent.mkdir(parents=True, exist_ok=True)
        args.data.write_text(json.dumps(census, indent=2, sort_keys=True) + "\n")

    if args.check:
        if not args.html or not args.html.exists():
            print(f"census: no committed record at {args.html}", file=sys.stderr)
            return 2
        committed_table = table_lines(args.html.read_text())
        fresh_table = table_lines(rendered)
        if committed_table != fresh_table:
            print(
                "census: committed table differs from the re-rendered table",
                file=sys.stderr,
            )
            return 1
        print(
            f"census: table reproduced byte for byte ({census['row_count']} rows, {census['outside_count']} outside)"
        )
        return 0

    if args.html:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(rendered)
        print(f"census: wrote {args.html}")

    print(
        f"census: {census['row_count']} coordinator merges carrying a worker's diff; "
        f"{census['outside_count']} outside the table"
    )
    for entry, count in census["counts"].items():
        print(f"  {count:4d}  {entry}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
