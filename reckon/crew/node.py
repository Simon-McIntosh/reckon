from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from reckon import capability, ledger
from reckon.crew.refusals import format_refusal
from reckon.evidence import EXECUTABLE_SECTION_ROLES

# The eight properties of the task-definition contract, in the order a reader of
# the plan meets them. Order is part of the contract: a node that is not scoped
# cannot be judged bounded.
NODE_PROPERTIES = (
    "single-goal",
    "fully-specified",
    "demonstrable",
    "closed",
    "scoped",
    "bounded",
    "independently-verifiable",
    "spec-level",
)

# The four fences a dispatch carries, and nothing else. The live plan stays the
# semantic authority; a copied brief becomes a second source of truth.
FENCES = ("scope", "time", "evidence", "delivery")

INTERRUPTED_RUN_PHASE = "interrupted"

_TERMINAL_RUN_PHASES = frozenset(
    {"complete", "failed", "stopped", INTERRUPTED_RUN_PHASE}
)

# A live pointer may remain at session closure only when another session owns
# its reconciliation, or while its worker is verifiably still running. Keeping
# this vocabulary closed makes an unexplained pointer fail closed instead of
# accepting arbitrary prose as proof that somebody owns it.
RUN_DRAIN_DISPOSITIONS = ("handed-off", "still-working")

# Session-owned roster rows are a short-lived index over durable run records.
# The default leaves enough time for an ordinary follow-up to reuse a warm
# worker while bounding growth when a caller does not supply a narrower policy.
DEFAULT_MEMBER_IDLE_WINDOW = "24h"

# A fleet watcher reports a quiet stream after the same fifteen-minute window
# used by the live view's freshness field. The command accepts a narrower or
# wider duration when a host needs a different wake cadence.
LOG_STALE_AFTER_SECONDS = 900
DEFAULT_WATCH_STALL_WINDOW = "15m"

# A done-when built from one of these is an opinion, not a measure. The fix is
# to name what would be observed instead.
SUBJECTIVE_TERMS = (
    "clean",
    "robust",
    "better",
    "improved",
    "good",
    "nice",
    "tidy",
    "sensible",
    "reasonable",
    "appropriate",
    "elegant",
    "readable",
    "properly",
    "correctly",
)

# A conjunction starts a second deliverable only when it introduces another
# action. Nouns may be conjoined inside one deliverable without splitting it,
# and one verb over several objects stays one node ("compare the base and the
# head"). A semicolon or "then" is judged by the same rule the conjunctions
# use: it separates deliverables only when the clause it opens carries its own
# action verb.
_DELIVERABLE_ACTIONS = frozenset(
    {
        "add",
        "build",
        "create",
        "delete",
        "deploy",
        "document",
        "fix",
        "implement",
        "land",
        "migrate",
        "publish",
        "remove",
        "rename",
        "replace",
        "resolve",
        "run",
        "ship",
        "stop",
        "update",
        "validate",
        "verify",
        "wire",
        "write",
    }
)
_NOUN_OR_ACTION_CONJUNCTIONS = (" and ", " & ", " plus ")
_DELIVERABLE_SEPARATORS = (" then ", ";")
_DELIVERABLE_CONJUNCTIONS = (*_DELIVERABLE_SEPARATORS, *_NOUN_OR_ACTION_CONJUNCTIONS)

# Text that shows a done-when names something observable rather than a feeling.
_EVIDENCE_SIGNALS = re.compile(
    r"\d|\btests?\b|\bpytest\b|\bexit\b|\breturns?\b|\bpasses\b|\bcommand\b"
    r"|\bgrep\b|\bstat\b|[/\\][\w.-]+",
    re.IGNORECASE,
)

_INDEPENDENT_READING = re.compile(
    r"\b(?:independent|second)\s+(?:\w+\s+){0,3}(?:reading|measurement|measure)\b"
    r"|\b(?:reading|measurement|measure)\s+(?:\w+\s+){0,3}(?:independent|second)\b",
    re.IGNORECASE,
)
_NUMERIC_AGREEMENT = re.compile(
    r"(?:\b(?:agree(?:s|ment)?|difference|disagreement)\b"
    r".{0,45}?\b(?:within|under|below|at most|no more than|to|<=|≤)\s*"
    r"|\btolerance\b\s*(?:of|:|=)?\s*)"
    r"\d+(?:\.\d+)?\s*(?:%|percent|seconds?|ms|milliseconds?)",
    re.IGNORECASE,
)
_ABSENCE_ALTERNATIVE = re.compile(
    r"\bmeasured\s+or\s+(?:explicitly[- ]?)?unmeasured\b",
    re.IGNORECASE,
)
_COVERAGE_FLOOR = re.compile(
    r"\bmeasured[- ]coverage\b\s*(?:is\s+)?"
    r"(?:at\s+least|>=|>|of\s+at\s+least)\s*(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
_BASE_COUNT = re.compile(
    r"\bbase\s+(?:count|corpus|population)\s*(?:of\s*)?(\d+)\b",
    re.IGNORECASE,
)
_ABSOLUTE_GREEN_GATE = re.compile(
    r"\bpytest\b[^.;\n]{0,160}?\btests/[\w./-]+\.py(?:\:\:[\w-]+)?\b"
    r"[^.;\n]{0,80}?\b(?:exits?|returns?)\s+0\b",
    re.IGNORECASE,
)
_BASE_REVISION_CITATION = re.compile(
    r"\b(?:green\s+at|against)\s+base\s+[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)
_DELTA_AGAINST_BASE = re.compile(
    r"\b(?:adds?\s+no\s+(?:new\s+)?failures?\s+(?:to|over|against)"
    r"|zero\s+added\s+failures?\s+against"
    r"|no\s+added\s+failures?(?:\s+by\s+id)?\s+against)"
    r"\s+(?:the\s+)?base\b"
    r"|\badds?\s+no\s+(?:new\s+)?failures?\b"
    r"|\bno\s+regressions?\s+(?:versus|against|relative\s+to)\s+(?:the\s+)?base\b"
    r"|\bsame\s+failures?\s+as\s+(?:the\s+)?base\b",
    re.IGNORECASE,
)
_NAMED_PYTEST_CHECK = re.compile(
    r"\btests/[\w./-]+\.py(?:\:\:[\w-]+)?\b", re.IGNORECASE
)


def done_when_warnings(done_when: str) -> list[dict[str, str]]:
    """Report named absolute-green checks whose base state the text leaves unknown."""
    if _BASE_REVISION_CITATION.search(done_when) or _DELTA_AGAINST_BASE.search(
        done_when
    ):
        return []
    checks: dict[str, None] = {}
    for match in _ABSOLUTE_GREEN_GATE.finditer(done_when):
        target = _NAMED_PYTEST_CHECK.search(match.group(0))
        if target:
            checks.setdefault(target.group(0), None)
    return [
        {
            "check": check,
            "detail": (
                f"base state for named check {check} is unstated or uncited; "
                "cite a green base revision or state the delta against base"
            ),
        }
        for check in checks
    ]


# An unresolved template placeholder names nothing the worker can act on, so a
# goal or a done-when may not carry one that survives into the brief. A quoted
# string is the author quoting a literal, so a placeholder inside one is data to
# reproduce rather than a gap to fill.
#
# A code span is NOT exempt on its own: which text an author quoted says nothing
# about whether the token inside it is a gap. What decides that is the shape of
# the text around the token, because a test-data literal and an unfilled
# template differ in exactly that way. A bracketed token embedded in a path or
# filename pattern (`pf<n>-terminal-edge.json`, `tests/<name>.py`) is a
# filename to reproduce, and a bracketed token that is itself an HTML element
# (`<strong>`) is markup written as test data. A token standing alone, such as
# `<project>` in a code span or `<n>` in prose, is a placeholder the worker
# would have to resolve, and is refused wherever it appears.
_PLACEHOLDER_TOKEN = re.compile(r"<[a-z][a-z0-9-]*>")

# The HTML elements a section may name as test data. A bracketed token in this
# set is markup being described, not a template to fill.
_HTML_ELEMENT_NAMES = frozenset(
    """
    a abbr address area article aside audio b base bdi bdo blockquote body br
    button canvas caption cite code col colgroup data datalist dd del details
    dfn dialog div dl dt em embed fieldset figcaption figure footer form h1 h2
    h3 h4 h5 h6 head header hgroup hr html i iframe img input ins kbd label
    legend li link main map mark menu meta meter nav noscript object ol optgroup
    option output p param picture pre progress q rp rt ruby s samp script
    section select slot small source span strong style sub summary sup table
    tbody td template textarea tfoot th thead time title tr track u ul var
    video wbr
    """.split()
)

# Characters that separate one whitespace-delimited word from punctuation an
# author wrapped around it or a sentence put after it.
_WORD_EDGE_PUNCTUATION = "`'\"()[]{}<>,;:."

# The vague placeholder words are refused in the goal, where they stand in for
# the work. The same words inside a done-when are the author naming a marker to
# count ("the counts of TODO-FIXME, xfail and skip markers"), which is a
# measure rather than an unresolved instruction. An unquoted goal that is
# nothing but one such word is refused by the same pattern.
_UNSPECIFIED = re.compile(
    r"\bTBD\b|\bTODO\b|\bFIXME\b|\?\?\?|\bfigure out\b|\bsomehow\b"
    r"|\bas appropriate\b",
    re.IGNORECASE,
)

# Quoted strings, blanked before a placeholder search so their contents are read
# as a literal the author quoted.
_QUOTED_STRING = re.compile(r'"[^"]*"')

# Code spans are kept rather than blanked: a span is one context unit, so the
# whole span text is what the shape test judges.
_CODE_SPAN = re.compile(r"`[^`]*`")


def _reads_as_literal(context: str) -> bool:
    """Whether a token's surrounding text reads as a filename pattern or a tag.

    ``context`` is the code span the token sits in, or the whitespace-delimited
    word containing it. It is a literal to reproduce when it holds a path
    separator or a file extension, or when the token itself names an HTML
    element that a section may carry as test data.
    """
    trimmed = context.strip(_WORD_EDGE_PUNCTUATION)
    if not trimmed:
        return False
    token = _PLACEHOLDER_TOKEN.search(context)
    if token is not None and token.group(0)[1:-1] in _HTML_ELEMENT_NAMES:
        return True
    # A path separator or a trailing file extension is what distinguishes a
    # pattern such as ``pf<n>-terminal-edge.json`` or ``tests/<name>.py`` from a
    # bracket standing in for a value.
    if "/" in trimmed:
        return True
    return bool(re.search(r"\.\w{1,8}$", trimmed))


def _placeholder_context(text: str, token: re.Match[str]) -> str:
    """The text whose shape decides whether one bracketed token is a literal.

    A token inside a code span is judged on the whole span, so a span naming a
    path is read as the pattern it is. Any other token is judged on the word it
    belongs to, which is what tells ``pf<n>-terminal-edge.json`` from a bare
    placeholder.
    """
    for span in _CODE_SPAN.finditer(text):
        if span.start() <= token.start() and token.end() <= span.end():
            return span.group(0)
    start = token.start()
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    end = token.end()
    while end < len(text) and not text[end].isspace():
        end += 1
    return text[start:end]


def _placeholder_gap(*texts: str) -> str | None:
    """Return an unresolved placeholder in a goal or done-when text, if any."""
    for text in texts:
        searchable = _QUOTED_STRING.sub(" ", text)
        for token in _PLACEHOLDER_TOKEN.finditer(searchable):
            # A token inside a quoted string was already blanked out of
            # ``searchable``, so every match here is either code-span or prose.
            if _reads_as_literal(_placeholder_context(searchable, token)):
                continue
            return token.group(0)
    word = _UNSPECIFIED.search(
        _CODE_SPAN.sub(" ", _QUOTED_STRING.sub(" ", texts[0]))
    )
    return word.group(0) if word else None


# ``decide`` is only unspecified intent when the node hands the choice to the
# WORKER. Describing machinery that decides something ("the resolver decides
# whether the relation reproduces its unit") is a specification, not a gap, so
# matching the bare verb refused well-formed nodes while missing "decides".
_DECISION_DEFERRED = re.compile(
    r"\b(?:you|worker|agent|implementer)\s+(?:\w+\s+){0,2}?decides?\b"
    r"|\bdecides?\s+(?:as\s+appropriate|for\s+yourself|at\s+your\s+discretion)\b"
    r"|(?:^|[.;]\s*)decide\b",
    re.IGNORECASE,
)

# A flagged adjective is the MEASURE only when it completes a copula: "is clean",
# "reads better", "is correctly formatted". The same word qualifying an input
# beside a counted result ("a correctly spelled property produces no row") leaves
# the measure intact, and refusing it teaches wording rather than measurability.
_SUBJECTIVE_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|be|been|being|look|looks|feel|feels|seem|seems"
    r"|read|reads)\s+(?:\w+\s+){0,1}?(?:"
    + "|".join(re.escape(term) for term in SUBJECTIVE_TERMS)
    + r")\b",
    re.IGNORECASE,
)

#: A duration is read in one notation, so a value declared for one reader is
#: accepted by every reader: one or more integer-plus-unit runs written
#: together (``1h30m``, summed), a scheduler clock (``01:15:00``), or a bare
#: count of seconds (``4500``).
_DURATION = re.compile(r"^(?:\d+[smhd])+$")
_DURATION_TERM = re.compile(r"(\d+)([smhd])")
_DURATION_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_CLOCK = re.compile(r"^(\d+):([0-5]\d)(?::([0-5]\d))?$")


def duration_refusal(value: object) -> str:
    """The one message every caller gives a duration it cannot read."""
    return (
        f"duration {value!r} is not readable; write one or more integers each "
        "followed by s, m, h or d (such as 25m or 1h30m), a clock (01:15:00), or "
        "a number of seconds (4500)"
    )


STALL_BUDGET_MULTIPLE = 2

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _deliverable_conjunction(goal: str) -> str | None:
    """Return the separator that introduces another deliverable, if any.

    Every separator — a semicolon, "then", "and", "&" or "plus" — opens a
    second deliverable only when the clause that follows it begins with its own
    action verb. Otherwise it joins parts of the one deliverable, which is
    where a semicolon between two objects and one verb over several objects
    both belong.

    The leading token is read whole, so a hyphenated compound whose first word
    happens to be an action verb ("verify-gate", "run-book") is the noun the
    author wrote rather than that verb opening a clause.
    """
    lowered = f" {goal.lower()} "
    for candidate in _DELIVERABLE_CONJUNCTIONS:
        for remainder in lowered.split(candidate)[1:]:
            first_token = re.match(r"\s*([a-z][a-z0-9-]*)", remainder)
            if first_token and first_token.group(1) in _DELIVERABLE_ACTIONS:
                return candidate
    return None


# Recognised on the first line of a worker report. A stuck worker owes a
# decision brief, not a plea, so the four fields below are all required.
NEEDS_HELP_MARKER = "NEEDS-HELP:"
NEEDS_HELP_FIELDS = ("tried", "options", "leaning", "cost-if-wrong")

# The summary reflex: one habit, four axes, used at every occasion.
SUMMARY_AXES = ("WHAT", "WHY", "HOW", "WHEN")

# A resolved followup outcome may close the chain instead of naming the next
# step, but it has to say so — silence is the failure this recognises.
CHAIN_CLOSED_MARKERS = ("no followup", "no follow-up", "no-followup")


class CrewError(Exception):
    """A dispatch cannot proceed, and the message says what to fix."""


# The three answers a process-liveness question can give about a live pointer's
# worker. Only ``gone`` may release a member; the other two refuse it. ``unknown``
# is a distinct answer rather than a synonym for ``gone`` because the crew config
# home is shared across login nodes, so a pid read on the wrong host, or a pointer
# written before its worker was spawned, fabricates both verdicts — releasing on
# either double-dispatches a member whose worker may be alive elsewhere. A stored
# phase is not an answer to this question: a run that has recorded a terminal end
# has not shown that its worker stopped writing, and a launch onto a member whose
# session still has a live writer dies at launch.
MEMBER_LIVENESS_ALIVE = "alive"
MEMBER_LIVENESS_GONE = "gone"
MEMBER_LIVENESS_UNKNOWN = "unknown"


@dataclass(frozen=True)
class MemberInFlightVerdict:
    """Whether a live pointer blocks its member, and the liveness observed.

    ``blocks`` is the guard's answer; ``liveness`` is which of the four states
    above it was taken from, so a caller can report which observation refused
    the dispatch rather than reporting the phase field that did not decide it.
    """

    blocks: bool
    liveness: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "blocks": self.blocks,
            "liveness": self.liveness,
            "reason": self.reason,
        }


