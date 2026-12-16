"""Schema, parser and durable store for independent node reviews.

A promoted run today carries a gate the worker wrote itself, which is why
gate pass sits at 1.00 on every lane in the committed ledger and cannot
separate one lane from another. This module supplies the second opinion: the
artefacts an independent review worker emits, how they are parsed into one
six-dimension record, and where those records live so they survive the run
directory and the worktree that produced them.

The six dimensions and their meanings are authored once in two mirrored
places. The Python schema below names them; the review worker learns their
meaning from ``prompts/review.md``, which this module loads from disk on each
call. A dimension renamed in the schema and not in the prompt fails the
falsifier that checks the prompt text for every schema name, so the two
cannot drift.

The parser turns the emitted form the prompt asks for into a record that
carries a value for every schema dimension. It never averages, weights, ranks
or compares lanes: the total is the arithmetic sum of what it parsed and
nothing else, and when a dimension is missing the total is withheld rather
than silently taken over fewer dimensions — a total computed over four is a
lower score indistinguishable from a worse one.

Alongside the dimensions, the parser records one verdict per checklist item —
the six read targets the prompt enumerates — and names any item that carries
none, by the same rule: an item with no verdict is reported as absent and the
item count is withheld rather than taken over the items that happen to be
present. The item verdicts are recorded and their absence named, but they do
not enter the completeness predicate a promotion reads (see
:func:`reckon.crew.recovery._review_is_complete`), which checks all schema
dimensions: reviews stored before this line existed carry no item verdicts,
and folding them into that predicate would mark every one of them incomplete.

It also records the production call sites the reviewer verified against the
change. A literal ``CALL_SITES: none`` is an explicit zero; an omitted line is
left absent so a missing measurement cannot be mistaken for a measured zero.
A label with no usable value is also left absent, but carries a machine-readable
emission state so a partial answer is not confused with an omitted question.

A finding may state whether it blocks the node's landing, by opening with one
of the declared severities and a colon. The value is recorded beside the
finding's file, line and text; a finding that states none carries no severity
field, because a defaulted severity is a judgement nobody made and the
distinction a gate reads is exactly the one a default would erase.

It records the revisions the review read under the canonical pair
``reviewed_base_sha`` and ``reviewed_head_sha``. A review is evidence about a
diff between two revisions: once a repair lands, a stored verdict describes
code that no longer exists, so a guard that reads the presence of a review as
evidence about the code being promoted is reading a true statement that
stopped being the one required. The store spells the pair five ways —
``reviewed_head_sha``, ``reviewed_commit``, ``commits_read``,
``reviewed_base_sha`` and ``reviewed_base`` — and the parser normalises them
without collapsing base into head. A record lacking either half is marked
incomplete: one revision cannot say what diff was reviewed.

The parser is on the live path, not a library awaiting a caller: dispatch and
runs resolve the review store through :func:`review_store_root`,
``reckon/crew/promotion.py`` reduces a stored record to the ledger block it
writes, and ``reckon/crew/recovery.py`` decides ``promotable`` from the
parsed dimensions. A change here changes what all of them store or decide.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from reckon import _store, file_memo

# ── The schema: six dimensions, one maximum ────────────────────────────────
# A dimension added later is added in exactly one place. The mirror lives in
# prompts/review.md, whose text the falsifier checks against these names.
#
# ``reuse`` is the sixth, and it is deliberately independent of the clone
# detector in ``reckon/clones.py``: that detector runs at promotion and sees
# textual copies, while this module's review judgement runs before promotion
# and reads capability duplication the detector cannot see — a re-implementation
# in different code of a mechanism the repository already owns.

REVIEW_DIMENSIONS: tuple[str, ...] = (
    "goal_fidelity",
    "evidence",
    "scope_discipline",
    "durability",
    "fit",
    "reuse",
)

REVIEW_MAX_SCORE = 20

# ── The checklist: six read targets, one verdict each ───────────────────────
# These mirror the "What to read" list in prompts/review.md. The first five
# use VERDICT lines and call_sites uses the dedicated CALL_SITES line. A
# reviewer that skips an item and summarises the rest produces a record
# indistinguishable from a thorough one unless the omission is named, which is
# what this list is for.
# The mirror is checked by the same falsifier that checks the dimension names.

REVIEW_ITEMS: tuple[str, ...] = (
    "goal",
    "done_when",
    "write_paths",
    "manifest",
    "diff",
    "call_sites",
)

# ── The positive-control elements a gating review must carry ────────────────
# A review that reads a diff and says "fine" is not evidence that the node's
# claims are true, so a promotion gated on a review also requires the review to
# have exercised the run's own evidence: re-derived one number the node claims
# from the committed receipt, re-run the node's gate at the head the review
# read, and confirmed that the negative control the node declared is the
# mutation that was applied and that it reddens for the claimed reason. The
# three are recorded under their own keys, the promotion refuses a record that
# lacks any of them, and the refusal names the missing one. Each element must
# carry the substance its name states — a digit for the re-derived number, a
# gate result for the re-run, the control's outcome for the control check —
# because an element present only as a word is a formality in a field, which is
# what this rule exists to refuse.
REDERIVED_NUMBER_KEY = "rederived_number"
GATE_RERUN_KEY = "gate_rerun"
CONTROL_CHECK_KEY = "control_check"
#: The key a ``crew repair`` amendment writes beside the control check it
#: replaced, carrying the old text, the new text, the session and the reason.
CONTROL_CHECK_REPAIR_KEY = "control_check_repair"
POSITIVE_CONTROL_ELEMENTS: tuple[tuple[str, str], ...] = (
    (REDERIVED_NUMBER_KEY, "a re-derived number"),
    (GATE_RERUN_KEY, "a merged-head gate re-run"),
    (CONTROL_CHECK_KEY, "a control check"),
)


# ── The actor a dimension's repair is owed by ──────────────────────────────
# A low dimension is owed by someone: the worker whose change it is, the
# coordinator who wrote the brief, or the tooling that should have caught it.
# The reviewer names it beside the score, because it sees the evidence when it
# scores and a stored answer routes a repair without every reader guessing. A
# reader may override the stored answer with a reason, and the override is
# kept beside the reviewer's entry rather than replacing it, so a wrong
# attribution is correctable without losing what the reviewer recorded.
DIMENSION_OWNER_ACTORS: tuple[str, ...] = ("worker", "coordinator", "tooling")
DIMENSION_OWNERS_KEY = "dimension_owners"
DIMENSION_OWNER_OVERRIDES_KEY = "dimension_owner_overrides"
_OWNER_RE = re.compile(r"^OWNER\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", re.IGNORECASE)

# ── The declared review checks a repository adds to the checklist ───────────
# A repository may declare questions a reviewer must answer about any node they
# apply to, matched against the node's write paths by
# ``reckon/crew/domain_rules.py``. They join the checklist above rather than a
# seventh scored dimension, so the dimension vocabulary, the acceptance floor
# and the lifecycle derivation are all untouched: a review of a matching node
# carries one verdict line per declared check, keyed by the check's own id, and
# a record that omits one is incomplete rather than a pass.
#
# A declared check's verdict opens with its outcome, so the parser can tell a
# question that was answered from one that was not. Only the two outcomes are
# declared: a check the reviewer could not answer is a question left open, and
# inventing a third word for it would let a record read as complete on an answer
# nobody gave.
CHECK_VERDICT_OUTCOMES: tuple[str, ...] = ("pass", "fail")
FAILED_CHECK_OUTCOME = "fail"


def check_verdict_outcome(verdict: str) -> str | None:
    """Return the outcome a declared check's verdict opens with, or ``None``.

    The outcome is the verdict's first word, in its declared spelling and
    case-insensitively, before the reviewer's one line of reading. Any other
    opening states no outcome this parser can act on, so the check reads as
    unanswered rather than as a pass — an unreadable answer is not an answer.
    """
    words = str(verdict or "").strip().split(None, 1)
    if not words:
        return None
    word = words[0].strip(".,;:").lower()
    return word if word in CHECK_VERDICT_OUTCOMES else None


# ── The severity a finding can state ────────────────────────────────────────
# A finding may say whether it blocks the node's landing, which is the
# distinction a gate reading findings has to make. The vocabulary is declared
# here once and mirrored in the emission form in prompts/review.md, held by the
# same falsifier that holds the dimension names. The blocking value is named on
# its own because a gate that acts on blocking findings alone compares against
# that name rather than against the literal it happens to hold.
FINDING_SEVERITIES: tuple[str, ...] = ("blocking", "non-blocking")
BLOCKING_FINDING_SEVERITY = "blocking"

# The spelling the non-blocking severity was written under before it was renamed.
# A record stored under it still reads as non-blocking, so an older review's
# judgement survives the vocabulary change; the current spelling is the only
# spelling the reader and the writer ever emit, so the retired word is mapped on
# the way in and never written back.
RETIRED_FINDING_SEVERITIES: dict[str, str] = {"follow-on": "non-blocking"}


def current_finding_severity(word: str) -> str:
    """Return the current spelling of a finding severity word.

    A word that is not a retired spelling is returned unchanged, so a word no
    reader can place reaches the vocabulary check as itself rather than as a
    guess.
    """
    return RETIRED_FINDING_SEVERITIES.get(word, word)


# A reviewer states a severity either in the ``severity`` field or by opening the
# finding's own text with the severity and a colon. The prefix is matched only at
# the start of the claim, so a phrase that merely mentions "blocking:" further in
# a sentence is not read as a declaration.
_SEVERITY_PREFIX = re.compile(r"^(non-blocking|blocking)\s*:", re.IGNORECASE)


def _severity_stated_in_text(finding: Any) -> str | None:
    """Return the severity a finding's claim opens with, or ``None``.

    The claim is read through :func:`finding_claim`, so a finding that states its
    text under any of the fields a record may carry states its prefix the same
    way. The prefix stands only where no ``severity`` key exists: an explicit
    field is the reviewer's declaration and a value outside the vocabulary in one
    is an unreadable judgement, not an invitation to re-read the prose.
    """
    text = finding_claim(finding)
    if not text:
        return None
    match = _SEVERITY_PREFIX.match(text.strip())
    return current_finding_severity(match.group(1).lower()) if match else None


def declared_severity(finding: Any) -> str | None:
    """Return the severity a stored finding declares, or ``None``.

    The one reader of a stored finding's severity, so the promotion audit, the
    repair reflex and the parser cannot disagree about which findings carry a
    judgement.

    A finding states one of :data:`FINDING_SEVERITIES` either in its
    ``severity`` field — in its declared spelling, surrounding whitespace
    trimmed, a retired spelling read as its current one — or by opening its claim
    with the severity and a colon. Without either, it states nothing: an absent
    key with an unprefixed claim, an empty string and a word outside the
    vocabulary all mean the same thing here, no declared severity. A value
    outside the vocabulary is never guessed at, because a defaulted severity is a
    judgement nobody made.

    A stored review may record its findings as plain text — a bare string such
    as ``"non-blocking: <path>:<line> ..."`` — rather than as records carrying
    that field, which is the shape a review worker writing its JSON by hand
    stores. Such a finding states its severity the way any finding's claim does,
    and is read through :func:`finding_claim` rather than treated as a record,
    so a plain-text finding answers with its stated severity instead of raising
    an attribute error that fails every consumer of the record.
    """
    if not isinstance(finding, Mapping):
        return _severity_stated_in_text(finding)
    value = finding.get("severity")
    if value is None:
        return _severity_stated_in_text(finding)
    word = current_finding_severity(str(value).strip())
    return word if word in FINDING_SEVERITIES else None


# ── The claim a finding states ──────────────────────────────────────────────
# A finding is only answerable if it says something: an acknowledgement or a
# resume names the finding's id and its text, so an entry carrying neither a
# claim nor a severity is a placeholder a reader cannot act on. The keys below
# are the fields a stored finding may state its claim under, in the order a
# finding carrying more than one is read: the review parser writes ``text``,
# while hand-written evidence and legacy reviews state the same claim as
# ``summary``, ``detail`` or ``title``. The order is fixed so one finding yields
# one claim text wherever it is read.
FINDING_CLAIM_FIELDS: tuple[str, ...] = ("text", "summary", "detail", "title")


def finding_claim(finding: Any) -> str | None:
    """Return the claim a finding states, or ``None`` when it states none.

    A finding states a claim either as a non-empty string — a bare string in a
    record's ``findings`` list — or as a mapping carrying a non-empty value
    under one of :data:`FINDING_CLAIM_FIELDS`. Every other shape states nothing:
    a mapping whose claim fields are all absent or empty, a number, a list, or
    a null. The one reader of a stored finding's claim, so the normaliser that
    answers a finding and the report that names a malformed record cannot
    disagree about which entries are findings at all. A claimless entry is
    left out rather than given an invented id, because an id that names no
    claim cannot be answered back.
    """
    if isinstance(finding, str):
        text = finding.strip()
        return text or None
    if isinstance(finding, Mapping):
        for key in FINDING_CLAIM_FIELDS:
            value = finding.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
    return None


def normalised_findings(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return a record's findings in the one shape a reader declares.

    A finding is written as an object carrying its ``text`` and, when it states
    one, its ``severity``. Records written before that shape was fixed carry a
    bare string, which is the finding's claim and nothing else; it is read as
    ``{"text": <claim>}`` so a reader that reads each finding's fields sees the
    same list from either record. A mapping is returned as the finding it
    already is, and an entry that states no claim is dropped, on the same rule
    :func:`finding_claim` applies. A record with no ``findings`` list carries
    no findings.
    """
    findings = record.get("findings")
    if not isinstance(findings, list):
        return []
    rows: list[dict[str, Any]] = []
    for finding in findings:
        claim = finding_claim(finding)
        if claim is None:
            continue
        if isinstance(finding, Mapping):
            rows.append(dict(finding))
        else:
            rows.append({"text": claim})
    return rows


