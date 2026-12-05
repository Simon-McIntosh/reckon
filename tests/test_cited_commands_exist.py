"""Every ``reckon`` command a skill or format document cites must exist.

The instruction corpus a coordinator or worker follows carries ``reckon``
invocations in backtick spans and fenced code blocks. Nothing checks that the
verbs and flags those invocations name still resolve, so a rename or a removal
leaves the prose pointing at a command that exits non-zero and the drift is
found only by reading. :func:`citations` extracts every such invocation, and
:func:`test_every_cited_command_and_flag_resolves` resolves each verb chain and
matches each flag against the command's own ``--help`` as a whole option token,
so a flag that is only a prefix of a longer option does not resolve.

Two kinds of text are exempt because they are not drift:

* a citation the surrounding sentence marks as planned and binds to a plan
  (``planned in `<slug>```), which is a forward reference rather than a claim;
* text where ``reckon`` is not invoked at all — ``a reckon SPA``, a path, or an
  identifier. A standalone ``reckon`` word is required, and a citation must sit
  at the head of its span or behind a shell launcher (``uv run``), never behind
  a sentence preposition such as ``from``.
"""

from __future__ import annotations

import re
from pathlib import Path

from click.testing import CliRunner

from reckon.cli import main
from reckon.crew.tombstones import TOMBSTONE_BY_NAME, Tombstone

ROOT = Path(__file__).resolve().parents[1]

#: A standalone ``reckon`` word: not ``reckon-build``, ``reckon.py``,
#: ``reckon/crew`` or any longer identifier.
_WORD = re.compile(r"(?<![\w./-])reckon(?![\w./-])")

#: A shell launcher that may precede a citation at the head of a span.
_LAUNCHER = re.compile(
    r"^\s*(?:\$\s*|>\s*)?(?:uv|sudo|python3?|command|env|time|nohup)\b"
)

#: One command word: lowercase, hyphenated, no placeholder punctuation.
_CMD = re.compile(r"^[a-z][a-z0-9-]*$")

_FLAG = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")

#: A sentence that marks a citation as planned and binds it to a plan slug.
_PLANNED = re.compile(r"planned in `[a-z0-9][a-z0-9-]*`")

_CORPUS_GLOBS = ("skills/**/*.md", "reckon/crew/prompts/*.md")


def corpus(root: Path) -> list[Path]:
    """The instruction files whose ``reckon`` citations are checked.

    Recursive by design: a reference nested under ``references/`` is as binding
    as the skill body that links it, so the walk reaches both and a citation is
    checked wherever it is filed. A dot-directory is never part of the corpus:
    ``.venv`` holds installed packages, and an untracked scratch tree such as
    ``.cache/`` holds copies of other revisions whose citations were true then.
    """
    found: list[Path] = []
    for pattern in _CORPUS_GLOBS:
        found += root.glob(pattern)
    found.append(root / "PLAN-FORMAT.md")
    found += [
        path
        for path in root.rglob("AGENTS.md")
        if not any(part.startswith(".") for part in path.relative_to(root).parts)
    ]
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in sorted(found):
        if path.is_file() and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def _uncommented(line: str) -> str:
    """``line`` up to a shell comment that starts outside a quote.

    A fenced line is a command, so a ``#`` that begins a word comments out the
    rest of it: what follows is prose about the command, and a ``reckon`` word
    inside a comment is not a second citation. A ``#`` inside a quoted argument
    or inside a word is not a comment and is kept.
    """
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def _spans(text: str):
    """Yield ``(line_no, span)`` candidates from backticks and fenced lines.

    Inline backtick runs are matched across line breaks (a citation may wrap);
    fenced code lines are read whole, up to any shell comment on them.
    ``reckon`` occurrences inside fenced regions are not re-read as inline
    spans, because that text is already seen line by line.
    """
    lines = text.splitlines()
    fenced = [False] * len(lines)
    infence = False
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            fenced[i] = True
            infence = not infence
            continue
        fenced[i] = infence

    masked = "\n".join("" if fenced[i] else line for i, line in enumerate(lines))
    for match in re.finditer(r"`([^`]*)`", masked, re.DOTALL):
        span = match.group(1)
        if _WORD.search(span):
            yield masked[: match.start()].count("\n") + 1, span

    for i, line in enumerate(lines, 1):
        command = _uncommented(line)
        if fenced[i - 1] and _WORD.search(command):
            yield i, command


def _candidates(text: str):
    """Yield ``(line_no, chain, flags, prefix, is_head)`` for one file's text.

    A span is split at every standalone ``reckon`` so two commands on one line
    are two candidates. ``prefix`` is the text before the word within its span,
    and ``is_head`` marks the head candidate — the only position a prose
    preposition can occupy.
    """
    for line_no, span in _spans(text):
        hits = list(_WORD.finditer(span))
        for index, hit in enumerate(hits):
            end = hits[index + 1].start() if index + 1 < len(hits) else len(span)
            segment = span[hit.end() : end]
            chain = _chain(segment)
            if not chain:
                continue
            yield (
                line_no,
                chain,
                _flags(segment),
                span[: hit.start()],
                index == 0,
                segment,
            )