def _member_worker_liveness(pointer: Mapping[str, Any]) -> tuple[bool | None, str]:
    """Judge whether a pointer's worker can still write, and why.

    The rule lives in one place: :func:`reckon.crew.claims._worker_liveness`
    already answers the pid-and-host question for the claim surfaces, so this
    guard consults it rather than restating the host comparison differently. The
    import is deferred because claims imports this module at load time.

    ``True`` means the worker is running, ``False`` means it is proven stopped on
    this host, and ``None`` means the question cannot be answered here. Every
    non-``False`` answer blocks, so a foreign launching host and a pointer with
    no recorded pid are both closed rather than assumed dead.

    A pid that can never name a worker is separated out before the probe,
    because the kernel gives pid 0 and every negative number to no process a
    launch could have produced: ``os.kill(0, 0)`` tests the caller's own process
    group and answers about the reader, and a record carrying such a value is a
    launch that produced no worker at all. That record blocks nothing -- there
    is no writer to collide with -- and it is not the same shape as a pointer
    written before its worker spawned, which carries no pid and stays with the
    probe as unanswerable.
    """
    from reckon.crew.claims import _worker_liveness

    pid = pointer.get("pid")
    if pid is not None and (
        isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
    ):
        return False, ""
    return _worker_liveness(pointer)


def member_in_flight_verdict(pointer: Mapping[str, Any]) -> MemberInFlightVerdict:
    """Report whether a live pointer still blocks the member that owns it.

    The answer is taken from process liveness, never from the phase alone: a
    running worker blocks, a worker proven gone on this host releases, and a
    liveness that cannot be established here blocks and is reported as
    ``unknown`` rather than as death. A stored terminal phase is not proof the
    worker stopped — the run reaching an end and the process releasing the
    session are different facts — and trusting the phase is how a dispatch
    launches onto a member whose session still has a live writer, where the
    backend's single-writer store then kills the launch before its first turn.
    The manifest is deliberately not consulted either — a delivered run and an
    abandoned one are told apart by whether a process is still running, never by
    what a worker wrote about itself, and a phase field that lags a finished
    worker is exactly the stale reading this predicate replaces.
    """
    alive, reason = _member_worker_liveness(pointer)
    if alive is True:
        return MemberInFlightVerdict(
            blocks=True, liveness=MEMBER_LIVENESS_ALIVE, reason=reason
        )
    if alive is False:
        return MemberInFlightVerdict(
            blocks=False,
            liveness=MEMBER_LIVENESS_GONE,
            reason="its worker process is gone on this host",
        )
    return MemberInFlightVerdict(
        blocks=True,
        liveness=MEMBER_LIVENESS_UNKNOWN,
        reason=reason or "its worker liveness could not be established",
    )


def refuse_member_in_flight(member: str, pointer: Mapping[str, Any]) -> None:
    """Refuse the dispatch when the pointer still blocks ``member``.

    The refusal names the liveness it observed, so a coordinator reading the
    refusal can tell a running worker from an unprovable one without re-reading
    the pointer.
    """
    verdict = member_in_flight_verdict(pointer)
    if verdict.blocks:
        raise MemberInFlight(
            member,
            str(pointer.get("run_id") or "unknown"),
            verdict=verdict,
        )


class MemberInFlight(CrewError):  # noqa: N818 - public refusal name
    """A roster member already owns a live, non-terminal run."""

    def __init__(
        self,
        member: str,
        run_id: str,
        *,
        verdict: MemberInFlightVerdict | None = None,
    ) -> None:
        self.member = member
        self.run_id = run_id
        self.verdict = verdict
        detail = ""
        if verdict is not None:
            detail = f" — {verdict.liveness}: {verdict.reason}"
        super().__init__(
            format_refusal(
                "D16",
                f"crew member {member!r} already holds in-flight run {run_id!r}{detail}",
            )
        )