def with_normalised_findings(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``record`` carrying its findings in the declared shape.

    The record's other fields are untouched, so a reader that normalises gains
    nothing but the shape a later consumer expects and loses no field it was
    reading before.
    """
    if not isinstance(record.get("findings"), list):
        return dict(record)
    return {**record, "findings": normalised_findings(record)}


def with_canonical_claims(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``record`` carrying its claim verdicts under the parser's key.

    A record that states them under :data:`CLAIM_VERDICT_FIELDS`'s other spelling
    is folded to ``claims``, so every reader — the delivery check and the
    promotion rule alike — asks one question of one field. A record already
    carrying ``claims`` is returned unchanged, the parser's spelling wins, and a
    record carrying neither list is left alone so the completeness rule still
    reports the measurement missing rather than seeing an empty list.
    """
    if isinstance(record.get("claims"), list):
        return dict(record)
    for field in CLAIM_VERDICT_FIELDS:
        candidate = record.get(field)
        if isinstance(candidate, list):
            return {**record, "claims": list(candidate)}
    return dict(record)


def claimless_findings(review: Mapping[str, Any]) -> list[tuple[int, Any]]:
    """Return each claimless entry with its index in the record's findings.

    Only the record's own ``findings`` list is read: a record carrying a
    reviewer's ``raw_text`` is parsed into findings elsewhere, and the
    malformation this reports is about what the record stored rather than about
    what a parser could derive from it. A record with no list, or with no such
    entry, yields an empty list.
    """
    findings = review.get("findings")
    if not isinstance(findings, list):
        return []
    return [
        (index, finding)
        for index, finding in enumerate(findings)
        if finding_claim(finding) is None
    ]


# ── The plan rubrics ────────────────────────────────────────────────────────
# A plan review reads a plan's authored content before it is built; a plan
# design review reads that plan against the codebase it would extend. Each item
# below is a check the reviewer must speak to, and each prompt file names the
# same items in the same spelling, so the same mirror that holds the code-review
# schema to its prompt holds these two. The rubrics are advisory: a finding is
# scored on whether it would have changed the plan, so the items are the checks
# a reviewer owes an answer to, not scores.
#
# Both rubrics judge the endpoint a section delivers, never the implementation
# that would reach it. A section that prescribes a code path, a step sequence, a
# formula or a function to extend is a finding, and the reuse map the design
# reviewer composes belongs to the node brief rather than to plan text.
PLAN_REVIEW_ITEMS: tuple[str, ...] = (
    "wiring",
    "done_when",
    "single_goal",
    "evidence_paths",
    "anchors_resolve",
    "naming",
    "reasoning",
)

PLAN_DESIGN_REVIEW_ITEMS: tuple[str, ...] = (
    "reuse_search",
    "deep_module",
    "thin_wrapper",
    "duplicate_owner",
    "interface_budget",
)

# The two rubrics a plan report is emitted under. Declared here beside the item
# sets so the parser that reads both and the error it raises for an unknown
# rubric name one list.
PLAN_REVIEW_RUBRICS: tuple[str, ...] = ("plan_review", "plan_design_review")

# ── The health rubric ───────────────────────────────────────────────────────
# A health review reads a neighbourhood of code — production modules and the
# modules one import away — rather than one diff, so it sees defects a
# single-diff review cannot: a capability duplicated by a second implementation,
# a module no entry point reaches, an interface grown with nothing retired. It
# reports one verdict per item and at most one treatment, and the items are
# mirrored into prompts/health_review.md, whose RUBRIC_ITEMS line the falsifier
# checks against this constant in both directions.
HEALTH_REVIEW_RUBRIC = "health"
HEALTH_REVIEW_ITEMS: tuple[str, ...] = (
    "known_findings",
    "duplicate_capability",
    "unreached",
    "interface_growth",
    "width",
    "test_debt",
)

# ── The claims rubric ───────────────────────────────────────────────────────
# A read-only run — an investigation or a brief-carried run with no commit past
# its base — leaves no diff to read and runs no gate suite, so the landed-node
# rubric's six dimensions and its added-failure count have nothing to measure.
# Its review is composed under the claims rubric instead: the reviewer re-runs
# the commands or scripts the report cites and records whether each claim
# reproduces. A finding-bearing report ranks its findings, and the review reads
# the top ones; the report is a text file under the run's directory, so the
# report's own summary line is checked against the table beneath it. The
# verdicts and the summary check are the record, and no suite-delta field is
# carried because no suite ran.
CLAIMS_RUBRIC = "claims"
CLAIM_VERDICTS: tuple[str, ...] = ("reproduced", "differs", "not-runnable")
# The verdicts the report's summary line is checked against: it either agrees
# with the table beneath it or it does not, and a reviewer that cannot read the
# table states that as ``not-runnable`` on the summary as well.
CLAIM_SUMMARY_VERDICTS: tuple[str, ...] = ("agrees", "differs", "not-runnable")
CLAIMS_REQUIRED = 3
# The keys a stored claims record may state its per-claim verdicts under. The
# parser writes ``claims``; a reviewer composing a record by hand states the same
# verdicts under ``claim_verdicts``, and one such record is stored. Both spellings
# name the same measurement, so they are folded to one before any reader judges
# the record: a reader that saw only one key would refuse a review that answered
# every claim, and two readers that folded differently would disagree about
# whether the same review is complete.
CLAIM_VERDICT_FIELDS: tuple[str, ...] = ("claims", "claim_verdicts")
# How a delivery refusal words each measure the completeness rule reports
# missing. The rule itself is not restated here: a second copy of it would
# answer differently from the one the promotion reader applies, and a record
# admitted by one and refused by the other is a review whose fate depends on
# which reader asks. The ``claims`` entry carries a ``{claims}`` placeholder
# because how many verdicts are owed is not actionable on its own: the refusal
# names the ranked claims the record left unanswered, so a reviewer re-runs
# those rather than guessing which of the report's claims it skipped.
CLAIMS_MISSING_MESSAGES: dict[str, str] = {
    "claims": (
        "review record carries no verdict for {claims}: a claims review records one "
        "`CLAIM <n>: <verdict>: <what the re-run showed>` line for each claim it "
        "is asked to check, ranked from 1, and the record owes "
        f"{CLAIMS_REQUIRED} of them — re-run the claims it skipped and store the "
        "record again"
    ),
    "claim verdicts": (
        "review record carries a claim verdict outside the vocabulary: each claim "
        f"line states one of {', '.join(CLAIM_VERDICTS)} — re-run that claim and "
        "store the record again"
    ),
    "claim_summary": (
        "review record carries no verdict for the report's summary: a claims "
        "review records one `CLAIM_SUMMARY: <agrees|differs|not-runnable>: <the "
        "report's summary line and how it compares to its table>` line, so the "
        "report's head-line figures go unchecked — compare them with the table "
        "beneath and store the record again"
    ),
}

# A figure review judges the rendered artifact as well as its source paths. Its
# findings are qualitative, so it records rubric verdicts rather than the
# landed-node score dimensions.
FIGURE_REVIEW_RUBRIC = "figure"
FIGURE_REVIEW_ITEMS: tuple[str, ...] = (
    "legibility",
    "data_ink",
    "decoration",
    "contrast",
    "table_form",
    "label_collision",
)

# ── The rubrics that measure verdicts rather than the six dimensions ────────
# Every rubric above records one verdict per item it asks about: the plan
# rubric and the plan-design rubric state whether a finding would change the
# plan, the health rubric one verdict per read target, the claims rubric one
# verdict per re-run claim, and the figure rubric one verdict per rendering
# check. None of them scores the landed-node dimensions, because none of them
# reads a landed diff. The delivery contract asks a reviewed record for its six
# text scores; the rubric the record names decides whether that is a
# measurement it owes, so a rubric listed here is exempt and one added later is
# exempted by being listed here rather than by a second rule beside the first.
ITEM_VERDICT_RUBRICS: frozenset[str] = frozenset(
    {
        CLAIMS_RUBRIC,
        FIGURE_REVIEW_RUBRIC,
        HEALTH_REVIEW_RUBRIC,
        *PLAN_REVIEW_RUBRICS,
    }
)


# ── The rubric a dispatch role is scored under.

# A review rubric is keyed by the role its run was dispatched with, because
# every run already carries that role and keying on it needs nothing new
# declared. An investigation leaves no diff and runs no suite, so it is scored
# under the claims rubric; a role that lands a diff is scored on the six
# dimensions. A role no entry names falls to the landed rubric, because every
# other role that reaches an unlisted name writes a diff.
LANDED_REVIEW_RUBRIC = "landed"
REVIEW_RUBRIC_BY_ROLE: dict[str, str] = {
    "implement": LANDED_REVIEW_RUBRIC,
    "test": LANDED_REVIEW_RUBRIC,
    "investigate": CLAIMS_RUBRIC,
}


def review_rubric_for_role(role: str) -> str:
    """The rubric a run dispatched under ``role`` is scored under.

    The role is the run's own dispatch role. A role that carries no entry is
    read as the landed rubric rather than refused: an unlisted role still
    lands a diff, and refusing it here would leave its review with no rubric
    at all.
    """
    return REVIEW_RUBRIC_BY_ROLE.get(
        str(role or "").strip().lower(), LANDED_REVIEW_RUBRIC
    )


# ── The figures one figure review judges ────────────────────────────────────
# A run that changed several figures gets one figure review, whose brief
# attaches each of them, so its record states the rubric verdicts per figure
# rather than once for the run: a single item map cannot hold two figures'
# ``legibility`` verdicts without one overwriting the other. The field below is
# that per-figure map — figure path to item verdicts — and every reader that
# asks whether the review answered its rubric reads it through
# :func:`figure_rubric_verdicts` and :func:`with_figure_verdicts`, so a record
# written in the per-figure shape and one written flat are answered alike. A
# reader that read the flat map alone reported a complete per-figure record as
# carrying no verdict at all, which is the refusal two sessions met.
FIGURE_VERDICTS_KEY = "figures"

# The figure-and-item pairs a per-figure record left unanswered, under the key
# a refusal reads them from. The folded item map can only say that an item is
# absent; this says which figure and which item, because a figure defect is
# repaired by opening the figure and an item name alone does not say which one.
FIGURE_VERDICT_SHORTFALLS_KEY = "figure_verdict_shortfalls"

# A figure reviewer writes one ``RUBRIC <item>: <verdict>`` line per item, and
# a record may store those lines without an item map beside them, so the lines
# are a second spelling of the same measurement the map carries. They are
# folded into one map before any reader judges the record, exactly as a claims
# record's ``claim_verdicts`` folds to ``claims``, and read through the one
# RUBRIC grammar this module declares for every rubric's verdict lines.
FIGURE_LINES_KEY = "rubric_lines"

# The keys a figure record may state its flat item map under, first one wins
# per item. ``rubric_items`` is the name the brief asks for. A reviewer told
# only to "include the rubric verdicts" wrote the same map as
# ``rubric_verdicts``, and records filed that way answer the rubric as fully.
FIGURE_ITEM_MAP_KEYS = ("rubric_items", "rubric_verdicts")


def figure_line_verdicts(record: Mapping[str, Any]) -> dict[str, str]:
    """The item verdicts a record states as ``RUBRIC <item>: <verdict>`` lines.

    The item name is folded to its lower-case spelling, because the rubric's
    item set is lower-case and a reviewer may capitalise the name. A line whose
    verdict is blank states nothing, so its item is left out and reads as
    missing rather than as checked. The first line for an item wins, because a
    duplicate line is not a second verdict on the same item.
    """
    lines = record.get(FIGURE_LINES_KEY)
    if not isinstance(lines, (list, tuple)):
        return {}
    stated: dict[str, str] = {}
    for line in lines:
        match = _PLAN_RUBRIC_LINE_RE.match(str(line))
        if match is None:
            continue
        item = match.group(1).lower()
        verdict = match.group(2).strip()
        if verdict and item not in stated:
            stated[item] = verdict
    return stated


def figure_rubric_verdicts(
    record: Mapping[str, Any],
) -> tuple[dict[str, str], list[str]]:
    """A figure record's item verdicts, folded from its per-figure verdicts.

    Returns the item map every rubric reader asks and the ``<figure>: <item>``
    pairs left unanswered. An item is present in the folded map only when every
    figure the record names carries a non-blank verdict for it, because a
    verdict for one figure says nothing about the next: a folded map that
    counted one figure's verdict for another's would report a review nobody
    made. A record stating its verdicts flat — one figure's record, the shape
    written before several figures shared a review — is returned as it stands,
    with no shortfall, so its reading does not move. An item the flat map does
    not answer is taken from the record's ``RUBRIC <item>: <verdict>`` lines, so
    a record that answered its rubric in the form the brief asks for and never
    folded it to an item map is read by the same verdict its reviewer wrote. A
    line answers its item for the whole record, so in a per-figure record it
    stands for every figure and clears that figure-and-item pair from the
    shortfalls.
    """
    stated: dict[str, str] = {}
    for key in FIGURE_ITEM_MAP_KEYS:
        flat = record.get(key)
        if not isinstance(flat, Mapping):
            continue
        for item, verdict in flat.items():
            if not str(stated.get(str(item)) or "").strip():
                stated[str(item)] = str(verdict)
    lines = figure_line_verdicts(record)
    for item, verdict in lines.items():
        if not str(stated.get(item) or "").strip():
            stated[item] = verdict
    figures = record.get(FIGURE_VERDICTS_KEY)
    if not isinstance(figures, Mapping):
        return stated, []
    folded: dict[str, list[str]] = {item: [] for item in FIGURE_REVIEW_ITEMS}
    shortfalls: list[str] = []
    named = 0
    for key, verdicts in sorted(figures.items(), key=lambda row: str(row[0])):
        path = str(key)
        named += 1
        stated_items = verdicts if isinstance(verdicts, Mapping) else {}
        for item in FIGURE_REVIEW_ITEMS:
            verdict = str(stated_items.get(item) or "").strip()
            if verdict:
                folded[item].append(f"{path}: {verdict}")
            else:
                shortfalls.append(f"{path}: {item}")
    answers = {
        item: "; ".join(rows) for item, rows in folded.items() if len(rows) == named
    }
    for item, verdict in lines.items():
        answers.setdefault(item, verdict)
    return answers, [
        entry for entry in shortfalls if entry.rsplit(": ", 1)[-1] not in lines
    ]


def with_figure_verdicts(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``record`` carrying a figure review's verdicts as one item map.

    A per-figure record is folded to the item map the completeness rule reads,
    and the pairs it left unanswered are carried beside it under
    :data:`FIGURE_VERDICT_SHORTFALLS_KEY` so a refusal can name the figure. A
    record already written flat is returned unchanged, so no reader sees a
    field it did not ask for.
    """
    if not isinstance(record.get(FIGURE_VERDICTS_KEY), Mapping):
        return dict(record)
    folded, shortfalls = figure_rubric_verdicts(record)
    return {
        **record,
        "rubric_items": folded,
        FIGURE_VERDICT_SHORTFALLS_KEY: [str(entry) for entry in shortfalls],
    }


# ── The template a reviewer may still be writing ────────────────────────────
# A review's brief hands the reviewer the line shapes its report must take, and
# a reviewer that pastes those shapes before it has read anything leaves the
# template's placeholders where a verdict and a finding go. Such a report parses
# as a finished review — the placeholder is non-empty text in the verdict cell
# and a claimless finding on the FINDING line — and storing it takes a record
# with no verdict and no finding back to the gate, which is how three real
# findings never reached one. The token is machine-only, so a report that still
# carries one is a report whose reviewer had not finished writing it.
REPORT_PLACEHOLDER_RE = re.compile(r"\b[A-Z][A-Z0-9_]*-PLACEHOLDER(?:-\d+)?\b")


def report_placeholders(text: str) -> list[str]:
    """The template placeholders a report still carries, each named once.

    Order is the order they appear in the report, named once each: a reviewer
    fixing its report reads the list as the places to fill, and a list that
    repeated one token per section would be longer than the repair it asks for.
    """
    found: list[str] = []
    for token in REPORT_PLACEHOLDER_RE.findall(text):
        if token not in found:
            found.append(token)
    return found


# ── The revision pair a review read ─────────────────────────────────────────
# The store already carries these five spellings. Base spellings describe the
# tree before the reviewed work; head spellings describe the landed work. A
# commit list contributes its last entry as head but cannot invent a base.
REVIEWED_BASE_KEY = "reviewed_base_sha"
REVIEWED_HEAD_KEY = "reviewed_head_sha"
BASE_REVISION_FIELDS: tuple[str, ...] = (REVIEWED_BASE_KEY, "reviewed_base")
HEAD_REVISION_FIELDS: tuple[str, ...] = (
    REVIEWED_HEAD_KEY,
    "reviewed_commit",
    "commits_read",
)
REVISION_FIELDS: tuple[str, ...] = (
    "reviewed_commit",
    "reviewed_base",
    REVIEWED_HEAD_KEY,
    REVIEWED_BASE_KEY,
    "commits_read",
)
_REVISION_LABELS = frozenset({"revision", *REVISION_FIELDS})

# The prompt is a versioned, diffable file rather than a string inside this
# module, so editing it is a text change rather than a code change. It is read
# from disk on every call: the module holds the path, not the text.
_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "review.md"

# The plan rubrics are the same shape: versioned, diffable files read from disk
# on every call, so editing a rubric is a text change rather than a code change.
_PLAN_REVIEW_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "plan_review.md"
)
_PLAN_DESIGN_REVIEW_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "plan_design_review.md"
)

# The claims rubric prompt is the same shape: a versioned file beside the two
# landed-node prompts, read from disk on every call.
_CLAIMS_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "claims_review.md"

# The health-review rubric is the same shape: a versioned file beside the other
# rubric prompts, read from disk on every call, so editing the rubric is a text
# change rather than a code change.
_HEALTH_REVIEW_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "health_review.md"
)

_FIGURE_REVIEW_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "figure_review.md"
)


# Prompt text, held against the identity of the file it was read from. A tick
# asks for a rubric once per run it classifies, so a steady tick re-read the
# same unchanged bytes hundreds of times. The identity is the stat identity, so
# an edit changes it and the next call reads the new text.


def _prompt_text(path: Path) -> str:
    return file_memo.memoized(
        "review_prompt", path, lambda: path.read_text(encoding="utf-8")
    )


def _sha_from(value: Any) -> str | None:
    """Reduce a stored or emitted revision value to one sha, or ``None``.

    A commit list reduces to its last entry, which is the head the review read;
    an empty string, ``None`` and an empty list all reduce to ``None``. The
    caller decides what that means — a spelling carried with no usable value is
    a recorded absence, which is why this returns ``None`` rather than raising.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (list, tuple)):
        for item in reversed(value):
            if isinstance(item, str) and item.strip():
                return item.strip()
        return None
    return None


def _first_carried_revision(
    record: Mapping[str, Any], fields: tuple[str, ...]
) -> tuple[bool, str | None]:
    """Return the first carried revision without treating emptiness as absence."""
    for field in fields:
        if field in record:
            return True, _sha_from(record[field])
    return False, None


def carried_revision_pair(
    record: Mapping[str, Any],
) -> tuple[bool, str | None, bool, str | None]:
    """Resolve the base/head pair from the five spellings the store carries.

    Each boolean is key presence rather than truthiness. A carried empty value
    is therefore preserved as a recorded absence and never falls through to a
    lower-precedence spelling. ``commits_read`` contributes only the head: a
    list of landed commits does not identify the tree they were based on.
    """
    base_carried, base_sha = _first_carried_revision(record, BASE_REVISION_FIELDS)
    head_carried, head_sha = _first_carried_revision(record, HEAD_REVISION_FIELDS)
    return base_carried, base_sha, head_carried, head_sha


# ── Resolving the revisions a record carries ────────────────────────────────
# A review record's revision pair is typed by hand more often than not, and a
# sha that lost characters mid-value still looks like one. A record keyed to a
# revision that names no commit matches nothing a reader compares against, so
# the mistake survives every reader until the reviewed run's own promotion
# fails to find the review it was promised — and the whole review has to be
# bought again. The pair is therefore resolved against the reviewed run's own
# repository while its tree is readable, and a carried revision that names no
# commit there is refused at both the write and the review run's check.


def _reviewed_run_pointer(reviewed_run_id: str) -> Mapping[str, Any] | None:
    """The reviewed run's live pointer, or ``None`` when it is not readable.

    The import is local because the run registry and the recovery reflex both
    read this module, so a module-level edge back to them would be a cycle.
    """
    if not reviewed_run_id:
        return None
    from reckon.crew.node import CrewError
    from reckon.crew.open_run_index import pointers
    from reckon.crew.runs import read_pointer

    snapshot = pointers()
    if snapshot is not None:
        return next(
            (row for row in snapshot if row.get("run_id") == reviewed_run_id), None
        )
    try:
        return read_pointer(reviewed_run_id)
    except (CrewError, OSError, ValueError):
        return None


def unresolved_reviewed_revision(record: Mapping[str, Any]) -> str | None:
    """The refusal a record earns when a carried revision names no commit.

    The reviewed run's own live pointer supplies both facts the refusal rests
    on: the repository the carried revisions must resolve in — the tree the
    run worked in, whose object store holds every commit the review could have
    read — and the head that tree actually carries, so the refusal names the
    stored value beside the real one and the reviewer repairs its own record
    while it still holds its turn. A record carrying no revision at all is
    left to the gates that require the pair, and a reviewed run with no
    readable pointer or tree is left alone: there is nothing to resolve
    against, and a guess about a reclaimed tree would refuse records that are
    correct. Formatting belongs to the caller, so the same sentence serves the
    store's write and the manifest check from one definition.
    """
    base_carried, base_sha, head_carried, head_sha = carried_revision_pair(record)
    carried = (
        (REVIEWED_BASE_KEY, base_sha if base_carried else None),
        (REVIEWED_HEAD_KEY, head_sha if head_carried else None),
    )
    if not any(sha for _key, sha in carried):
        return None
    pointer = _reviewed_run_pointer(str(record.get("reviewed_run_id") or "").strip())
    if pointer is None:
        return None
    from reckon.crew.recovery import (
        _resolve_commit,
        _review_tree,
        _run_head_for_review,
    )

    tree = _review_tree(pointer)
    if tree is None:
        return None
    for key, sha in carried:
        if not sha or _resolve_commit(tree, sha):
            continue
        head = _run_head_for_review(pointer)
        actual = (
            f"the reviewed worktree's head is {head!r}"
            if head
            else "the reviewed worktree carries no readable head"
        )
        return (
            f"{key} {sha!r} does not resolve to a commit in the reviewed "
            f"repository {str(tree)!r}; {actual}"
        )
    return None


def _manifest_write_paths(text: str) -> tuple[str, ...]:
    """The declared write paths a delivered manifest names, or nothing.

    A run's own directory holds the manifest it delivered, whose declared write
    paths survive there after the pointer and the ledger row are gone. The
    declared set is read first and the changed set second: the declared set is
    what the node's checks were matched against when it ran, while a node that
    changed nothing still owed every check its declaration selected. Both fields
    are read through the module's manifest-field reader, so a field this function
    reads is a field the rest of the contract reads the same way.
    """
    for key in ("orientation_write_paths", "changed_paths"):
        for part in _manifest_field_lines(text, key):
            try:
                value = json.loads(part)
            except ValueError:
                continue
            if isinstance(value, list):
                paths = tuple(str(item) for item in value if str(item).strip())
                if paths:
                    return paths
    return ()


def _stored_run_row(project: str, reviewed_run_id: str) -> Mapping[str, Any] | None:
    """The committed per-run row beside a project's ledger, or ``None``.

    The row is written when a run is promoted, which is also when its live
    pointer is reclaimed, so it is the source that outlives the pointer. A
    project that names no readable ledger, and a row that is absent, unreadable
    or not an object, all yield ``None``: a run whose row cannot be read is a
    run whose node the caller must find elsewhere or refuse on.
    """
    from reckon import ledger

    try:
        row = json.loads(
            ledger.run_path(project, reviewed_run_id).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, ledger.LedgerError):
        return None
    return row if isinstance(row, Mapping) else None


def _stored_reviewed_node(
    record: Mapping[str, Any], reviewed_run_id: str
) -> Mapping[str, Any] | None:
    """The node a reviewed run ran as, read from the records it left behind.

    A live pointer is reclaimed when its run is promoted, so a review checked
    after its subject was promoted would otherwise resolve no checks at all and
    the guard would switch itself off exactly when the review is filed. Two
    sources outlive the pointer. The committed per-run row beside the project's
    ledger carries the node definition the run was dispatched from, write paths
    included; failing that, the run's own directory holds the manifest it
    delivered, which names the paths it declared. Both are read here before the
    caller is told the checklist cannot be established.
    """
    project = str(record.get("project") or "").strip()
    if project:
        row = _stored_run_row(project, reviewed_run_id)
        if isinstance(row, Mapping):
            node = row.get("node_definition")
            if isinstance(node, Mapping) and node.get("write_paths"):
                return node
    directory = _run_directory(reviewed_run_id)
    if directory is None:
        return None
    try:
        text = (directory / _MANIFEST_FILE_NAME).read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return None
    paths = _manifest_write_paths(text)
    return {"write_paths": list(paths)} if paths else None


def declared_review_checks(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    """The declared check ids the reviewed node's write paths require.

    The checklist a composed brief carried, the verdicts a parser requires and
    the answers the delivery contract holds a record to are one list, matched by
    the one module that answers which rules a node touches: the reviewed run
    carries the node, its write paths select the checks, and the project's
    flight layer declares them.

    The return distinguishes three states, because collapsing them is how the
    guard switches itself off. ``()`` is a resolved checklist that owes nothing
    — the project declared no checks, or declared none for this node — and is
    held to none. ``None`` is a checklist that could not be established: the
    reviewed run's node is readable from the live pointer, from the committed
    per-run row or from the run's own delivered manifest, and when none of the
    three can be read the contract refuses the record rather than reading an
    unreadable subject as owing nothing. A project that declares no review
    check at all is not in that state — every node under it owes the same empty
    checklist — so it resolves to ``()`` without the node.

    A record naming no reviewed run is the one case that returns ``()`` without
    resolving anything: the missing-key refusals already name it, and refusing
    it twice would report one defect as two. The import is local because the
    brief composer reads this module, so a module-level edge back to it would be
    a cycle.
    """
    project = str(record.get("project") or "").strip()
    reviewed_run_id = str(record.get("reviewed_run_id") or "").strip()
    if not project or not reviewed_run_id:
        return ()
    pointer = _reviewed_run_pointer(reviewed_run_id)
    node: Mapping[str, Any] | None = None
    if pointer is not None and isinstance(pointer.get("node"), Mapping):
        node = pointer["node"]
    if node is None:
        node = _stored_reviewed_node(record, reviewed_run_id)
    from reckon.crew.domain_rules import declares_review_checks
    from reckon.crew.recovery_review_subject import domain_review_checks

    if node is None:
        # A project declaring no checks under any node puts every node the same
        # empty checklist, so "nothing owed" is established here rather than
        # guessed; a project that declares checks cannot say which of them this
        # node touched, and that is the state the caller refuses on.
        return None if declares_review_checks(project) else ()
    return tuple(str(check.id) for check in domain_review_checks(project, node))


def _answered_check_ids(record: Mapping[str, Any]) -> set[str]:
    """The declared check ids a record carries an answered verdict for.

    Folded to lower case, because a check's id is matched the way the parser
    matches it. Both spellings are read: the ``item_verdicts`` a parse that was
    handed the declared set writes, and the reviewer's own ``VERDICT`` lines in
    the emitted text it stored — the only place an answer survives when the
    parse was not handed the set. A line stating no recognised outcome answers
    nothing, which is the rule the parser applies.
    """
    answered: set[str] = set()

    def _record(name: str, sentence: str) -> None:
        if sentence.strip() and check_verdict_outcome(sentence) is not None:
            answered.add(name.strip().lower())

    verdicts = record.get("item_verdicts")
    if isinstance(verdicts, Mapping):
        for item, sentence in verdicts.items():
            _record(str(item), str(sentence))
    for line in _review_text_lines(str(record.get("raw_text") or "")):
        match = _VERDICT_RE.match(line)
        if match:
            _record(match.group(1), match.group(2))
    return answered


def unanswered_review_checks(record: Mapping[str, Any]) -> list[str]:
    """The refusals a record earns for each declared check it left unanswered.

    A review is composed to answer the checks its node touches, so a record
    carrying no verdict for one has not finished the review it was dispatched
    for: the delivery contract refuses it and names the check, rather than
    filing it as a review that answered everything. The checks are resolved here
    rather than handed in, because the parser reads a reviewer's emitted text
    and the review it belongs to is not passed to it — so the contract, which
    does hold the record, is where a skipped check is caught.

    A record whose owed checks cannot be established is refused for that reason
    instead of passing as one that owed none: the two states read identically
    from the outside, and only one of them is a review that answered its
    checklist. Formatting belongs to the caller, so one sentence serves the
    store's write, the reviewer's own ``crew check --review`` and the audit that
    reads stored records.
    """
    reviewed_run_id = str(record.get("reviewed_run_id") or "").strip()
    checks = declared_review_checks(record)
    if checks is None:
        return [
            (
                f"review record names reviewed run {reviewed_run_id!r}, whose "
                "declared checks cannot be established: neither its live pointer, "
                "its committed run record nor its run directory could be read, so "
                "the review cannot be shown to have answered the checks it owed — "
                "restore the run's record and check the review again"
            )
        ]
    if not checks:
        return []
    answered = _answered_check_ids(record)
    return [
        f"review record answers no verdict for the declared check {check!r}: the "
        "reviewed node's write paths match a check this project declared, so the "
        f"review owes a `VERDICT {check}: pass|fail — <what you read>` line and "
        "the record carries none — restate the verdict and store the record again"
        for check in checks
        if check.strip().lower() not in answered
    ]


class ReviewScoreError(ValueError):
    """A score fell outside the allowed range and was refused, not clamped.

    The error message names the dimension and the offending value so the
    caller can show the reviewer what was rejected. Clamping would turn a
    wrong score into a plausible one; refusal keeps it visible.
    """

    def __init__(self, dimension: str, value: int) -> None:
        self.dimension = dimension
        self.value = value
        super().__init__(
            f"review score for {dimension} is {value}; "
            f"allowed range is 0..{REVIEW_MAX_SCORE}"
        )


# ── The prompt ──────────────────────────────────────────────────────────────


def load_review_prompt() -> str:
    """The review prompt, read from disk unless the prompt file is unchanged."""
    return _prompt_text(_PROMPT_PATH)


def load_claims_review_prompt() -> str:
    """The claims prompt, read from disk unless the prompt file is unchanged."""
    return _prompt_text(_CLAIMS_PROMPT_PATH)


def load_plan_review_prompt() -> str:
    """The plan-review prompt, read from disk unless the file is unchanged."""
    return _prompt_text(_PLAN_REVIEW_PROMPT_PATH)


def load_plan_design_review_prompt() -> str:
    """The plan-design prompt, read from disk unless the file is unchanged."""
    return _prompt_text(_PLAN_DESIGN_REVIEW_PROMPT_PATH)


def load_health_review_prompt() -> str:
    """The health prompt, read from disk unless the file is unchanged."""
    return _prompt_text(_HEALTH_REVIEW_PROMPT_PATH)


def load_figure_review_prompt() -> str:
    """The figure prompt, read from disk unless the file is unchanged."""
    return _prompt_text(_FIGURE_REVIEW_PROMPT_PATH)


# ── The parser ──────────────────────────────────────────────────────────────
# The emitted form the prompt asks for is one line per element:
#     VERDICT <item>: <one sentence saying what was read and what was found>
#     SCORE <dimension>: <integer 0..20>
#     JUSTIFICATION <dimension>: <one sentence citing a path or a line>
#     FINDING <file>:<line> <what is wrong and why it matters>
#     FINDING <file>:<line> <severity>: <what is wrong and why it matters>
# The second finding form says whether the defect blocks the node's landing; the
# severity is one of the declared values above. A finding that states no
# severity carries no ``severity`` field: a defaulted one would be a judgement
# nobody made, which is the state the gate exists to distinguish.
# Lines in any other shape are ignored, so the reviewer may surround the
# emitted lines with prose without breaking the parse.

_SCORE_RE = re.compile(
    r"^SCORE\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(\S+)\s*$", re.IGNORECASE
)
_JUST_RE = re.compile(
    r"^JUSTIFICATION\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", re.IGNORECASE
)
# The item group carries the characters a declared review check's id may use,
# because those checks are named by the project that declared them rather than
# by a constant here. The captured item is still matched against a known set, so
# a line naming nothing declared is ignored exactly as before.
_VERDICT_RE = re.compile(
    r"^VERDICT\s+([A-Za-z_][A-Za-z0-9_.-]*)\s*:\s*(.*)$", re.IGNORECASE
)
_CALL_SITES_RE = re.compile(r"^CALL_SITES\s*:\s*(.*)$", re.IGNORECASE)
# The claims rubric emits one line per re-run claim and one for the report's
# own summary:
#     CLAIM <rank>: <reproduced|differs|not-runnable>: <what the re-run showed>
#     CLAIM_SUMMARY: <agrees|differs|not-runnable>: <the report's summary line and how it compares to its table>
# The verdict is the second colon-delimited field; the detail is everything after
# the third colon, so a detail may carry its own colons.
_CLAIM_RE = re.compile(
    r"^CLAIM\s+(\S+?)\s*:\s*([A-Za-z][A-Za-z-]*)\s*:\s*(.+)$", re.IGNORECASE
)
_CLAIM_SUMMARY_RE = re.compile(
    r"^CLAIM_SUMMARY\s*:\s*([A-Za-z][A-Za-z-]*)\s*:\s*(.+)$", re.IGNORECASE
)
_FIND_RE = re.compile(r"^FINDING\s+(\S+)\s*(.*)$", re.IGNORECASE)
# The positive-control lines a gating review emits:
#     REDERIVED: <the number, its re-derived value, and the receipt it was read from>
#     GATE_RERUN: <command> at <revision>: <passed|failed> — <what it reported>
#     CONTROL_CHECK: <the declared mutation>: <reddened|did not redden> — <failure ids or why>
# The text after the label is kept verbatim, so a later reader can check the
# emitted sentence against the record it cites rather than trusting a word.
_REDERIVED_RE = re.compile(r"^REDERIVED\s*:\s*(.*)$", re.IGNORECASE)
_GATE_RERUN_RE = re.compile(r"^GATE_RERUN\s*:\s*(.*)$", re.IGNORECASE)
_CONTROL_CHECK_RE = re.compile(r"^CONTROL_CHECK\s*:\s*(.*)$", re.IGNORECASE)
_REVISION_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")


def _as_int(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def _stated_severity(text: str) -> str | None:
    """Return the declared severity a finding's text states, or ``None``.

    A finding states its severity by opening with one of the declared values
    and a colon. The word is matched case-insensitively and recorded in its
    declared spelling. The vocabulary decision is :func:`declared_severity`'s,
    so a word outside the vocabulary states nothing this parser can read: it
    stays where the reviewer wrote it — in the text — and no severity is
    recorded, since a guess would put a judgement in the record that nobody
    made. The text itself is never rewritten, so a finding parses to the same
    ``file``, ``line`` and ``text`` it parsed to before this slot existed.
    """
    word, separator, _ = text.partition(":")
    if not separator:
        return None
    return declared_severity({"severity": word.strip().lower()})


def _review_text_lines(text: str) -> Iterator[str]:
    """Yield each stripped line of emitted reviewer text.

    Both reviewer-text grammars read line by line and ignore every line their
    own shape does not match, so prose around the emitted lines does not break
    the parse. The splitting and trimming live here once, so the code-review and
    plan-report grammars cannot drift in how they read the text they are given.
    """
    for raw in text.splitlines():
        yield raw.strip()


# The statuses a stored run-review record may carry, and the only values
# ``parse_review`` writes: a review that recognised at least one score
# (``"parsed"``), one that recognised none (``"unparsed"``), and one whose
# revision pair could not identify the diff (``"incomplete"``). A reader acts
# on ``"parsed"`` alone, so a record carrying any other status is one no reader
# acts on. The set is public so a reader that selects reviews imports it rather
# than restating the vocabulary and drifting from it.
RECOGNISED_REVIEW_STATUSES: frozenset[str] = frozenset(
    {"parsed", "unparsed", "incomplete"}
)


def store_review_refusals(record: Mapping[str, Any]) -> list[str]:
    """Return the store's read-only refusals for a run review."""
    refusals = []
    if not record.get("project"):
        refusals.append("missing project")
    if not names_a_review_subject(record):
        refusals.append(
            "review record names neither a reviewed run nor a plan, so it has no subject"
        )
    if not record.get("reviewed_run_id"):
        refusals.append("missing reviewed_run_id")
    if not carries_review_material(record):
        refusals.append("missing review material")
    status_refusal = review_status_refusal(record)
    if status_refusal:
        refusals.append(status_refusal)
    if not refusals:
        revision_refusal = unresolved_reviewed_revision(record)
        if revision_refusal:
            refusals.append(revision_refusal)
    return refusals


def missing_claim_ranks(record: Mapping[str, Any]) -> list[str]:
    """The ranked claims a claims record carries no verdict for, in rank order.

    A claims review answers the report's top ``CLAIMS_REQUIRED`` ranked claims,
    so a skipped re-run is named by the rank it left out. Both spellings of a
    claim's identity answer a rank — the ``CLAIM <n>`` line's rank and the id a
    structured record may carry instead — because a claim that states its id is
    still a claim the reviewer answered. The record must already carry its
    verdicts under the canonical key; :func:`with_canonical_claims` folds them
    first.
    """
    claims = record.get("claims")
    answered: set[str] = set()
    if isinstance(claims, list):
        for claim in claims:
            if not isinstance(claim, Mapping):
                continue
            for key in ("rank", "id"):
                value = claim.get(key)
                if value is not None and not isinstance(value, bool):
                    text = str(value).strip().lstrip("#")
                    if text:
                        answered.add(text)
    return [
        str(rank) for rank in range(1, CLAIMS_REQUIRED + 1) if str(rank) not in answered
    ]


def _claims_owed_phrase(record: Mapping[str, Any]) -> str:
    """How a refusal names the claims a record left unanswered."""
    ranks = missing_claim_ranks(record)
    label = "claim" if len(ranks) == 1 else "claims"
    return f"{label} {', '.join(ranks)}"


def claims_verdict_refusals(record: Mapping[str, Any]) -> list[str]:
    """The refusals a claims record earns for a measure it left unanswered.

    A claims review re-runs the claims the report ranks highest and records one
    verdict for each, plus one for the report's own summary line. Whether a
    stored record carries that measurement is decided in one place — the
    promotion reader's ``_claims_missing_measures`` — because a record admitted
    here and refused at promotion is a review whose fate depends on which reader
    asks: it passes its delivery check and then cannot land. So this function
    calls that rule rather than restating it, and every refusal it returns names
    one of the measures the stored record is missing — and, for the verdicts
    themselves, the ranks of the claims left unanswered, so the refusal says
    which re-run is owed.

    The rule is imported at call time because the module that owns it reads this
    one, and a module-level edge would close a cycle. A measure it reports that
    this table cannot word raises rather than being dropped, so a rule that grows
    a measure fails loudly here instead of going unreported. The record's verdicts
    are folded to their canonical key first, by the same
    :func:`with_canonical_claims` the store's read path applies, so a record
    written by hand under the other spelling is judged on the answers it gave.
    """
    from .recovery_review_subject import _claims_missing_measures

    canonical = with_canonical_claims(record)
    refusals: list[str] = []
    for name in _claims_missing_measures(canonical):
        message = CLAIMS_MISSING_MESSAGES[name]
        if name == "claims":
            message = message.format(claims=_claims_owed_phrase(canonical))
        refusals.append(message)
    return refusals


#: The value ``added_failure_count`` carries when a review files a waived count.
#: A run whose suite delta was waived produced no pair of arms to difference, so
#: its review states that no count exists rather than the number zero: zero is a
#: measured clean pair, and a reader cannot tell the two apart once the count is
#: an integer. The waived form is accepted only against a run that carries the
#: suite-delta waiver, which is what keeps an absent count from passing as one.
WAIVED_ADDED_FAILURE_COUNT = "waived"

#: The committed ``suite_delta.status`` values a recorded waiver may appear
#: under. Two spellings write one fact: a pair whose added failure or whose arms
#: were waived records ``waived``, and a matched pair that ``crew complete
#: --waive-suite-delta`` was given a reason for records ``clean`` with that
#: reason in ``waiver_reason``, because there the status names what the evidence
#: found rather than how it was accepted. A reader that knew only the first
#: spelling made the waiver invisible once the run's pointer was gone, so a
#: review of a run that landed clean-with-reason was refused its waived count.
WAIVER_ROW_STATUSES = ("waived", "clean")


def _recorded_waiver_reason(value: object, *, statuses: Sequence[str] = ()) -> str:
    """The reason a recorded suite-delta waiver carries, or "".

    ``statuses``, when given, admits only those ``status`` values. The two
    spellings a record may use differ in status rather than in where the reason
    lives: a pair whose addition or arms were waived records ``waived``, and a
    matched pair that ``crew complete --waive-suite-delta`` was given a reason
    for records ``clean`` with that reason beside it, because the status names
    what the evidence found rather than how it was accepted. Both carry
    ``waiver_reason``, and a record carrying neither form yields nothing.
    """
    if not isinstance(value, Mapping):
        return ""
    if statuses and str(value.get("status") or "") not in statuses:
        return ""
    return str(value.get("waiver_reason") or value.get("reason") or "").strip()


def recorded_suite_delta_waiver(reviewed_run_id: object, project: object = "") -> str:
    """The reason a run's suite delta stands waived, or "" when it does not.

    One reader for every place a waived review count is judged, so filing, the
    delivery check, a repair and a later audit all answer from the same record.
    Two sources hold it and both are read: the live pointer, which carries the
    waiver from the ``crew complete --waive-suite-delta`` attempt that recorded
    it until the run's promotion writes its row, and the committed row, which is
    what a stored review is judged against once the pointer is gone. A run
    carrying neither has no waiver, and a review may not read one into it.
    """
    run_id = str(reviewed_run_id or "").strip()
    if not run_id:
        return ""
    try:
        pointer = _reviewed_run_pointer(run_id) or {}
    except Exception:  # noqa: BLE001 - an unread pointer is a run with no waiver
        pointer = {}
    reason = _recorded_waiver_reason(pointer.get("suite_delta_waiver"))
    if reason:
        return reason
    reason = _recorded_waiver_reason(
        pointer.get("suite_delta"), statuses=WAIVER_ROW_STATUSES
    )
    if reason:
        return reason
    named_project = str(pointer.get("project") or project or "").strip()
    if not named_project:
        return ""
    from reckon import run_store

    try:
        rows = run_store.stored_run_rows(named_project, run_ids=[run_id])
    except Exception:  # noqa: BLE001 - an unread store is no waiver either
        return ""
    for row in rows or ():
        reason = _recorded_waiver_reason(
            row.get("suite_delta"), statuses=WAIVER_ROW_STATUSES
        )
        if reason:
            return reason
    return ""


def waived_failure_count_refusals(
    record: Mapping[str, Any], *, suite_delta_waiver: bool | None = None
) -> list[str]:
    """The refusals a review's ``added_failure_count`` form earns, if any.

    The waived form is accepted only for a run whose suite delta is waived: the
    count exists to show that a delivered head is no redder than its base, and a
    run that produced no comparable pair owes that absence to a written reason
    before a review may state it instead of a number. ``suite_delta_waiver`` is
    the caller's own reading of the run; ``None`` resolves it from the run's
    record here, which reads the live pointer beside the committed row.

    A record naming an integer is judged only for agreement with its ids, so the
    measured form is exactly as it was. A null or missing count is refused as it
    always was: an absent count is never read as zero.
    """
    count = record.get("added_failure_count")
    if count != WAIVED_ADDED_FAILURE_COUNT:
        refusals: list[str] = []
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            refusals.append("missing or invalid added_failure_count")
        return refusals
    refusals = []
    reason = record.get("added_failure_waiver")
    if not isinstance(reason, str) or not reason.strip():
        refusals.append(
            "missing added_failure_waiver: a waived added_failure_count must "
            "state why the reviewed run has no count to file"
        )
    if suite_delta_waiver is None:
        suite_delta_waiver = bool(
            recorded_suite_delta_waiver(
                record.get("reviewed_run_id"), record.get("project")
            )
        )
    if not suite_delta_waiver:
        refusals.append(
            "added_failure_count is waived but the reviewed run records no "
            "suite-delta waiver: only a run whose suite delta is waived with "
            "`crew complete --waive-suite-delta '<why>'` may file a waived "
            "count"
        )
    return refusals


def review_record_refusals(
    record: Mapping[str, Any], *, suite_delta_waiver: bool | None = None
) -> list[str]:
    """Check the current review delivery contract and the store's refusals."""
    required = (
        "project",
        "reviewed_run_id",
        "review_run_id",
        "reviewed_base_sha",
        "reviewed_head_sha",
    )
    refusals = [
        f"missing {key}" for key in required if not str(record.get(key) or "").strip()
    ]
    # A record under a verdict-per-item rubric is not scored on the six text
    # dimensions, so it needs neither a ``scores`` mapping nor the dimensions
    # inside one. Its reviewer records a verdict per rubric item instead, so the
    # absence of the text scores is the rubric, not an omission.
    rubric = _review_record_rubric(record)
    if rubric not in ITEM_VERDICT_RUBRICS:
        scores = record.get("scores")
        if not isinstance(scores, Mapping):
            refusals.append("missing scores")
        elif record.get("status") == "parsed":
            refusals.extend(
                f"missing scores.{key}"
                for key in REVIEW_DIMENSIONS
                if key not in scores
            )
    elif rubric == CLAIMS_RUBRIC:
        refusals.extend(claims_verdict_refusals(record))
    count = record.get("added_failure_count")
    refusals.extend(
        waived_failure_count_refusals(record, suite_delta_waiver=suite_delta_waiver)
    )
    ids = record.get("added_failure_ids")
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        refusals.append("missing or invalid added_failure_ids")
    elif count == WAIVED_ADDED_FAILURE_COUNT and ids:
        # A waived count names no failure, so a list beside it claims failures
        # the record also says it cannot count.
        refusals.append(
            "added_failure_ids must be empty when added_failure_count is waived"
        )
    elif isinstance(count, int) and count != len(ids):
        refusals.append("added_failure_count differs from added_failure_ids")
    if not isinstance(record.get("findings"), list):
        refusals.append("missing findings")
    refusals.extend(unanswered_review_checks(record))
    for refusal in store_review_refusals(record):
        if refusal not in refusals:
            refusals.append(refusal)
    return refusals


def review_status_refusal(record: Mapping[str, Any]) -> str | None:
    """Refuse a record with an unreadable status or a finding with no claim.

    The one check on a record's status, so the store that writes a record and
    every reader that judges one already written cannot disagree about which
    statuses are recognised. A record whose ``status`` is absent, or carries no
    usable value, is refused naming the accepted set: a reader that selects
    ``parsed`` alone reads such a record as absent, so a record carrying any
    other status sits on disk claiming a verdict that no consumer ever reads.
    The accepted set is :data:`RECOGNISED_REVIEW_STATUSES`, and formatting
    belongs to the caller, so the store's write and the manifest check report
    from one definition.
    """
    accepted = ", ".join(sorted(RECOGNISED_REVIEW_STATUSES))
    status = record.get("status")
    if not status:
        return (
            "review record carries no status, so no reader can act on it; the "
            f"accepted statuses are {accepted}"
        )
    if status not in RECOGNISED_REVIEW_STATUSES:
        return (
            f"review record carries status {status!r}, which no reader acts on; "
            f"the accepted statuses are {accepted}"
        )
    claimless = claimless_findings(record)
    if claimless:
        entries = "; ".join(
            f"index {index} keys "
            + (
                ", ".join(sorted(str(key) for key in finding))
                if isinstance(finding, Mapping)
                else "(not a mapping)"
            )
            for index, finding in claimless
        )
        accepted = ", ".join(FINDING_CLAIM_FIELDS)
        return (
            f"review record has findings that state no claim: {entries}; "
            f"accepted claim fields are {accepted}"
        )
    return None


def _score_total(scores: Mapping[str, Any], absent: Iterable[str] = ()) -> int | None:
    """Sum the six measured dimensions only when every score is present."""
    if absent:
        return None
    values = [scores.get(dimension) for dimension in REVIEW_DIMENSIONS]
    if any(not isinstance(value, int) or isinstance(value, bool) for value in values):
        return None
    return sum(values)


def _derive_landed_total(record: Mapping[str, Any]) -> dict[str, Any]:
    """Use measured scores for a landed review's total on write, and on read
    for a record that carries no integer total of its own."""
    result = dict(record)
    if result.get("rubric") == CLAIMS_RUBRIC:
        return result
    scores = result.get("scores")
    total = (
        _score_total(scores, result.get("absent") or ())
        if isinstance(scores, Mapping)
        else None
    )
    reported = result.get("total")
    if reported is not None and reported != total:
        result.setdefault("reviewer_total", reported)
    result["total"] = total
    return result


def _has_integer_total(record: Mapping[str, Any]) -> bool:
    """Whether the record already carries an integer total to read as its own."""
    total = record.get("total")
    return isinstance(total, int) and not isinstance(total, bool)


def parse_review(
    text: str,
    *,
    record: Mapping[str, Any] | None = None,
    review_checks: Sequence[str] = (),
) -> dict[str, Any]:
    """Parse emitted review text into the complete dimension schema.

    Returns a record shaped like the stored one, without the run metadata a
    call site adds before persisting:

    - ``status`` — ``"parsed"`` when at least one SCORE line was recognised,
      ``"unparsed"`` when none of the emitted text parsed as a review.
    - ``scores`` — dimension to score, for the dimensions that were emitted.
    - ``absent`` — schema dimensions with no recognised SCORE line.
    - ``justifications`` — dimension to its one-sentence justification.
    - ``item_verdicts`` — checklist item to the verdict sentence it carried,
      for the items that were emitted with text. A declared review check joins
      the same mapping under its own id, once its verdict states one of
      :data:`CHECK_VERDICT_OUTCOMES`.
    - ``absent_items`` — checklist items with no recognised VERDICT line, or
      with one carrying no text: a line that says nothing is not a verdict.
      Every declared check in ``review_checks`` that carried no answered verdict
      is named here after the fixed items, in the order it was declared.
    - ``item_aggregate`` — how many checklist items carried a verdict, when
      every item did, otherwise ``None``. Withheld on the same rule as the
      total: a count over the items that happen to be present reads as a
      review that checked fewer, which is indistinguishable from one that
      skipped one.
    - ``call_sites`` and ``call_site_count`` — the production call sites the
      reviewer verified against the change and their parseable count. An
      explicit ``CALL_SITES: none`` records an empty list and zero; an omitted
      or empty line leaves both keys absent because omission and zero are
      different claims.
    - ``call_sites_emission`` — ``"empty"`` when the reviewer emitted the
      label but supplied no site, whitespace, or only separators. The count
      remains absent in this state because the line measured nothing.
    - ``findings`` — a list of ``{"file", "line", "text"}``, each carrying a
      ``severity`` key only when the finding stated one of the declared values;
      a finding that states none is recorded without the key, never defaulted.
      A declared check answered ``fail`` contributes a finding of its own,
      carrying :data:`BLOCKING_FINDING_SEVERITY` and the check's id with the
      verdict as its text, so the review reports the check's question as
      unanswered-and-defective rather than as a topic it merely discussed.
    - ``total`` — the arithmetic sum of the parsed scores when every dimension
      is present, otherwise ``None``. The total is never computed over a
      subset: a total taken over fewer dimensions is a lower score
      indistinguishable from a worse one.
    - ``reviewed_base_sha`` and ``reviewed_head_sha`` — the revision pair the
      review read. Base and head legacy spellings are normalised independently;
      a commit list supplies only its last entry as head. When ``record`` was
      supplied and either usable half is absent, ``status`` is ``"incomplete"``
      even when every score parsed: one revision cannot identify the diff.
    - ``raw_text`` — the verbatim emitted text, so a later reader can
      re-derive the parse from the record alone.

    ``record`` is the merged record a call site already holds — the stored
    metadata carrying legacy spellings of the pair. Supplying it lets an
    existing stored record be parsed and canonicalised in one call.

    ``review_checks`` names the declared review checks the review was composed
    for, taken from the same matcher that composed them into its brief
    (:func:`reckon.crew.domain_rules.rules_for`). They are the required set: one
    answered verdict is owed for each, and a record owing one is ``"incomplete"``
    whether the omission is the line or its outcome.

    A score outside ``0..REVIEW_MAX_SCORE`` raises :class:`ReviewScoreError`
    naming the dimension and the value; it is never clamped into range.
    """
    source_record = record
    scores: dict[str, int] = {}
    justifications: dict[str, str] = {}
    dimension_owners: dict[str, str] = {}
    item_verdicts: dict[str, str] = {}
    findings: list[dict[str, str]] = []
    claims: list[dict[str, str]] = []
    claim_summary: dict[str, str] | None = None
    call_sites: list[str] = []
    call_sites_seen = False
    call_sites_emission: str | None = None
    base_carried = False
    base_sha: str | None = None
    head_carried = False
    head_sha: str | None = None
    rederived_number = ""
    gate_rerun = ""
    control_check = ""
    declared_checks = tuple(str(check) for check in review_checks if str(check).strip())
    declared_by_folded = {check.lower(): check for check in declared_checks}
    for line in _review_text_lines(text):
        match = _SCORE_RE.match(line)
        if match:
            dimension = match.group(1).lower()
            value = _as_int(match.group(2))
            if value is None:
                continue
            if not 0 <= value <= REVIEW_MAX_SCORE:
                raise ReviewScoreError(dimension, value)
            if dimension in REVIEW_DIMENSIONS:
                scores[dimension] = value
            continue
        match = _JUST_RE.match(line)
        if match:
            dimension = match.group(1).lower()
            if dimension in REVIEW_DIMENSIONS:
                justifications[dimension] = match.group(2).strip()
            continue
        match = _VERDICT_RE.match(line)
        if match:
            item = match.group(1).lower()
            verdict = match.group(2).strip()
            if item in REVIEW_ITEMS and verdict:
                item_verdicts[item] = verdict
                continue
            check = declared_by_folded.get(item)
            if check is not None and verdict:
                outcome = check_verdict_outcome(verdict)
                if outcome is not None:
                    item_verdicts[check] = verdict
                    if outcome == FAILED_CHECK_OUTCOME:
                        findings.append(
                            {
                                "text": f"{check}: {verdict}",
                                "severity": BLOCKING_FINDING_SEVERITY,
                            }
                        )
            continue
        match = _CALL_SITES_RE.match(line)
        if match:
            call_sites_seen = True
            value = match.group(1).strip()
            if value.lower() == "none":
                call_sites_emission = "none"
                item_verdicts["call_sites"] = "no production call sites found"
            else:
                call_sites = [site.strip() for site in value.split(",") if site.strip()]
                if call_sites:
                    call_sites_emission = "sites"
                    item_verdicts["call_sites"] = (
                        f"verified {len(call_sites)} production call site(s)"
                    )
                else:
                    call_sites_seen = False
                    call_sites_emission = "empty"
            continue
        match = _OWNER_RE.match(line)
        if match:
            dimension = match.group(1).lower()
            actor = match.group(2).strip().lower()
            if dimension in REVIEW_DIMENSIONS and actor in DIMENSION_OWNER_ACTORS:
                dimension_owners[dimension] = actor
            continue
        match = _REVISION_RE.match(line)
        if match and match.group(1).lower() in _REVISION_LABELS:
            label = match.group(1).lower()
            value = match.group(2).split(",")
            if label in BASE_REVISION_FIELDS:
                base_carried = True
                base_sha = _sha_from(value)
            else:
                # REVISION is retained as a head-only compatibility label.
                # It cannot make a record complete without an independently
                # carried base revision.
                head_carried = True
                head_sha = _sha_from(value)
            continue
        match = _CLAIM_SUMMARY_RE.match(line)
        if match:
            verdict = match.group(1).lower()
            if verdict in CLAIM_SUMMARY_VERDICTS:
                claim_summary = {
                    "verdict": verdict,
                    "detail": match.group(2).strip(),
                }
            continue
        match = _CLAIM_RE.match(line)
        if match:
            verdict = match.group(2).lower()
            if verdict in CLAIM_VERDICTS:
                claims.append(
                    {
                        "rank": match.group(1),
                        "verdict": verdict,
                        "detail": match.group(3).strip(),
                    }
                )
            continue
        match = _FIND_RE.match(line)
        if match:
            ref, finding_text = match.group(1), match.group(2).strip()
            if ":" in ref:
                file_path, _, line_ref = ref.rpartition(":")
                finding = {"file": file_path, "line": line_ref, "text": finding_text}
                severity = _stated_severity(finding_text)
                if severity is not None:
                    finding["severity"] = severity
                findings.append(finding)
            continue
        match = _REDERIVED_RE.match(line)
        if match:
            rederived_number = match.group(1).strip()
            continue
        match = _GATE_RERUN_RE.match(line)
        if match:
            gate_rerun = match.group(1).strip()
            continue
        match = _CONTROL_CHECK_RE.match(line)
        if match:
            control_check = match.group(1).strip()
            continue
    absent = [dim for dim in REVIEW_DIMENSIONS if dim not in scores]
    absent_items = [item for item in REVIEW_ITEMS if item not in item_verdicts]
    absent_checks = [check for check in declared_checks if check not in item_verdicts]
    absent_items.extend(absent_checks)
    claims_bearing = bool(claims) or claim_summary is not None
    if not scores and not claims_bearing:
        status = "unparsed"
        total = None
    else:
        status = "parsed"
        total = _score_total(scores, absent)
    item_aggregate = None if absent_items else len(item_verdicts)
    record = {
        "status": status,
        "scores": scores,
        "absent": absent,
        "justifications": justifications,
        "item_verdicts": item_verdicts,
        "absent_items": absent_items,
        "item_aggregate": item_aggregate,
        "findings": findings,
        "total": total,
        "raw_text": text,
    }
    # The positive-control lines a gating review emits. Each is carried only
    # when the reviewer stated it, so an omitted line stays absent: a defaulted
    # empty string would be indistinguishable from a control the reviewer
    # checked and found nothing to report, and the refusal below names the
    # element it could not find.
    if rederived_number:
        record[REDERIVED_NUMBER_KEY] = rederived_number
    if gate_rerun:
        record[GATE_RERUN_KEY] = gate_rerun
    if control_check:
        record[CONTROL_CHECK_KEY] = control_check
    if call_sites_seen:
        record["call_sites"] = call_sites
        record["call_site_count"] = len(call_sites)
    if call_sites_emission == "empty":
        record["call_sites_emission"] = call_sites_emission
    if dimension_owners:
        record[DIMENSION_OWNERS_KEY] = dimension_owners
    # A record carrying claim verdicts is a claims record and is read under that
    # rubric: the landed-node dimensions are not what its reviewer measured, so
    # a completeness check keyed to them would call it absent. The rubric key is
    # written only for a claims record, so a landed-node record is unchanged.
    if claims_bearing:
        record["rubric"] = CLAIMS_RUBRIC
        record["claims"] = claims
        record["claim_summary"] = claim_summary
    if source_record is not None:
        carried_base, stored_base, carried_head, stored_head = carried_revision_pair(
            source_record
        )
        if not base_carried and carried_base:
            base_carried, base_sha = True, stored_base
        if not head_carried and carried_head:
            head_carried, head_sha = True, stored_head
    if base_carried:
        record[REVIEWED_BASE_KEY] = base_sha
    if head_carried:
        record[REVIEWED_HEAD_KEY] = head_sha
    if source_record is not None and (not base_sha or not head_sha):
        record["status"] = "incomplete"
    # A declared check the review owes an answer for and did not give leaves the
    # record incomplete, so a review that skipped the question it was composed
    # for is not stored as one that answered it. An unparsed record stays
    # unparsed: it answered nothing, which its own status already says.
    if absent_checks and record["status"] == "parsed":
        record["status"] = "incomplete"
    return record


# ── The positive control a gating review must state ────────────────────────
# The completeness predicate a reader uses to decide whether a review exists
# (:func:`reckon.crew.recovery_review_subject._review_missing_measures`) is
# deliberately left alone: records stored before these lines existed carry none
# of them, and folding them into that predicate would mark every one of them
# incomplete. The positive control is instead a condition on a promotion that
# consumes a review, so a record stored before the rule keeps its meaning and a
# review presented as the evidence for a gated promotion is held to it.


def _positive_control_text(record: Mapping[str, Any], key: str) -> str:
    return str(record.get(key) or "").strip()


def _rederived_states_a_number(text: str) -> bool:
    """Whether a re-derived element names a value, or states only that it looked."""
    return bool(re.search(r"\d", text))


def _gate_rerun_states_a_result(text: str) -> bool:
    """Whether a gate re-run states the result it reached.

    The element is a claim about a run that happened, so a line naming the
    command without saying whether it passed is not the element: the reader
    cannot tell it from an intention.
    """
    return bool(re.search(r"\b(passed|failed)\b", text, re.IGNORECASE))


# A control is not always a code mutation. A mutation states its outcome by
# reddening a test; a statistical control states it by rejecting, failing or
# holding the hypothesis it tested, and each is the outcome the element owes.
# A line that names the control and stops states none of them, so it stays
# refused: the promotion needs what the control did, not its name. The outcome
# is the verb, so every tense of it is accepted — "holds" reads the same element
# as "held" — and the irregular past participle is named separately because no
# single stem covers both. Each tense is spelled out rather than matched by a
# trailing wildcard, because a word that merely begins with an outcome is a
# different word: a control's "holder" or "holdings", or a "failure_count"
# field, names the control and states no outcome.
_CONTROL_OUTCOME_RE = re.compile(
    r"\b(?:redden|reddens|reddened|reddening"
    r"|reject|rejects|rejected|rejecting"
    r"|fail|fails|failed|failing"
    r"|hold|holds|held|holding)\b",
    re.IGNORECASE,
)


def _control_check_states_an_outcome(text: str) -> bool:
    """Whether a control check states the outcome its control reached.

    Either control form satisfies the element: a code mutation that reddened
    a test, or a statistical control that was rejected, failed or held.
    """
    return bool(_CONTROL_OUTCOME_RE.search(text))


#: The tests each element's text must pass, in the order the refusal lists
#: them. An element that is present but states none of its substance is absent
#: for the same reason a missing one is: the promotion needs the measurement,
#: not the field.
_POSITIVE_CONTROL_TESTS: dict[str, Callable[[str], bool]] = {
    REDERIVED_NUMBER_KEY: _rederived_states_a_number,
    GATE_RERUN_KEY: _gate_rerun_states_a_result,
    CONTROL_CHECK_KEY: _control_check_states_an_outcome,
}

#: The line prefix a review brief carries when it asks the reviewer for the
#: positive-control elements; its absence from a readable brief means the review
#: was composed before the brief asked.
POSITIVE_CONTROL_ASK = "REDERIVED:"

#: The review block key recording that the review's brief never asked for the
#: positive control; present only as ``False``, so a block without it is held to
#: the rule.
POSITIVE_CONTROL_ASKED_KEY = "positive_control_asked"


def brief_asked_for_positive_control(record: Mapping[str, Any] | None) -> bool:
    """Whether the brief a review was composed from asked for its positive control.

    A review can only be held to lines its brief asked for. A review composed
    before the brief carried the ask states none of them through no fault of the
    reviewer, and refusing it leaves the run promotable to the composer, which
    then declines a fresh review, and unpromotable to the gate: a deadlock with
    no route through. The review's own run directory holds the brief it was
    given, so that file decides. A record naming no review run, or a brief that
    cannot be read, is taken as having asked, so the rule relaxes only on
    positive evidence that the ask was never made.
    """
    run_id = str((record or {}).get("review_run_id") or "").strip()
    if not run_id:
        return True
    from reckon.crew.runs import run_dir

    try:
        text = (run_dir(run_id) / "brief.md").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return True
    return POSITIVE_CONTROL_ASK in text


def positive_control_shortfall(record: Mapping[str, Any] | None) -> list[str]:
    """The positive-control elements a gating review lacks, in declared order.

    Only a landed-node text review is under the rule: the figure, claims,
    health and plan rubrics judge different artefacts (see
    :data:`ITEM_VERDICT_RUBRICS`) and carry their own evidence forms, so
    requiring a merged-head gate re-run of a rendered figure or a read-only
    investigation would refuse exactly the records those rubrics ask for. An
    empty list means the record states all three elements with their substance.
    The names are the refusal's payload, so a coordinator learns which element
    is missing rather than that the review is unacceptable.
    """
    if record is None:
        return [label for _key, label in POSITIVE_CONTROL_ELEMENTS]
    if str(record.get("status") or "") != "parsed":
        return [label for _key, label in POSITIVE_CONTROL_ELEMENTS]
    if _review_record_rubric(record) in ITEM_VERDICT_RUBRICS:
        return []
    missing: list[str] = []
    for key, label in POSITIVE_CONTROL_ELEMENTS:
        text = _positive_control_text(record, key)
        if not text or not _POSITIVE_CONTROL_TESTS[key](text):
            missing.append(label)
    return missing


def first_gated_promotions(
    project: str,
    root: str | Path | None = None,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """The first gated promotions landed under the positive-control rule.

    A row is under the rule when the review it promoted on carries all three
    elements, which is the same test the promotion applied, so a run promoted
    on a hollow review cannot appear here. The row's own review block is
    returned with its scores and total. Rows are in ledger order, which is the
    order they landed, so the first ten are the first ten, up to ``limit``.
    """
    from reckon import ledger

    data, _version = ledger.load(project, root)
    rows: list[dict[str, Any]] = []
    for row in data.get("runs") or ():
        if not isinstance(row, Mapping):
            continue
        block = row.get("review")
        if not isinstance(block, Mapping):
            continue
        if not all(
            _positive_control_text(block, key)
            for key, _label in POSITIVE_CONTROL_ELEMENTS
        ):
            continue
        if positive_control_shortfall(block) != []:
            continue
        rows.append(
            {
                "run_id": row.get("run_id"),
                "node": row.get("node"),
                "review": dict(block),
            }
        )
        if len(rows) >= limit:
            break
    return rows


# ── Resolving a dimension's owning actor ───────────────────────────────────
# The reviewer records the actor beside the score; a reader may override it
# with a reason. The two are kept under separate keys so the reviewer's entry
# survives the override and a later reader can see both what was recorded and
# what was decided. One resolver reads them, so the obligations row, a repair
# route and any surface that names the actor answer alike.


def _owner_entry_valid(kind_field: str, entry: Any) -> str | None:
    """The actor an owner or override entry names, or ``None`` when unusable.

    An owner entry is the bare actor word; an override entry carries its actor
    and the reason the reader gave. Both must name one of
    :data:`DIMENSION_OWNER_ACTORS` in its declared spelling, and an override
    must carry a non-empty reason, because an override with no reason is a
    replacement with no account of why the reviewer's answer was wrong.
    """
    if not isinstance(entry, Mapping):
        return str(entry or "").strip().lower() if entry else None
    actor = str(entry.get("actor") or "").strip().lower()
    if actor not in DIMENSION_OWNER_ACTORS:
        return None
    if kind_field == "reason" and not str(entry.get("reason") or "").strip():
        return None
    return actor


def dimension_owner(record: Mapping[str, Any], dimension: str) -> str | None:
    """The actor a scored dimension's repair routes to, or ``None``.

    A reader's override, when it names a declared actor and carries its reason,
    is the answer; otherwise the reviewer's own owner entry is. A dimension
    with neither states no owner, which is recorded as an absence rather than
    defaulted, so an unowned dimension stays visible as one no one answered
    for. The name is matched in the schema's lower-case spelling.
    """
    name = str(dimension or "").strip().lower()
    if name not in REVIEW_DIMENSIONS or not isinstance(record, Mapping):
        return None
    overrides = record.get(DIMENSION_OWNER_OVERRIDES_KEY)
    if isinstance(overrides, Mapping):
        override = _owner_entry_valid("reason", overrides.get(name))
        if override is not None:
            return override
    owners = record.get(DIMENSION_OWNERS_KEY)
    if isinstance(owners, Mapping):
        actor = _owner_entry_valid("actor", owners.get(name))
        if actor is not None:
            return actor
    return None


def dimension_owner_override_valid(entry: Any) -> bool:
    """Whether an override answers a dimension with an actor and a reason."""
    return _owner_entry_valid("reason", entry) is not None


# ── The plan-report grammar ─────────────────────────────────────────────────
# A plan review emits its own line form beside the code-review one:
#     RUBRIC <item>: <pass, or the finding it produced — one sentence>
#     FINDING <item> <file>:<line> — <what is wrong and why> — WOULD_CHANGE_THE_PLAN: <yes|no> — REASON: <one line>
# The anchor is a ``<file>:<line>`` or a ``<plan>#<node>`` reference. The
# would-change verdict and its reason are the record: a finding without the
# verdict cannot be scored, so a finding line that carries no parseable verdict
# is still returned the id, type, anchor and text with ``would_change`` left
# ``None`` rather than defaulted. Lines in any other shape are ignored, so the
# reviewer may surround the emitted lines with prose without breaking the parse.
# The line reading is shared with :func:`parse_review` through
# :func:`_review_text_lines`, and a delivered report additionally has a leading
# Markdown list marker stripped by :func:`_plan_report_lines`.
#
# The rubric name selects the checklist items a report is judged against. Both
# item sets are owned by this module and mirrored into the two prompt files
# under prompts/, so they are read from there rather than copied. The dispatch
# flag spells the two rubrics ``content`` and ``design``; both aliases are
# accepted so a sidecar written from either reaches the same item set.
_PLAN_REPORT_RUBRIC_ITEMS: dict[str, tuple[str, ...]] = {
    "plan_review": PLAN_REVIEW_ITEMS,
    "plan_design_review": PLAN_DESIGN_REVIEW_ITEMS,
}
_PLAN_REPORT_RUBRIC_ALIASES: dict[str, str] = {
    "content": "plan_review",
    "design": "plan_design_review",
}
# The RUBRIC verdict line — ``RUBRIC <item>: <verdict sentence>`` — is the same
# grammar in the plan-review parser, the health parser and the delivered-report
# check, so all three read one compiled pattern declared here.
_PLAN_RUBRIC_LINE_RE = re.compile(
    r"^RUBRIC\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", re.IGNORECASE
)
_PLAN_FINDING_LINE_RE = re.compile(r"^FINDING\s+(\S+)\s+(.+)$", re.IGNORECASE)
# A plan review's report is Markdown, so a reviewer may introduce an emitted
# line with a list marker — ``- ``, ``* `` or ``1. `` — rather than writing it
# bare. The marker is stripped by the one line reader below instead of being
# written into the two patterns, which the health grammar also matches on, so a
# bulleted plan report reads the same as a bare one and no other grammar moves.
# Only the plan-report reader strips: a subject is read by the grammar it was
# composed under, so a code report reads through the health grammar's reader
# unchanged and the admission guard agrees with the parser that will read it.
_PLAN_REPORT_LIST_MARKER_RE = re.compile(r"^(?:[-*]|\d+\.)\s+")
_PLAN_FINDING_TAIL_RE = re.compile(
    r"^(?P<anchor>.*?)\s+(?:—|--)\s+(?P<text>.*?)\s+(?:—|--)\s+"
    r"WOULD_CHANGE_THE_PLAN\s*:\s*(?P<would_change>yes|no)\b"
    r"(?:\s+(?:—|--)\s+REASON\s*:\s*(?P<reason>.*))?$",
    re.IGNORECASE,
)


def _plan_report_lines(text: str) -> Iterator[str]:
    """Yield each line of a delivered plan-review report, list marker removed.

    A report is Markdown, so ``- FINDING ...`` and ``FINDING ...`` state the
    same line; a marker left in place anchors the pattern at the marker and
    drops the line, which is how a bulleted finding reached the plan only when
    a reader compared the report with the record by hand. Both readers of a
    delivered *plan* report — :func:`parse_plan_review_report` and the admission
    guard reading a plan subject — read these lines. The health grammar a code
    report is read under keeps :func:`_review_text_lines`, the reader
    :func:`parse_health_review` reads with, so a code report is admitted on
    exactly the lines the health parser will see and the guard cannot pass a
    report whose own grammar reads nothing in it.
    """
    for line in _review_text_lines(text):
        yield _PLAN_REPORT_LIST_MARKER_RE.sub("", line, count=1)


def plan_report_rubric_name(rubric: str) -> str:
    """The canonical name of the plan-report rubric ``rubric`` spells, else ``""``.

    A caller that must act on which rubric a report was delivered under reads
    the name from here rather than restating the alias table, so the two
    spellings the dispatch flag accepts (``content``, ``design``) and the two
    the item sets are keyed by resolve in one place.
    """
    name = str(rubric or "").strip().lower()
    name = _PLAN_REPORT_RUBRIC_ALIASES.get(name, name)
    return name if name in _PLAN_REPORT_RUBRIC_ITEMS else ""


def _plan_report_rubric_items(rubric: str) -> tuple[str, ...]:
    """Return the checklist items a report under ``rubric`` is judged against."""
    name = _PLAN_REPORT_RUBRIC_ALIASES.get(str(rubric or "").strip().lower(), "")
    name = name or str(rubric or "").strip().lower()
    items = _PLAN_REPORT_RUBRIC_ITEMS.get(name)
    if items is None:
        raise ValueError(
            f"unknown review rubric {rubric!r}; known rubrics are "
            f"{', '.join(PLAN_REVIEW_RUBRICS)}"
        )
    return items


def _parse_plan_finding(item: str, remainder: str) -> dict[str, Any]:
    """Parse one FINDING line's tail into a finding, per the prompt grammar.

    The structured form carries the anchor, the text, the would-change verdict
    and its reason. A line that does not carry the verdict is accepted with
    ``would_change`` left ``None`` — an unstated verdict is a recorded absence,
    not a defaulted judgement — and the anchor is read as the leading token.
    """
    match = _PLAN_FINDING_TAIL_RE.match(remainder)
    if match:
        return {
            "anchor": match.group("anchor").strip(),
            "text": match.group("text").strip(),
            "would_change": match.group("would_change").lower() == "yes",
            "reason": (match.group("reason") or "").strip(),
        }
    anchor, separator, text = remainder.partition(" ")
    if not separator:
        anchor, text = remainder, ""
    return {
        "anchor": anchor.strip(),
        "text": text.strip(),
        "would_change": None,
        "reason": "",
    }


def parse_plan_review_report(text: str, *, rubric: str) -> dict[str, Any]:
    """Parse a delivered plan-review report into the store's record shape.

    The rubric selects the checklist items the report is judged against, and
    both item sets come from this module. Returns:

    - ``rubric`` — the rubric the report was parsed under.
    - ``rubric_items`` — item to the verdict sentence its ``RUBRIC`` line
      carried, for the items that were emitted with text.
    - ``absent_items`` — checklist items with no ``RUBRIC`` line, or with one
      carrying no text: a line that says nothing is not a verdict, so the item
      is reported absent rather than silently taken as checked.
    - ``findings`` — a list of ``{"id", "type", "anchor", "text",
      "would_change", "reason"}``, one per ``FINDING`` line whose item belongs
      to the rubric and which is a mapping. The id is ``<item>-<n>`` with ``n``
      counting the report's findings of that item in the order they appear, so
      an id is stable across a re-read of the same report and two findings of
      one type never share an id.
    - ``placeholders`` — the template placeholders the report still carries,
      each named once. A report carrying one was being written when it was
      read, and the verdicts above are the template's own text.
    """
    items = _plan_report_rubric_items(rubric)
    rubric_items: dict[str, str] = {}
    findings: list[dict[str, Any]] = []
    counters: dict[str, int] = {}
    for line in _plan_report_lines(text):
        match = _PLAN_RUBRIC_LINE_RE.match(line)
        if match:
            item = match.group(1).lower()
            verdict = match.group(2).strip()
            if item in items and verdict:
                rubric_items[item] = verdict
            continue
        match = _PLAN_FINDING_LINE_RE.match(line)
        if match:
            item = match.group(1).lower()
            if item not in items:
                continue
            parsed = _parse_plan_finding(item, match.group(2).strip())
            counters[item] = counters.get(item, 0) + 1
            parsed["id"] = f"{item}-{counters[item]}"
            parsed["type"] = item
            findings.append(parsed)
            continue
    absent_items = [item for item in items if item not in rubric_items]
    return {
        "rubric": rubric,
        "rubric_items": rubric_items,
        "absent_items": absent_items,
        "findings": findings,
        # A report whose lines still read the brief's placeholders has not been
        # written yet, and the lines above read as a finished review because a
        # placeholder is non-empty text. The tokens are returned beside them so
        # the store refuses the report by name rather than reading it.
        "placeholders": report_placeholders(text),
    }


# ── The health-review grammar ───────────────────────────────────────────────
# A health review emits its own line form beside the plan-review one:
#     RUBRIC <item>: <verdict sentence>
#     FINDING <item> <file>:<line> — CLASS: <class> — <text> — CITES: <row|new>
#     TREATMENT — GOAL: <...> — WRITE_PATHS: <p>, <p> — DONE_WHEN: <...> — EXPECTED_DELTA: <±n>
#     TREATMENT: none — <reason>
# A finding already named in the brief is cited by its findings-reader row under
# CITES rather than re-reported; a finding the brief does not carry uses
# ``CITES: new``. The treatment is the review's whole point, so exactly one
# TREATMENT line is admitted: the none form records that no repair is owed, and
# an emitted warrant carries its write paths and a measurable done-when. The
# separators between treatment fields are em dashes, the same separator the
# plan-review finding tail uses. Lines in any other shape are ignored, so the
# reviewer may surround the emitted lines with prose without breaking the parse.
# The line reading is shared with :func:`parse_review` through
# :func:`_review_text_lines`.

_HEALTH_FINDING_LINE_RE = re.compile(
    r"^FINDING\s+([A-Za-z_][A-Za-z0-9_]*)\s+(\S+)\s*(.*)$", re.IGNORECASE
)
_HEALTH_FINDING_TAIL_RE = re.compile(
    r"^—\s*CLASS:\s*(?P<class>[^—]+?)\s+—\s+(?P<text>.+?)\s+—\s+"
    r"CITES:\s*(?P<cites>.+)$",
    re.IGNORECASE,
)
_TREATMENT_LINE_RE = re.compile(r"^TREATMENT\b\s*(.*)$", re.IGNORECASE)
_TREATMENT_NONE_RE = re.compile(r"^:\s*none\s*(?:—\s*(?P<reason>.*))?$", re.IGNORECASE)
_TREATMENT_LABEL_RE = re.compile(
    r"(GOAL|WRITE_PATHS|DONE_WHEN|EXPECTED_DELTA)\s*:\s*", re.IGNORECASE
)

# The field labels a warranted treatment carries. A treatment missing its write
# paths is refused by name — it cannot be dispatched — and one missing any other
# label is refused as incomplete, because a treatment with no goal or no
# done-when cannot be reviewed or measured.
_TREATMENT_FIELDS: tuple[str, ...] = (
    "goal",
    "write_paths",
    "done_when",
    "expected_delta",
)

# The rules a health-review output can break. Each is a machine-readable name so
# a caller distinguishes the refusals without reading the message, and the
# message names the offending text so the reviewer repairs its own record.
HEALTH_NO_TREATMENT = "no_treatment"
HEALTH_MULTIPLE_TREATMENTS = "multiple_treatments"
HEALTH_TREATMENT_WITHOUT_WRITE_PATHS = "treatment_without_write_paths"
HEALTH_TREATMENT_INCOMPLETE = "treatment_incomplete"


class HealthReviewError(ValueError):
    """A health-review output broke a rule the rubric states.

    ``reason`` is the machine-readable name of the rule broken, so the
    one-treatment rule and the write-path rule are told apart without reading the
    message. The message names the offending text, so the reviewer sees what was
    rejected rather than re-emitting blind.
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


# A reviewer wraps a long record across source lines, so a field labelled at the
# end of one line (``WRITE_PATHS:``) has its value on the next. Reading each
# record as one source line then loses everything after the wrap — the treatment
# parses as naming no write path and the store refuses a sound report. A
# continuation is any non-blank line that neither opens a new record nor starts
# a heading, so the records are reassembled before they are parsed.
_HEALTH_HEADING_RE = re.compile(r"^#{1,6}\s")

# What may follow ``TREATMENT`` on a line that opens a wrapped record and carries
# nothing else yet: only separators and whitespace, as in ``TREATMENT`` or
# ``TREATMENT —`` with the labelled fields on the lines below. A line carrying
# any other text is prose, so a wrapped record's own words cannot open another.
_TREATMENT_BARE_CHARS = "—- "


def _opens_health_record(line: str) -> bool:
    """Whether ``line`` begins a record the parser acts on.

    The record patterns are case-insensitive, so a wrapped record's prose can
    begin with an ordinary word like ``finding`` and match the FINDING shape
    without being a finding. A line opens a record only when it carries a rubric
    item the parser would keep, or a treatment in its none, labelled or bare
    form — the bare form being the keyword and its separator alone, its fields
    wrapped onto the lines below — the same relevance test the parse loop
    applies to what it reads.
    """
    match = _PLAN_RUBRIC_LINE_RE.match(line)
    if match and match.group(1).lower() in HEALTH_REVIEW_ITEMS:
        return True
    match = _HEALTH_FINDING_LINE_RE.match(line)
    if match and match.group(1).lower() in HEALTH_REVIEW_ITEMS:
        return True
    match = _TREATMENT_LINE_RE.match(line)
    if match:
        remainder = match.group(1).strip()
        if (
            _TREATMENT_NONE_RE.match(remainder)
            or _TREATMENT_LABEL_RE.search(remainder)
            or not remainder.strip(_TREATMENT_BARE_CHARS)
        ):
            return True
    return False


def _health_records(text: str) -> Iterator[str]:
    """Yield each emitted health-review record with its continuation lines joined.

    A record opens on a RUBRIC, FINDING or TREATMENT line and runs until a blank
    line, a heading, or the next record. Prose that follows no open record is
    ignored, as the line-by-line reader ignored it, so a report whose records
    each fit one line yields exactly the lines it did before.
    """
    current = ""
    for line in _review_text_lines(text):
        if current:
            if (
                line
                and not _opens_health_record(line)
                and not _HEALTH_HEADING_RE.match(line)
            ):
                current = f"{current} {line}"
                continue
            yield current
            current = ""
        if _opens_health_record(line):
            current = line
    if current:
        yield current


def _health_finding_tail(remainder: str) -> dict[str, Any]:
    """Parse one health FINDING line's tail into class, text and citation.

    The structured form carries the class, the text and the citation row. A tail
    that carries none of them is accepted with ``class`` and ``cites`` left
    ``None`` — an unstated class is a recorded absence, not a defaulted judgement
    — and the whole remainder is read as the text.
    """
    match = _HEALTH_FINDING_TAIL_RE.match(remainder.strip())
    if match:
        return {
            "class": match.group("class").strip(),
            "text": match.group("text").strip(),
            "cites": match.group("cites").strip(),
        }
    return {"class": None, "text": remainder.strip(), "cites": None}


def _parse_health_treatment(remainder: str) -> dict[str, Any]:
    """Parse one TREATMENT line's tail into the none form or the warrant form.

    The none form records a reason and nothing else. The warrant form carries the
    four labelled fields; the values are read by label position rather than by
    splitting on the separator, so a value carrying an em dash is kept whole.
    """
    none_match = _TREATMENT_NONE_RE.match(remainder.strip())
    if none_match:
        return {"none": (none_match.group("reason") or "").strip()}
    labels = list(_TREATMENT_LABEL_RE.finditer(remainder))
    fields: dict[str, str] = {}
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(remainder)
        value = remainder[label.end() : end].strip().strip("—").strip()
        fields.setdefault(label.group(1).lower(), value)
    missing = [name for name in _TREATMENT_FIELDS if not fields.get(name)]
    if "write_paths" in missing:
        raise HealthReviewError(
            HEALTH_TREATMENT_WITHOUT_WRITE_PATHS,
            f"treatment names no write path: {remainder.strip()!r}",
        )
    if missing:
        raise HealthReviewError(
            HEALTH_TREATMENT_INCOMPLETE,
            f"treatment omits {', '.join(missing)}: {remainder.strip()!r}",
        )
    write_paths = [
        part.strip() for part in fields["write_paths"].split(",") if part.strip()
    ]
    if not write_paths:
        raise HealthReviewError(
            HEALTH_TREATMENT_WITHOUT_WRITE_PATHS,
            f"treatment names no write path: {remainder.strip()!r}",
        )
    return {
        "goal": fields["goal"],
        "write_paths": write_paths,
        "done_when": fields["done_when"],
        "expected_delta": fields["expected_delta"],
    }


def parse_health_review(text: str) -> dict[str, Any]:
    """Parse emitted health-review text into the rubric's record shape.

    The health rubric reads a neighbourhood rather than a diff, so its record is
    the item verdicts, the findings and the one treatment. Returns:

    - ``rubric`` — :data:`HEALTH_REVIEW_RUBRIC`, the rubric the text was read
      under.
    - ``rubric_items`` — item to the verdict sentence its ``RUBRIC`` line
      carried, for the items that were emitted with text.
    - ``absent_items`` — checklist items with no ``RUBRIC`` line, or with one
      carrying no text: a line that says nothing is not a verdict, so the item is
      reported absent rather than silently taken as checked.
    - ``findings`` — a list of ``{"id", "item", "anchor", "class", "text",
      "cites"}``, one per ``FINDING`` line whose item belongs to the rubric. The
      id is ``<item>-<n>`` with ``n`` counting that item's findings in the order
      they appear, so an id is stable across a re-read and two findings of one
      item never share an id. A tail carrying no ``CLASS`` or ``CITES`` records
      both as ``None`` rather than defaulting them — an unstated class is a
      judgement nobody made.
    - ``treatment`` — exactly one entry. The none form is ``{"none": <reason>}``;
      the warrant form is ``{"goal", "write_paths", "done_when",
      "expected_delta"}`` with ``write_paths`` as a list of the named paths.

    A text that carries no ``TREATMENT`` line, or more than one, is refused with
    :class:`HealthReviewError` (``reason`` :data:`HEALTH_NO_TREATMENT` or
    :data:`HEALTH_MULTIPLE_TREATMENTS`); a warrant naming no usable write path is
    refused with :data:`HEALTH_TREATMENT_WITHOUT_WRITE_PATHS`. The refusals are
    the rubric's own rules — a health review proposes one repair, and a repair
    that names no write path cannot be dispatched — so a malformed review is
    refused by name rather than stored.
    """
    rubric_items: dict[str, str] = {}
    findings: list[dict[str, Any]] = []
    counters: dict[str, int] = {}
    treatments: list[str] = []
    for line in _health_records(text):
        match = _PLAN_RUBRIC_LINE_RE.match(line)
        if match:
            item = match.group(1).lower()
            verdict = match.group(2).strip()
            if item in HEALTH_REVIEW_ITEMS and verdict:
                rubric_items[item] = verdict
            continue
        match = _HEALTH_FINDING_LINE_RE.match(line)
        if match:
            item = match.group(1).lower()
            if item not in HEALTH_REVIEW_ITEMS:
                continue
            parsed = _health_finding_tail(match.group(3))
            counters[item] = counters.get(item, 0) + 1
            parsed["id"] = f"{item}-{counters[item]}"
            parsed["item"] = item
            parsed["anchor"] = match.group(2)
            findings.append(parsed)
            continue
        match = _TREATMENT_LINE_RE.match(line)
        if match:
            treatments.append(match.group(1).strip())
            continue
    if not treatments:
        raise HealthReviewError(
            HEALTH_NO_TREATMENT,
            "health review carries no TREATMENT line; it emits exactly one, or "
            "TREATMENT: none — <reason>",
        )
    if len(treatments) > 1:
        raise HealthReviewError(
            HEALTH_MULTIPLE_TREATMENTS,
            f"health review carries {len(treatments)} TREATMENT lines; exactly "
            "one is allowed",
        )
    treatment = _parse_health_treatment(treatments[0])
    absent_items = [item for item in HEALTH_REVIEW_ITEMS if item not in rubric_items]
    return {
        "rubric": HEALTH_REVIEW_RUBRIC,
        "rubric_items": rubric_items,
        "absent_items": absent_items,
        "findings": findings,
        "treatment": treatment,
    }


# ── Failures the reviewed run's own gate logs added ─────────────────────────
# A review can score a run highly while the run's own gate logs show tests that
# were green at the base revision and red at the head. That is the failures the
# run added, and a review that omits them reports a verdict a reader cannot
# reconcile with the evidence the run itself produced.
#
# The derivation lives on the read path, not the write path. A review worker
# writes its review JSON by hand inside its own sandbox; nothing in production
# calls store_review. Deriving at write time would therefore leave every
# delivered review unannotated, which is the same as deriving nothing. So
# read_review reconstructs the count from the reviewed run's own manifest —
# run_dir(run_id)/manifest.md — every time it returns a record, and the file on
# disk is never rewritten. A hand-written review and one built through
# store_review are treated alike, because both are read through this one path.
#
# The count is a set difference over pytest node ids, not a difference of two
# counts. A run that fixed one pre-existing failure while introducing another
# nets to zero by number and added a failing test by id; the two readings
# disagree exactly on the cases the count exists to catch.
#
# The gate logs are the files the reviewed run's manifest names under
# ``baseline_suite`` and ``after_suite`` — the same fields the promotion
# suite-delta check reads. A manifest naming no base log or no head log leaves
# the count unmeasured rather than zero: a zero asserts a measurement, and one
# that was never taken is a different claim.

# The total a review of a run with unretired added failures is capped at. The
# promotion path reads REVIEW_MAX_SCORE as the score a fully satisfied dimension
# reaches, so a capped total a quarter of one dimension cannot be read as the
# reviewer's own arithmetic on the six dimensions. The record carries the
# count, the ids and the reason beside it, so the cap is never mistaken for a
# measurement the reviewer made.
ADDED_FAILURES_TOTAL_CAP = REVIEW_MAX_SCORE // 4

# A pytest short-summary failure line is ``FAILED <node id>`` or ``FAILED
# <node id> - <reason>``. A parametrised node id prints whole, spaces inside
# its brackets included, so the id is everything after the prefix up to pytest's
# `` - `` reason separator; the remainder is trimmed and split.
_SUMMARY_REASON_SEPARATOR = " - "
_GATE_FAILURE_RE = re.compile(r"^(?:FAILED|ERROR)\s+(.+)$", re.MULTILINE)

# What a pytest failure line's id looks like: a test address carrying pytest's
# ``::`` separator, or the file path a collection error names. A test's own
# captured log output reaches the same lines looking like ``ERROR
# package.module:file.py:3553 message`` — a logger, a filename and a line
# number, separated by single colons — and that shape is a message a test
# printed, never a test that failed.
_FAILURE_FILE_ID_RE = re.compile(r"^\S+\.py$")
_FAILURE_BARE_ID_RE = re.compile(r"^\S+$")
_CAPTURED_RECORD_RE = re.compile(r"^[^\s:]+:\S+:\d+(?:\s|$)")


def _is_failure_node_id(candidate: str) -> bool:
    """Whether a failure line's id name is a test identity rather than printed text.

    A short-summary id is a node id (``tests/test_x.py::TestY::test_z``, with
    any parametrisation in brackets), the file path a collection error names, or
    the bare test name a manifest records and the shared matching rule lets
    stand for a qualified id. A captured logging record is a logger, filename
    and line number separated by single colons and followed by a message, which
    is none of those.
    """
    if _CAPTURED_RECORD_RE.match(candidate):
        return False
    return (
        "::" in candidate
        or _FAILURE_FILE_ID_RE.match(candidate) is not None
        or _FAILURE_BARE_ID_RE.match(candidate) is not None
    )


# A ctest gate log's failure summary. Every entry under the block header is a
# failure, so a test reported ``(Not Run)`` counts as one. The entry shape is
# ``<index> - <name> (<reason>)``, where the reason may itself contain spaces,
# as ``Not Run`` and ``Subprocess aborted`` do.
_CTEST_FAILED_HEADER_RE = re.compile(r"^The following tests FAILED:\s*$", re.MULTILINE)
_CTEST_ENTRY_RE = re.compile(r"^\s*\d+\s*-\s*(.+?)\s+\(([^)]*)\)\s*$")

# A ctest id copied from a run's summary, ``157 - XPOINT_BASELINE/ITER/imas/corsica``.
# The leading index is the test's position in that one run's list, not part of
# its identity, so an id carrying it names the same test as the reader that
# takes the name alone out of a log's failure block. A pytest node id never
# opens this way and is left untouched.
_CTEST_INDEX_RE = re.compile(r"^\d+\s+-\s+")

# A ctest progress line, ``1/1 Test #1155: unit/imas/iron_limb_outline ......   Passed``.
# ctest writes one per test as it runs, so a log that was cut down to an extract
# (a truncated log, or one whose summary header fell outside the captured range)
# still records which tests it ran and how each ended. The status is the
# ``***``-prefixed token ctest writes on a failure, ``***Failed``, ``***Not
# Run``, ``***Timeout`` and ``***Exception: <detail>`` among them. The name is
# the label the project gave the test, taken verbatim like the block's entries.
_CTEST_PROGRESS_LINE_RE = re.compile(
    r"^[ \t]*\d+/\d+[ \t]+Test[ \t]+#\d+:", re.MULTILINE
)
_CTEST_PROGRESS_FAILURE_RE = re.compile(
    r"^[ \t]*\d+/\d+[ \t]+Test[ \t]+#\d+:[ \t]+(?P<name>.+?)[ \t]+\.+[ \t]*\*\*\*",
    re.MULTILINE,
)

# The reasons ctest attaches to a test it reports as failed. Inside a failure
# block every entry is a failure whatever its reason; an entry-shaped line
# outside a block is only a failure when its reason is one of these, so a test's
# own output that happens to print ``<n> - <text> (<detail>)`` is not read as a
# ctest entry. ``Subprocess aborted`` and ``SEGFAULT`` are reasons ctest prints
# verbatim.
_CTEST_FAILURE_REASON_RE = re.compile(
    r"Failed|Not Run|Timeout|Exception|aborted|SEGFAULT|Killed", re.IGNORECASE
)

# An entry line carrying one of those reasons, as an extract whose failure
# header fell outside the capture still prints it. It is a ctest marker in its
# own right: no pytest log reports a failure in this shape, and a pytest gate
# whose tests print such a line reports its own failures as ``FAILED`` node ids
# first, which are read before this.
_CTEST_FAILED_ENTRY_RE = re.compile(
    r"^[ \t]*\d+[ \t]*-[ \t]*.+?[ \t]+"
    r"\([^)]*(?:Failed|Not Run|Timeout|Exception|aborted|SEGFAULT|Killed)[^)]*\)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# The lines a log carries when it is a ctest run, with or without failures. A
# green ctest log has no failure block, so its format is recognised from the
# run summary ctest always prints; without one the extractor cannot tell a
# green ctest log from a log that records nothing. An extract cut below the
# summary is recognised from its progress lines instead.
_CTEST_SUMMARY_RE = re.compile(r"tests passed,|tests failed out of|Total Test time")

# The lines a log carries when it is a pytest run, with or without failures. A
# green pytest log has no ``FAILED`` line, so its format is recognised from the
# pytest summary, which is also what a run that failed nothing prints.
_PYTEST_SUMMARY_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed|deselected)\b"
    r"|no tests ran|short test summary info|=\s*(?:FAILURES|ERRORS)\s*=",
    re.MULTILINE,
)

# A manifest line that opens a top-level field. The value is everything after
# the first colon, which for the two suite fields is a JSON object on one line.
_MANIFEST_FIELD_RE = re.compile(
    r"^(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(?P<value>.*)$"
)

# The manifest fields naming the two gate logs. The head field is read alone
# when the base field is absent, because the pair is what a difference needs and
# a missing base is a state to report rather than a reason to skip the read.
_BASE_LOG_FIELD = "baseline_suite"
_HEAD_LOG_FIELD = "after_suite"

# Within a suite field, the key naming the log file. The path is read from the
# field's JSON object, or from a ``log_path`` line written beneath the field.
_LOG_PATH_KEY = "log_path"

# Within a suite field, the key naming the command that produced the log. The
# command is where an arm records the directory it ran in.
_COMMAND_KEY = "command"

# The manifest field naming the working directory a measurement resolved from,
# which a worker running a gate or a base arm in a scratch tree records.
_MEASUREMENT_CWD_FIELD = "measurement_cwd"

# The revision a gate log's first line names is what ties its recorded count to
# the commit it measured. The conventional first line spells it ``revision
# <sha> tree <path>``; a promotion replay spells it ``revision: <sha>`` and an
# arm log may spell it ``revision=<sha>``. Only the header line is read, so a
# revision-shaped token in a test's own output cannot be mistaken for the log's.
# The pattern itself is the audit's own — ``reports._GATE_LOG_REVISION`` — so the
# reader here and the write-time check read the same labels, in the same case,
# and a log the audit accepts always annotates with the revision it names. A
# second pattern here would drift from that one and report a null revision for a
# log the check had already passed.

# The keys the annotated review carries for the revision each arm's gate log
# names. They sit beside the added-failure count so a reader can tell the
# revision the count is evidence about without re-running the gate — the fact a
# header naming the base withholds.
_BASE_LOG_REVISION_KEY = "base_log_revision"
_HEAD_LOG_REVISION_KEY = "head_log_revision"

# The token that pins a recorded command's working directory, in the two
# spellings ``env`` accepts. The match is anchored on ``env`` so a ``-C`` flag
# belonging to some other tool in the same command is not mistaken for it.
_ENV_CHDIR_RE = re.compile(
    r"\benv\b[^\n;|&]*?(?:-C|--chdir=)\s*(?P<directory>[^\s'\";|&]+)"
)

_MANIFEST_FILE_NAME = "manifest.md"

# The key a record carries when it was found away from the path its own run id
# names. The store keys a record by the run it reviews, so a record that names
# the run it reviews while sitting at another run's path is right in content and
# wrong in filename — the shape a hand-written review produces when its worker
# keys the file on its own run id. It also keeps :func:`stored_record`'s writer
# callers honest: the path returned beside the record is a path the record was
# actually read from, not a path it should have come from.
MISFILED_KEY = "misfiled"

# The filename a record carries when the store wrote it as a partial that must
# not enter current-review selection. The content scan skips these, because the
# exemption is deliberate and content matching must not undo it.
_INCOMPLETE_RECORD_MARK = ".incomplete-"

# The manifest fields that carry the observation rather than prose about it.
# They are dropped before retirement is read: the suite fields list the very
# ids being counted, so scanning them would find every added id named and never
# cap a total. Retirement is what a worker wrote about the ids.
_MEASURED_FIELDS = (_BASE_LOG_FIELD, _HEAD_LOG_FIELD)


# The path component a node id is reduced to. A gate log does not carry the
# repository root, so the reduction anchors on the directory the repository
# keeps its tests under: the component a base arm run at the repository root
# prints first, and the one a head arm run elsewhere prints after whatever
# prefix its own working directory contributed.
_REPO_PATH_ANCHOR = "tests"

# The opening components that mark a path as written from a working directory
# rather than from the repository root: an absolute path, whose first component
# is empty, and one beginning with the current or parent directory. A spelling
# that opens with a plain component is repository-relative already, and may
# legitimately name a package that keeps its own ``tests`` directory, so it is
# left whole rather than reduced onto the anchor.
_CWD_COMPONENTS = ("", ".", "..")

# The repository root this module lives in. A recorded working directory is a
# scratch tree — a copy of the repository — so a leading id component that names
# a real path under this root is part of a repository-relative id rather than
# the tree's own contribution. An arm run as ``env -C /tmp/pkg`` where the
# repository holds a ``pkg`` package prints ``pkg/tests/x.py`` for a test that
# is not the repository's ``tests/x.py``, and the tree's basename only coincides
# with the leading component; reducing the two onto one spelling would merge a
# package's own test into the repository's ``tests/`` and hide a failure the
# head really added. The root is read from this module's own location rather
# than written down, because a checkout sits under whatever directory it was
# created in — a worktree under the node's.
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

# The directory name the repository occupies. An arm invoked from a directory
# above the repository prints its summary lines with this component first
# (``reckon/tests/x.py``) where the arm run at the repository root printed
# ``tests/x.py``, and the two name one test.
_REPO_DIRECTORY_NAME = _REPOSITORY_ROOT.name


# The separator a recorded working directory is split on. Its components are
# what a leading id component is matched against: pytest prints a summary line's
# id relative to the root directory it resolved, which can sit above the arm's
# own working directory, so a plain relative spelling may open with that
# directory's trailing components. An arm run as ``env -C /tmp/rcq2-base`` whose
# root directory resolved to ``/tmp`` printed ``rcq2-base/tests/x.py`` where the
# arm at the repository root printed ``tests/x.py``. The tail is what tells that
# prefix apart from a plain repository-relative spelling — the repository
# directory name above is the one instance of it that needs no recording.
_DIRECTORY_SEPARATOR = "/"


def _recorded_directory_tail(arm_directory: str | Path | None) -> tuple[str, ...]:
    """Return the components of a recorded working directory, outermost first."""
    text = str(arm_directory or "").replace("\\", _DIRECTORY_SEPARATOR).strip()
    return tuple(
        part for part in text.split(_DIRECTORY_SEPARATOR) if part not in ("", ".")
    )


def _names_repository_path(component: str) -> bool:
    """Whether ``component`` names a real path at the repository root.

    A repository-relative id opens with the name of a real repository entry —
    ``pkg/tests/x.py`` names a package's own test. A scratch tree's own
    contribution opens with the tree's basename, which is arbitrary
    (``rcq2-base``). The two are indistinguishable from the id alone when the
    tree is named like a repository path, so the id is kept whole rather than
    reduced: reducing a genuine repository-relative id merges a package's own
    test into the repository's ``tests/`` spelling and hides a failure the head
    really added, the direction the count exists to prevent.
    """
    if not component:
        return False
    try:
        return (_REPOSITORY_ROOT / component).exists()
    except OSError:
        return False


def _strip_recorded_directory(path: str, arm_directory: str | Path | None) -> str:
    """Return ``path`` without the leading components the arm's own directory contributed.

    The longest run of leading components that reproduces the tail of the
    recorded directory is removed, and the rest of the path is left for the
    caller to reduce as it would any other spelling. Removing the whole run
    rather than one component keeps a scratch tree nested below the root
    directory the log resolved against — ``tmp/rcq2-base/tests/x.py`` — reading
    as one test with the id an arm at the repository root printed, while a path
    whose leading components share no suffix with the record
    (``pkg/tests/x.py``) is untouched and stays a different test. A path the
    strip would empty keeps its own spelling, so an id naming the directory
    itself is still compared rather than reduced to nothing.

    A leading component that names a real path at the repository root is left
    whole even when it matches the directory's basename: a scratch tree named
    like a repository path (``env -C /tmp/pkg`` with a ``pkg`` package in the
    repository) would otherwise reduce a genuine ``pkg/tests/x.py`` onto the
    repository's ``tests/`` spelling.
    """
    tail = _recorded_directory_tail(arm_directory)
    if not tail:
        return path
    components = path.split(_DIRECTORY_SEPARATOR)
    if _names_repository_path(components[0]):
        return path
    for length in range(len(tail), 0, -1):
        if length < len(components) and components[:length] == list(tail[-length:]):
            return _DIRECTORY_SEPARATOR.join(components[length:])
    return path


def canonical_node_id(node_id: str, arm_directory: str | Path | None = None) -> str:
    """Return a pytest node id in the repository-relative form the count compares.

    A gate log carries whatever spelling the command that wrote it printed, and
    that command may run from anywhere: a head arm invoked from another working
    directory reports its summary lines with the path relative to that
    directory (``../../home/…/tests/x.py``) or with an absolute one, where the
    base arm run at the repository root reported ``tests/x.py``. Compared
    verbatim, one test reads as two, and a run that added nothing reads as
    having added failures — which caps its total below the promotion floor.

    Three prefixes are the working directory's contribution rather than part of
    the path, and all are removed. A path opening with an absolute or dot
    component keeps the sub-path from its last ``tests`` component onward,
    because everything above the anchor there came from where the command ran.
    A path opening with the repository's own directory name has that one
    component removed, which is what an arm invoked from the repository's
    parent printed. A path opening with the trailing components of
    ``arm_directory`` — the working directory the arm's own record names — has
    those removed, which is what an arm run inside a scratch tree printed when
    the log's root directory resolved above it. Any other plain relative
    spelling is kept whole: reducing it would merge a package's own
    ``pkg/tests/x.py`` into ``tests/x.py``, and an addition under one would read
    as one the other already had. Separators are normalised to ``/`` in every
    case. A ctest id copied from a run's summary opens with the test's index in
    that run (``157 - XPOINT_BASELINE/ITER/imas/corsica``), which is a position
    and not part of the name, so a leading ctest index is dropped before the
    rest is reduced; the name alone is what a ctest log's failure block carries,
    and the two spellings are one test. The ``::`` segments and parametrisation
    brackets are returned
    untouched, because they are what tells apart two tests sharing a file. An id
    carrying no ``tests`` component cannot be resolved against the repository and
    is kept verbatim: it is still compared, under the spelling its own log used,
    rather than dropped from the difference.
    """
    path, separator, segments = node_id.partition("::")
    path = path.replace("\\", "/")
    path = _CTEST_INDEX_RE.sub("", path, count=1)
    path = _strip_recorded_directory(path, arm_directory)
    components = path.split("/")
    if len(components) > 1 and components[0] == _REPO_DIRECTORY_NAME:
        components = components[1:]
        path = "/".join(components)
    if components[0] in _CWD_COMPONENTS:
        for index in range(len(components) - 1, -1, -1):
            if components[index] == _REPO_PATH_ANCHOR:
                path = "/".join(components[index:])
                break
    return path + separator + segments


_PARAMETER_BRACKET_RE = re.compile(r"\[[^\[\]]*\]$")


def failure_ids_covered(base_ids: Iterable[str], head_ids: Iterable[str]) -> set[str]:
    """Return the head failure ids the base ids do not cover.

    The two sides are written by different commands, so they name one test in
    different shapes. A manifest's ``baseline_suite.failure_ids`` often carries
    a bare test name a worker copied from a summary line, while the head is a
    gate log whose ``FAILED`` lines carry the qualified id
    ``tests/x.py::test_charge``. Compared verbatim, one test reads as two and a
    head that added nothing is refused as having added a failure.

    One test is compared on the name the two sides share:

    - A qualified id matches only itself: ``tests/x.py::test_charge`` is not
      covered by ``tests/y.py::test_charge``, because two tests sharing a name
      in different files are different tests.
    - A bare base name covers a head id whose final ``::`` segment, with a
      trailing parameter bracket removed, equals it. So ``test_charge`` covers
      both ``tests/x.py::test_charge[1]`` and ``tests/x.py::test_charge[2]``.
    - A bare base name that carries a bracket keeps it: ``test_charge[1]``
      covers only that parametrisation, never ``tests/x.py::test_charge[2]``.

    The bracket is only stripped from the head side, so the rule stays
    one-directional: a bare name covers a qualified id, and a qualified id
    never covers a different spelling of itself. Ids carrying no ``::`` on
    either side, such as a ctest test name, compare on the whole string.
    """
    heads = {str(test_id).strip() for test_id in head_ids if str(test_id).strip()}
    _, covered = _directional_failure_matches(base_ids, heads)
    return heads - covered


def _directional_failure_matches(
    base_ids: Iterable[str], head_ids: Iterable[str]
) -> tuple[set[str], set[str]]:
    """Return ids on each side covered by the directional bare-name rule."""
    base = {str(test_id).strip() for test_id in base_ids if str(test_id).strip()}
    bare_base = {test_id for test_id in base if "::" not in test_id}
    matched_base: set[str] = set()
    matched_head: set[str] = set()
    for raw in head_ids:
        head_id = str(raw).strip()
        if not head_id:
            continue
        final_segment = head_id.rpartition("::")[2]
        matches = {head_id} & base
        matches.update(
            {final_segment, _PARAMETER_BRACKET_RE.sub("", final_segment)} & bare_base
        )
        if matches:
            matched_base.update(matches)
            matched_head.add(head_id)
    return matched_base, matched_head


# A runner's result-count line: ``518 passed, 20 failed, 2 skipped in 91.2s``.
# It is the line a gate log states its own totals on, so both the check that a
# command executed and the receipt that claims a failure count read this one
# recogniser rather than each keeping its own copy.
RESULT_COUNT_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed|deselected"
    r"|warnings?)\b|\bno tests ran\b"
)

# The failure figures a result-count line states. They are summed because a
# collection or setup error is a failure a receipt counts too, and a receipt
# that left them out would read as agreeing with a log naming more.
_SUMMARY_FAILURE_FIGURE_RE = re.compile(r"\b(\d+)\s+(?:failed|error|errors)\b")


def pytest_summary_line(log_text: str) -> str | None:
    """The text's last pytest result-count line, stripped, or ``None``.

    A pytest run prints one result-count line at its end, and a log holding two
    runs prints one per run, so the last is the one whose exit status a capture
    also records at the tail. A failure line is skipped even when its reason
    quotes a count, because a ``FAILED`` line names a test rather than
    summarising a run; the ``====`` decoration a full pytest run wraps the line
    in is stripped so a reader compares the figure rather than the banner.

    ``None`` means the text carries no result-count line at all — a ctest log,
    or a pytest run that stopped before its summary.
    """
    measured: str | None = None
    for raw in log_text.splitlines():
        line = raw.strip().strip("=").strip()
        if _GATE_FAILURE_RE.match(line) or "::" in line:
            continue
        if RESULT_COUNT_RE.search(line) is None:
            continue
        measured = line
    return measured


def pytest_summary_failure_count(log_text: str) -> int | None:
    """The failed-plus-errored figure of the text's last pytest summary line.

    A pytest run prints one result-count line at its end, and a log holding two
    runs prints one per run, so the last is the one whose exit status a capture
    also records at the tail. A failure line is skipped even when its reason
    quotes a count, because a ``FAILED`` line names a test rather than
    summarising a run.

    ``None`` means the text carries no result-count line at all — a ctest log,
    or a pytest run that stopped before its summary — so the count is unmeasured
    rather than zero. A run that reported nothing to run reads zero, because
    ``no tests ran`` is a summary stating exactly that.
    """
    line = pytest_summary_line(log_text)
    if line is None:
        return None
    return sum(int(figure) for figure in _SUMMARY_FAILURE_FIGURE_RE.findall(line))


def pytest_summary_failure_total(log_text: str) -> int | None:
    """The failure figure a gate log states, summed across a per-file gate.

    A log of repeated attempts at one suite states its result on the last
    attempt's summary, so that is the figure read. A per-file gate log states
    one result per file, and every file belongs to the gate, so the figures are
    summed across all of them — the same runs whose ids
    :func:`gate_log_failure_ids` reports.

    A gate that runs several test processes into one capture closes each with
    a process header (``PROCESS_EXIT_RE``), and every process belongs to the
    gate as every file does, so those figures are summed too: the arm repair
    reads the same log per process, and the two must agree on its count.

    ``None`` means the log states no figure: its last attempt reached no
    summary, or a marked per-file run or a process did. A killed file is
    unmeasured rather than clean, so a gate holding one has no count until that
    file's run is finished.
    """
    runs = per_file_gate_runs(log_text)
    if runs is None:
        runs = process_runs(last_run_text(log_text))
    if runs is None:
        return pytest_summary_failure_count(last_run_text(log_text))
    total = 0
    for _name, text in runs:
        figure = pytest_summary_failure_count(text)
        if figure is None:
            return None
        total += figure
    return total


class FailureIdMatch(NamedTuple):
    """Matched and unmatched failure identities on each side of a comparison."""

    matched_base: set[str]
    matched_head: set[str]
    unmatched_base: set[str]
    unmatched_head: set[str]


def failure_ids_match(
    base_ids: Iterable[str], head_ids: Iterable[str]
) -> FailureIdMatch:
    """Match shared test identities with a bare name on either side.

    Coverage remains directional. Overlap instead accepts either side's bare
    spelling, while different qualified paths and distinct parameter brackets
    still identify different tests. Each result set retains its side's ids.
    """
    base = {str(test_id).strip() for test_id in base_ids if str(test_id).strip()}
    head = {str(test_id).strip() for test_id in head_ids if str(test_id).strip()}
    forward_base, forward_head = _directional_failure_matches(base, head)
    reverse_head, reverse_base = _directional_failure_matches(head, base)
    matched_base = forward_base | reverse_base
    matched_head = forward_head | reverse_head
    return FailureIdMatch(
        matched_base, matched_head, base - matched_base, head - matched_head
    )


def _pytest_failure_ids(
    log_text: str, arm_directory: str | Path | None = None
) -> set[str]:
    """Return the pytest node ids a gate log reports FAILED or ERROR.

    A pytest summary line is one node id per line prefixed ``FAILED`` (or
    ``ERROR`` for a collection or setup error), optionally followed by
    `` - <reason>``. A parametrised node id prints whole with spaces inside its
    brackets, so the id runs from after the prefix to the reason separator, or
    to the end of the line when the line carries no reason; surrounding
    whitespace is stripped. Both logs of a difference are read through
    :func:`canonical_node_id`, so the two sides are compared as ids rather than
    as the working directory each arm happened to be invoked from, and the
    directory this arm's own record names is the one its ids are reduced
    against.
    """
    ids: set[str] = set()
    for raw in log_text.splitlines():
        match = _GATE_FAILURE_RE.match(raw.strip())
        if match:
            node_id = match.group(1).partition(_SUMMARY_REASON_SEPARATOR)[0].strip()
            # A line a test prints carries its own prefix-shaped text and is
            # not a failure pytest reported, so only a node-id-shaped name
            # counts.
            if not _is_failure_node_id(node_id):
                continue
            ids.add(canonical_node_id(node_id, arm_directory))
    return ids


def _ctest_failure_ids(log_text: str) -> set[str]:
    """Return the test names a ctest gate log reports as failed.

    The block ctest writes beneath ``The following tests FAILED:`` is
    authoritative wherever it is present, so a full-summary log reads exactly as
    it did: its entries are the run's failures, and the progress lines ctest
    printed while those same tests ran name the same tests, so reading both
    would count one failure twice when the two spellings differ.

    A log whose block header fell outside the captured range — an extract — is
    read from what it does carry. ctest writes one progress line per test,
    ``N/M Test #<index>: <name> ...***<reason>``, so a line ending in a
    ``***`` status names a failure whatever its reason. It also repeats the
    failing test as an entry line ``<index> - <name> (<reason>)``, which is the
    block's own entry shape without the header; an entry line is read only when
    its reason is one of ctest's failure statuses, so a test's own output that
    happens to print the shape is not read as a failure.

    The name is taken verbatim: a ctest name is the label the project gave the
    test, not a path relative to a working directory, so it needs no reduction
    against the arm that printed it.
    """
    blocks = _ctest_block_failure_ids(log_text)
    if blocks is not None:
        return blocks
    ids: set[str] = set()
    for raw in log_text.splitlines():
        progress = _CTEST_PROGRESS_FAILURE_RE.match(raw)
        if progress:
            ids.add(progress.group("name").strip())
            continue
        match = _CTEST_ENTRY_RE.match(raw)
        if match and _CTEST_FAILURE_REASON_RE.search(match.group(2)):
            ids.add(match.group(1))
    return ids


def _ctest_block_failure_ids(log_text: str) -> set[str] | None:
    """The names ctest lists beneath its ``The following tests FAILED:`` blocks.

    Each entry under the header is a failure whatever its reason, so a test
    reported ``Not Run`` behind a build break reads the same as one that ran and
    failed. A block ends at the first line that is not an entry, and the scan
    resumes rather than stopping: a multi-label gate runs ctest once per label,
    so its log carries one block per label and every one of them belongs to the
    gate's failure set.

    ``None`` means the log carries no block header, so this reader has nothing
    to report and the caller reads the extract's own lines instead. A set that
    is present and empty means the blocks were found and listed no entry.
    """
    blocks: set[str] = set()
    found = False
    in_block = False
    for raw in log_text.splitlines():
        if _CTEST_FAILED_HEADER_RE.match(raw.strip()):
            in_block = True
            found = True
            continue
        if not in_block:
            continue
        match = _CTEST_ENTRY_RE.match(raw)
        if match:
            blocks.add(match.group(1))
            continue
        if raw.strip():
            in_block = False
    return blocks if found else None


# The terminal ``EXIT=<n>`` record a capture writes. The status group is for the arm
# observation, which records the figure; a reader that only needs the position
# reads the match itself.
_EXIT_RECORD_LINE_RE = re.compile(r"^\s*EXIT=(-?\d+)\s*$", re.MULTILINE)

# The header a per-file gate runner writes before each file's own run, as
# ``# file: tests/test_x.py``. The same header names the file a mutation is
# applied to in a control log, so one spelling covers both. A gate log carrying
# these headers holds several files of one gate rather than repeated attempts at
# one suite, and the whole log is what its receipt describes: a file that
# failed before one that passed is still a failure the gate reported.
PER_FILE_MARKER_RE = re.compile(
    r"^[ \t]*#[ \t]*file:[ \t]*(?P<file>\S[^\n]*?)[ \t]*$", re.MULTILINE
)


def per_file_gate_runs(log_text: str) -> list[tuple[str, str]] | None:
    """The runs a per-file gate log marks, each cut at the next file header.

    Each marked run is the text from its ``# file:`` header to the one before
    the next header, so a run's own output — its runner summary and its
    ``EXIT=<n>`` record — stays with the file it belongs to. Text before the
    first header is the gate's own preamble rather than any file's run and is
    not returned.

    ``None`` means the log carries no per-file header, so its several runs are
    successive attempts at one suite rather than separate files of one gate.
    """
    markers = list(PER_FILE_MARKER_RE.finditer(log_text))
    if not markers:
        return None
    runs: list[tuple[str, str]] = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(log_text)
        runs.append((marker.group("file").strip(), log_text[marker.end() : end]))
    return runs


def process_runs(log_text: str) -> list[tuple[str, str]] | None:
    """The process runs one capture holds, each closed by its process header.

    Each run is the text from the previous header, or the start of the log,
    to the header that closes it, named by its one-based ordinal. Text after the
    last header holds only the capture's own closing record and is no
    process's output. ``None`` means the log carries no process header, so it
    holds one process.
    """
    headers = list(PROCESS_EXIT_RE.finditer(log_text))
    if not headers:
        return None
    runs: list[tuple[str, str]] = []
    start = 0
    for ordinal, header in enumerate(headers, start=1):
        runs.append((str(ordinal), log_text[start : header.start()]))
        start = header.end()
    return runs


def last_run_text(log_text: str) -> str:
    """The log's last run, read after the ``EXIT=`` record that precedes it.

    A capture that runs two commands into one log appends one ``EXIT=<n>``
    record per command, so the run whose status the receipt asserts is the text
    after the second-to-last of them. A log carrying a single record, or none,
    holds one run and is returned whole: there is no earlier run to cut away,
    and cutting at the only record would discard the output the status belongs
    to.

    Several records may close one run: a job wrapper that runs the gate script
    and prints its own status writes a second ``EXIT=<n>`` immediately after
    the gate's, so the two together close the run that ended above them rather
    than separating it from a later one. Records with nothing but whitespace
    between them are one closing tail, and the run is the text after the record
    that precedes the tail. An ``EXIT=`` line separated from the next by any
    output of its own still marks a boundary, because text there is a run that
    began after it.
    """
    records = list(_EXIT_RECORD_LINE_RE.finditer(log_text))
    if len(records) < 2:
        return log_text
    head = len(records) - 1
    while (
        head > 0
        and not log_text[records[head - 1].end() : records[head].start()].strip()
    ):
        head -= 1
    if head == 0:
        return log_text
    return log_text[records[head - 1].end() :]


def _per_file_failure_ids(
    runs: list[tuple[str, str]], arm_directory: str | Path | None
) -> set[str] | None:
    """The failing ids of every file a per-file gate log marks.

    Every marked run belongs to the gate, so the ids are summed across all of
    them rather than read at the last. A run that reached no summary line —
    a file killed or still running when the log was closed — states no result,
    and the gate's count is then unmeasured rather than short by that file's
    failures: ``None`` says the log cannot answer.
    """
    ids: set[str] | None = set()
    for _name, text in runs:
        log_format = _gate_log_format(text)
        if log_format is None:
            return None
        if log_format == "pytest" and pytest_summary_failure_count(text) is None:
            return None
        if log_format == "ctest":
            ids |= _ctest_failure_ids(text)
        else:
            ids |= _pytest_failure_ids(text, arm_directory)
    return ids


def gate_log_failure_ids(
    log_text: str,
    arm_directory: str | Path | None = None,
    *,
    last_run: bool = False,
) -> set[str] | None:
    """Return the failing ids a gate log names, in whichever format it is written.

    This is the one reader both the review's added-failure count and the
    promotion-side readers go through, so a single log cannot be read two ways.
    A pytest log's failures are its ``FAILED``/``ERROR`` node ids, canonicalised
    against the arm's own recorded directory; a ctest log's are the entries of
    its ``The following tests FAILED:`` block, including those marked ``Not
    Run``, keyed by test name verbatim — or, in an extract whose block header
    fell outside the capture, the tests its progress and entry lines report as
    failed.

    ``None`` means the log is in neither format, so the reader cannot tell
    whether it recorded failures: the caller reads that as unmeasured rather
    than as a zero. A log whose format is recognised but which lists no failures
    reads the empty set — it was read, and it names nothing.

    ``last_run`` reads only the log's final run, cut by :func:`last_run_text`,
    so a log holding two commands reports the failures of the one whose exit
    status is also read from the tail. Reading the whole text would answer for
    a run the receipt does not describe. A per-file log is the exception: its
    marked runs are files of one gate rather than attempts at one suite, so
    every one of them is read whatever ``last_run`` asks.
    """
    per_file = per_file_gate_runs(log_text)
    if per_file is not None:
        return _per_file_failure_ids(per_file, arm_directory)
    read = last_run_text(log_text) if last_run else log_text
    log_format = _gate_log_format(read)
    if log_format is None:
        return None
    if log_format == "ctest":
        return _ctest_failure_ids(read)
    return _pytest_failure_ids(read, arm_directory)


def _gate_log_format(log_text: str) -> str | None:
    """Return the format a gate log is written in, or ``None`` when unreadable.

    ``"ctest"`` and ``"pytest"`` are the two formats a gate log in this fleet
    takes, told apart by the summary each always prints — a log that recorded
    no failures prints one too, so a green run is recognised rather than read
    as a log that records nothing. ctest is tested first because a failing
    ctest run with output-on-failure can carry a captured subprocess's own
    pytest-shaped text, which belongs to the test rather than to the gate.

    A ctest log cut down to an extract carries no run summary, so its progress
    lines are read as a marker too. A progress line ending in a ``***`` status
    is ctest's own vocabulary and outranks a pytest summary, because a ctest
    entry line's presence is a stronger statement about the runner than the
    summary alone; a mere ``Passed`` progress line is weaker than a pytest
    ``FAILED`` node id, so a pytest gate whose captured output happens to print
    a ctest-shaped line is still read as pytest.

    ``None`` means the log carries no marker of either format, so the extractor
    cannot tell whether it recorded failures; the caller reads that as
    unmeasured rather than as a zero.
    """
    if _CTEST_FAILED_HEADER_RE.search(log_text) or _CTEST_SUMMARY_RE.search(log_text):
        return "ctest"
    if _CTEST_PROGRESS_FAILURE_RE.search(log_text):
        return "ctest"
    if _GATE_FAILURE_RE.search(log_text):
        return "pytest"
    if _CTEST_PROGRESS_LINE_RE.search(log_text):
        return "ctest"
    if _CTEST_FAILED_ENTRY_RE.search(log_text):
        return "ctest"
    if _PYTEST_SUMMARY_RE.search(log_text):
        return "pytest"
    return None


# A gate that runs several test processes into one log closes each process with
# its own header carrying that child's status, as
# ``# ---- process exit 1 rc=1``, or closed by a rule of dashes as
# ``# ---- process exit: tests/test_a.py rc=1 ----``. The text between two
# headers is one process's output, and the log's terminal ``EXIT=<n>`` record
# describes them all.
PROCESS_EXIT_RE = re.compile(
    r"^[ \t]*#[ \t]*-{2,}[ \t]*process exit\b[^\n]*?\brc=(-?\d+)[ \t]*(?:-+[ \t]*)?$",
    re.MULTILINE,
)


def _process_label(text: str, ordinal: int) -> str:
    """What a process in a multi-process log is called in a record.

    A per-file gate writes ``# file: <path>`` before the file's own run, which
    names the process as the file it ran. A log with no such header still names
    each process by its position, so an incomplete one can be pointed at.
    """
    marker = PER_FILE_MARKER_RE.search(text)
    if marker is not None:
        return marker.group("file").strip()
    return f"process {ordinal}"


def _process_reports_summary(text: str) -> bool:
    """Whether one process's output in a gate log reports its own result.

    A pytest process is complete when its own summary line is present; a ctest
    process is complete when its run summary is. A process that stopped before
    its summary states no result at all, so its log is unmeasured rather than
    clean.
    """
    log_format = _gate_log_format(text)
    if log_format is None:
        return False
    if log_format == "ctest":
        return _CTEST_SUMMARY_RE.search(text) is not None
    return pytest_summary_failure_count(text) is not None


def arm_log_observation(
    log_text: str, arm_directory: str | Path | None = None
) -> dict[str, Any]:
    """The exit status, failure ids and completion a suite arm's log records.

    A log of several test processes is read per process: each header closes one
    process and the text since the previous header is that process's output.
    The arm is complete when every process reports its own summary and the
    log's terminal ``EXIT=<n>`` record agrees with the processes — a non-zero
    record when some process failed, a zero one when none did. The failure ids
    are the union of every process's ids, since each process belongs to the
    one gate. A process that stopped without a summary leaves the arm
    incomplete and is named, because a killed or abandoned process states no
    result rather than a clean one.

    A log with no process header is one process: its status is its own terminal
    ``EXIT=<n>`` record and its ids are read from the whole log. A log whose
    format is unrecognised is unmeasured in both directions, so its arm is left
    incomplete rather than trusted. A ctest log reports its own result and is
    read the same way.

    ``exit_status`` is the terminal record when one is present, else the last
    process's own status so a log whose capture omitted the record still says
    what it holds. Both readings use the one pattern the module owns for that
    record, so the observation and the run-cutter cannot disagree about which
    line is the capture's own status.
    """
    headers = list(PROCESS_EXIT_RE.finditer(log_text))
    terminal = [match.group(1) for match in _EXIT_RECORD_LINE_RE.finditer(log_text)]
    exit_status = int(terminal[-1]) if terminal else None

    ids: set[str] = set()
    measurable = True
    incomplete: list[str] = []
    process_codes: list[int] = []
    if not headers:
        segments = [(log_text, None)]
    else:
        segments = []
        start = 0
        for header in headers:
            segments.append((log_text[start : header.start()], int(header.group(1))))
            start = header.end()
        # The tail after the last process header holds only the log's own
        # closing record, never a process's output.
    file_labelled = PER_FILE_MARKER_RE.search(log_text) is not None
    for ordinal, (segment, code) in enumerate(segments, start=1):
        # The only segment of a log without process headers carries the
        # terminal EXIT= record, which is the log's and not the process's.
        body = _EXIT_RECORD_LINE_RE.sub("", segment) if code is None else segment
        # Text before the first file header is the gate's own preamble rather
        # than a process's output, and only a leading segment can be that.
        if (
            ordinal == 1
            and file_labelled
            and not PER_FILE_MARKER_RE.search(body)
            and not _process_reports_summary(body)
        ):
            continue
        if not _process_reports_summary(body):
            incomplete.append(_process_label(body, ordinal))
            continue
        segment_ids = gate_log_failure_ids(body, arm_directory)
        if segment_ids is None:
            measurable = False
            continue
        ids |= segment_ids
        if code is not None:
            process_codes.append(code)

    if exit_status is None and process_codes:
        exit_status = process_codes[-1]
    # The record and the children must tell one story: a non-zero closing
    # record when a child failed, a zero one when none did.
    if (
        exit_status is not None
        and process_codes
        and (exit_status != 0) != any(code != 0 for code in process_codes)
    ):
        measurable = False

    completed = measurable and not incomplete and exit_status is not None
    return {
        "exit_status": exit_status,
        "failure_ids": sorted(ids) if measurable else [],
        "completed": completed,
        "incomplete_processes": incomplete,
    }


def _manifest_field_lines(manifest_text: str, field: str) -> list[str]:
    """Return a manifest field's value text and any block written beneath it.

    The field's own line contributes the text after the colon; a field written
    with an empty value contributes the indented lines that follow, which is how
    a worker writes a nested ``log_path``. Both shapes a real manifest uses are
    therefore read without a full parse, and this reader stays local on purpose:
    the read path must not fail a review because the reviewed run's manifest
    carries a field this module does not know.
    """
    lines = manifest_text.splitlines()
    for index, raw in enumerate(lines):
        match = _MANIFEST_FIELD_RE.match(raw.strip())
        if not match or match.group("key") != field:
            continue
        collected = [match.group("value").strip()]
        indent = len(raw) - len(raw.lstrip(" \t"))
        for following in lines[index + 1 :]:
            if not following.strip():
                continue
            if len(following) - len(following.lstrip(" \t")) <= indent:
                break
            collected.append(following.strip())
        return [part for part in collected if part]
    return []


def _gate_log_path(manifest_text: str, field: str) -> str | None:
    """Return the gate-log path a manifest names for ``field``, or ``None``.

    The value is read in the two shapes a manifest produces for a suite
    observation: a JSON object carrying ``log_path``, which is what the
    dispatch contract's manifest writes, and a bare path on the field line or
    on the first line indented beneath it.
    """
    parts = _manifest_field_lines(manifest_text, field)
    if not parts:
        return None
    first = parts[0]
    if first.startswith("{"):
        try:
            loaded = json.loads(first)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, Mapping):
            named = str(loaded.get(_LOG_PATH_KEY) or "").strip()
            if named:
                return named
    if first and not first.startswith(("{", "[")):
        return first.strip("'\"")
    for part in parts[1:]:
        match = _MANIFEST_FIELD_RE.match(part)
        if match and match.group("key") == _LOG_PATH_KEY:
            named = match.group("value").strip().strip("'\"")
            if named:
                return named
    return None


# A delivered run's logs never change, so a repeated read of its review would
# re-read and re-scan the same bytes for every reader that asked. What is held
# is the pair's own result — the count, the ids and each arm's header revision —
# never an arm log's text: the station is long-lived, a pair of logs runs to
# megabytes, and an entry bound says nothing about how many bytes an entry may
# hold.


def _gate_log_file(log_path: str | None, run_directory: Path | None) -> Path | None:
    """Return where a named gate log sits, or ``None`` when none is named.

    A relative path is resolved against ``run_directory``, the reviewed run's
    own directory, and a retired run's path is resolved to the run's archived
    location rather than read as missing.
    """
    if not log_path:
        return None
    path = Path(log_path)
    if not path.is_absolute() and run_directory is not None:
        path = Path(run_directory) / path
    from reckon.crew.runs import resolve_run_path

    return resolve_run_path(path)


def _read_gate_log_text(path: Path) -> str:
    """Read one gate log's bytes as text.

    This is the one place an arm log is read, so a stand-in placed here counts
    the reads of each arm's log rather than the review's own bookkeeping.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _read_gate_log_attempt(path: Path | None) -> tuple[str | None, bool]:
    """Return one gate log's text and whether reading it failed.

    A path that names no log is not a failure: the run simply has no such log,
    and that is a state the record can carry as unmeasured. A log that is there
    but cannot be read is a failure, and the caller must not keep what a failed
    read produced — the next read of the same pair has to try again rather than
    inherit one transient error for the life of the process.
    """
    if path is None:
        return None, False
    try:
        return _read_gate_log_text(path), False
    except OSError:
        return None, True


def _read_gate_log_at(path: Path | None) -> str | None:
    """Return one gate log's text, or ``None`` when it is absent or unreadable.

    A review read before its run delivered the log has no text to read, and that
    is a state the record can carry as unmeasured rather than a reason to raise.
    """
    return _read_gate_log_attempt(path)[0]


def _gate_log_identity(path: Path | None) -> tuple[int, ...] | None:
    """Return the stat identity a gate log's bytes are keyed on, or ``None``."""
    if path is None:
        return None
    try:
        return file_memo.file_signature(path)
    except OSError:
        return None


def _read_gate_log(log_path: str | None, run_directory: Path | None) -> str | None:
    """Read a named gate log, resolving a relative path against ``run_directory``."""
    return _read_gate_log_at(_gate_log_file(log_path, run_directory))


class _ArmLogPair(NamedTuple):
    """The facts one derivation of an arm-log pair yields.

    The count and the added ids are the derivation's answer; ``base_present``
    distinguishes a missing base log from a pair that simply added nothing, and
    the two revisions are what each arm's own header records. No log text is
    carried, so holding the result holds no bytes of the logs.
    """

    count: int | None
    added_ids: list[str]
    base_present: bool
    base_revision: str | None
    head_revision: str | None


# One entry per pair of arm-log identities, each a few short strings and the ids
# the head added. The bound is on entries, which is what an entry's size depends
# on: no log text is held, so 4096 pairs of a large run cost the same as 4096
# pairs of a small one.
_PAIR_RESULTS: file_memo.BoundedMap[_ArmLogPair] = file_memo.bounded_map(
    "review_gate_log_pair_results", limit=4096
)


def _added_failures_for_arm_logs(
    base_path: Path | None,
    head_path: Path | None,
    *,
    base_directory: str | Path | None,
    head_directory: str | Path | None,
) -> _ArmLogPair:
    """Return the pair's count, ids, base-log presence and both revisions.

    The pair is derived once per pair of stat identities and answered from the
    map on every later read of the same pair, so five reads of an unchanged
    review read each log once. A log rewritten to a new identity misses the key
    and the pair is derived again from both logs — the difference needs both
    arms, and neither arm's bytes are retained to avoid the second read.

    A derivation that reads a log unsuccessfully is handed to this caller and
    not kept: the text it read is missing rather than empty, so the result says
    nothing about the pair, and holding it would keep one transient error in
    place until the process restarted. A pair whose logs are simply absent is
    kept, because the key already carries that absence and a log that appears
    changes it.

    The held value is the result alone: the count, the added ids, whether the
    base log was there, and the two revision strings each header names. No log
    text is kept, so an entry's size follows the number of failing tests rather
    than the size of the logs it was derived from.
    """
    key = (
        _gate_log_identity(base_path),
        _gate_log_identity(head_path),
        os.fspath(base_directory) if base_directory is not None else "",
        os.fspath(head_directory) if head_directory is not None else "",
    )
    held = _PAIR_RESULTS.get(key)
    if held is not None:
        # The ids are handed out as a fresh list: a record built from this pair
        # carries them, and a caller that changed them must not reach the entry
        # every later reader is answered from.
        return held._replace(added_ids=list(held.added_ids))
    pair, failed = _derive_arm_log_pair(
        base_path,
        head_path,
        base_directory=base_directory,
        head_directory=head_directory,
    )
    if not failed:
        _PAIR_RESULTS.put(key, pair)
    return pair._replace(added_ids=list(pair.added_ids))


def _derive_arm_log_pair(
    base_path: Path | None,
    head_path: Path | None,
    *,
    base_directory: str | Path | None,
    head_directory: str | Path | None,
) -> tuple[_ArmLogPair, bool]:
    """Read both arms and return the pair's result and whether a read failed."""
    base_text, base_failed = _read_gate_log_attempt(base_path)
    head_text, head_failed = _read_gate_log_attempt(head_path)
    count, added_ids = added_failures_from_gate_logs(
        base_text,
        head_text,
        base_directory=base_directory,
        head_directory=head_directory,
    )
    return (
        _ArmLogPair(
            count=count,
            added_ids=added_ids,
            base_present=base_text is not None,
            base_revision=recorded_log_revision(base_text),
            head_revision=recorded_log_revision(head_text),
        ),
        base_failed or head_failed,
    )


def recorded_log_revision(log_text: str | None) -> str | None:
    """Return the revision a gate log's first line names, or ``None``.

    The first line is the log's own record of the revision it ran at, and it is
    what ties the failures it lists to a commit. A log whose first line names no
    revision says nothing about what it measured, so ``None`` is returned rather
    than a guess at the arm's revision. Only the header line is read: a node id
    or a traceback path in the body can carry a revision-shaped token, and those
    belong to the output rather than to the measurement.
    """
    if not log_text:
        return None
    lines = log_text.splitlines()
    if not lines:
        return None
    from reckon.crew.reports import _GATE_LOG_REVISION

    match = _GATE_LOG_REVISION.search(lines[0])
    return match.group(1) if match else None


def _manifest_prose(manifest_text: str) -> str:
    """Return a manifest's text with the two suite observations removed.

    Retirement is read from the manifest's prose, and the suite fields are not
    prose: their ``failure_ids`` lists name every added id, so a scan that kept
    them would find each id already named and no total would ever be capped.
    The field line and the block indented beneath it are dropped together,
    because a suite observation may carry its log path on a nested line.
    """
    kept: list[str] = []
    lines = manifest_text.splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index]
        match = _MANIFEST_FIELD_RE.match(raw.strip())
        if match is None or match.group("key") not in _MEASURED_FIELDS:
            kept.append(raw)
            index += 1
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        index += 1
        while index < len(lines):
            following = lines[index]
            deeper = len(following) - len(following.lstrip(" \t"))
            if following.strip() and deeper <= indent:
                break
            index += 1
    return "\n".join(kept)


# The punctuation a sentence may wrap a node id in, and which is therefore not
# part of the id: a manifest naming an id in backticks and following it with a
# comma writes it with both. Only the token's edges are trimmed, so the ``::``
# segments and parametrisation brackets inside an id survive untouched.
_PROSE_EDGE_CHARS = "`'\"()<>{};,:.!?*|"

# The separators a retirement sentence writes between ids. A manifest retiring
# several ids groups them as the manifest's own list fields do: comma
# separated, with or without a space. Splitting on whitespace alone leaves such
# a group as one token that names no id and retires neither of them.
_PROSE_TOKEN_SPLIT_RE = re.compile(r"[,\s]+")


def _prose_id_token(raw: str) -> str | None:
    """Return the node id a prose token carries, or ``None`` when it carries none.

    A manifest retires an added id by naming the test, and names it as the
    manifest knows it. The wrapping punctuation of the sentence around it,
    trimmed here, is not part of the name. Unbalanced square brackets are
    trimmed too — a bracketed mention is prose, not a parametrised id — while a
    parametrised id keeps its own closing bracket, balanced against the one
    that opens it.
    """
    token = raw.strip(_PROSE_EDGE_CHARS).removeprefix("[")
    if token.endswith("]") and token.count("[") < token.count("]"):
        token = token.removesuffix("]")
    return token if "::" in token or token.startswith("test_") else None


def _retires_id(
    text: str,
    test_id: str,
    arm_directories: tuple[str | Path | None, ...] = (),
) -> bool:
    """Whether retirement prose covers a counted test identity.

    A bare test name covers its qualified id through the shared coverage rule.
    The prose spelling and the counted id are compared as canonical forms
    rather than as spellings, because they are written by different hands: the
    count's id comes from a gate log, which may have been printed from another
    working directory, while the manifest names the test as the repository
    knows it. A manifest that spells the id with the working-directory prefix the
    gate log printed must still retire it, and both sides therefore reduce
    through :func:`canonical_node_id`. Qualified tokens retain their full test
    identity, so a longer name cannot retire a shorter one by substring. The sentence is
    split on the separators a manifest's own list fields use, so a single
    sentence retiring several ids retires each of them. Each recorded working
    directory is applied to the token as well, so a manifest that spells the id
    with the prefix the arm's own tree contributed still retires the counted id.
    """
    if not text or not test_id:
        return False
    target = canonical_node_id(test_id)
    directories = tuple(directory for directory in arm_directories if directory)
    for raw in _PROSE_TOKEN_SPLIT_RE.split(text):
        token = _prose_id_token(raw)
        if token is None:
            continue
        canonical_tokens = {canonical_node_id(token)}
        canonical_tokens.update(
            canonical_node_id(token, directory) for directory in directories
        )
        if not failure_ids_covered(canonical_tokens, {target}):
            return True
    return False


# ── The durable store ───────────────────────────────────────────────────────
# Records are keyed by project, reviewed run id and reviewed head revision,
# under the crew configuration directory but outside any run directory and
# any worktree. A recheck therefore accumulates beside its predecessor instead
# of replacing the evidence that motivated it.


def review_store_root(base_dir: str | Path | None = None) -> Path:
    """Resolve the durable review store root.

    ``base_dir`` overrides the configured crew home for a caller (or a test)
    that wants the store elsewhere; when omitted the root resolves under the
    configuration directory through :func:`reckon._store._config_home`, so a
    ``RECKON_HOME`` override moves it too.
    """
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    return _store._config_home() / "crew" / "reviews"


# ── The committed store ─────────────────────────────────────────────────────
# The host staging store above holds a live review where the gate and
# acceptance read it, but it is not versioned and not shared with any other
# clone: its record timestamp is when the record was stored rather than when
# the reviewed work was dispatched and completed, and answering a finding
# rewrites it in place. A review is evidence about a plan or a run, so it also
# belongs beside the ledger, in the project's repository, where it travels with
# the plan, the ledger and the evidence and keeps its history.
#
# The committed tree is ``docs/state/<project>/reviews/`` — the same
# ``docs/state/<project>`` directory the ledger lives in — with a ``plan/<slug>``
# or ``run/<reviewed-run-id>`` directory naming the subject and one file per
# review named for the review run that produced it. The path functions below
# gain the committed root beside the unchanged staging root rather than a
# second path rule, so a caller selects the tree it writes to and the staging
# path is byte-identical to what it always was.

COMMITTED_REVIEWS_DIRNAME = "reviews"
COMMITTED_PLAN_DIRNAME = "plan"
COMMITTED_RUN_DIRNAME = "run"

# The two stamps a committed record carries from the run that produced it,
# never the moment the file was stored.
DISPATCH_TIME_KEY = "dispatched_at"
COMPLETION_TIME_KEY = "completed_at"

# The stage a committed record's dispatch time was resolved from, recorded on
# the record so a reader can tell a stamp the run itself carried from one
# reconstructed from the run id's own dispatch instant. A record no source
# resolves a time for is still committed, and the absence is marked ``unknown``
# rather than being refused or defaulted to the store clock.
RUN_RECORD_TIMES_SOURCE = "run-record"
RECORD_TIMES_SOURCE = "record"
RUN_ID_TIMES_SOURCE = "run-id"
UNKNOWN_TIMES_SOURCE = "unknown"
TIMES_SOURCE_KEY = "times_source"

# A run id is ``r-<YYYYmmdd>T<HHMMSS><ffffff>-<node>`` (see ``runs.new_run_id``),
# so it encodes the moment the run was minted — its dispatch, never its
# completion.
_RUN_ID_STAMP = re.compile(r"^r-(\d{8})T(\d{6})(\d{6})")

# The dispatch sidecar the plan-review reflex writes into a report directory.
# It names the crew run that actually ran the review, which is a different id
# from the composed id the directory (and the record's review run id) carries.
REVIEW_DISPATCH_FILE_NAME = "dispatch.json"

# A body is a review when it names the plan or the run it reviews and carries
# the material a review produces. Merely naming a subject is not enough: a
# ledger row or an index that references a run is not a review of it.
REVIEW_MATERIAL_KEYS = ("findings", "scores", "rubric")
REVIEW_REVISION_KEYS = ("reviewed_commit", "reviewed_commits")


def names_a_review_subject(record: Mapping[str, Any]) -> bool:
    """Whether a body names the plan or the run it reviews.

    A plan subject carries a slug and an integer version; a run subject carries
    a reviewed run id. A plan slug with no usable version names no subject, so a
    partial plan reference is not misread as a run.
    """
    if str(record.get("reviewed_run_id") or "").strip():
        return True
    if str(record.get("plan_slug") or "").strip():
        try:
            int(record.get("plan_version"))
        except (TypeError, ValueError):
            return False
        return True
    return False


def carries_review_material(record: Mapping[str, Any]) -> bool:
    """Whether a body carries the material a review produces.

    The material is a rubric's ``findings``, ``scores`` or ``rubric`` field, or
    the revision the review read — a ``reviewed_commit``/``reviewed_commits``
    pair or any ``reviewed_*sha*`` field. Naming a subject alone does not make
    a body a review, so a scratch file that happens to reference a run is not
    accepted as one.
    """
    if any(key in record for key in REVIEW_MATERIAL_KEYS):
        return True
    return any(
        str(key) in REVIEW_REVISION_KEYS
        or (str(key).startswith("reviewed_") and "sha" in str(key))
        for key in record
    )


def derived_legacy_review_run_id(record_bytes: bytes) -> str:
    """Return the stable legacy id a record naming no review run is filed under.

    The id is ``legacy-`` plus the first twelve hex of the sha256 of the
    record's own bytes, so a re-run over the same bytes derives the same id —
    a second import files nothing — while two different records never collide.
    """
    return "legacy-" + hashlib.sha256(record_bytes).hexdigest()[:12]


def committed_review_root(
    project: str, *, root: str | Path | None = None
) -> Path | None:
    """Return the project's committed reviews tree, or ``None`` when unmounted.

    The tree lives under the project's own ``docs/state/<project>/`` — the
    directory its ledger is committed in — so it is shared with every clone.
    ``root`` names the checkout to resolve against (a worker's worktree);
    omitted, the project's mounted docs directory resolves it, so no caller
    supplies a second path rule. A project with no resolvable docs directory
    has no committed tree and ``None`` is returned rather than an invented
    path under the configuration home.
    """
    docs_dir = _store._docs_dir_for_project(project, root)
    if docs_dir is None:
        return None
    return docs_dir / "state" / project / COMMITTED_REVIEWS_DIRNAME


def _blob_suffix(value: str, *, length: int | None = None) -> str:
    """Validate a revision and return its ``.at-<sha>`` sibling suffix.

    ``length`` truncates the digest to that many characters; omitted, the whole
    digest is kept. A value that is not a hex revision of at least seven
    characters is refused rather than silently normalised into a path. Callers
    that key a stored record by a content blob — a code review by the reviewed
    head, a plan review by the reviewed plan blob — build the suffix through
    here, so the store's keying rule is spelled once.
    """
    sha = str(value).strip()
    if not re.fullmatch(r"[0-9A-Fa-f]{7,64}", sha):
        raise ValueError(f"invalid reviewed_head_sha {value!r}")
    sha = sha.lower()
    if length is not None:
        sha = sha[:length]
    return f".at-{sha}"


def review_path(
    project: str,
    reviewed_run_id: str,
    base_dir: str | Path | None = None,
    *,
    reviewed_head_sha: str | None = None,
    rubric: str | None = None,
    committed_root: str | Path | None = None,
    review_run_id: str | None = None,
) -> Path:
    """Return the store path of one run review.

    The staging path — ``<store>/<project>/<reviewed-run-id>.json``, with a
    ``.at-<sha>`` sibling when the reviewed head is named — is unchanged and
    is what is returned when ``committed_root`` is omitted.

    ``committed_root`` selects the committed tree instead:
    ``<committed_root>/run/<reviewed-run-id>/<review-id>.json``, the run
    directory named for the reviewed run and the file named for the review run
    that produced it. The committed file is keyed by the review run rather than
    by a head revision, because a re-review is a new review run rather than a
    second file of one run; a caller that names no review run is refused, so
    two review runs of one reviewed run can never resolve the same file.
    """
    if committed_root is not None:
        name = str(review_run_id or "").strip()
        if not name:
            raise ValueError(
                "a committed review path needs the review run id that names it"
            )
        is_figure = rubric == FIGURE_REVIEW_RUBRIC
        rubric_prefix = f"{FIGURE_REVIEW_RUBRIC}." if is_figure else ""
        suffix = (
            _blob_suffix(reviewed_head_sha)
            if is_figure and reviewed_head_sha is not None
            else ""
        )
        return (
            Path(committed_root)
            / COMMITTED_RUN_DIRNAME
            / reviewed_run_id
            / f"{rubric_prefix}{name}{suffix}.json"
        )
    suffix = "" if reviewed_head_sha is None else _blob_suffix(reviewed_head_sha)
    rubric_suffix = f".{FIGURE_REVIEW_RUBRIC}" if rubric == FIGURE_REVIEW_RUBRIC else ""
    return (
        review_store_root(base_dir)
        / project
        / f"{reviewed_run_id}{rubric_suffix}{suffix}.json"
    )


def _review_record_rubric(record: Mapping[str, Any]) -> str:
    """The rubric name a review record carries, or the legacy empty name."""
    return str(record.get("rubric") or "").strip().lower()


def _review_rubric_matches(record: Any, rubric: str | None) -> bool:
    """Keep figure records out of the default text-review selection."""
    if not isinstance(record, Mapping):
        return False
    is_figure = _review_record_rubric(record) == FIGURE_REVIEW_RUBRIC
    return is_figure if rubric == FIGURE_REVIEW_RUBRIC else not is_figure


def _complete_review_exists(
    project: str,
    reviewed_run_id: str,
    base_dir: str | Path | None,
    *,
    rubric: str | None = None,
) -> bool:
    """Return whether any stored record for the run carries a usable pair."""
    directory = review_store_root(base_dir) / project
    candidates = [review_path(project, reviewed_run_id, base_dir, rubric=rubric)]
    if directory.is_dir():
        candidates.extend(directory.glob(f"{reviewed_run_id}*.at-*.json"))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not _review_rubric_matches(stored, rubric):
            continue
        _, base_sha, _, head_sha = carried_revision_pair(stored)
        if base_sha and head_sha:
            return True
    return False


def _partial_identity(record: Mapping[str, Any]) -> str:
    """Return the identity that keeps two partial records of one run apart.

    A record that cannot supply both halves of the revision pair is stored
    outside current-review selection, keyed by the run that wrote it. Two such
    records from one reviewing run would otherwise land on one path and the
    second would destroy the first, so the head the partial did carry — the one
    fact that distinguishes two partial answers about the same run — is folded
    in ahead of the reviewing-run id. That id stays last so the suffix a caller
    was already told about is unchanged, and a record carrying no run id falls
    back to its own timestamp.
    """
    head_sha = carried_revision_pair(record)[3]
    reviewing = str(record.get("review_run_id") or "").strip()
    if reviewing:
        return "-".join(part for part in (head_sha or "", reviewing) if part)
    return str(record.get("timestamp") or "").strip() or "unknown"


def _incomplete_review_path(
    project: str,
    reviewed_run_id: str,
    record: Mapping[str, Any],
    base_dir: str | Path | None,
) -> Path:
    """Return a durable path excluded from current-review selection."""
    identity = re.sub(r"[^A-Za-z0-9._-]+", "-", _partial_identity(record))
    identity = identity.strip("-.") or "unknown"
    rubric = _review_record_rubric(record)
    rubric_suffix = f".{rubric}" if rubric == FIGURE_REVIEW_RUBRIC else ""
    return (
        review_store_root(base_dir)
        / project
        / (f"{reviewed_run_id}{rubric_suffix}.incomplete-{identity}.json")
    )


def _stored_partial_identity(path: Path) -> str:
    """Return the partial identity a stored file holds, or ``""`` if unreadable."""
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return _partial_identity(stored) if isinstance(stored, Mapping) else ""


def _partial_review_path(
    project: str,
    reviewed_run_id: str,
    record: Mapping[str, Any],
    base_dir: str | Path | None,
) -> Path:
    """Return where a record lacking the revision pair is stored.

    A complete record stored beside this run keeps the partial out of
    current-review selection whatever it carries. With no complete record, the
    first partial keeps the legacy path so a reader that has not learned to name
    a revision still finds it; rewriting that same partial targets the same
    path, while a second partial carrying different revision evidence must not
    overwrite it and moves to the identity-keyed path beside it.
    """
    rubric = _review_record_rubric(record)
    if _complete_review_exists(project, reviewed_run_id, base_dir, rubric=rubric):
        return _incomplete_review_path(project, reviewed_run_id, record, base_dir)
    legacy = review_path(project, reviewed_run_id, base_dir, rubric=rubric)
    if not legacy.is_file():
        return legacy
    if _stored_partial_identity(legacy) == _partial_identity(record):
        return legacy
    return _incomplete_review_path(project, reviewed_run_id, record, base_dir)


def added_failures_from_gate_logs(
    base_text: str | None,
    head_text: str | None,
    *,
    base_directory: str | Path | None = None,
    head_directory: str | Path | None = None,
) -> tuple[int | None, list[str]]:
    """Return the added-failure count and ids the two gate logs support.

    The count is the failing tests the head log reports that the base log does
    not. A pytest log's failures are the node ids it reports FAILED or ERROR; a
    ctest log's are the entries of its "The following tests FAILED:" block,
    including those marked Not Run, keyed by test name. The two arms are
    compared only when both are the same format: a ctest name and a pytest node
    id name different things, so a difference taken across the two would report
    every head entry as added.

    ``(None, [])`` means unmeasured: one or both logs are absent, or a log is
    in neither format, or the two logs are in different formats. A count that
    was never taken must not be stored as a measured zero. A count of ``0`` with
    no ids means both logs were read, in one format, and the run added no
    failing test.

    Each pytest log is read against its own arm's recorded working directory, so
    ids an arm printed from inside a scratch tree are compared in the
    repository-relative form rather than under the prefix that tree
    contributed.
    """
    if base_text is None or head_text is None:
        return None, []
    base_format = _gate_log_format(base_text)
    head_format = _gate_log_format(head_text)
    if base_format is None or head_format is None or base_format != head_format:
        return None, []

    base_ids = gate_log_failure_ids(base_text, base_directory)
    head_ids = gate_log_failure_ids(head_text, head_directory)
    added = sorted(failure_ids_covered(base_ids or (), head_ids or ()))
    return len(added), added


def annotate_added_failures(
    record: dict[str, Any],
    *,
    base_text: str | None,
    head_text: str | None,
    retirement_text: str = "",
    base_directory: str | Path | None = None,
    head_directory: str | Path | None = None,
) -> dict[str, Any]:
    """Store the reviewed run's added failures on ``record`` and cap its total.

    Given the two gate logs' text and the retirement prose to read, records the
    added node ids and their count, then caps a nonzero count's stored total at
    :data:`ADDED_FAILURES_TOTAL_CAP` — unless ``retirement_text`` names every
    added id in full, the reviewed node's ``done_when`` or its manifest having
    retired those tests, in which case the total is left as the reviewer scored
    it and the record says the ids were retired.

    The count is recorded as unmeasured, never as zero, when either log is
    absent; the total is left alone in that case. The note naming the cap is
    written only when the cap lowered the stored total, so a total already at or
    below the cap is left unannotated and a record whose own total is null reads
    as unscored with its added failures counted. The returned record is a copy;
    the caller's mapping is not mutated.

    ``base_directory`` and ``head_directory`` are the working directories the
    two arms' own records name, and every id on the count's two sides is reduced
    against the arm that printed it.

    A waived count is returned unchanged: the record says there was no pair to
    difference, so deriving one here would replace the reviewer's stated reason
    with a count taken from logs the run's own waiver says cannot support it —
    and a reader would then judge the record by a count the reviewer never
    filed.
    """
    if record.get("added_failure_count") == WAIVED_ADDED_FAILURE_COUNT:
        return dict(record)
    count, added_ids = added_failures_from_gate_logs(
        base_text,
        head_text,
        base_directory=base_directory,
        head_directory=head_directory,
    )
    return _annotated_added_failure_count(
        record,
        count,
        added_ids,
        base_present=base_text is not None,
        retirement_text=retirement_text,
        base_directory=base_directory,
        head_directory=head_directory,
    )


def _annotated_added_failure_count(
    record: dict[str, Any],
    count: int | None,
    added_ids: list[str],
    *,
    base_present: bool,
    retirement_text: str = "",
    base_directory: str | Path | None = None,
    head_directory: str | Path | None = None,
) -> dict[str, Any]:
    """Record an already-taken added-failure count on ``record`` and cap its total.

    The count and the ids are handed in rather than derived here so a caller
    reading the same pair of logs again does not rescan them for a number it
    already holds; :func:`annotate_added_failures` derives them and delegates
    here, and the review reader takes them from
    :func:`_added_failures_for_arm_logs`. What is decided from the count — the
    unmeasured note, the retirement of added ids and the total's cap — stays
    here, because it is the record's shape rather than the logs' content.
    """
    if record.get("added_failure_count") == WAIVED_ADDED_FAILURE_COUNT:
        return dict(record)
    result = dict(record)
    result["added_failure_count"] = count
    result["added_failure_ids"] = added_ids
    if count is None:
        missing = "base" if not base_present else "head"
        result["added_failures_note"] = (
            f"unmeasured: the reviewed manifest names no {missing} gate log, so "
            "the added-failure count was not taken"
        )
        return result
    if count == 0:
        return result
    unretired = [
        test_id
        for test_id in added_ids
        if not _retires_id(retirement_text, test_id, (base_directory, head_directory))
    ]
    if not unretired:
        result["added_failures_note"] = (
            "added failures retired by name in the reviewed node's done-when or "
            "manifest; total not capped"
        )
        return result
    stored_total = result.get("total")
    if stored_total is None:
        # A record the reviewer left unscored has no total to lower, so the note
        # records the added failures without naming a cap that was never applied.
        result["added_failures_note"] = f"unscored; {count} added failures"
        return result
    capped = min(int(stored_total), ADDED_FAILURES_TOTAL_CAP)
    result["total"] = capped
    if capped < int(stored_total):
        result["added_failures_note"] = (
            f"total capped at {ADDED_FAILURES_TOTAL_CAP}: the reviewed run added "
            f"{count} failing test(s) not retired by name ({', '.join(unretired)})"
        )
    return result


def _recorded_working_directory(manifest_text: str) -> str | None:
    """Return the working directory the manifest records for a measurement, if any.

    The field carries a bare path on its own line, which is the shape the
    dispatch contract's manifest writes. A value that opens as a JSON object or
    list is a structured record rather than a path and is not read as one.
    """
    for part in _manifest_field_lines(manifest_text, _MEASUREMENT_CWD_FIELD):
        named = part.strip().strip("'\"")
        if named and not named.startswith(("{", "[")):
            return named
    return None


def _suite_value(manifest_text: str, field: str, key: str) -> str | None:
    """Return one named value from a suite field, or ``None`` when it names none.

    The suite fields are written in the two shapes a manifest produces: a JSON
    object on the field's own line, which is what the dispatch contract's
    manifest writes, and a ``key: value`` line indented beneath the field. Both
    are read, so a worker writing either shape has its record understood.
    """
    parts = _manifest_field_lines(manifest_text, field)
    if not parts:
        return None
    first = parts[0]
    if first.startswith("{"):
        try:
            loaded = json.loads(first)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, Mapping):
            named = str(loaded.get(key) or "").strip()
            if named:
                return named
    for part in parts[1:]:
        match = _MANIFEST_FIELD_RE.match(part)
        if match and match.group("key") == key:
            named = match.group("value").strip().strip("'\"")
            if named:
                return named
    return None


def _arm_directory(manifest_text: str, field: str) -> str | None:
    """Return the working directory one arm's own record names, or ``None``.

    Two recorded facts can name it. A gate command pinning the run with ``env
    -C <directory>`` decides the directory the arm ran in. The manifest's own
    ``measurement_cwd`` names the tree a measurement in a scratch tree resolved
    from, and it is attributed to the arm whose command mentions it — the arm
    that ran elsewhere is left without one rather than given its sibling's tree,
    because the reduction is applied per arm and a directory attributed to the
    wrong arm reduces that arm's ids. An arm whose suite record names no command
    at all names no directory either: the manifest's single ``measurement_cwd``
    is not evidence that this arm ran there, so it is withheld rather than
    attributed to whichever arm is read first.
    """
    recorded = _recorded_working_directory(manifest_text)
    command = _suite_value(manifest_text, field, _COMMAND_KEY) or ""
    if not command:
        return None
    match = _ENV_CHDIR_RE.search(command)
    if match:
        return match.group("directory")
    if recorded and recorded in command:
        return recorded
    return None


def _run_directory(reviewed_run_id: str) -> Path | None:
    """Return the reviewed run's own directory, or ``None`` when it has none.

    The import is local because the run registry reads this module's store root
    to enumerate delivery locations, so a module-level edge between the two
    would be a cycle.
    """
    try:
        from reckon.crew.runs import run_dir

        directory = run_dir(reviewed_run_id)
    except (OSError, ValueError):
        return None
    return directory if directory.is_dir() else None


def annotate_review_of_run(
    record: dict[str, Any], reviewed_run_id: str
) -> dict[str, Any]:
    """Annotate ``record`` with the failures the reviewed run's own evidence added.

    Reads ``run_dir(reviewed_run_id)/manifest.md`` and the two gate logs it
    names, then applies :func:`annotate_added_failures`. A reviewed run with no
    manifest on disk yields the record unchanged: there is no evidence to derive
    from, and a review read before its run delivered a manifest must not gain a
    count that was never taken. A manifest that is present but names no base log
    or no head log yields an explicit unmeasured count, which is a state the
    record can carry.

    Each log is read against the working directory its own arm's record names,
    so an arm run inside a scratch tree is compared with the arm at the
    repository root rather than under the tree's prefix.

    A claims record is returned unchanged: a read-only run ran no gate suite,
    so there is no base/head log pair to reduce. Annotating it would stamp an
    ``added_failure_count`` and an ``added_failures_note`` onto a record whose
    rubric never measured one, which reads as a suite delta the run never had.
    """
    if record.get("rubric") in (CLAIMS_RUBRIC, FIGURE_REVIEW_RUBRIC):
        return record
    run_directory = _run_directory(reviewed_run_id)
    if run_directory is None:
        return record
    try:
        manifest_text = (run_directory / _MANIFEST_FILE_NAME).read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return record
    base_directory = _arm_directory(manifest_text, _BASE_LOG_FIELD)
    head_directory = _arm_directory(manifest_text, _HEAD_LOG_FIELD)
    # The pair's result is derived once per pair of log identities, so the
    # duties that read the same stored review within a tick share one derivation
    # rather than repeating it for each of them.
    pair = _added_failures_for_arm_logs(
        _gate_log_file(_gate_log_path(manifest_text, _BASE_LOG_FIELD), run_directory),
        _gate_log_file(_gate_log_path(manifest_text, _HEAD_LOG_FIELD), run_directory),
        base_directory=base_directory,
        head_directory=head_directory,
    )
    annotated = _annotated_added_failure_count(
        record,
        pair.count,
        pair.added_ids,
        base_present=pair.base_present,
        retirement_text=_manifest_prose(manifest_text),
        base_directory=base_directory,
        head_directory=head_directory,
    )
    # Each arm log's own header says which revision it measured, so recording it
    # lets a reader tie the added-failure count to that commit without re-running
    # the gate. A header naming the base while the change is at another commit
    # then reads as the mismatch it is rather than as evidence about the change.
    annotated[_BASE_LOG_REVISION_KEY] = pair.base_revision
    annotated[_HEAD_LOG_REVISION_KEY] = pair.head_revision
    return annotated


def _stamp_finding_ids(record: dict[str, Any]) -> dict[str, Any]:
    """Return ``record`` with an ``id`` on every mapping finding that lacks one.

    A repair answers a finding by its id, and the id is a pure function of the
    finding's own ``file``, ``line`` and ``text`` shared with
    :func:`reckon.crew.repair.finding_id`. Stamping it at store time means the
    record on disk carries the identity a later answer names, rather than every
    reader having to re-derive it and a hand-written record being answerable by
    nothing. A bare-string finding keeps its shape: it has no location to derive
    from here and is given its id when read. The caller's mapping is not
    mutated; a copy is returned only when at least one id was added.
    """
    findings = record.get("findings")
    if not isinstance(findings, list):
        return record
    # Imported here because repair imports this module; a module-level import
    # would close the cycle at load time.
    from reckon.crew.repair import finding_id as _finding_id

    stamped: list[Any] = []
    changed = False
    for entry in findings:
        finding = entry
        if isinstance(entry, Mapping) and not str(entry.get("id") or "").strip():
            identifier = _finding_id(entry)
            if identifier:
                finding = {**entry, "id": identifier}
                changed = True
        stamped.append(finding)
    if not changed:
        return record
    return {**record, "findings": stamped}


def review_brief_head_refusal(
    record: Mapping[str, Any], *, review_run: Mapping[str, Any] | None = None
) -> str | None:
    """Compare a run review with the head in its reviewer's stored brief.

    The dispatch snapshot belongs to this review round. The source brief and
    the reviewed worktree can advance while that round is working, so neither
    supplies its expected head. Records without a readable run-review brief
    retain the store's revision checks without inventing an expected revision.
    """
    if not record.get("reviewed_run_id"):
        return None
    review_run_id = str(record.get("review_run_id") or "").strip()
    if review_run is None:
        if not review_run_id:
            return None
        review_run = _reviewed_run_pointer(review_run_id) or {}
    review_run_id = str(review_run.get("run_id") or review_run_id).strip()
    brief = review_run.get("brief") or {}
    path = str(brief.get("path") or "") if isinstance(brief, Mapping) else ""
    if not path:
        if not review_run_id:
            return None
        from reckon.crew import runs

        path = str(runs.run_dir(review_run_id) / "brief.md")
    from reckon.crew.recovery_review_subject import brief_named_head, same_revision

    expected = brief_named_head(Path(path))
    if not expected:
        return None
    _, _, _, reviewed = carried_revision_pair(record)
    if same_revision(reviewed or "", expected):
        return None
    return (
        f"review record describes head {reviewed or '(unnamed)'} but its "
        f"brief {path} names head {expected}; file a review of the briefed head"
    )


def store_review(
    record: dict[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Persist one review record and return the path it was written to.

    The record must name ``project`` and ``reviewed_run_id``, which key the
    file. A missing ``timestamp`` is stamped with the current UTC moment so
    every stored record carries one; an existing timestamp is preserved. The
    five legacy revision spellings are normalised onto the canonical base/head
    pair before writing. A carried revision that names no commit in the
    reviewed run's own repository is refused before anything is written: a
    record keyed to it matches no revision any reader compares against, so
    refusing it here is what keeps the reviewer from storing a record whose
    subject cannot be found. A complete pair selects a revision-keyed path. A
    record lacking the pair is preserved outside current-review selection under
    its reviewing-run identity, so it can neither displace a complete review
    nor overwrite another partial record of the same run. The write is atomic.

    A record whose ``status`` is absent or outside
    :data:`RECOGNISED_REVIEW_STATUSES` is refused before anything is written,
    naming the status found and the accepted set: no reader acts on such a
    record, so storing it would file a review that every consumer reads as
    absent while it sits on disk.

    A landed record's total is derived from its six scores before writing;
    a different reviewer-supplied total is kept as ``reviewer_total``.

    The added-failure derivation is not applied here. Records are annotated
    when they are read, from the reviewed run's own manifest, so a record may be
    written by a caller with no access to that manifest — a review worker
    writing its JSON by hand is the production case — and still be annotated
    for every reader. See :func:`annotate_review_of_run`.
    """
    project = record.get("project")
    reviewed_run_id = record.get("reviewed_run_id")
    if not project:
        raise ValueError("review record is missing project")
    if not names_a_review_subject(record):
        raise ValueError(
            "review record names neither a reviewed run nor a plan, so it has "
            "no subject"
        )
    if not reviewed_run_id:
        raise ValueError("review record is missing reviewed_run_id")
    if not carries_review_material(record):
        raise ValueError(
            "review record carries no review material — findings, scores, a "
            "rubric or a reviewed revision — so it is not a review"
        )
    status_refusal = review_status_refusal(record)
    if status_refusal:
        raise ValueError(status_refusal)
    brief_refusal = review_brief_head_refusal(record)
    if brief_refusal:
        raise ValueError(brief_refusal)
    if record.get("added_failure_count") == WAIVED_ADDED_FAILURE_COUNT:
        # A waived count is filed only against a run that carries the
        # suite-delta waiver, and the run's own record is where that is read.
        # The refusal is the delivery check's, so a record the store refuses and
        # one ``crew check --review`` refuses cannot be two different records.
        count_refusals = waived_failure_count_refusals(record)
        if count_refusals:
            raise ValueError("; ".join(count_refusals))
    base_carried, base_sha, head_carried, head_sha = carried_revision_pair(record)
    if base_carried or head_carried:
        record = dict(record)
        if base_carried:
            record[REVIEWED_BASE_KEY] = base_sha
        if head_carried:
            record[REVIEWED_HEAD_KEY] = head_sha
    refusal = unresolved_reviewed_revision(record)
    if refusal:
        raise ValueError(refusal)
    if not record.get("timestamp"):
        record = dict(record)
        record["timestamp"] = datetime.now(UTC).isoformat()
    record = with_normalised_findings(record)
    record = _stamp_finding_ids(record)
    record = _derive_landed_total(record)
    if base_sha and head_sha:
        path = review_path(
            project,
            reviewed_run_id,
            base_dir,
            reviewed_head_sha=head_sha,
            rubric=_review_record_rubric(record),
        )
    else:
        path = _partial_review_path(project, reviewed_run_id, record, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_record(path, record)
    return path


# A worker writes its record inside its reviewing run. The supervisor files
# that delivery into the reviewed run's record directory and the shared store
# outside the fence. Both locations use names keyed by subject and reviewed
# head, so readers select the same review whichever copy they hold.
RUN_REVIEW_RECORD_DIRNAME = "review-records"


def run_review_record_directory(run_directory: str | Path) -> Path:
    """The record subdirectory beneath a run's durable home."""
    return Path(run_directory) / RUN_REVIEW_RECORD_DIRNAME


def run_review_record_paths(
    run_directory: str | Path,
    reviewed_run_id: str,
    *,
    reviewed_head_sha: str = "",
    rubric: str | None = None,
) -> list[str]:
    """The record paths a run review declares, in the order it declares them.

    One path for the record, and a second keyed by the reviewed head when the
    review names one — the store's own two spellings, so a delivered file keeps
    the name every store reader parses a subject from wherever it lands.
    """
    directory = run_review_record_directory(run_directory)
    rubric_suffix = f".{FIGURE_REVIEW_RUBRIC}" if rubric == FIGURE_REVIEW_RUBRIC else ""
    names = [f"{reviewed_run_id}{rubric_suffix}.json"]
    if reviewed_head_sha:
        names.append(
            f"{reviewed_run_id}{rubric_suffix}{_blob_suffix(reviewed_head_sha)}.json"
        )
    return [str(directory / name) for name in names]


def run_review_record_location(
    declared: str | Path, run_directory: str | Path
) -> Path | None:
    """Where a declared path lands, when it is a run review's own record path."""
    candidate = Path(str(declared))
    if candidate.parent == run_review_record_directory(run_directory):
        return candidate
    return None


def delivered_run_review_paths(
    record: Mapping[str, Any], run_directory: str | Path
) -> list[Path]:
    """The record files a run review delivered.

    The declared names come first, in the order they were declared. A reviewer
    writes its record by hand, so it can name the file by its own run id rather
    than the path its dispatch declared, and a filing that read only the
    declared names left a well-formed record where nothing read it: measured
    2026-10-24 on a review run whose manifest said the declared paths had been
    written. The content arm below finds that record, so the filing is decided
    by what a record says about itself as well as by where it was meant to sit.
    """
    from reckon.crew import runs

    node = record.get("node") or {}
    reviewer = str(record.get("run_id") or record.get("review_run_id") or "")
    directories = [Path(run_directory)]
    if reviewer:
        own = runs.run_dir(reviewer)
        if own not in directories:
            directories.append(own)
    paths = []
    for declared in node.get("write_paths") or ():
        for directory in directories:
            located = run_review_record_location(declared, directory)
            if located is not None and located not in paths:
                paths.append(located)
    for directory in directories:
        for path in _records_naming_this_review(
            record, directory, reviewed_run_id=Path(run_directory).name
        ):
            if path not in paths:
                paths.append(path)
    return paths


def _records_naming_this_review(
    record: Mapping[str, Any],
    run_directory: str | Path,
    *,
    rubric: str | None = None,
    reviewed_run_id: str | None = None,
) -> list[Path]:
    """Records in the reviewed run's record directory that name this review.

    A record is selected by the pair of identities it carries — its own
    ``review_run_id`` and the ``reviewed_run_id`` of the run it reviews — and
    both must name the runs this filing is for. Requiring the pair is what
    keeps another review's record out: a sibling review of the same run and
    head names itself, not this run, so it is left where it is and cannot
    displace the record already stored for that head or the dispositions
    written on it.

    The review's own id is read from ``run_id``, which a run pointer carries, or
    from ``review_run_id``, which a stored review record carries, so a
    disposition writer answering from a record selects exactly the copies a
    filing of that review selects. ``rubric`` narrows the selection to records
    of one rubric; a caller that names none takes every rubric, because a run
    pointer does not carry the rubric its reviewer eventually wrote under.
    """
    review_run_id = str(
        record.get("run_id") or record.get("review_run_id") or ""
    ).strip()
    reviewed_run_id = reviewed_run_id or Path(run_directory).name
    if not review_run_id or not reviewed_run_id:
        return []
    found: list[Path] = []
    for candidate in sorted(run_review_record_directory(run_directory).glob("*.json")):
        try:
            body = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(body, Mapping):
            continue
        if str(body.get("review_run_id") or "").strip() != review_run_id:
            continue
        if str(body.get("reviewed_run_id") or "").strip() != reviewed_run_id:
            continue
        if rubric is not None and _review_record_rubric(body) != rubric:
            continue
        found.append(candidate)
    return found


class FiledRunReviews(list[Path]):
    """List-compatible filing receipt with the refused deliveries beside it."""

    def __init__(self, filed: list[Path], refused: list[dict[str, str]]) -> None:
        super().__init__(filed)
        self.refused = refused


def file_delivered_run_reviews(
    record: Mapping[str, Any], *, run_directory: str | Path
) -> FiledRunReviews:
    """File a review's delivered records into the store, return their paths.

    The supervisor calls this when its worker exits, and ``crew complete``
    calls it again for a run whose supervisor did not get that far, so a record
    delivered into a run directory reaches the store on either path. The
    store's own writer decides what a review is and where it goes, so a record
    it refuses is left unfiled: a reader that finds nothing in the store reads
    the review as undelivered, which is what a half-written record is, and
    forcing it in would file a review every consumer reads as absent.
    """
    report = file_delivered_run_review_report(record, run_directory=run_directory)
    return FiledRunReviews(report["filed"], report["refused"])


def file_delivered_run_review_report(
    record: Mapping[str, Any], *, run_directory: str | Path
) -> dict[str, Any]:
    """Return filed paths and each delivered record the store refused."""
    filed: list[Path] = []
    refused: list[dict[str, str]] = []
    for source in delivered_run_review_paths(record, run_directory):
        try:
            body = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            refused.append({"record": str(source), "reason": f"unreadable JSON: {exc}"})
            continue
        if not isinstance(body, dict):
            refused.append({"record": str(source), "reason": "record is not an object"})
            continue
        from reckon.crew import runs

        own = runs.run_dir(str(record.get("run_id") or ""))
        if (
            record.get("run_id")
            and source.is_relative_to(own)
            and (
                body.get("review_run_id") != record.get("run_id")
                or body.get("reviewed_run_id") != Path(run_directory).name
                or body.get("project") != record.get("project")
            )
        ):
            refused.append(
                {
                    "record": str(source),
                    "reason": "record names a different review or subject",
                }
            )
            continue
        brief_refusal = review_brief_head_refusal(body, review_run=record)
        if brief_refusal:
            refused.append({"record": str(source), "reason": brief_refusal})
            continue
        try:
            from reckon.crew.stage_receipts import review_file_instant

            with review_file_instant(source):
                filed.append(store_review(body))
        except (ValueError, OSError) as exc:
            refused.append({"record": str(source), "reason": str(exc)})
            continue
    return {"filed": filed, "refused": refused}


def _repaired_review_bytes(original: bytes, updates: Mapping[str, Any]) -> bytes:
    """Replace top-level repair fields while preserving every other JSON byte."""
    source = original.decode("utf-8")
    decoder = json.JSONDecoder()

    def skip_space(position: int) -> int:
        while position < len(source) and source[position].isspace():
            position += 1
        return position

    position = skip_space(0)
    if source[position : position + 1] != "{":
        raise ValueError("review record is not an object")
    position += 1
    fields: dict[str, tuple[int, int]] = {}
    while True:
        position = skip_space(position)
        if source[position : position + 1] == "}":
            closing = position
            break
        key, position = decoder.raw_decode(source, position)
        if not isinstance(key, str):
            raise TypeError("review record has a non-string key")
        position = skip_space(position)
        if source[position : position + 1] != ":":
            raise ValueError("review record has no separator after a key")
        position = skip_space(position + 1)
        start = position
        _, position = decoder.raw_decode(source, position)
        fields[key] = (start, position)
        position = skip_space(position)
        if source[position : position + 1] == ",":
            position += 1
            continue
        if source[position : position + 1] != "}":
            raise ValueError("review record has no separator after a value")
    edits = [
        (start, end, json.dumps(value, ensure_ascii=False))
        for key, value in updates.items()
        if key in fields
        for start, end in (fields[key],)
    ]
    added = [
        f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in updates.items()
        if key not in fields
    ]
    if added:
        edits.append((closing, closing, ("," if fields else "") + ", ".join(added)))
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    return source.encode("utf-8")


def committed_run_review_directory(
    project: str, reviewed_run_id: str, *, root: str | Path | None = None
) -> Path | None:
    """The run's directory in the project's committed reviews tree, if mounted.

    A promoted run's review record lives here, beside the ledger rather than in
    the host staging store, so a repair that only knows the staging directory
    cannot reach the record a promotion landed. The directory is named for the
    reviewed run and holds files named for the review runs that produced them.
    """
    committed_root = committed_review_root(project, root=root)
    if committed_root is None:
        return None
    return Path(committed_root) / COMMITTED_RUN_DIRNAME / reviewed_run_id


def committed_record_project(
    record_path: str | Path, reviewed_run_id: str
) -> str | None:
    """The project a committed run-review path names, or ``None``.

    A record under ``<checkout>/docs/state/<project>/reviews/run/<run>/`` names
    its own project in its path, so a repair of a committed record resolves the
    project without a live pointer or a ledger row for the reviewed run — the
    two sources that are absent exactly when the run was promoted from another
    checkout and its live pointer has since been cleared.
    """
    parts = Path(record_path).expanduser().resolve().parts
    if len(parts) < 6:
        return None
    if parts[-2] != reviewed_run_id:
        return None
    if parts[-3] != COMMITTED_RUN_DIRNAME or parts[-4] != COMMITTED_REVIEWS_DIRNAME:
        return None
    if parts[-6] != "state" or not parts[-5]:
        return None
    return parts[-5]


def repair_run_review(
    run_id: str,
    record_path: str | Path,
    change: str,
    reason: str,
    *,
    project: str | None = None,
    session: str = "",
) -> dict[str, str]:
    """Repair a delivered review's status, subject ids, mistyped run id or control check.

    A control check may be amended when the record stated a control in a form
    the promotion gate cannot read — a statistical control whose outcome the
    reviewer recorded as a test result rather than as a reddening, say. The
    amendment keeps the text it replaced beside the text it wrote, the session
    that made the change and the reason, so a later reader sees what the record
    said before the coordinator's hand touched it. The promotion check reads the
    amended ``control_check`` like any other.

    ``run_id`` names the reviewed run, or the review run that wrote the record.
    A review delivers into the reviewed run's review-records directory, so a
    coordinator repairing a mistyped id holds the review run's id and the
    record's own path: the location check accepts the directory of either run,
    whichever id the caller names, and the record's own fields settle which run
    it is about.

    The record may sit at either location a run review is stored in: the host
    review-records directory a live reviewer delivers into, or the project's
    committed tree once a promotion has landed the record there. The committed
    directory accepts a file named for the review run, which is how the
    committed store keys it, rather than requiring the reviewed run's id the
    staging directory keys on. A path under neither is still refused.

    A committed record names its project in its own path, so the project is
    taken from there when the caller resolved none — a promoted run whose live
    pointer and ledger row are both gone is still repairable from the record
    alone.

    ``review_run_id`` may be rewritten only to an id that extends the stored
    value: a record that dropped a suffix from its own id names a review that
    never ran under the shortened name, and nothing else distinguishes that
    typo from a record that names a different review entirely, so any other
    replacement is refused.

    A committed record is a tracked file, so its rewrite is committed here as
    the other committed record writes are: an uncommitted write is visible only
    to the checkout that made it. The as-delivered copy is kept beside it under
    a name outside the ``*.json`` glob the committed reader selects from, so the
    preservation copy can never be read as the record.
    """
    from reckon.crew import runs

    source = Path(record_path).expanduser().resolve()

    def _stages(run: str) -> bool:
        return (
            bool(run)
            and source.parent
            == run_review_record_directory(runs.run_dir(run)).resolve()
        )

    try:
        original = source.read_bytes()
    except OSError:
        # Containment follows from the path and the run the caller named, so a
        # record outside the named run's directory is refused for that reason
        # instead of for a read that never had to happen: a mistyped path and a
        # path that is simply not there otherwise surfaces the OS's error
        # rather than the rule the repair applies.
        if not _stages(run_id):
            raise ValueError(
                "record is outside the reviewed run's review-records directory"
            ) from None
        raise
    body = json.loads(original)
    if not isinstance(body, dict):
        raise TypeError("review record is not an object")
    reviewed_run_id = str(body.get("reviewed_run_id") or "").strip()
    stored_review_run_id = str(body.get("review_run_id") or "").strip()
    replacement_review_run_id = (
        change.partition("=")[2].strip() if change.startswith("review_run_id=") else ""
    )

    in_staging = any(
        _stages(name) and source.name.startswith(name)
        for name in (run_id, reviewed_run_id)
    )
    if not project and not in_staging and source.name.endswith(".json"):
        project = committed_record_project(source, run_id) or committed_record_project(
            source, reviewed_run_id
        )
    committed = committed_run_review_directory(project, run_id) if project else None
    in_committed = (
        committed is not None
        and source.parent == committed.resolve()
        and source.name.endswith(".json")
    )
    if not (in_staging or in_committed):
        raise ValueError(
            "record is outside the reviewed run's review-records directory"
        )
    if reviewed_run_id and run_id not in (
        reviewed_run_id,
        stored_review_run_id,
        replacement_review_run_id,
    ):
        raise ValueError("review record names a different reviewed run")
    explanation = reason.strip()
    if not explanation:
        raise ValueError("a review repair requires a non-empty --reason")
    if change.startswith("status="):
        value = change.partition("=")[2]
        if value not in RECOGNISED_REVIEW_STATUSES:
            raise ValueError(
                "status must be one of " + ", ".join(sorted(RECOGNISED_REVIEW_STATUSES))
            )
    elif change.startswith("review_run_id="):
        value = replacement_review_run_id
        if (
            not value
            or not stored_review_run_id
            or value == stored_review_run_id
            or not value.startswith(stored_review_run_id)
        ):
            raise ValueError(
                "review_run_id may only be repaired to an id that extends the "
                "stored one"
            )
    elif change.startswith("control_check="):
        replacement_control_check = change.partition("=")[2].strip()
        if not replacement_control_check:
            raise ValueError("a control_check repair requires non-empty text")
    elif change != "subject":
        raise ValueError(
            "--set may only name status=<accepted value>, review_run_id=<longer id>, "
            "control_check=<text> or subject"
        )
    updates: dict[str, Any] = {}
    if change == "subject":
        subject_run = reviewed_run_id or run_id
        reviewed = runs.read_pointer(subject_run)
        project = str(reviewed.get("project") or "")
        if not project:
            raise ValueError("reviewed run records no project")
        reviewers = [
            pointer
            for pointer in runs.list_live(project=project)
            if str(source) in (pointer.get("node") or {}).get("write_paths", ())
        ]
        if len(reviewers) != 1:
            raise ValueError("cannot identify exactly one review run for this record")
        for key, filled in (
            ("project", project),
            ("reviewed_run_id", subject_run),
            ("review_run_id", reviewers[0]["run_id"]),
        ):
            if not body.get(key):
                body[key] = filled
                updates[key] = filled
    elif change.startswith("review_run_id="):
        body["review_run_id"] = value
        updates["review_run_id"] = value
    elif change.startswith("control_check="):
        previous = str(body.get(CONTROL_CHECK_KEY) or "")
        body[CONTROL_CHECK_KEY] = replacement_control_check
        body[CONTROL_CHECK_REPAIR_KEY] = {
            "old": previous,
            "new": replacement_control_check,
            "session": session.strip(),
            "reason": explanation,
            "at": datetime.now(UTC).isoformat(),
        }
        updates[CONTROL_CHECK_KEY] = replacement_control_check
        updates[CONTROL_CHECK_REPAIR_KEY] = body[CONTROL_CHECK_REPAIR_KEY]
    else:
        body["status"] = value
        updates["status"] = value
    body["repair_reason"] = explanation
    updates["repair_reason"] = explanation
    refusals = review_record_refusals(body)
    if refusals:
        raise ValueError("repaired review remains unfileable: " + "; ".join(refusals))
    revision_refusal = unresolved_reviewed_revision(body)
    if revision_refusal:
        raise ValueError(revision_refusal)
    rewritten = _repaired_review_bytes(original, updates)
    if json.loads(rewritten) != body:
        raise ValueError("review repair changed fields outside the permitted set")
    if in_committed:
        preserved = source.with_name(source.name + ".asdelivered")
    else:
        preserved = source.with_name(source.stem + ".asdelivered.json")
    if not preserved.exists():
        preserved.write_bytes(original)
    filed = store_review(body)
    from reckon.crew import review_records

    review_records.record_written(source, body, serialized=rewritten)
    if in_committed and project:
        from reckon.crew.review_records import commit_record_write

        commit_record_write(project, [source, preserved])
    return {
        "record": str(source),
        "as_delivered": str(preserved),
        "filed": str(filed),
        "reason": explanation,
    }


def run_record_times(
    project: str,
    run_id: str,
    *,
    root: str | Path | None = None,
) -> tuple[str, str]:
    """Return the ``(dispatched_at, completed_at)`` a run's own record carries.

    The run's own record — its committed per-run file beside the ledger — is
    what carries both stamps, so a committed review's times are the run's own
    rather than the moment the review file was stored. A run not yet promoted
    has no committed per-run file, so the live pointer stands in and supplies
    both stamps it carries: its ``created_at`` dispatch stamp and its
    ``completed_at`` completion stamp.

    A record whose times resolve from no source is committed as ``unknown``:
    with neither a committed file nor a live pointer, or with a source that
    carries no stamp, both entries are empty strings rather than the store's
    own clock, because a defaulted time is a time nobody recorded.
    """
    if not run_id:
        return "", ""
    from reckon import ledger

    try:
        path = ledger.run_path(project, run_id, root)
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ledger.LedgerError):
        record = None
    if not isinstance(record, Mapping):
        pointer = _reviewed_run_pointer(run_id)
        if pointer is None:
            return "", ""
        return (
            str(pointer.get("created_at") or ""),
            str(pointer.get("completed_at") or ""),
        )
    return (
        str(record.get("dispatched_at") or ""),
        str(record.get("completed_at") or ""),
    )


def run_id_dispatch_time(run_id: str) -> str:
    """Return the ISO-8601 dispatch instant a run id encodes, or ``""``.

    A run id is ``r-<YYYYmmdd>T<HHMMSS><ffffff>-<node>``, so the instant it
    carries is the moment the run was minted — its dispatch. A completion is
    never encoded, so a caller that resolves a dispatch from here has no
    completion to take. An id matching no such grammar yields the empty string
    rather than a guessed instant.
    """
    match = _RUN_ID_STAMP.match(str(run_id or "").strip())
    if match is None:
        return ""
    date, clock, micros = match.groups()
    try:
        moment = datetime(
            int(date[:4]),
            int(date[4:6]),
            int(date[6:8]),
            int(clock[:2]),
            int(clock[2:4]),
            int(clock[4:6]),
            int(micros),
            tzinfo=UTC,
        )
    except ValueError:
        return ""
    return moment.isoformat()


def _plan_review_crew_run_id(project: str, plan_slug: str, review_run_id: str) -> str:
    """Return the crew run a plan review's report directory names, or ``""``.

    A plan review's review run id is the composed id its report directory is
    named for (``r-<stamp>-`` followed by ``recovery.PLAN_REVIEW_NODE_PREFIX``
    and the plan slug), which is not a crew run and
    has no run record of its own. The crew run that actually ran the review
    carries a different id, recorded in the directory's ``dispatch.json``
    sidecar, so resolving that sidecar is what lets a plan review's committed
    times come from the run that produced it. A directory or sidecar that is
    absent, or one naming no run, yields no id.
    """
    if not (project and plan_slug and review_run_id):
        return ""
    from reckon.crew.plan_review import review_report_directory

    try:
        directory = review_report_directory(project, plan_slug, review_run_id)
        sidecar = json.loads(
            (directory / REVIEW_DISPATCH_FILE_NAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return ""
    if not isinstance(sidecar, Mapping):
        return ""
    return str(sidecar.get("run_id") or "").strip()


def resolve_record_times(
    project: str,
    record: Mapping[str, Any],
    *,
    root: str | Path | None = None,
) -> tuple[str, str, str]:
    """Return ``(dispatched_at, completed_at, times_source)`` for a record.

    The store clock is never substituted for a stamp. The sources are tried in
    order, and the first that supplies a **dispatch** time fixes the returned
    ``times_source`` while every source still contributes a completion it
    carries:

    1. the run records — the review run's own record or live pointer, the crew
       run a plan review's report directory names, and the reviewed run's
       record, each through :func:`run_record_times`;
    2. the record's own ``dispatched_at``/``completed_at`` stamps;
    3. the dispatch instant the review run id encodes.

    ``times_source`` is ``"run-record"``, ``"record"`` or ``"run-id"``, or
    ``"unknown"`` when no dispatch time resolves. A dispatch resolved only from
    the run id leaves ``completed_at`` empty only when no earlier source carried
    a completion, because a run id itself encodes none and the clock is never
    substituted for one. A record whose times resolve from no source is
    committed with both stamps empty and ``"unknown"`` under ``times_source``,
    marking the absence rather than refusing the record or giving it a time
    nobody recorded.
    """
    review_run_id = str(record.get("review_run_id") or "").strip()
    reviewed_run_id = str(record.get("reviewed_run_id") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()

    dispatched = ""
    completed = ""

    def absorb(pair: tuple[str, str]) -> None:
        nonlocal dispatched, completed
        dispatched = dispatched or pair[0]
        completed = completed or pair[1]

    absorb(run_record_times(project, review_run_id, root=root))
    if plan_slug:
        crew_run_id = _plan_review_crew_run_id(project, plan_slug, review_run_id)
        if crew_run_id:
            absorb(run_record_times(project, crew_run_id, root=root))
    if reviewed_run_id:
        absorb(run_record_times(project, reviewed_run_id, root=root))
    own_dispatched = str(record.get(DISPATCH_TIME_KEY) or "").strip()
    own_completed = str(record.get(COMPLETION_TIME_KEY) or "").strip()
    # The dispatch time fixes the source, but the completion is kept from
    # whichever source supplied one: a run record can name a completion while
    # its dispatch falls through to the record's own stamp or to the instant the
    # run id encodes, and that earlier completion must survive the fall-through.
    if dispatched:
        return dispatched, completed or own_completed, RUN_RECORD_TIMES_SOURCE

    if own_dispatched:
        return own_dispatched, completed or own_completed, RECORD_TIMES_SOURCE

    encoded = run_id_dispatch_time(review_run_id)
    if encoded:
        return encoded, completed or own_completed, RUN_ID_TIMES_SOURCE

    # No source resolved a dispatch time — no record supplies one, no carried
    # stamp resolves and the run id encodes no instant — so the record is
    # committed with both stamps empty and the absence marked under
    # ``times_source``. The store clock is never substituted for a stamp nobody
    # recorded, whatever other records exist for the review run.
    return "", "", UNKNOWN_TIMES_SOURCE


def read_review(
    project: str,
    reviewed_run_id: str,
    *,
    base_dir: str | Path | None = None,
    reviewed_head_sha: str | None = None,
    rubric: str | None = None,
) -> dict[str, Any] | None:
    """Return a stored review, optionally selecting the head it reviewed.

    A named head is matched against the record's normalised
    ``reviewed_head_sha`` rather than trusted from its filename, which keeps
    older short-sha preservation copies readable. Without a named head, the
    newest record is returned for compatibility with callers that have not yet
    learned to state the revision they need.

    A record filed under another run id is still returned when its content
    names this run, carrying :data:`MISFILED_KEY`; see :func:`stored_record`.
    The six-score total is derived even for an older record that omitted it.
    The returned record is annotated with the failures the reviewed run's own
    gate logs added, and its total is capped when those failures were not
    retired by name; see :func:`annotate_review_of_run`. The stored file is not
    rewritten — the annotation is a read-time view — so a review written by hand
    and one written through :func:`store_review` are read alike, and a reader
    that never calls this function sees the record exactly as it was stored.
    """
    _, record = stored_record(
        project,
        reviewed_run_id,
        base_dir=base_dir,
        reviewed_head_sha=reviewed_head_sha,
        rubric=rubric,
    )
    if record is None:
        return None
    record = with_figure_verdicts(record)
    record = with_normalised_findings(record)
    record = with_canonical_claims(record)
    if not _has_integer_total(record):
        record = _derive_landed_total(record)
    return annotate_review_of_run(record, reviewed_run_id)


def ledger_block(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the compact shape a promoted ledger row stores for a review.

    ``None`` means no review was stored — the run was promoted unreviewed,
    which is not a score of zero. A stored record reduces to its status,
    per-dimension scores, absent dimensions and total, dropping the verbatim
    text and findings that belong in the review store. A figure-rubric record
    is not scored on the six text dimensions, so it reduces to status
    ``"parsed"`` with empty scores and a ``None`` total: it is the one parsed
    record that carries no text scores, and a reader tells it from an unscored
    text record by its rubric. Any other record that never produced scores
    keeps a status other than ``"parsed"`` with empty scores, so it reads
    unlike an absent review and unlike a parsed review whose dimensions
    genuinely measure zero.

    A record that names the revision it read carries the canonical
    ``reviewed_base_sha``/``reviewed_head_sha`` pair onto the block, resolved
    through :func:`carried_revision_pair` so any of the store's legacy
    spellings reaches the row under the canonical names. A record naming none
    keeps the bare block: the absence is a fact about the record, and a
    defaulted pair would claim the review read a revision nobody recorded.

    The checklist item verdicts are deliberately not carried here. This block
    is what a promotion and a lane comparison read, and both are defined on
    the six dimensions alone; the item verdicts are recorded in the stored
    record instead. A ledger block that gained a second, non-comparable set of
    fields would change what those readers mean without changing their code.
    """
    if record is None:
        return None
    score_values = record.get("scores")
    scores: dict[str, int] = {}
    if isinstance(score_values, Mapping):
        scores = {
            str(dimension): int(value)
            for dimension, value in score_values.items()
            if isinstance(value, int) and not isinstance(value, bool)
        }
    total = record.get("total")
    block: dict[str, Any] = {
        "status": str(record.get("status") or "unparsed"),
        "scores": scores,
        "absent": [str(dimension) for dimension in (record.get("absent") or [])],
        "total": None if total is None else int(total),
    }
    base_carried, base_sha, head_carried, head_sha = carried_revision_pair(record)
    if base_carried:
        block[REVIEWED_BASE_KEY] = base_sha
    if head_carried:
        block[REVIEWED_HEAD_KEY] = head_sha
    # The rubric the record was judged under travels with the block: it is what
    # tells a reader whether the positive control applies, so a block that
    # dropped it would make a figure or claims record look like a text review
    # that failed to state its controls.
    rubric = _review_record_rubric(record)
    if rubric:
        block["rubric"] = rubric
    # The positive-control elements are the evidence a gated promotion rests
    # on, and the durable row is where a reader after the fact can check that
    # the review exercised the run rather than merely approving it. Only the
    # elements the record states are carried, so an absent one stays absent.
    for key, _label in POSITIVE_CONTROL_ELEMENTS:
        value = _positive_control_text(record, key)
        if value:
            block[key] = value
    # A waived count is the one added-failure reading the block carries: it is
    # not a figure, so it has no place among the scores, and the reason it rests
    # on is the whole of its evidence. The row therefore keeps both, so a reader
    # of the durable record alone learns that no count exists and why rather than
    # finding an absent count it cannot tell from an unscored review.
    if record.get("added_failure_count") == WAIVED_ADDED_FAILURE_COUNT:
        block["added_failure_count"] = WAIVED_ADDED_FAILURE_COUNT
        waiver_reason = str(record.get("added_failure_waiver") or "").strip()
        if waiver_reason:
            block["added_failure_waiver"] = waiver_reason
    return block


# ── Floors on the dimensions, and the dispositions that answer them ─────────
# A total is a sum, so a single dimension far below the others is invisible in
# it: a review whose durability is 5 of 20 promotes on the same 78 as one whose
# six dimensions are even. The floor closes that, and it lives in flight
# configuration under ``gates.dimension_floors``, keyed by dimension name, so
# the standard a stored score is read against travels with the other gate
# settings and is readable by whoever is deciding what to do next.
#
# A dimension the map does not name carries no floor. A floor of zero would
# report nothing, since every stored score is at or above zero — so reading an
# undeclared floor as zero would claim a standard the configuration never
# declared while changing no verdict. The absence of a declared floor is read
# as the absence of a standard rather than as a standard of nothing.
#
# A sub-floor dimension is a finding with its own disposition, never a lower
# total: the total remains the reviewer's arithmetic over what it parsed, and
# the dimension keeps its own recorded score. The finding stands until a
# disposition in the closed set below is recorded against that dimension on
# the same stored record, by the code path that does the deciding.

DIMENSION_FLOORS_KEY = "dimension_floors"

# Where a disposition lives on the stored record. Keyed by dimension name, so
# one review may carry a folded durability and an exempted fit at once, and
# each row's own answer is readable without re-deriving it.
DIMENSION_DISPOSITIONS_KEY = "dimension_dispositions"

# The closed set a disposition may come from. ``folded`` names the dispatched
# node the finding was folded into; ``exempted`` records the reason it is not
# being acted on. Nothing else clears a finding: an unrecognised or incomplete
# entry leaves the row standing rather than silently retiring it, so a session
# cannot report a clean close over a dimension nobody answered.
DIMENSION_DISPOSITION_KINDS: tuple[str, ...] = ("folded", "exempted")


# Where a disposition on one finding lives on the stored record, keyed by the
# finding's index within its own findings list — the same index the findings
# reader prints as ``finding``. The value is the closed set's own shape: a fold
# names the node the finding went into, an exemption records why it is not being
# acted on. It is a different key from the dimension map because a finding and a
# dimension are answered in different spaces, and an entry written under one is
# not a disposition for the other.
FINDING_DISPOSITIONS_KEY = "finding_dispositions"


def _write_record(path: Path, record: Mapping[str, Any]) -> None:
    """Write one record to ``path`` atomically through the shared writer.

    The shared writer creates the parent when needed, preserves its mode,
    and publishes the record's content hash in the staging index.
    """
    from reckon.crew import review_records

    review_records.record_written(path, record)
    from reckon.crew.stage_receipts import note_review_record

    note_review_record(record)


def compose_run_review(
    run_id: str,
    *,
    dry_run: bool = False,
    prefer_local: bool = False,
    config: Mapping[str, Any] | None = None,
    launcher: Any = None,
) -> dict[str, Any]:
    """Compose the code review of one named delivered run at its current head.

    ``crew review`` takes a plan, a code neighbourhood or a portfolio, so a
    coordinator had no command to compose the review of a single delivered run
    when the reflex would not. The run's own live record is resolved here and
    the dispatch is composed exactly as the reflex composes it, so the head
    reviewed is the head the run carries now, and the standing review the
    dispatch leaves is the one the reflex finds in flight: it composes no
    second review for that head.

    A run whose newest open review still carries a blocking finding is refused
    by the same predicate the reflex applies, naming the finding and the
    command that lifts it, so a coordinator cannot spend a round repeating a
    finding already known.
    """
    from reckon.crew.node import CrewError
    from reckon.crew.recovery_review_dispatch import dispatch_review_for_run
    from reckon.crew.runs import read_pointer

    name = str(run_id or "").strip()
    if not name:
        raise CrewError("--run requires a run id")
    try:
        pointer = read_pointer(name)
    except (CrewError, OSError, ValueError) as exc:
        raise CrewError(f"no live run {name!r} to review: {exc}") from exc
    # A coordinator naming the run asks for its review whether or not it holds
    # the run: a hold keeps the run from landing, not from being reviewed.
    return dispatch_review_for_run(
        pointer,
        config=config,
        launcher=launcher,
        prefer_local=prefer_local,
        dry_run=dry_run,
        review_held=True,
    )


# ── The review-record store family, owned by review_records ──
# The store's readers, writers and index moved to
# :mod:`reckon.crew.review_records`. They are re-exported here,
# rather than copied, so a caller that has always resolved them through this
# module keeps resolving them, and a test that patches one of these names
# patches it here. The import sits at the foot of the module for the same
# reason as the one at the foot of that module: neither may answer with a name
# the other has not defined yet, whichever is imported first.
from reckon.crew.review_records import (  # noqa: E402, F401
    _committed_record_at,
    _merge_record_answers,
    _store_index,
    collect_read_failures,
    commit_record_write,
    note_read_failure,
    reconcile_foreign_write,
    record_for_review_run,
    record_written,
    review_records_index_names,
    reviewed_run_ids,
    store_committed_review,
    store_index_changed_runs,
    store_index_document,
    store_index_run_digest,
    store_index_version,
    stored_record,
    stored_records_for_run,
)
