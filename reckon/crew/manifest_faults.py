"""The refusals a delivered manifest earns, stated once for both readers.

A worker can repair its own manifest only while it still holds a turn. So a
fault that promotion refuses hours later is worth nothing to the worker that
committed it: by then the turn has ended, the manifest is the delivery, and the
repair has to be made through the coordinator's own verbs. The check a worker
runs before delivery reads the same file, so it must refuse the same faults with
the same words, and it must be the same words rather than a second copy that can
drift away from promotion's.

This module holds the rules, and both readers ask it. Each rule returns a
:class:`Fault` naming the field and carrying the refusal text verbatim: the
audit appends ``fault.reason`` to its findings and promotion raises it as
``run <id> cannot be promoted: <reason>``, so the reason a worker reads before
delivery is the reason a coordinator reads at the gate.

What belongs here is a fault judged from the manifest alone, with no repository
measurement: whether the two readers agree is the whole point, and a rule that
had to run git would refuse differently depending on where it was called from.

Five rules live here, and each reason names the repair:

* a suite arm whose revision is prose or an abbreviation, which cannot be
  compared with the base;
* a gate command naming an absolute path under the temporary directory, which
  is cleared before the run's record is ever read;
* a gate command whose first word is an option rather than a program, or which
  carries only variable assignments, so a shell has nothing to start and the
  landing's replay stalls before measuring;
* a gate command that submits a batch job without waiting for it, whose
  status is the submission's rather than the tests';
* a gate line that is a sentence rather than a command: it reports the check's
  result instead of naming the program and arguments that produced it.

A gate command the run's own gate declaration supplies is judged in place of
the recorded line: the declaration states what the arms actually ran, and a
worker that recorded an option there has that declaration as its repair.

A commit entry is not judged here. Both readers resolve an entry to the ids it
carries, so a citation written as ``<sha> <subject>`` reads as the revision it
names on either side and needs no rule to keep the two agreeing.

An unrecognised status is refused beside these rules and is not restated here:
both readers refuse it through the manifest reader, which already raises with
one rejection message for both.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SUITE_ARMS = ("baseline_suite", "after_suite")

# A recorded revision is a git object id, in either of the two hashes git writes.
FULL_REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# A revision that is the beginning of an object id: hexadecimal, and shorter than
# either hash. It is the id's shape, so it is an abbreviation rather than a name.
_OBJECT_ID_PREFIX = re.compile(r"(?:[0-9a-f]{4,39}|[0-9a-f]{41,63})")

_NONE_VALUES = {"", "none", "n/a", "-", "nil"}

# Characters a command's words pick up from shell quoting, a trailing clause, or
# an assignment's prefix. A path is judged after these are stripped.
_WORD_TRIM = "\"'`,;:()[]{}<>"

# A shell variable assignment: a name, then `=`, then the value it sets.
_SHELL_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


# A result claim is what a sentence reports in place of a command: a count
# beside a runner's outcome word, or a trailing "at <stamp>" naming when the
# result was seen. A command line does not carry either on its own.
_RESULT_CLAIM = re.compile(
    r"(?<![\w./-])\d+\s+"
    r"(?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?|tests)"
    r"(?![\w./-])",
    re.IGNORECASE,
)
_OUTCOME_STAMP = re.compile(
    r"\bat\s+\d{2,4}[-/:]\d{1,2}[-/:]\d{1,2}"
    r"(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?(?:Z|[+-]\d{2}:?\d{2})?(?![\w./-])"
)

# Shell syntax that marks a line as a command: an operator, quoting, a
# redirection, an expansion or an assignment's ``=``. A line carrying any of
# these is left to the other rules, because a result claim may legitimately sit
# in a quoted argument, a log path or an operator's operand.
#
# Grouping brackets are deliberately not in this set. They do not make a line a
# command on their own, and a sentence that reports a check sets its count in
# parentheses — ``… dispatch cases (47 passed).`` — so treating brackets as an
# exemption let exactly that prose reach the shell.
_COMMAND_SYNTAX = frozenset("&|;$><=*?!`\"'~")


def gate_command_sentence(command: str) -> str | None:
    """The sentence a gate line states instead of a command, or None.

    A ``tests:`` line is replayed by a shell, so a line that *reports* the
    check's result rather than naming the command that produced it describes
    evidence and cannot be re-executed: the shell starts its first word as a
    program, and the run is recorded as a gate that failed for a reason the
    merged revision never caused.

    The judgement is deliberately narrow, because a false refusal costs a
    coordinator a promotion. A sentence is recognised by the result it reports
    — a count beside an outcome word, or an ``at <stamp>`` clause — and on a
    line carrying no operator, redirect, quoting or assignment. A real command
    that quotes a result, redirects to a log, or sets an option with ``=``
    therefore keeps its verdict: the claim is admitted as part of a command
    rather than read as a whole sentence.

    Grouping brackets are not an exemption of their own. A sentence sets its
    reported count in parentheses, and a claim inside brackets on an otherwise
    word-like line is still a report rather than a command.

    Returns the line itself when it is a sentence, so a refusal can quote it.
    """
    text = str(command or "").strip()
    if not text:
        return None
    if any(character in _COMMAND_SYNTAX for character in text):
        return None
    if _RESULT_CLAIM.search(text) or _OUTCOME_STAMP.search(text):
        return text
    return None


def gate_sentence_reason(command: str) -> str:
    """The refusal for a gate line that is a sentence rather than a command."""
    return (
        f"the tests: line {command!r} is a sentence rather than a command: it "
        "reports the check's result instead of naming the program and arguments "
        "that produced it, so no gate can re-run it. Record the literal command "
        "that ran on this line, so the gate can be re-executed at the merged "
        "head (for example `.venv/bin/python -m pytest tests/test_a.py`), and "
        "put the readable result in the outcome or the gate log"
    )


def is_full_revision(revision: str) -> bool:
    """Whether a recorded revision is a commit object id rather than a spelling."""
    return FULL_REVISION.fullmatch(revision.strip().lower()) is not None


@dataclass(frozen=True)
class Fault:
    """One refusal a manifest earns, with the words both readers use."""

    field: str
    reason: str


def manifest_faults(manifest: Mapping[str, Any]) -> list[Any]:
    """Every fault this module can judge from the manifest alone, in field order."""
    faults = []
    faults.extend(
        fault
        for name in SUITE_ARMS
        if (fault := _arm_revision_fault(name, manifest.get(name))) is not None
    )
    faults.extend(_gate_command_faults(manifest))
    return faults


def judged_faults(
    manifest: Mapping[str, Any], *, role: str = "", declared_gate_command: str = ""
) -> list[Any]:
    """The faults of the manifest as this run's record says it should be read.

    A gate command declared through ``crew declare-gate`` stands in place of the
    recorded line. A review run records no gate at all: its ``tests`` line
    describes the record it stored rather than a command, and promotion reads
    the command from that record, so the line is left unjudged rather than
    refused for a shape it was once written in.
    """
    judged = with_declared_gate(manifest, declared_gate_command)
    if str(role or "").strip().lower() == "review":
        judged = {**judged, "tests": ""}
    return manifest_faults(judged)


def with_declared_gate(
    manifest: Mapping[str, Any], declared_command: str = ""
) -> Mapping[str, Any]:
    """The manifest as the rules should judge it, its gate command declared
    through ``crew declare-gate`` standing in place of the recorded line.

    A declaration states the command the run's arms actually ran, so it is the
    command the lander replays; a recorded line that names no program is the
    worker's to repair by recording the literal command or by declaring the one
    that ran. Calling the rules on the substituted mapping keeps them judging
    one gate command, whichever surface supplied it.
    """
    declared = str(declared_command or "").strip()
    if not declared:
        return manifest
    return {**manifest, "tests": declared}


def arm_revision_reason(name: str, revision: str) -> str:
    """The refusal for an arm whose revision is prose or an abbreviation."""
    return (
        f"{name}.revision {revision.strip()!r} is not a commit object id: an "
        "arm's revision is the id the command ran against, so a prose or "
        "abbreviated revision cannot be compared with the base it must match. "
        "Run the command at each revision, or re-point the arm with "
        f"`crew repair --arm {name} --revision <sha>`"
    )


def gate_command_reason(path: str) -> str:
    """The refusal for a gate command naming an absolute path in the temp root."""
    return (
        f"the gate command names {path!r}, an absolute path under the "
        "temporary directory, which is cleared without notice and is gone "
        "before any later reader re-runs the command. Name the test paths "
        "repository-relatively, or record the command that ran at the base "
        "revision"
    )


def gate_program_reason(command: str, detail: str) -> str:
    """The refusal for a gate command naming no program a shell can start."""
    return (
        f"the recorded gate command {command!r} names no program a shell can "
        f"start: {detail}. The lander replays this text through a shell, which "
        "cannot start it, so the landing stalls without running the check. "
        "Record the literal command that ran, naming the program as well as its "
        "arguments (for example `.venv/bin/python -m pytest tests/test_a.py`), "
        "or declare the command that ran with `crew declare-gate --run <run> "
        "--command '<the literal command>'`"
    )


def resolves_under(path: str, root: str) -> bool:
    """Whether ``path`` points inside ``root`` once symbolic links are followed.

    Judged by where the path points rather than by whether it exists: a
    directory removed before delivery and one that was never written are the
    same citation, and both are refused.
    """
    candidate = os.path.realpath(os.path.expanduser(path))
    resolved_root = os.path.realpath(root)
    return candidate == resolved_root or candidate.startswith(resolved_root + os.sep)


def _arm_revision_fault(name: str, observation: Any) -> Fault | None:
    """The refusal for an arm revision that is a spelling rather than an id.

    An arm whose revision is absent, or declared ``none``, is left to the
    completeness rules: what is wrong there is a missing measurement, not a
    value that cannot be compared. An arm whose revision is a full id is left to
    the comparison that measures whether it matches: a full revision that names
    a different commit is a claim the gate can test against the tree, and it
    heals rather than refuses. A value that is neither is refused only when its
    form is one no comparison can use — prose, or the beginning of an object id.
    Any other token is left to the comparison, which may well match it: a
    record may name the base by object id, and the manifest alone cannot tell
    which spellings the run's own record carries.
    """
    if not isinstance(observation, Mapping):
        return None
    revision = str(observation.get("revision") or "").strip()
    if revision.lower() in _NONE_VALUES or is_full_revision(revision):
        return None
    if _is_prose(revision) or _OBJECT_ID_PREFIX.fullmatch(revision.lower()):
        return Fault(field=name, reason=arm_revision_reason(name, revision))
    return None


def _is_prose(revision: str) -> bool:
    """Whether a revision is written as more than one word, or as an aside."""
    return len(revision.split()) > 1 or any(char in revision for char in "()[]")


def _gate_command_faults(manifest: Mapping[str, Any]) -> list[Fault]:
    """The refusals one gate command earns: a temp-tree path, then no program."""
    command = str(manifest.get("tests") or "")
    if not command.strip():
        return []
    sentence = gate_command_sentence(command)
    if sentence is not None:
        # No gate can run a description, so the sentence is the whole fault:
        # the shape rules below judge a command's words and would only add
        # noise beside the one repair the worker can make.
        return [Fault(field="tests", reason=gate_sentence_reason(sentence))]
    faults = []
    root = tempfile.gettempdir()
    for word in _command_words(command):
        if word.startswith(os.sep) and resolves_under(word, root):
            faults.append(Fault(field="tests", reason=gate_command_reason(word)))
            break
    program = _program_fault(command)
    if program is not None:
        faults.append(program)
    submission = detached_submission(command)
    if submission:
        faults.append(
            Fault(field="tests", reason=detached_submission_reason(command, submission))
        )
    return faults


def detached_submission_reason(command: str, submission: str) -> str:
    """The refusal for a gate command that hands its check to a batch queue."""
    return (
        f"the gate command {command!r} submits a batch job and returns "
        f"({submission!r}): sbatch without --wait exits 0 once the job is "
        "queued, so its status says the submission succeeded and nothing about "
        "the tests. A replay of it measures no revision, and every replay "
        "queues another job. Record a command that blocks until the check "
        "finishes: the script itself (the landing runs it on its own measure "
        "partition), `srun ...`, or `sbatch --wait ...`, with `crew "
        "declare-gate --run <run> --command '<the blocking command>'`"
    )


# Wrappers that start the program after them; their own option words are
# skipped to reach it. Each maps to the number of positional words it consumes
# before the program (``timeout 60 cmd`` takes the duration).
_PASS_THROUGH_PROGRAMS = {
    "env": 0,
    "nohup": 0,
    "nice": 0,
    "time": 0,
    "command": 0,
    "exec": 0,
    "timeout": 1,
}

_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})


def detached_submission(command: str) -> str:
    """The batch submission a command makes without waiting for it, or "".

    ``sbatch`` returns as soon as the scheduler accepts the job, so a gate
    command built on it exits 0 whatever the tests do, unless ``--wait`` (or
    ``-W``) makes it block until the job ends. Each simple command of the line
    is read past its assignments and pass-through wrappers (``env``,
    ``timeout``, ``nohup``), and a ``sh -c`` body is read the same way, so the
    submission is found wherever it sits. A line the shell lexer cannot split
    is left alone: whether it runs is another rule's question.
    """
    import shlex

    try:
        lexer = shlex.shlex(str(command or ""), posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return ""
    segment: list[str] = []
    for token in [*tokens, ";"]:
        if token and set(token) <= set(";&|"):
            found = _segment_submission(segment)
            if found:
                return found
            segment = []
        else:
            segment.append(token)
    return ""


def _segment_submission(words: list[str]) -> str:
    """The detached submission one simple command makes, or ""."""
    index = 0
    while index < len(words):
        word = words[index]
        if _SHELL_ASSIGNMENT.match(word):
            index += 1
            continue
        name = os.path.basename(word)
        if name in _PASS_THROUGH_PROGRAMS:
            index += 1
            while index < len(words) and (
                words[index].startswith("-") or _SHELL_ASSIGNMENT.match(words[index])
            ):
                index += 1
            index += _PASS_THROUGH_PROGRAMS[name]
            continue
        break
    if index >= len(words):
        return ""
    program = os.path.basename(words[index])
    arguments = words[index + 1 :]
    if program in _SHELLS and "-c" in arguments:
        body = arguments.index("-c") + 1
        return detached_submission(arguments[body]) if body < len(arguments) else ""
    if program != "sbatch":
        return ""
    if any(
        argument in ("-W", "--wait") or argument.startswith("--wait=")
        for argument in arguments
    ):
        return ""
    return " ".join(words[index:])


def _program_fault(command: str) -> Fault | None:
    """The refusal for a gate command whose first word is an option, not a program.

    The lander hands the recorded text to a shell, and a shell reads a leading
    option as an argument list with no program to receive it: it exits without
    running any check. What is judged here is only that shape, taken from the
    line's first word, because the manifest alone cannot say which programs a
    tree holds — whether a word that does look like a program resolves to an
    executable is the promotion's own question, answered against the checkout.

    The judgement is deliberately the first word and nothing else. A recorded
    line may carry a summary after the command, and a line recording one that
    happens to open with an assignment is a description rather than a command
    this rule can fault from the manifest alone. Both are left to the check the
    lander runs, which has the tree to resolve them against.
    """
    words = [word for raw in command.split() if (word := raw.strip(_WORD_TRIM))]
    if not words:
        return None
    if words[0].startswith("-"):
        return Fault(
            field="tests",
            reason=gate_program_reason(
                command,
                f"its first word {words[0]!r} is an option rather than the "
                "program that ran the check",
            ),
        )
    if all(_SHELL_ASSIGNMENT.match(word) for word in words):
        return Fault(
            field="tests",
            reason=gate_program_reason(
                command,
                "it carries only variable assignments, so no program is left to start",
            ),
        )
    return None


def _command_words(command: str) -> list[str]:
    """The words of a command line, each stripped of quoting and assignment prefixes."""
    words = []
    for raw in command.split():
        trimmed = raw.strip(_WORD_TRIM)
        if "=" in trimmed:
            trimmed = trimmed.rsplit("=", 1)[-1].strip(_WORD_TRIM)
        words.append(trimmed)
    return words