class ScopeConflict(CrewError):  # noqa: N818 - public refusal name
    """A live run already claims a containing or contained write path."""

    def __init__(
        self,
        *,
        run_id: str,
        node_id: str,
        candidate_path: str,
        claimed_path: str,
    ) -> None:
        self.run_id = run_id
        self.node_id = node_id
        self.candidate_path = candidate_path
        self.claimed_path = claimed_path
        super().__init__(
            format_refusal(
                "D12",
                f"write scope {candidate_path!r} conflicts with live claim "
                f"{claimed_path!r} held by run {run_id!r} (node {node_id!r})",
            )
        )


class UnreconciledRuns(CrewError):  # noqa: N818 - public refusal name
    """Finished worker records must be reconciled before more work starts."""

    def __init__(self, runs: Iterable[Mapping[str, Any]], grace: str) -> None:
        self.runs = [dict(run) for run in runs]
        self.grace = grace
        actions = "\n".join(
            f"- {run['run_id']}: {run['next_action']}" for run in self.runs
        )
        super().__init__(
            format_refusal(
                "D11",
                f"project has {len(self.runs)} unreconciled run(s) older than the "
                f"{grace} grace:\n{actions}\n"
                "reconcile each run, or pass --allow-unreconciled-runs to record "
                "an explicit waiver on the new run",
            )
        )


def dispatch_invocation_shape(*, project: str, role: str = "investigate") -> str:
    """Compose the crew-dispatch invocation shape a refusal can teach.

    A refusal that names the family of command to run costs one retry; a bare
    "no" costs a diagnosis. Angle-bracket placeholders mark what only the
    live plan and the caller's own work list can resolve — a refusal raised
    outside dispatch has no section, goal, or done-when to fill in, only the
    project and the role the redirected work belongs to.
    """
    return (
        f"reckon crew dispatch --project {project} --plan <slug> "
        f"--section <section> --role {role} --node <node> "
        '--goal "<one deliverable>" --done-when "<measure>" '
        "--write-path <path> --time-budget <duration> --session <session>"
    )


class WatcherRequired(CrewError):  # noqa: N818 - public refusal name
    """A dispatch needs a producer, and a reader for the dispatching session.

    Two distinct failures answer to the same fix, so they share one type. A
    project with no producer writes no transitions at all; a project whose
    producer is read by nobody in *this* session writes them where this
    coordinator will never look. The second is the one that kept happening,
    because every liveness field a caller could read — ``watcher_live``,
    ``seat_held`` — is project-global and reads true while the caller is deaf.
    """

    def __init__(
        self,
        project: str,
        watch: Mapping[str, Any],
        *,
        session: str | None = None,
    ) -> None:
        self.project = project
        self.watch = dict(watch)
        self.session = session
        attach = watch.get("attach_line") or "reckon crew follow"
        # The repair for a project with no watcher process is the command that
        # starts one as a durable service, taken from the watcher's own state
        # rather than composed here — one definition, so a better remedy reaches
        # every refusal without a second copy to keep in step.
        ensure = watch["ensure_line"]
        if session is None:
            super().__init__(
                format_refusal(
                    "D13",
                    f"project {project!r} has no live crew watcher process; start "
                    f"one with `{ensure}`, which is safe to run against a watcher "
                    f"that is already up, then attach this session to it with "
                    f"`{attach}` as a per-line monitor -- a live seat is "
                    "project-global and does not by itself deliver anything to the "
                    "session that dispatched. Or pass --no-watch to record an "
                    "explicit waiver for a synchronous dispatch",
                )
            )
            return
        delivery = str(watch.get("follower", {}).get("delivery") or "none")
        cause = (
            f"its follower writes to a {delivery}, which nothing reads until "
            "the command exits -- and a follower does not exit"
            if delivery == "file"
            else "it has no registered follower"
        )
        super().__init__(
            format_refusal(
                "D13",
                f"session {session!r} would not hear this run finish: {cause}. "
                f"Arm `{attach}` with the harness primitive that reports each line "
                "as it is written -- named for this host in reckon-build "
                "references/orchestrator-harness/<harness>.md -- then dispatch "
                "again. A copied-but-wrongly-armed line is the common case: the "
                "command is right and its lines still end where nothing reads "
                "them. A live seat is project-global and wake delivery is "
                "session-local, so `watcher_live` being true says nothing about "
                "this session. Or pass --no-watch to waive delivery for a "
                "synchronous dispatch",
            )
        )


class BudgetHold(CrewError):  # noqa: N818 - public refusal name
    """A wave is held on budget rather than failed.

    A distinct type because the two outcomes call for opposite responses: a
    malformed node is reshaped, while a held one is left exactly as it is and
    retried after the reported reset. Nothing was created, nothing failed, and
    the node stays ready — so a caller that cannot tell these apart either
    rewrites work that was fine or abandons work that was only waiting.
    """

    def __init__(self, verdict: Mapping[str, Any]) -> None:
        self.verdict = dict(verdict)
        super().__init__(
            format_refusal(
                "D10",
                f"wave held on budget for backend {verdict.get('backend')!r} — "
                f"{verdict.get('reason')}",
            )
        )


def _rendered_context_detail(verdict: Mapping[str, Any]) -> str | None:
    """Return routing's own rendering of the fit, or None when it carries none.

    The figures and the dominant-term wording are rendered once, by routing, so
    the line dispatch prints and the payload a reader inspects cannot drift
    apart: the printed line is that rendering rather than a sentence assembled
    beside it. A verdict built without the fit it came from -- a hand-built
    refusal, or one that fell through on another measure -- has nothing to
    borrow, and the caller states the figures it does carry.
    """

    from reckon.crew.routing import _context_refusal_detail

    context_fit = verdict.get("context")
    if not isinstance(context_fit, Mapping):
        return None
    return _context_refusal_detail(context_fit)


def _context_refusal_recommendation(verdict: Mapping[str, Any]) -> str:
    """Return the split-or-reroute remedy a context refusal carries.

    The routing verdict builds this recommendation itself; reading it back keeps
    the message and the structured payload the same sentence. A verdict that
    arrives without one still gets the remedy, from the same estimate, so the
    constructor stays total for callers that build the fields by hand.
    """
    recommendation = verdict.get("recommendation")
    if recommendation:
        return str(recommendation)
    return format_refusal(
        "D08",
        "split the node or route it to a backend with at least "
        f"{verdict['estimated_tokens']} usable input tokens",
    )


class CompetenceLimit(CrewError):  # noqa: N818 - public refusal name
    """A node must be split before this worker configuration can run it."""

    def __init__(self, verdict: Mapping[str, Any]) -> None:
        # The verdict is preserved exactly as built, reason included: a real
        # refusal and the dry run that previewed it must be the same payload,
        # or the preview answers a question the dispatch does not. The message
        # names the measure that actually refused the node: a context window is
        # a token budget, and rendering it as neutral-hour fields states a
        # horizon nobody measured and sends the reader to the wrong remedy.
        self.verdict = dict(verdict)
        if str(verdict.get("reason") or "") == "context-window-exceeded":
            rendered = _rendered_context_detail(verdict)
            figures = (
                f"node context estimate {verdict['estimated_tokens']} usable input "
                f"tokens exceeds the {verdict['window_tokens']} token window by "
                f"{verdict['shortfall_tokens']} tokens"
            )
            detail = (
                f"{rendered}; {_context_refusal_recommendation(verdict)}"
                if rendered is not None
                else f"{figures}; {_context_refusal_recommendation(verdict)}"
            )
        else:
            detail = (
                f"node estimate {verdict['estimated_hours']} worker-hours exceeds "
                f"the {verdict['competence_horizon_hours']} worker-hour competence "
                f"horizon after speed adjustment; split into nodes no larger than "
                f"{verdict['target_size_hours']} worker-hours"
            )
        super().__init__(format_refusal("D08", detail))


class PlanVisibilityError(CrewError):
    """The worker's base ref cannot show the named plan section."""

    def __init__(self, detail: str) -> None:
        super().__init__(format_refusal("D05", detail))


class PlanReviewMissingError(CrewError):
    """The plan carries no answered review of the content about to be built."""

    def __init__(self, detail: str) -> None:
        super().__init__(format_refusal("D23", detail))


# ── Placement requirements ──────────────────────────────────────────────────


def _placement_target(placement: Mapping[str, Any] | None) -> str:
    """Name where a placement sends its workers, for a refusal to quote.

    The target is read from the scheduler options the placement declares rather
    than from a site reckon knows, because a partition name is user data.
    """
    for option in (placement or {}).get("options") or ():
        text = str(option)
        for prefix in ("--partition=", "-p"):
            if text.startswith(prefix) and len(text) > len(prefix):
                return text[len(prefix) :].lstrip("=").strip()
        if text == "-p":
            continue
    return "the target node"


def placement_requirement_node_local(
    *,
    backend: str,
    placement: Mapping[str, Any] | None,
    name: str,
    path: str,
) -> str:
    """Refuse a requirement that lives on per-node storage.

    This one gets its own sentence because it fails silently rather than
    loudly: the path exists on the dispatcher, so nothing is wrong at launch,
    and the worker dies on a node where the same path names different bytes or
    nothing at all. The remedy is a path on shared storage, not a retry.
    """
    return format_refusal(
        "D22",
        f"backend {backend!r} places its workers on {_placement_target(placement)} "
        f"but requirement {name!r} names {path!r}, which is per-node storage: it "
        "exists on this dispatcher and not on the node the worker runs on, so "
        "the launch would succeed and the worker would then fail on a path that "
        "reads as present and is not. Point the requirement at the shared "
        "filesystem, or write the worker's scratch there",
    )


def placement_requirement_unmet(
    *,
    backend: str,
    placement: Mapping[str, Any] | None,
    name: str,
    detail: str,
) -> str:
    """Refuse a requirement the target node cannot satisfy."""
    return format_refusal(
        "D22",
        f"backend {backend!r} places its workers on {_placement_target(placement)} "
        f"but requirement {name!r} is not visible from there: {detail}",
    )


def placement_query_undeclared(
    *,
    backend: str,
    scheduler: str,
) -> str:
    """Refuse a placement that names a wrapper it does not say how to ask.

    A placement without a query is not merely less informative: the liveness
    read falls through to a pid that belongs to the scheduler client on another
    host, so a job that ended and a worker that is running are told apart by
    nothing. Declaring the query beside the wrapper is what makes following a
    placement the wrapper's own fact rather than a table in reckon.
    """
    return format_refusal(
        "D22",
        f"backend {backend!r} declares placement wrapper {scheduler!r} but no "
        "state_query and reason_query, so reckon cannot ask that scheduler about "
        "the jobs it starts and a placed run's liveness would fall back to a pid "
        "on the wrong host. Declare both queries beside the wrapper, with the job "
        "id spelled as the {job} token",
    )


