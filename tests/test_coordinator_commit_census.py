"""The census classifier and escaper, over a repository built for the test.

Each case synthesises its own repository, so a failing expectation reports the
classifier rather than the state of any checkout on this machine.
"""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "coordinator_commit_census", ROOT / "scripts" / "coordinator_commit_census.py"
)
census = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(census)

ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={**ENV, "HOME": str(repo.parent)},
    ).stdout


def repository(
    tmp_path: pathlib.Path, path: str, base: str, left: str, right: str, result: str
):
    """A repo where both sides edit ``path`` and the merge result is ``result``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(base)
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "side")
    if right:
        target.write_text(right)
        git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "main")
    if left:
        target.write_text(left)
        git(repo, "commit", "-qam", "main")
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-ff", "side"],
        capture_output=True,
        text=True,
        check=False,
        env={**ENV, "HOME": str(repo.parent)},
    )
    target.write_text(result)
    git(repo, "add", path)
    git(repo, "commit", "-qm", "merge")
    merged = git(repo, "rev-parse", "HEAD").strip()
    parents = git(repo, "rev-parse", f"{merged}^@").split()
    base_sha = git(repo, "merge-base", parents[0], parents[1]).strip()
    return repo, parents, merged, base_sha


@pytest.mark.parametrize(
    ("path", "result", "expected"),
    [
        ("docs/plans/a-plan.html", "left\nright\n", census.ENTRY_HTML),
        ("docs/state/demo/crew.json", '{"a": 1, "b": 2}\n', census.ENTRY_STATE),
        ("reckon/cli.py", "left\nright\n", census.OUTSIDE),
    ],
)
def test_classify_file_names_the_entry_a_path_falls_under(
    tmp_path, path, result, expected
):
    repo, parents, merged, base = repository(
        tmp_path, path, "base\n", "left\n", "right\n", result
    )
    assert census.classify_file(repo, parents, merged, base, path) == expected


def test_html_merge_that_drops_a_side_is_outside_the_table(tmp_path):
    repo, parents, merged, base = repository(
        tmp_path, "docs/evidence/landed.html", "base\n", "left\n", "right\n", "left\n"
    )
    assert (
        census.classify_file(repo, parents, merged, base, "docs/evidence/landed.html")
        == census.OUTSIDE
    )


def test_json_merge_that_does_not_parse_is_outside_the_table(tmp_path):
    repo, parents, merged, base = repository(
        tmp_path, "docs/mounts.json", "{}\n", "left\n", "right\n", "{not json\n"
    )
    assert (
        census.classify_file(repo, parents, merged, base, "docs/mounts.json")
        == census.OUTSIDE
    )


def test_esc_quotes_and_apostrophes():
    assert census.esc("a & b <c> \"d\" 'e'") == (
        "a &amp; b &lt;c&gt; &quot;d&quot; &#x27;e&#x27;"
    )


def test_recorded_revisions_reads_the_pins_the_record_renders(tmp_path):
    record = tmp_path / "record.html"
    record.write_text(
        "<code>reckon@0b4a9316ddcd nova@54096118c4c4</code> and a word@notarev"
    )
    assert census.recorded_revisions(record) == {
        "reckon": "0b4a9316ddcd",
        "nova": "54096118c4c4",
    }