def _chain(segment: str) -> list[str]:
    chain: list[str] = []
    for raw in segment.split():
        token = raw.strip("`,;|&()[]")
        if _CMD.match(token):
            chain.append(token)
        else:
            break
    return chain


def _flags(segment: str) -> list[str]:
    return sorted(set(_FLAG.findall(segment)))


class Citation:
    """One ``reckon`` invocation named in the corpus, with where it was seen."""

    __slots__ = ("chain", "flags", "line", "path", "planned")

    def __init__(self, path, line, chain, flags, planned):
        self.path = path
        self.line = line
        self.chain = chain
        self.flags = flags
        self.planned = planned

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}"

    def __repr__(self) -> str:
        return f"<Citation {self.where} {' '.join(self.chain)} {self.flags}>"


def citations(root: Path = ROOT) -> list[Citation]:
    """Every ``reckon`` command citation in the corpus, planned ones included."""
    out: list[Citation] = []
    for path in corpus(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        rel = path.relative_to(root)
        for line_no, chain, flags, prefix, is_head, _segment in _candidates(text):
            if is_head and prefix.strip() and not _LAUNCHER.match(prefix):
                continue
            planned = bool(_PLANNED.search(lines[line_no - 1]))
            out.append(Citation(str(rel), line_no, chain, flags, planned))
    return out


def _tree():
    return main


def _resolve(chain: list[str]):
    """Walk ``chain`` down the click command tree.

    Returns ``(command, bad_token)``. ``bad_token`` is set when a token lands in
    the subcommand position of a group but names no subcommand — the defect this
    guard exists to catch. A token read after a leaf is an argument, never a
    verb, so a chain longer than the command path is not itself an error.
    """
    node = _tree()
    for token in chain:
        subs = getattr(node, "commands", None)
        if not subs:
            break
        if token not in subs:
            return None, token
        node = subs[token]
    return node, None


def _retired(chain: list[str]) -> Tombstone | None:
    """The tombstone a ``crew <name>`` chain names, or ``None``.

    A retired verb is not a registered subcommand — it is matched only when a
    caller uses it — so :func:`_resolve` reports it as an unknown command. This
    walks the same tree and recognises the one shape a tombstone takes: the
    token after ``crew``. A citation of the retired name is drift that must be
    repointed, so it is reported with the successor rather than left as a bare
    unknown command.
    """
    node = _tree()
    prefix: list[str] = []
    for token in chain:
        subs = getattr(node, "commands", None)
        if not subs:
            break
        if token not in subs:
            return TOMBSTONE_BY_NAME.get(token) if prefix == ["crew"] else None
        node = subs[token]
        prefix.append(token)
    return None


def _help(path: list[str]) -> str:
    result = CliRunner().invoke(main, [*path, "--help"])
    return result.output


def _help_has_flag(help_text: str, flag: str) -> bool:
    """True when ``flag`` appears in ``help_text`` as a whole option token.

    A cited flag resolves only when the option name stands alone in the help
    body: ``--time`` is not satisfied by ``--timeout``, because the option name
    is bounded by anything that could extend it on either side.
    """
    return re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text) is not None


def _flag_problems(cite: Citation, help_text: str) -> list[str]:
    """The flags of ``cite`` that ``help_text`` does not offer as whole tokens."""
    return [
        f"{cite.where}: {' '.join(cite.chain)} has no {flag} in --help"
        for flag in cite.flags
        if not _help_has_flag(help_text, flag)
    ]


def _citation_problems(found: list[Citation]) -> list[str]:
    """Every unplanned citation that names a retired verb or an unknown command.

    A citation reaching a tombstone is drift and is reported with the successor
    it must be repointed to, before the unknown-command arm would see it only as
    a bare missing token.
    """
    problems: list[str] = []
    for cite in found:
        if cite.planned:
            continue
        retired = _retired(cite.chain)
        if retired is not None:
            problems.append(
                f"{cite.where}: cites the retired verb `crew {retired.retired}` "
                f"(successor: {retired.successor})"
            )
            continue
        command, bad = _resolve(cite.chain)
        if bad is not None:
            problems.append(
                f"{cite.where}: unknown command {' '.join(cite.chain)} ({bad!r})"
            )
            continue
        if cite.flags and command is not None:
            help_text = _help(cite.chain[: _path_len(cite.chain)])
            problems.extend(_flag_problems(cite, help_text))
    return problems


def test_every_cited_command_and_flag_resolves():
    found = citations()
    checked = [c for c in found if not c.planned]
    problems = _citation_problems(found)

    print(
        f"citations={len(found)} checked={len(checked)} "
        f"planned={len(found) - len(checked)} problems={len(problems)}"
    )
    for problem in problems:
        print("  " + problem)
    assert not problems, f"{len(problems)} cited command(s) do not resolve"