# ── Node definition and the task contract ───────────────────────────────────


def _json_ready(value: Any) -> Any:
    """Return one node field value as a deep copy of its JSON-ready data.

    Every nested list and mapping is copied as well as the outer one, so a
    reader of the serialised node holds nothing that reaches the node's own
    collections.
    """
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    return value


@dataclass
class TaskNode:
    """One dispatchable unit of work, before it is judged well-formed.

    The node carries no plan prose. ``plan`` and ``section`` point at the live
    plan, which owns context, decisions, evidence inputs and constraints; the
    node adds only what cannot live there — this run's scope, budget, measure
    and delivery path. A node may instead carry a ``brief``: a stored text file
    served as its semantic authority with no committed plan behind it. The
    brief's digest and its stored copy are filled by dispatch, so ``brief``
    alone is what a caller sets and ``brief_sha256``/``brief_path`` record what
    the worker actually read.
    """

    id: str
    goal: str
    plan: str
    section: str = ""
    after: list[str] = field(default_factory=list)
    # When set, ``after`` is the whole of what the request waits on: the
    # section's declared waits, the plan's ``depends_on`` and the section's
    # gates are not inherited. A section's waits describe its own deliverable,
    # not every node filed under it, so a coordinator can file a small
    # correction beside a section without parking it behind work it does not
    # need. The section is still recorded for routing, landing and the plan's
    # review gate.
    waits_only_after: bool = False
    brief: str = ""
    brief_sha256: str = ""
    brief_path: str = ""
    role: str = "implement"
    spec_level: str = ""
    done_when: str = ""
    write_paths: list[str] = field(default_factory=list)
    regenerate_paths: list[str] = field(default_factory=list)
    anchor_paths: list[str] = field(default_factory=list)
    time_budget: str = ""
    # The resolved fence is a sizing reference. Record budgets above it beside
    # an optional explanation so pointers and ledger rows retain the context.
    over_fence_reason: str = ""
    over_fence_note: str = ""
    manifest_path: str = ""
    negative_control: str = ""
    # The command the plan section declares its nodes are measured with. Empty
    # leaves the project's armed command in place. Carried on the node because
    # the dispatch writes it into the run's gate declaration before a worker
    # exists, so both the worker's brief and the lander's arms read one command.
    gate_command: str = ""
    # The MCP set this node's worker connects to, named by the plan section or
    # the brief that dispatched it and resolved against the flight's declared
    # sets. Empty names no set, so the worker gets the flight's default list or
    # none at all. Carried on the node rather than in the prompt because it is
    # a fact the launch acts on: it decides which servers the harness starts.
    mcp_set: str = ""
    estimated_hours: float | None = None
    requires_decisions: list[str] = field(default_factory=list)
    peer_scopes: dict[str, list[str]] = field(default_factory=dict)
    images: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    compares_with: str = ""
    admission_findings: list[dict[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Fold a regenerated path into the write scope it is claimed under.

        A regenerated path is overwritten wholesale, so it is a write path for
        every scope purpose: claimed against a peer, refused with a
        scope-conflict, and counted as written by promotion. Recording it in the
        write scope here makes that true at the type level rather than at each
        consumer, which is also why the estimator can still charge it by its own
        reference cost -- the regenerated set names which write paths are
        regenerated.
        """
        claimed = self.write_paths
        for path in self.regenerate_paths:
            if path not in claimed:
                claimed.append(path)

    def as_dict(self) -> dict[str, Any]:
        """Return the node as JSON-ready data, carrying every declared field.

        The queued dispatch path stores this dict and rebuilds the node from it
        at launch, so a field this method omits is a field the launched worker
        never sees. The field list is the dataclass's own: a field added to
        ``TaskNode`` is carried without a second list to keep in step with it.
        """
        return {
            spec.name: _json_ready(getattr(self, spec.name)) for spec in fields(self)
        }


def normalize_section(value: str) -> str:
    """Return the canonical spelling for a numbered plan section."""
    return ledger.normalize_section(value)


@dataclass
class NodeValidation:
    """The verdict on one node, naming every property it failed."""

    ok: bool
    findings: list[dict[str, str]] = field(default_factory=list)

    @property
    def failed_properties(self) -> list[str]:
        return [finding["property"] for finding in self.findings]

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "properties": list(NODE_PROPERTIES),
            "findings": [dict(sorted(f.items())) for f in self.findings],
        }


def parse_duration(value: object) -> int:
    """Return a duration in seconds, or raise naming the accepted notation.

    One or more integer-plus-unit runs may be written together and are summed,
    so ``1h30m`` is the same ninety minutes as ``90m``. A scheduler clock
    (``01:15:00``) and a bare count of seconds (``4500``) read to the same
    figure, so every caller accepts exactly the forms every other caller does.
    """
    if isinstance(value, bool):
        raise CrewError(duration_refusal(value))
    if isinstance(value, (int, float)):
        seconds = int(value) if value >= 0 else None
    else:
        text = str(value).strip()
        if _DURATION.match(text):
            seconds = sum(
                int(count) * _DURATION_SECONDS[unit]
                for count, unit in _DURATION_TERM.findall(text)
            )
        elif _DURATION_CLOCK.match(text):
            clock = _DURATION_CLOCK.match(text)
            seconds = (
                int(clock.group(1)) * 3600
                + int(clock.group(2)) * 60
                + int(clock.group(3) or 0)
            )
        else:
            seconds = int(text) if text.isdigit() else None
    if seconds is None:
        raise CrewError(duration_refusal(value))
    return seconds


# A role that may not write repository source is refused the moment it declares
# a path outside its own delivery roots — at dispatch, before any worktree
# exists — rather than at promotion where the worker time is already spent. The
# role's own dispatched default is its run directory, which lies outside the
# repository, so only a scope that reaches into source, or away from the
# delivery roots entirely, is refused.
REPOSITORY_WRITE_RESTRICTED_ROLES = frozenset({"test"})


def role_may_write_repository_paths(role: str) -> bool:
    """Return whether a single role may alter paths inside the repository.

    A verifier reads the repository it grades but writes only its own run
    directory — manifest, report and logs — which live outside it, so a role
    that cannot write source is refused when its declared scope reaches into
    the repository. Every other role dispatches into the repository and is
    never refused here. One spelling serves both the dispatch validation and
    the promotion refusal, so a run that predates the earlier gate is caught
    later by the same rule rather than by a copy that has drifted from it.
    """
    return str(role or "").strip() not in REPOSITORY_WRITE_RESTRICTED_ROLES


def _dispatch_repository() -> Path:
    """Return the repository a dispatch-time scope check judges paths against.

    The check runs before any worktree exists, so the only checkout a caller's
    paths can be compared with is the one its working directory belongs to —
    and a linked worktree answers with the repository it was cut from, so two
    spellings of one repository do not read as two.
    """
    working = Path.cwd()
    return repository_identity(working) or working.resolve()


def _delivery_write_roots(manifest_path: str = "") -> tuple[Path, ...]:
    """Return the roots a restricted role's delivery may use outside the repository.

    The node's own run directory, the shared reports root, and the manifest it
    documents when that lies elsewhere are the paths a read-only role writes.
    They are enumerated here so the refusal can name the list it matched a
    declared path against rather than describe a conclusion drawn from it.
    """
    from reckon.crew.runs import reports_dir, runs_dir

    roots: list[Path] = [runs_dir(), reports_dir()]
    manifest = Path(str(manifest_path or "")).expanduser()
    if manifest.is_absolute():
        roots.append(manifest)
    return tuple(root.resolve() for root in roots)


def _compose_write_scope_refusal(
    role: str,
    repository_paths: list[str],
    outside_roots: list[str],
    *,
    repository: Path,
    delivery_roots: tuple[Path, ...],
) -> str:
    """Compose the refusal for a declared scope a role may not write.

    The two cases are separated because they call for opposite corrections. A
    path inside the repository is a scope error only an implement node
    resolves. A path outside every delivery root is a path to move under one of
    the roots this role does have, which is not a repository path at all. Each
    clause names the list it was matched against, so the message reports the
    check that was made rather than a claim about where the path lives.
    """
    clauses: list[str] = []
    if repository_paths:
        verb = "resolves" if len(repository_paths) == 1 else "resolve"
        clauses.append(
            f"{', '.join(repository_paths)} {verb} inside the repository "
            f"{repository}; a verifier writes only its manifest, report and "
            "logs, which live outside it — dispatch an implement node for "
            "source edits"
        )
    if outside_roots:
        verb = "is" if len(outside_roots) == 1 else "are"
        declared = ", ".join(outside_roots)
        roots = ", ".join(str(root) for root in delivery_roots)
        clauses.append(
            f"{declared} {verb} outside the repository {repository} and "
            f"outside every delivery root this role may write ({roots}); "
            "declare the path under one of those roots, or dispatch an "
            "implement node when the work changes the worktree"
        )
    return f"role {role!r} may not write repository paths — " + "; ".join(clauses)


def write_scope_refusal(node: TaskNode) -> str | None:
    """Return the refusal for a declared write scope a role may not hold.

    A path admitted by the role's delivery roots is left alone. A repository
    path and a path outside every delivery root are refused, and are kept apart
    in the refusal because only the first of them is a path inside the
    repository — a caller correcting a scratch path is not being asked to hand
    source edits to an implement node.
    """
    repository = _dispatch_repository()
    delivery_roots = _delivery_write_roots(node.manifest_path)
    repository_paths: list[str] = []
    outside_roots: list[str] = []
    for raw in node.write_paths:
        declared = Path(str(raw)).expanduser()
        if not declared.is_absolute():
            # A relative path resolves against the worker's checkout and has
            # nowhere else to go, so it is a repository path by construction.
            repository_paths.append(str(raw))
            continue
        resolved = declared.resolve()
        if any(resolved.is_relative_to(root) for root in delivery_roots):
            continue
        if resolved.is_relative_to(repository):
            repository_paths.append(str(raw))
        else:
            outside_roots.append(str(raw))
    if not repository_paths and not outside_roots:
        return None
    return _compose_write_scope_refusal(
        node.role,
        repository_paths,
        outside_roots,
        repository=repository,
        delivery_roots=delivery_roots,
    )


# ── A node that writes a check declares the mutation it fails against ───────

# The node-record field carrying the declaration, and the word that exempts a
# check from having one. Both are named here so a refusal and the reader of a
# ledger row quote one spelling rather than composing a second.
NEGATIVE_CONTROL_FIELD = "negative_control"
NEGATIVE_CONTROL_NONE = "none"

# A write path is a test file when its basename follows the test-naming
# convention or an enclosing directory names the test tree. The suffix set is
# the languages this repository tests in; a path that matches none of them is
# not treated as a check, because the trigger is a file a reader would
# recognise as a test rather than a substring guess.
_TEST_DIRECTORY_NAMES = frozenset({"test", "tests"})
_TEST_FILE_RE = re.compile(
    r"^(?:test_.+|.+_test|.+\.test|.+\.spec)\.(?:py|sh|js|jsx|ts|tsx|mjs|cjs)$"
)


# pytest's own default ``python_files``, which this repository does not
# override. It is deliberately narrower than ``_TEST_FILE_RE``: that pattern
# decides whether a node is writing a check, while this one decides whether
# pytest can run the file at all. A ``.test.py`` or ``.spec.py`` module, a
# fixture and a helper are all part of a check, and none of them is collected.
_COLLECTIBLE_TEST_FILE_RE = re.compile(r"^(?:test_.*|.*_test)\.py$")


def is_test_path(path: str) -> bool:
    """Return whether a declared write path names a test file.

    This is the trigger the dispatcher evaluates without reading prose: a node
    whose scope includes a test file is writing a check, and a check that cannot
    fail for the reason it was written is a guard that reports a protection it
    does not provide.
    """
    parts = Path(str(path)).parts
    if not parts:
        return False
    if any(part.lower() in _TEST_DIRECTORY_NAMES for part in parts[:-1]):
        return True
    return bool(_TEST_FILE_RE.match(parts[-1].lower()))


def is_collectible_test_path(path: str) -> bool:
    """Return whether pytest's default collection would run this path as a test.

    A suite command hands its arguments to pytest, so a path only belongs in one
    when pytest can collect a test from it. ``is_test_path`` answers a different
    question — whether a node is writing part of a check — and a fixture under
    ``tests/`` answers yes to that and no to this. Naming the fixture in the
    command makes pytest exit on a usage error, so an arm that never ran reads
    as one that collected nothing.

    The basename is matched exactly rather than lowered, because pytest matches
    its patterns case-sensitively: admitting a case variant would name a file
    pytest then refuses.
    """
    parts = Path(str(path)).parts
    if not parts:
        return False
    return bool(_COLLECTIBLE_TEST_FILE_RE.match(parts[-1]))


def declares_negative_control(node: TaskNode) -> bool:
    """Return whether a node carries a negative-control declaration."""
    return bool(str(node.negative_control or "").strip())


def negative_control_writes_a_check(node: TaskNode) -> bool:
    """Return whether a node writes a check and declares no negative control.

    A check is written when a declared write path is a test file. A node that
    declares no write paths has no fence to read, so the check it writes is the
    test file its done-when names: the measure is the same one, read from the
    same field the measure itself is stated in.
    """
    if declares_negative_control(node):
        return False
    if node.write_paths:
        return any(is_test_path(path) for path in node.write_paths)
    return bool(_done_when_test_paths(node.done_when))


def negative_control_is_none(declaration: str) -> bool:
    """Whether a declaration states that no mutation applies, rather than one."""
    head = str(declaration or "").strip().split(":", 1)[0].strip()
    return head.lower() == NEGATIVE_CONTROL_NONE


def negative_control_reason(declaration: str) -> str:
    """Return the reason carried beside a ``none`` declaration, if any."""
    text = str(declaration or "").strip()
    head, separator, rest = text.partition(":")
    if not separator or str(head).strip().lower() != NEGATIVE_CONTROL_NONE:
        return ""
    return rest.strip()


def _done_when_test_paths(done_when: str) -> list[str]:
    """Return the test paths a node's done-when names, in the order named.

    The pattern is the repository's one owner of "a test path a text names" —
    the one the repair round grants a test from — so a node's measure and a
    review's remedy recognise the same set. A second rule written here would
    drift the moment that one moves.
    """
    from reckon.crew.recovery_repair_dispatch import _TEST_PATH_PATTERN

    return [match.group(0) for match in _TEST_PATH_PATTERN.finditer(done_when)]


def negative_control_finding(node: TaskNode) -> dict[str, str] | None:
    """Compose the dispatch refusal for a check written without a negative.

    The declaration is a structured field rather than a phrase mined out of the
    done-when, so the refusal has something exact to name and a brief author
    knows what to write. ``none`` is a declaration too, and carries the reason
    it applies, so the escape is explicit rather than silent.
    """
    if not negative_control_writes_a_check(node):
        return None
    test_paths = sorted(str(path) for path in node.write_paths if is_test_path(path))
    if test_paths:
        trigger = (
            f"the node's write paths include a test file ({', '.join(test_paths)})"
        )
    else:
        trigger = (
            "the node's done-when names a test file "
            f"({', '.join(_done_when_test_paths(node.done_when))})"
        )
    return {
        "property": NEGATIVE_CONTROL_FIELD,
        "detail": (
            f"{trigger}, "
            f"so it writes a check, but its {NEGATIVE_CONTROL_FIELD} field declares "
            "no mutation that check must fail against; name the mutation in that "
            f"field, or declare it as `{NEGATIVE_CONTROL_NONE}: <reason>` when no "
            "mutation could be applied without disabling the system"
        ),
    }


# ── A gate population names files the repository has ────────────────────────

# The finding name for a gate population the repository cannot resolve. It is
# not one of the eight contract properties: those judge the node's own
# definition, while this judges the working tree the node will run in, so a
# reader can tell a malformed node from a misdirected one.
GATE_POPULATION_FIELD = "gate-population"

# A gate population is a repository-relative token that names a SET of files,
# which is what a glob metacharacter spells. The token needs at least one path
# separator, so a prose word cannot be read as a population. A single literal
# path is a file claim rather than a population, and one the repository lacks
# fails loudly inside the worker's own gate run, so it is not this finding's
# subject; a glob matching nothing is, because it silently narrows the set the
# gate was meant to cover. Beyond that the spelling is never judged: the
# question put to the repository is whether it holds a match.
_GATE_POPULATION = re.compile(
    r"(?<![\w.*?\[\]{}/-])([\w.*?\[\]{}-]+(?:/[\w.*?\[\]{}-]+)+)"
)
_GATE_POPULATION_IS_A_SET = re.compile(r"[?*\[]")


def gate_population_patterns(gate_command: str) -> list[str]:
    """Return the population patterns a gate command names, deduplicated.

    Order is preserved so a refusal reads in the order the brief wrote them.
    """
    seen: dict[str, None] = {}
    for match in _GATE_POPULATION.finditer(str(gate_command or "")):
        # Trailing sentence punctuation belongs to the prose around the token,
        # not to the pattern the repository is asked about.
        token = match.group(1).rstrip(".,;:)\"'")
        if not token or token.startswith("/"):
            continue
        if _GATE_POPULATION_IS_A_SET.search(token):
            seen.setdefault(token, None)
    return list(seen)


def _gate_population_matches(repository: Path, pattern: str) -> bool:
    """Whether the repository's working tree holds at least one match.

    The store answers the question, so a pattern the glob engine cannot parse is
    admitted rather than refused: an unreadable query is not evidence of
    absence, and refusing one would reject a pattern for its spelling.
    """
    import glob as _glob

    try:
        return bool(_glob.glob(str(repository / pattern), recursive=False))
    except (ValueError, OSError):
        return True


def _population_covers_a_declared_write_path(pattern: str, declared: set[str]) -> bool:
    """Whether a gate population resolves against a path this node will write.

    A node that creates the files its own gate runs names them in the gate
    command before they exist, so the pattern is asked of the store the node is
    about to extend: each declared write path is matched against the pattern as
    a glob. That is the door the exemption leaves open, so a node writing its
    own evidence population is not refused for an absence it is there to fill.
    """
    import fnmatch

    return any(fnmatch.fnmatchcase(path, pattern) for path in declared if path)


def gate_population_finding(
    node: TaskNode, *, repository: str | Path
) -> dict[str, str] | None:
    """Compose the dispatch refusal for a gate population the repository lacks.

    The gate command is the node's own measure — the check the brief tells the
    worker to run — and the populations it names are evidence about what was run.
    A population matching no file is caught here, where it costs a refusal,
    rather than inside the worker, where it costs the worker's judgement about
    which substitute the coordinator meant. The repository is asked whether it
    holds a match; the pattern's spelling is never the subject.
    """
    repository_path = Path(repository)
    declared = {
        str(path).strip().strip("/") for path in node.write_paths if str(path).strip()
    }
    missing = [
        pattern
        for pattern in gate_population_patterns(node.done_when)
        if not _population_covers_a_declared_write_path(pattern, declared)
        and not _gate_population_matches(repository_path, pattern)
    ]
    if not missing:
        return None
    named = ", ".join(missing)
    return {
        "property": GATE_POPULATION_FIELD,
        "detail": (
            f"the gate command names {named}, and the repository "
            f"{repository_path} holds no file matching "
            + ("that pattern" if len(missing) == 1 else "those patterns")
            + "; name a population the repository has, or add the path to the "
            "node's write paths when this node creates it"
        ),
    }


# ── A brief run names the plan whose product it changes ─────────────────────

# The finding name for a brief implementing dispatch that names no owner. This
# judges the call a coordinator made rather than a property of the node, so it
# is composed here beside the other findings but is not one of the contract
# properties and is called by the dispatch entry alone: the production callers
# that re-dispatch, re-resolve or re-lane an existing run have no owner left to
# choose, and must neither refuse it nor invent a value for it.
BRIEF_PLAN_OWNER_FIELD = "brief-plan-owner"


def brief_owner_state(
    *,
    brief: str,
    plan: str,
    role: str,
    plan_link: str,
    unplanned_reason: str,
) -> tuple[bool, str]:
    """Return whether a brief run owes a plan owner, and the role that owes it.

    A brief implementing run has no plan section to move, so nothing joins its
    product change to a plan unless the run itself names that owner, as a plan
    link or as an unplanned reason. The first value says whether the rule asks
    this run for an owner at all — false for a run with no brief, a run that
    names a plan, and a role that executes no section — and the second names the
    executing role when an owner is owed and no discharge was given, empty when
    one was.

    Two values rather than one because the callers need different facts from the
    same rule: the dispatch refusal only asks whether an owner is owed, while
    landing also records the discharge it accepted, and a discharge the rule
    never asked for must not be written to the row. The dispatch refusal and the
    landing refusal read this one rule, so they cannot come to disagree about
    which runs owe an owner.
    """
    if not str(brief or "").strip():
        return False, ""
    if str(plan or "").strip():
        return False, ""
    executable = str(role or "").strip()
    if executable not in EXECUTABLE_SECTION_ROLES:
        return False, ""
    if str(plan_link or "").strip() or str(unplanned_reason or "").strip():
        return True, ""
    return True, executable


def brief_plan_owner_finding(
    node: TaskNode,
    *,
    plan_link: str = "",
    unplanned_reason: str = "",
) -> dict[str, str] | None:
    """Compose the dispatch refusal for a brief run that names no plan owner.

    A brief implementing run has no plan section to move, so nothing joins its
    product change to a plan unless the dispatch says so. Landing refuses to
    promote one without either a plan link or an unplanned reason, and meeting
    that refusal after the work is done costs the coordinator the whole node,
    so the same two flags are asked for at the call that dispatches it. A plan
    run and a non-executable role name their owner elsewhere; a brief beside a
    plan section is briefed plan work, and the plan it names is its owner. None
    of them needs either flag.
    """
    role = brief_owner_state(
        brief=node.brief,
        plan=node.plan,
        role=node.role,
        plan_link=plan_link,
        unplanned_reason=unplanned_reason,
    )[1]
    if not role:
        return None
    return {
        "property": BRIEF_PLAN_OWNER_FIELD,
        "detail": (
            f"this {role}-role brief dispatch names neither a plan link nor an "
            "unplanned reason; pass --plan-link <slug> naming the plan whose "
            "product it changes, or --unplanned-reason <text> stating why it "
            "changes no plan"
        ),
    }


def validate_node(
    node: TaskNode,
    *,
    locked_decisions: Iterable[str] = (),
    budget_ceiling: str = "",
    execution_capable: bool | None = None,
    override: bool = False,
    repository: str | Path | None = None,
) -> NodeValidation:
    """Judge a node against every contract property, reporting every failure.

    Every property is reported rather than stopping at the first, because a
    caller reshaping a node wants the whole list in one pass. The verdict is
    advisory here and binding in :func:`dispatch`, which refuses to send a node
    that fails.

    ``repository`` names the working tree the node will run in, so a gate
    population that matches nothing there is caught on every path that judges a
    node rather than only the single-dispatch one. A caller with no tree to ask
    leaves it unset and the population question goes unasked.
    """
    findings: list[dict[str, str]] = []
    locked = set(locked_decisions)

    def fail(prop: str, detail: str) -> None:
        findings.append({"property": prop, "detail": detail})

    goal = node.goal.strip()
    if not goal:
        fail("single-goal", "the node states no goal")
    else:
        hit = _deliverable_conjunction(goal)
        if hit:
            fail(
                "single-goal",
                f"the goal joins deliverables with {hit.strip()!r}; "
                "split it into one node per deliverable",
            )

    plan = node.plan.strip()
    section = node.section.strip()
    brief = node.brief.strip()
    # A node names its authority in one of three shapes. A plan section alone
    # is the committed authority. A brief alone stands in for one. A brief
    # beside a plan section is the coordinator's instructions for that section:
    # the plan stays the authority and every gate that joins the node to its
    # committed section still runs, because ``plan_dispatch`` keys those gates
    # on the plan being named rather than on the brief being absent. The pair
    # is scoped to a section, so each half is refused when it stands without
    # the other: a section with no plan, and a briefed plan with no section.
    # Only a node naming neither is refused for naming no authority at all.
    if brief and not plan and section:
        fail(
            "fully-specified",
            f"the node names section {section!r} and no plan; a "
            "section is a plan's part, so name the plan it belongs to",
        )
    elif brief and plan and not section:
        fail(
            "fully-specified",
            f"the node names plan {plan!r} and no section; a brief beside a "
            "plan is the coordinator's instructions for a section, so name the "
            "section the brief belongs to",
        )
    elif not plan and not brief:
        fail(
            "fully-specified",
            "no plan or brief is named as the semantic authority",
        )
    if node.waits_only_after and not node.after:
        fail(
            "waits-only-after",
            "the node waits only on its own --after refs and names none; "
            "a request that waits on nothing is queued at once, so name at "
            "least one request the work depends on",
        )
    combined = f"{goal} {node.done_when}"
    deferred = _DECISION_DEFERRED.search(combined)
    unspecified = _placeholder_gap(goal, node.done_when) or (
        deferred.group(0).strip() if deferred else None
    )
    if unspecified:
        fail(
            "fully-specified",
            f"{unspecified!r} leaves the worker to infer intent; "
            "state the input or add a decision node before this one",
        )
    if execution_capable is not None:
        # The measure-versus-role comparison dispatch applies, reused so a node
        # is judged whole before any run is created. The override is the
        # caller's declared intention to run an execution measure on a role the
        # lane does not call execution-capable, so it is honoured here rather
        # than compared again later.
        fit = capability.assess_execution_fit(
            node.done_when,
            role=node.role,
            execution_capable=execution_capable,
            override=override,
        )
        if not fit.allowed:
            fail("fully-specified", fit.refusal_detail())

    done_when = node.done_when.strip()
    if not done_when:
        fail("demonstrable", "no done-when measure is stated")
    else:
        predicate = _SUBJECTIVE_PREDICATE.search(done_when)
        if predicate:
            present = sorted(
                term
                for term in SUBJECTIVE_TERMS
                if re.search(rf"(?<!-)\b{re.escape(term)}\b", done_when, re.IGNORECASE)
            )
            fail(
                "demonstrable",
                f"the measure itself is {predicate.group(0).strip()!r} "
                f"(subjective term(s): {', '.join(present)}); replace that clause "
                "with what would be observed. The same word qualifying an input is "
                "fine when the verdict beside it is concrete.",
            )
        if not _EVIDENCE_SIGNALS.search(done_when):
            fail(
                "demonstrable",
                "done-when emits no evidence; name a test, a command output or "
                "a numeric result against a stated bound",
            )
        if _INDEPENDENT_READING.search(done_when) and not _NUMERIC_AGREEMENT.search(
            done_when
        ):
            fail(
                "demonstrable",
                "an independent reading of the same quantity needs a numerical "
                "agreement tolerance; a plausibility band cannot establish agreement",
            )
        if _ABSENCE_ALTERNATIVE.search(done_when):
            floor = _COVERAGE_FLOOR.search(done_when)
            count = _BASE_COUNT.search(done_when)
            if (
                not floor
                or float(floor.group(1)) <= 0
                or not count
                or int(count.group(1)) <= 0
            ):
                fail(
                    "demonstrable",
                    "measured-or-unmeasured evidence can pass with universal absence; "
                    "name a positive numerical measured-coverage floor and a base count",
                )

    unlocked = [key for key in node.requires_decisions if key not in locked]
    if unlocked:
        fail(
            "closed",
            f"needs unlocked decision(s) {', '.join(sorted(unlocked))}; "
            "a decision node precedes this one",
        )

    if node.write_paths:
        mine = set(node.write_paths)
        # An anchor is a path the worker must be able to find without being
        # handed its contents, so a path both anchored and written is not a
        # scope question with two valid answers: the node either edits the file
        # and pays for reading it, or it does not edit it. Resolving it either
        # way silently would hide half of a contradiction the dispatcher can
        # see, so it is refused with the path named.
        both = sorted(mine.intersection(node.anchor_paths))
        if both:
            fail(
                "scoped",
                f"{', '.join(both)} is named as an anchor and declared a write "
                "path; a node cannot both edit a file and be briefed without "
                "reading it. Drop the anchor or the write path.",
            )
        # Peer declarations are information, not write boundaries. Repository-
        # aware dispatch checks protect only paths a textual merge cannot combine.
        if not role_may_write_repository_paths(node.role):
            refusal = write_scope_refusal(node)
            if refusal is not None:
                fail("scoped", refusal)

    node.over_fence_note = ""
    if not node.time_budget:
        fail("bounded", "no time budget is set")
    else:
        try:
            seconds = parse_duration(node.time_budget)
        except CrewError as exc:
            fail("bounded", str(exc))
        else:
            if budget_ceiling:
                ceiling = parse_duration(budget_ceiling)
                if seconds > ceiling:
                    node.over_fence_note = (
                        f"budget {node.time_budget} exceeds the resolved fence "
                        f"{budget_ceiling}"
                    )
                    # The fence is binding rather than advisory: a budget above
                    # it is admitted only when the caller says why, and the
                    # reason rides the node so the run record carries it. A note
                    # alone let an over-fence node dispatch as if it were sized.
                    if not node.over_fence_reason.strip():
                        fail(
                            "bounded",
                            f"{node.over_fence_note}; pass --over-fence REASON to "
                            "state why it must run above the fence",
                        )

    if not node.manifest_path:
        fail(
            "independently-verifiable",
            "no manifest path is named, so completion could only be judged by "
            "reading the implementation",
        )
    elif not Path(node.manifest_path).is_absolute():
        # A relative manifest path resolves against the worker's cwd, which is
        # its worktree — so the orchestrator, reading from elsewhere, finds
        # nothing, treats a delivered node as silent, and redispatches work that
        # already succeeded. That is the exact failure the delivery fence exists
        # to remove, so the path has to be absolute.
        fail(
            "independently-verifiable",
            f"manifest path {node.manifest_path!r} is relative; it would resolve "
            "against the worker's worktree and be invisible to the orchestrator",
        )

    if not node.spec_level:
        fail(
            "spec-level",
            "no specification level is declared; pass --spec-level exact, guided "
            "or open so the run remains visible to calibration",
        )

    # A node whose scope includes a test file writes a check, and a check whose
    # author never named the mutation it must fail against is a guard that
    # passed by not exercising anything. The trigger is a write path when the
    # node declares one, and the test file its done-when names when it declares
    # none, so every node that writes a check owes a negative control however
    # its scope is stated.
    control_finding = negative_control_finding(node)
    if control_finding is not None:
        findings.append(control_finding)

    # The gate command is the check the brief tells the worker to run, so a
    # population that names no file the repository holds is caught here, where
    # it costs a refusal, rather than inside the worker, where it costs the
    # worker's judgement about which substitute the coordinator meant.
    if repository is not None:
        population_finding = gate_population_finding(node, repository=Path(repository))
        if population_finding is not None:
            findings.append(population_finding)

    return NodeValidation(ok=not findings, findings=findings)


# ── A write claim is scoped to a repository, and to a living run ────────────

# A live pointer names the repository twice and the two spellings disagree.
# ``repo`` is resolved from the claiming run's PROJECT mount, while ``worktree``
# is the checkout the worker actually writes in. A run dispatched with one
# project's plan into another project's checkout therefore records a ``repo``
# that contains none of its declared paths, and comparing claims on that field
# lets two runs fence one file: the paths resolve into two different
# repositories that never intersect. The worktree cannot disagree with itself,
# so repository identity is taken from it.
_WORKTREE_REPOSITORY_FIELDS = ("worktree", "repo")


def _git_answer(
    cwd: Path, *args: str, env: Mapping[str, str] | None = None
) -> str | None:
    """Return stripped git stdout, or None when the command could not answer.

    An empty answer and an unanswerable one are kept apart, because they mean
    opposite things about a claim: no output from ``rev-list`` says the work is
    integrated, while a failure says the comparison never happened.

    ``env`` is merged over the process environment for a caller that needs git
    to leave the repository alone — a reading taken while a peer may hold the
    index lock passes ``GIT_OPTIONAL_LOCKS=0`` rather than duplicating this
    answer.
    """
    environment = {**os.environ, **env} if env else None
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )
    except OSError:
        return None
    return None if result.returncode else result.stdout.strip()


def _git_output(cwd: Path, *args: str) -> str | None:
    """Return git stdout when there is any, and None otherwise."""
    return _git_answer(cwd, *args) or None


def repository_identity(
    path: str | Path,
    *,
    cache: MutableMapping[str, Path | None] | None = None,
) -> Path | None:
    """Return the one repository root that a checkout path belongs to.

    Every linked worktree of a repository shares its object store, so a path
    inside any of them names the same resource as the same path inside the main
    checkout. ``--git-common-dir`` is what collapses them: it answers with the
    main checkout's ``.git`` from a worktree as well as from the checkout
    itself, which makes two spellings of one repository compare equal instead of
    reading as two. A plain ``resolve()`` cannot do this — the worktree lives
    outside the checkout it belongs to, under its own directory tree.

    Each answer costs a ``git rev-parse`` subprocess, so a read that resolves
    many checkouts passes ``cache`` and shares them within itself: two hundred
    live pointers over two repositories then cost two probes rather than two
    hundred. The cache is scoped to that read rather than held for the process,
    because a worktree is created and removed under a long-lived process and a
    process-lifetime cache would answer for a checkout that is no longer there.
    """
    candidate = Path(str(path)).expanduser()
    key = str(candidate)
    if cache is not None and key in cache:
        return cache[key]
    resolved = _resolve_repository_identity(candidate)
    if cache is not None:
        cache[key] = resolved
    return resolved


def _resolve_repository_identity(candidate: Path) -> Path | None:
    """Probe git once for one checkout path's repository root."""
    if not candidate.is_dir():
        return None
    common = _git_output(
        candidate, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    if not common:
        return candidate.resolve()
    common_dir = Path(common).resolve()
    # A bare or unusual layout has no working tree above its git dir; the
    # directory itself is then the most specific answer available.
    return common_dir.parent if common_dir.name == ".git" else candidate.resolve()


def claim_repository(
    pointer: Mapping[str, Any],
    *,
    cache: MutableMapping[str, Path | None] | None = None,
) -> Path | None:
    """Resolve the repository whose files one live claim fences."""
    for field_name in _WORKTREE_REPOSITORY_FIELDS:
        value = str(pointer.get(field_name) or "")
        if not value:
            continue
        resolved = repository_identity(value, cache=cache)
        if resolved is not None:
            return resolved
    return None


# A stopped pointer's two git answers are asked on every read that judges its
# claim, and a roadmap read asks more than once per read. A stopped run has no
# worker, so its worktree almost never moves between two reads, and without a
# memo the second read repeats the first's subprocesses. The commit answer
# depends only on object ids and is stored under the crew home, so a fresh
# process is answered without git; the uncommitted-change answer reads the
# working tree and is reused within a process only while the files it read are
# unchanged.
_CLAIM_ANSWER_CACHE_LIMIT = 256
_CLAIM_COMMIT_ANSWERS: dict[tuple[str, str, str, str], str] = {}
_CLAIM_STATUS_ANSWERS: dict[tuple[str, tuple[str, ...]], tuple[tuple, str]] = {}

# The identities ``_worktree_head_identity`` returns when the tree, its git
# directory or its head could not be read. None of them names a revision, so an
# answer keyed on one would be served for a state that has not been observed.
_UNREADABLE_HEAD_IDENTITIES = frozenset({"no-tree", "no-git", "no-head"})

# A ref expression this reader can resolve from git's files is an ordinary
# branch name. Anything carrying revision syntax is left to git.
_PLAIN_REF = re.compile(r"[A-Za-z0-9._/-]+")


def _claim_commit_answer(
    worktree: Path, integration_ref: str, base_sha: str, *, store: bool = True
) -> str | None:
    """Which commits in ``worktree`` neither ``integration_ref`` nor ``base`` reach.

    This is ``git rev-list HEAD ^<integration ref> ^<base>``, and every input it
    reads is an object id: the worktree's HEAD, the commit the integration ref
    currently names, and the recorded base. So the answer is a function of three
    ids and cannot go stale while they hold, which is what lets the crew home's
    git-answer store answer it for a fresh process without spawning git.

    The HEAD identity and the ref's commit are read from git's files rather than
    by a subprocess, so an unchanged worktree costs no process at all. When
    either cannot be read that way — a packed ref, a detached oddity — git is
    asked and nothing is stored, because an answer whose key was not observed
    would be served for a state nobody measured.

    ``store=False`` keeps the answer in this process only. A read that judges a
    hundred trees at once passes it: the store is one shared file rewritten
    under a lock, so a per-tree write costs a whole-file rewrite for every tree
    of a hundred-tree pass, and the derivation is a read path rather than a
    claim's fate. The memo in this process still answers a tree that has not
    moved.
    """
    from reckon.crew.recovery_memo import _worktree_head_identity
    from reckon.crew.recovery_watch import (
        _remember_unreachable_answer,
        _stored_unreachable_answer,
    )

    head = _worktree_head_identity(worktree)
    merged = _integration_ref_revision(worktree, integration_ref)
    cacheable = head not in _UNREADABLE_HEAD_IDENTITIES and bool(merged)
    key = (str(worktree), head, merged, base_sha)
    if cacheable:
        cached = _CLAIM_COMMIT_ANSWERS.get(key)
        if cached is not None:
            return cached
        if store:
            stored = _stored_unreachable_answer(worktree, head, merged, base_sha)
            if stored is not None:
                _remember_claim_commit_answer(key, stored)
                return stored
    answer = _git_answer(
        worktree, "rev-list", "HEAD", f"^{integration_ref}", f"^{base_sha}"
    )
    if cacheable and answer is not None:
        _remember_claim_commit_answer(key, answer)
        if store:
            _remember_unreachable_answer(worktree, head, merged, base_sha, answer)
    return answer


_CLAIM_ANSWER_LOCK = threading.Lock()


def _remember_claim_commit_answer(key: tuple[str, str, str, str], answer: str) -> None:
    """Keep one reachability answer, bounded by the fleet it describes."""
    cache = _CLAIM_COMMIT_ANSWERS
    # Launches set up in parallel share this cache. The prune asks the
    # filesystem about each key, which lets another launch write between two
    # keys, so the keys are copied before they are walked and the whole update
    # is made under one lock.
    with _CLAIM_ANSWER_LOCK:
        if len(cache) >= _CLAIM_ANSWER_CACHE_LIMIT and key not in cache:
            for stale in [item for item in list(cache) if not Path(item[0]).is_dir()]:
                cache.pop(stale, None)
            while len(cache) >= _CLAIM_ANSWER_CACHE_LIMIT:
                cache.pop(next(iter(list(cache))), None)
        cache[key] = answer


def _integration_ref_revision(worktree: Path, integration_ref: str) -> str:
    """The commit an integration branch's name currently resolves to, by file.

    A branch name moves, so it cannot be stored as part of an immutable key;
    the commit it names is what the reachability answer is a function of. It is
    read from the loose ref, then from ``packed-refs``, so the ordinary case
    costs two file reads. Empty when the name is not a plain branch name or no
    file holds it, which leaves the caller asking git.
    """
    from reckon.crew.recovery_memo import _git_directory, _is_full_revision, _ref_roots

    if not _PLAIN_REF.fullmatch(integration_ref):
        return ""
    if _is_full_revision(integration_ref):
        return integration_ref
    git_dir = _git_directory(worktree)
    if git_dir is None:
        return ""
    git_roots = _ref_roots(git_dir)
    for root in git_roots:
        try:
            named = (root / "refs" / "heads" / integration_ref).read_text(
                encoding="utf-8"
            )
        except OSError:
            continue
        if _is_full_revision(named.strip()):
            return named.strip()
    return _packed_ref_revision(
        git_roots[-1] / "packed-refs", f"refs/heads/{integration_ref}"
    )


def _packed_ref_revision(packed: Path, ref: str) -> str:
    """The commit ``packed-refs`` records for ``ref``, or empty."""
    try:
        lines = packed.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        if not line or line[0] in "#^":
            continue
        written, _, named = line.partition(" ")
        if named.strip() == ref and len(written) >= 40:
            return written
    return ""


def _claim_status_answer(worktree: Path, relative: list[str]) -> str | None:
    """Uncommitted changes at a claim's declared paths, reused while they hold.

    ``git status --porcelain -- <declared paths>`` reads the working tree, so
    its answer may be reused only while the declared paths are unchanged; a
    moved signature asks git again.

    A declared path that is a tracked file under a declared DIRECTORY is the
    case this cannot cover, so a pointer declaring any directory asks git every
    time: editing a tracked file beneath a directory moves neither the
    directory's stat nor the index's, while git reports the edit. Reusing the
    clean answer there would release a stopped claim whose worktree still holds
    unrecovered work, which is the one error a claim must never make.
    """
    signature = _claim_paths_signature(worktree, relative)
    key = (str(worktree), tuple(relative))
    if signature is not None:
        cached = _CLAIM_STATUS_ANSWERS.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    answer = _git_answer(worktree, "status", "--porcelain", "--", *relative)
    if signature is not None and answer is not None:
        after = _claim_paths_signature(worktree, relative)
        # The declared paths must be unchanged across the call, or the answer
        # describes a state that has already gone and a later reuse would serve
        # it for the state that replaced it. The index is allowed to move,
        # because git refreshes its stat cache as part of answering; the answer
        # is then keyed on the index git left behind, which is the state every
        # later comparison is made against.
        if after is not None and after[1:] == signature[1:]:
            _remember_claim_status_answer(key, after, answer)
    return answer or None


def _remember_claim_status_answer(
    key: tuple[str, tuple[str, ...]], signature: tuple, answer: str
) -> None:
    """Keep one uncommitted-change answer, bounded per process."""
    cache = _CLAIM_STATUS_ANSWERS
    if len(cache) >= _CLAIM_ANSWER_CACHE_LIMIT and key not in cache:
        for stale in [item for item in cache if not Path(item[0]).is_dir()]:
            cache.pop(stale, None)
        while len(cache) >= _CLAIM_ANSWER_CACHE_LIMIT:
            cache.pop(next(iter(cache)), None)
    cache[key] = (signature, answer)


def _claim_paths_signature(worktree: Path, relative: list[str]) -> tuple | None:
    """The stat identity of everything the uncommitted-change answer depends on.

    The index is what git compares the working tree against. Every declared
    path must be an ordinary file: a directory's own stat does not move when a
    tracked file under it is edited, so an answer read while it stood still
    would be reused across a change git would have reported. ``None`` means the
    answer cannot be reused for this pointer at all.
    """
    from reckon import file_memo
    from reckon.crew.recovery_memo import _git_directory

    git_dir = _git_directory(worktree)
    if git_dir is None:
        return None
    try:
        signature = [file_memo.file_signature(git_dir / "index")]
    except OSError:
        return None
    for path in relative:
        candidate = worktree / path
        try:
            if not candidate.is_file():
                return None
            signature.append(file_memo.file_signature(candidate))
        except OSError:
            return None
    return tuple(signature)


def unintegrated_claim_work(
    pointer: Mapping[str, Any],
    *,
    integration_ref: str = "main",
) -> list[str]:
    """Describe work a claim's worktree still holds that nothing else has.

    Two independent ways a stopped worker leaves work behind, both reported so
    a refusal can say which: uncommitted changes at the paths it declared, and
    commits past its recorded base that the integration branch cannot reach.
    """
    worktree_value = str(pointer.get("worktree") or "")
    if not worktree_value:
        return []
    worktree = Path(worktree_value).expanduser()
    if not worktree.is_dir():
        # A recorded worktree that is gone cannot be read, and an unreadable
        # claim must not report the same emptiness as an inspected clean one:
        # a removed worktree is how a commit stops being reachable at all.
        return [f"a recorded worktree at {worktree} that is gone"]

    findings: list[str] = []
    node = pointer.get("node")
    declared = (
        list((node or {}).get("write_paths") or ()) if isinstance(node, Mapping) else []
    )
    relative = [
        path
        for path in (str(item) for item in declared)
        if not Path(path).expanduser().is_absolute()
    ]
    if relative:
        dirty = _claim_status_answer(worktree, relative)
        if dirty:
            findings.append(
                f"{len(dirty.splitlines())} uncommitted change(s) at declared paths"
            )

    base_sha = str(pointer.get("base_sha") or "")
    if base_sha:
        unreachable = _claim_commit_answer(worktree, integration_ref, base_sha)
        if unreachable is None:
            # The comparison could not run — most often because this repository
            # integrates on a differently named branch. Reporting that as an
            # empty worktree would release the claim on the strength of a
            # question nobody answered, so it is reported as work instead.
            findings.append(
                f"work that could not be compared against {integration_ref!r}"
            )
        elif unreachable:
            findings.append(
                f"{len(unreachable.splitlines())} commit(s) beyond its base that "
                f"{integration_ref} cannot reach"
            )
    return findings


@dataclass(frozen=True)
class ClaimDisposition:
    """Whether one live write claim still fences its paths, and why.

    ``binding`` is the only field a caller must act on; ``reason`` exists so a
    refusal names the run to promote or recover and an admission names the claim
    it walked past, because a silent admission is the one a reader cannot check.
    """

    binding: bool
    reason: str
    unintegrated: tuple[str, ...] = ()
    #: Set when the claim stopped binding because it lapsed, so an admission
    #: that walks past it can say so rather than leaving the run unnamed.
    lapsed: bool = False


WAITING_REQUEST_PHASES = frozenset(
    {"queued", "awaiting-upstream", "blocked-upstream", "held"}
)

#: The pointer field carrying a coordinator's release of a stopped run's scope.
SCOPE_RELEASE_FIELD = "scope_release"


def scope_release(pointer: Mapping[str, Any]) -> dict[str, Any] | None:
    """The scope release this claim carries, or ``None`` when it was not released.

    A scope release says a stopped run has been given up by a coordinator: its
    claim on its paths stops binding while its worktree and commits stay where
    they are, so a fresh node may write those paths and merges the kept head by
    the revision the release names.

    The release is pinned to the attempt it was taken against. A resume or a
    fresh dispatch of the same run is a new attempt, and one that stops again
    has not been given up by anybody, so a release recorded against an earlier
    attempt never covers it — reading it as covering would walk past work
    nobody had released.
    """
    release = pointer.get(SCOPE_RELEASE_FIELD)
    if not isinstance(release, Mapping):
        return None
    if int(release.get("attempt") or 1) != int(pointer.get("attempt") or 1):
        return None
    return dict(release)


def claim_disposition(
    pointer: Mapping[str, Any],
    *,
    integration_ref: str = "main",
) -> ClaimDisposition:
    """Judge whether a live claim still holds the paths it declared.

    A claim binds while its worker runs, and keeps binding after the worker
    stops for as long as its worktree holds work nobody else has. Only a claim
    that is both stopped and empty is walked past.

    A DEAD PROCESS GROUP ALONE IS DELIBERATELY NOT ENOUGH, and the weaker
    predicate was measured before being rejected: of six claims whose process
    group was gone, five held work — four carrying a commit past their base and
    one holding three uncommitted files — and exactly one was safe to walk past.
    A stopped worker means the work stopped, not that it landed, so admitting a
    second writer onto those paths stacks a new change on an unrecovered commit,
    after which the first commit survives only as long as its worktree does.
    Refusing a stopped-but-loaded claim is also the more useful answer: it names
    a run to promote or recover, which someone can act on, where admitting
    quietly leaves nothing to act on at all.

    The alternative of releasing the claim when the run turns terminal is not
    taken. It needs an actor that notices the transition, while terminal runs
    are already surfaced by the unreconciled-runs fence; judging the claim at
    read time adds no actor and cannot lag the state it reports.

    A WAITING REQUEST DOES NOT BIND, and it is judged by its phase rather than
    by the pid it lacks. Queued, upstream-waiting, and held requests have no
    worker or worktree, so their paths are checked when they reach launch.
    A ``starting`` run — pid-less between its pointer write and worker spawn —
    keeps binding exactly as it must.
    """
    run_id = str(pointer.get("run_id") or "unknown")
    phase = str(pointer.get("phase") or "")
    if phase in WAITING_REQUEST_PHASES:
        return ClaimDisposition(
            binding=False,
            reason=(
                f"run {run_id!r} is {phase} and holds no worker or worktree, so "
                "its claim is disregarded"
            ),
        )
    pid = pointer.get("pid")
    alive = _claim_process_alive(pointer)
    if alive is None:
        # A pointer is written before its worker is spawned, so no recorded
        # process means "not yet" rather than "gone". Reading the two alike
        # would open the window between the two writes to a second dispatch,
        # which is the collision the claim exists to prevent.
        return ClaimDisposition(
            binding=True,
            reason=f"run {run_id!r} records no worker process yet",
        )
    if alive:
        return ClaimDisposition(
            binding=True, reason=f"run {run_id!r} is still running as pid {pid}"
        )
    release = scope_release(pointer)
    if release is not None:
        kept = str(release.get("kept_head") or "").strip()
        reason = (
            f"run {run_id!r} has stopped and its scope was released by "
            f"{release.get('by') or 'a coordinator'}"
            f"{f' at {kept}' if kept else ''}: {str(release.get('reason') or '').strip()}"
        )
        if kept:
            reason += f" — the worktree is kept, and a fresh node merges {kept}"
        return ClaimDisposition(binding=False, reason=reason + ", so its claim is released")
    lapsed = _lapsed_claim_reason(pointer)
    if lapsed is not None:
        return ClaimDisposition(binding=False, reason=lapsed, lapsed=True)
    unintegrated = unintegrated_claim_work(pointer, integration_ref=integration_ref)
    if unintegrated:
        return ClaimDisposition(
            binding=True,
            reason=(
                f"run {run_id!r} has stopped but its worktree still holds "
                f"{'; '.join(unintegrated)} — promote or recover it before "
                "dispatching over its paths"
            ),
            unintegrated=tuple(unintegrated),
        )
    return ClaimDisposition(
        binding=False,
        reason=(
            f"run {run_id!r} left no process and no unintegrated work at its "
            "declared paths, so its claim is disregarded"
        ),
    )


def _lapsed_claim_reason(pointer: Mapping[str, Any]) -> str | None:
    """Why a stopped delivered run's claim lapsed, read in the claim module.

    Imported here rather than at module load because the claim module reads
    this one for the disposition it reports, and the judgement belongs with the
    claim operations that share its rules.
    """
    from reckon.crew.claims import lapsed_claim_reason

    return lapsed_claim_reason(pointer)


def _claim_process_alive(pointer: Mapping[str, Any]) -> bool | None:
    """Report worker liveness, or None when the pointer records no process."""
    from reckon.crew.runs import record_process_alive

    return record_process_alive(pointer)