def _path_len(chain: list[str]) -> int:
    node = _tree()
    used = 0
    for token in chain:
        subs = getattr(node, "commands", None)
        if subs and token in subs:
            node = subs[token]
            used += 1
        else:
            break
    return used


def test_a_cited_flag_is_matched_as_a_whole_option_token():
    """A cited flag that is only a substring of a real flag is reported.

    ``crew dispatch`` offers ``--project`` but no ``--proj``, so a citation of
    ``--proj`` must be named as a problem even though the option name occurs
    inside a longer one. The flag arm resolves whole tokens, not substrings.
    """
    help_text = _help(["crew", "dispatch"])
    real = max(sorted(_FLAG.findall(help_text)), key=len)
    substring = real[:-1]
    cite = Citation(
        "skills/example/SKILL.md", 1, ["crew", "dispatch"], [substring], False
    )

    assert _help_has_flag(help_text, real)
    assert not _help_has_flag(help_text, substring)
    problems = _flag_problems(cite, help_text)
    assert problems, f"{substring} is inside {real} yet was reported as resolving"
    assert substring in problems[0]


def test_a_citation_naming_a_tombstone_is_refused_with_its_successor():
    """A citation of a retired name is drift, reported with its successor.

    A retired verb is not a registered subcommand, so :func:`_resolve` sees it
    only as an unknown command. :func:`_retired` recognises the token after
    ``crew`` and names the invocation that replaced it, so a fold that leaves a
    citation behind is told what to repoint it to.
    """
    retired = _retired(["crew", "review-plan", "--plan", "p"])
    assert retired is not None
    assert retired.retired == "review-plan"
    assert retired.successor == "crew review"

    # The guard is silent on the current corpus: no citation reaches a
    # tombstone, so every folded name still has its citations repointed.
    assert [c for c in citations() if _retired(c.chain) is not None] == []


def test_a_document_citing_a_retired_verb_fails_the_check(tmp_path: Path):
    """A document that cites ``reckon crew review-plan`` is reported, not passed.

    The corpus is walked from a temporary root, so the check is shown to fire on
    a document that reaches a tombstone and to name both the retired verb and
    the successor it must be repointed to.
    """
    doc = tmp_path / "skills" / "example" / "SKILL.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "Review a plan with `reckon crew review-plan --plan p`.\n", encoding="utf-8"
    )

    problems = _citation_problems(citations(tmp_path))

    assert problems, "a citation of a retired verb passed the check"
    assert "review-plan" in problems[0]
    assert "crew review" in problems[0]


def test_a_fenced_lines_comment_is_not_read_as_a_citation(tmp_path: Path):
    """A ``#`` comment after a fenced command is prose, not a second command.

    The crew surface documents a verb and then explains it on the same line, and
    that explanation is a sentence: "Lists reckon processes whose recorded owner
    is dead". Read as a command it names the unknown verb ``processes``, so the
    command part is what the line is, one citation, with its flags.
    """
    doc = tmp_path / "skills" / "example" / "SKILL.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "```text\n"
        "reckon crew census [--apply]    # Lists reckon processes whose "
        "recorded owner is dead.\n"
        "```\n",
        encoding="utf-8",
    )

    found = citations(tmp_path)

    assert [c.chain for c in found] == [["crew", "census"]]
    assert found[0].flags == ["--apply"]
    assert _citation_problems(found) == []


def test_a_second_command_on_a_fenced_line_is_still_read(tmp_path: Path):
    """Only a comment ends a fenced line's commands; two commands are two.

    Two invocations share a line throughout the crew surface, so the truncation
    at a comment must not swallow the second one: an unknown verb there is
    reported exactly as it is without a comment.
    """
    doc = tmp_path / "skills" / "example" / "SKILL.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "```text\nreckon crew gc    reckon processes whose owner is dead\n```\n",
        encoding="utf-8",
    )

    problems = _citation_problems(citations(tmp_path))

    assert problems == [
        (
            "skills/example/SKILL.md:2: unknown command processes whose owner is "
            "dead ('processes')"
        )
    ]


def test_a_dot_directory_copy_is_not_part_of_the_corpus(tmp_path: Path):
    """An untracked scratch copy under a dot-directory is never checked.

    A checkout that holds an old tree under ``.cache/`` carries that revision's
    AGENTS.md, whose citations named verbs since retired; reading it made the
    check fail on a file the repository does not contain.
    """
    (tmp_path / "AGENTS.md").write_text("kept\n", encoding="utf-8")
    nested = tmp_path / "pkg" / "AGENTS.md"
    nested.parent.mkdir()
    nested.write_text("kept\n", encoding="utf-8")
    for hidden in (".cache/scratch", ".venv/lib"):
        stray = tmp_path / hidden / "AGENTS.md"
        stray.parent.mkdir(parents=True)
        stray.write_text("stray\n", encoding="utf-8")
    found = {path.relative_to(tmp_path).as_posix() for path in corpus(tmp_path)}
    assert found == {"AGENTS.md", "pkg/AGENTS.md"}
