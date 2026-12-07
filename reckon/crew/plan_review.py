"""Record, store and query the advisory reviews of plan versions.

A plan is reviewed before it is built: every authored change to a plan earns one
rubber-duck review of the settled version, and before an implementation node is
released the plan must carry a review of its current content in which every
finding has been answered. This module owns that record — its shape, where it
lives, how it is keyed to the plan content it read, how an author answers a
finding, and how a finding declined across plans is counted.

The record is joined to plan content by a fingerprint rather than by the plan's
version integer, and the reason is measured. ``reckon._plan_html.write_state``
and the MCP store bump ``version`` on *every* write, including the impl-only edit
that must not produce a review. A review keyed to the integer would be orphaned
by the first impl bump: the version would move, the stored review would describe
a version that no longer exists, and the dispatch gate would refuse every later
build with no review able to clear it. So the fingerprint normalises out exactly
the server-managed metadata scalars — the plan's version, modified stamp,
implementation fraction, status, ROI, effort, owner, sprint, tags and archive
flag — together with the ``commits`` the landing beat records — and digests the
authored content: the sections' prose and the document
unit's decisions, gates, summary and other authored state. A plan's dependency
wiring and effort figures are ordered out beside them (:data:`PLAN_ORDERING_KEYS`)
because they say when work may run and how long it should take rather than what
a node builds, so re-ordering a plan never re-opens a review of it. Comments and
followups are normalised out beside the metadata scalars, both the authored and
the promotion's landing ones, because they record work done and next steps
rather than the design a review reads; the section declarations are normalised
out too, since a landing collapse rewrites a section's lifecycle declaration in
the same write that replaces its body with a landed card. The parser derives a little
more state from those scalars, so :data:`PLAN_DERIVED_SCALARS` removes that
too; without it, adding the named effort field to a plan that carried only the
legacy effort letter would move the fingerprint through the derived calibration
flag and orphan a review on exactly the plans that predate the named field. A
metadata-only write therefore neither triggers a review nor invalidates one,
and an authored edit changes the fingerprint so the gate demands a fresh
review.

The store reuses the crew review store root, so a plan review is queryable
across plans and projects beside the code reviews: ``reviews/<project>/
plan-<slug>.v<N>.json``, with a ``.at-`` sibling when one version is reviewed
twice. The second review of a version lands beside the first rather than over
it, because a re-review accumulates as evidence next to the review that
motivated it. A second review of a version whose bytes are unchanged still
lands beside the first. ``reviewed_blob_sha`` is the git blob sha of the reviewed
bytes: content-addressing is what lets a review taken against an uncommitted
MCP write join the committed plan later, since identical bytes hash identically
in a worktree, the main checkout and a commit.

A finding's answer is an act or a decline with a one-line reason each. The
decline's reason is the record, not decoration: a repeated decline of one
finding type across three or more distinct plans means either the rubric is
wrong or a practice is, and either way the lead rules on it — so a reasonless
decline is refused rather than stored, and :func:`declined_recurrence` counts
distinct plans per finding type so that recurrence can reach the lead.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reckon import _plan_html, file_memo
from reckon._plan_html import DOCUMENT_UNIT, landed_section_ids
from reckon._store import write_json_atomically
from reckon.crew import domain_rules as _domain_rules
from reckon.crew import review as _review_store
from reckon.crew import review_need, runs
from reckon.served_code import neighbourhood

# Reviewer-text parsing is owned by reckon.crew.review, so the code-review and
# plan-report grammars share one line reader rather than each defining their
# own. This module keeps only the store-side logic; the parser is re-exported
# under the name its callers already use.
parse_review_report = _review_store.parse_plan_review_report

# ── The fingerprint exclusion set ───────────────────────────────────────────
# These are the bookkeeping scalars: written by the store, the web surface or
# the landing beat, never authored as plan content. A change to any of them
# neither requires a review nor invalidates one, so they are normalised out of
# the digest. ``commits`` belongs here although the landing beat writes it rather
# than the store: it records which commits landed the plan, which is provenance
# rather than the design a review reads, and the beat sets it on every landing.
# Left in, each landing would move the ``_document`` digest and make the next
# dispatch refuse with ``plan-review-missing``. Every other key of the parsed
# plan is authored content and stays in.
PLAN_METADATA_SCALARS: tuple[str, ...] = (
    "version",
    "modified",
    "impl",
    "status",
    "roi",
    "effort_hours",
    "owner",
    "sprint",
    "tags",
    "archived",
    "commits",
)

# ── The derived-field exclusions ────────────────────────────────────────────
# Excluding a metadata scalar is not sufficient: the parser derives further
# state from those scalars, and a derived key left in the digest re-introduces
# the very write that must not invalidate a review. Measured by sweeping every
# plan under docs/plans and every evidence doc and editing each scalar in
# PLAN_METADATA_SCALARS in turn: exactly these keys move, and nothing else does.

#   effort_calibrated     - set from whether the plan parses an explicit
#                           ``plan-effort-hours`` meta or falls back to a legacy
#                           effort letter. It states how the effort field was
#                           supplied, not authored content, so it moves
#                           whenever ``effort_hours`` is written.
#   compatibility_warnings - the parser's diagnostics channel, whose text
#                           quotes the values it read ("legacy letter 'M' maps
#                           to 8.0 worker-hours", "wall-clock ... exceeds ...
#                           worker-hours"). It is commentary on the metadata
#                           rather than plan content; a warning about authored
#                           content sits beside the key it concerns, which the
#                           digest carries on its own.
#   impl_source           - "computed", "declarations" or "authored", set from
#                           whether the parser derived ``impl`` from the section
#                           records, derived it by count from the section
#                           declarations while the records are partial, or read
#                           it from the ``plan-impl`` meta. It states how the
#                           implementation fraction was supplied, not authored
#                           content, and every plan's first landing beat sets an
#                           impl on a plan that carried none while a later write
#                           may move it between the three — any of which would
#                           move the digest without an authored change.
PLAN_DERIVED_SCALARS: tuple[str, ...] = (
    "effort_calibrated",
    "compatibility_warnings",
    "impl_source",
)

# ── The ordering and bookkeeping exclusions ─────────────────────────────────
# A plan's dependency wiring says when its work may run and its effort figures
# say how long that work is expected to take. Neither is the contract a node
# builds against, so neither may earn a review: left in the document unit's
# digest, a coordinator re-ordering a queue re-opens a review of text nobody
# edited, and the plan holds its own build while a writer re-reads the
# decisions and gates it already reviewed.
#
#   depends_on, blocks, after, informs - the plan-level dependency lists, each
#                           a ``<meta name="plan-*">`` the roadmap resolves. A
#                           queue edit rewrites them and nothing a node reads
#                           changes.
#   section_depends_on    - the ``plan-section-depends-on`` mapping, read from
#                           the head meta by ``reckon._schema.section_depends_on``
#                           rather than by the state parser, so it reaches this
#                           digest only when a caller hands in an
#                           already-parsed state that carries it (a roadmap row
#                           does).
#   effort                - the legacy plan-level effort letter,
#                           ``effort_hours`` already being normalised out; the
#                           letter is the same figure stated another way.
#   wall_clock_hours      - the wall-clock estimate beside the worker-hour one.
#
# ``effort_calibrated`` and ``compatibility_warnings`` are excluded beside them
# already, both derived from the effort figure that moved.
PLAN_ORDERING_KEYS: tuple[str, ...] = (
    "depends_on",
    "blocks",
    "after",
    "informs",
    "section_depends_on",
    "effort",
    "wall_clock_hours",
)

# A section record's own bookkeeping: the lifecycle declaration (handled with
# the declarations map below), its effort estimate, and the dispatch attempt
# count the read API derives from runs. All three move on a queue edit, a
# landing or a dispatch rather than on an authored word, so a section is
# digested by its identity, its capability and its links instead.
_SECTION_BOOKKEEPING_FIELDS: tuple[str, ...] = (
    "status",
    "effort_hours",
    "attempts",
)

# Content and design reviews share their rubric vocabulary with the report
# parser in reckon.crew.review, which owns the names and item sets.

# ── The two review moments ─────────────────────────────────────────────────
# A content review is the rubber-duck read an author composes once a writing
# session ends; a design review is the prior-art and depth read a plan carries
# before its first implementation node. Spelled as the ``review`` verb
# takes them.
CONTENT_RUBRIC = "content"
DESIGN_RUBRIC = "design"

# Dispatching a review needs the coordinator session its completion is
# delivered to, which no composing surface knows, so a composed command names
# this placeholder for the reader to fill in rather than leaving the flag out.
SESSION_PLACEHOLDER = "<session>"

# A stored record spells the design rubric as the verb's flag or as the item-set
# name the report parser resolves the flag to, one of review.PLAN_REVIEW_RUBRICS.
_DESIGN_RUBRIC_NAMES = (DESIGN_RUBRIC, "plan_design_review")


def review_invocation(
    project: str,
    plan_slug: str,
    *,
    rubric: str = CONTENT_RUBRIC,
    session: str = "",
) -> str:
    """The command that composes a review of a plan, as every surface prints it.

    One composer, so a write's ``review_owed`` note, the stale-review hint and
    the dispatch gate's refusals hand their reader the same command, and one the
    verb accepts once the session is filled in. It names no lane: a review that
    names none takes the review lanes ``review_excluded_backends`` leaves, which
    keeps it off metered lanes, and holds when the local lane is saturated.
    """
    named = shlex.quote(session) if session else SESSION_PLACEHOLDER
    return (
        f"reckon crew review --project {shlex.quote(project)} "
        f"--plan {shlex.quote(plan_slug)} --rubric {rubric} --session {named}"
    )


def answer_invocation(project: str, plan_slug: str, finding_id: str) -> str:
    """The command that answers one finding, acted on, declined, or carried."""
    return (
        f"reckon crew review --project {shlex.quote(project)} "
        f"--plan {shlex.quote(plan_slug)} --answer {shlex.quote(finding_id)} "
        f"--acted (or --declined '<reason>' or --carried)"
    )


# ── The promotion-comment exclusion ─────────────────────────────────────────
# A promotion appends one comment per promoted run to the section the run
# landed against, under an id derived from the run id and beginning with this
# prefix. The comment is the plan's own record that work landed, written by
# machinery rather than authored, so it is normalised out of the digest beside
# the metadata scalars: without that, every promotion moves a reviewed plan's
# fingerprint and buys the plan another review of content nobody changed.
RUN_COMMENT_PREFIX = "c-run-"


def _is_run_comment(comment_id: Any) -> bool:
    """Recognise the run-derived identity promotion uses for landing comments."""
    return str(comment_id or "")[: len(RUN_COMMENT_PREFIX)] == RUN_COMMENT_PREFIX


# The states the surface renders beside the version a review read. ``ready`` is
# what a freshly stored review carries; ``acted`` and ``declined`` are reached
# once every finding is answered; ``pending`` is the surface's state for a
# version with no stored review yet.
# ``incomplete`` is what a delivered report carries when it leaves out an item
# its own brief listed: the review answered fewer checks than it was asked for,
# so it is not the review the plan owed and it covers nothing until a complete
# one is composed. It is set at delivery against the rubric that review was
# asked for, and it stays off every record stored before the mark existed, so
# an older review that merely lists an absent item keeps the coverage it had.
PLAN_REVIEW_STATUSES: tuple[str, ...] = (
    "pending",
    "ready",
    "acted",
    "declined",
    "incomplete",
)
DEFAULT_STATUS = "ready"
INCOMPLETE_STATUS = "incomplete"

# An author answers each finding by acting on it or by declining it. Either
# answer closes the finding for the dispatch gate; a decline must carry a reason.
RESPONSE_ACTIONS: tuple[str, ...] = ("acted", "declined")

# A third answer beside acted and declined: the finding is carried into the
# section it is about rather than acted on in the plan, and a later dispatch of
# that section appends its text to the node's done-when. A carried finding is
# answered for the gate like the other two, so answering it in the plan never
# reopens the review gate and the section cannot loop.
CARRIED_ACTION = "carried"

# The answer a finding gets when the review that raised it said the finding
# would not change the plan. It closes the finding for the dispatch gate like
# the author's own answers, so the review a plan owes stops waiting on a
# decision nobody has to make, and the coordinator is woken only for the
# findings that would. It is deliberately not one of :data:`RESPONSE_ACTIONS`:
# those are the author's judgement, and a decline recorded here would be
# counted by :func:`declined_recurrence` as an author ruling on the rubric.
NOTED_ACTION = "noted"
ANSWER_ACTIONS: tuple[str, ...] = (*RESPONSE_ACTIONS, CARRIED_ACTION, NOTED_ACTION)

# What the commit an ``acted`` answer cites is evidence of. An answer given after
# its edit landed cites that edit; an answer given before it landed can only cite
# the plan's newest commit at that moment, which is not evidence of the fix and is
# recorded as such rather than presented as the edit's commit.
EDIT_COMMIT = "edit"
PLAN_COMMIT_AT_ANSWER = "plan commit at answer time"

# The append-only list of every answer a record has received. The ``responses``
# map keeps only the latest answer per finding, so a finding answered twice
# keeps only the second there; this list is where the first survives, as the
# event it was. The record body itself is never rewritten.
RESPONSE_EVENTS_KEY = "response_events"

# The append-only list of accepted edits: a coordinator's record that the plan's
# edits since this review answer the findings it raised, so the units those
# edits changed stay covered until a later edit changes them again. Each entry
# carries the session that accepted them and its reason, and the digest of
# every unit it covers at acceptance, which is what a later edit moves.
ACCEPTED_EDITS_KEY = "accepted_edits"

# A finding type declined across this many distinct plans surfaces to the lead.
RECURRENCE_THRESHOLD = 3


def _as_state(plan: Mapping[str, Any] | str | Path) -> Mapping[str, Any]:
    """Coerce the accepted plan inputs to parsed plan state.

    A mapping is taken as already-parsed state; a path is read and parsed as its
    document, so a path and that document's text give one fingerprint rather than
    two.
    """
    if isinstance(plan, Mapping):
        return plan
    if isinstance(plan, Path):
        return _plan_html.read_state(plan.read_text(encoding="utf-8", errors="replace"))
    if isinstance(plan, str):
        return _plan_html.read_state(plan)
    raise TypeError(
        f"plan_fingerprint expects a mapping, path or html, got {type(plan)!r}"
    )


def _as_document(plan: Mapping[str, Any] | str | Path) -> str | None:
    """Return the plan's document text, or ``None`` for an already-parsed mapping."""
    if isinstance(plan, Path):
        return plan.read_text(encoding="utf-8", errors="replace")
    if isinstance(plan, str):
        return plan
    if isinstance(plan, Mapping):
        return None
    raise TypeError(
        f"plan_fingerprint expects a mapping, path or html, got {type(plan)!r}"
    )


def _without_comments_and_followups(state: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return parsed state with authored comments and followups removed.

    The document unit digests the design a worker builds from. Comments and
    followups record work done and next steps — the landing comments and
    followups a coordinator writes as it works — not that design, so folding
    them in re-arms a review of the whole plan on every landing beat. Both keys
    are dropped entirely, so a promotion's run comments fall out with the
    authored ones. Decisions and dependencies stay: a resolved decision or a
    new dependency changes what is built, so it belongs to the reviewed content.

    A state without either key is returned with what it carries; the
    normalisation drops whole keys and never reaches inside a value it cannot
    classify.
    """
    return {
        key: value
        for key, value in state.items()
        if key not in ("comments", "followups")
    }


def _without_section_bookkeeping(
    state: Mapping[str, Any],
    *,
    fields: Iterable[str] = _SECTION_BOOKKEEPING_FIELDS,
) -> Mapping[str, Any]:
    """Return parsed state with each section's bookkeeping removed.

    A section carries a declaration (``deferred``, ``implementable``, ``done``)
    that a landing work-beat both reads and writes: it sets the declaration to
    ``done`` in the same write that replaces the section's authored body with
    its landed card. That declaration is
    per-section lifecycle state, the analogue of the plan-level ``status`` scalar
    already normalised out, and it is not part of the design a review reads. Left
    in, it moves the fingerprint on a landing collapse even after the card is
    excluded, so it is dropped — from the ``section_declarations`` map and from
    each ``sections`` record's own bookkeeping fields
    (:data:`_SECTION_BOOKKEEPING_FIELDS`: its status, its effort estimate and
    its dispatch attempt count) — and the section is digested by its identity
    and its structural record instead. The per-section effort and attempt count
    move on a queue edit and on a dispatch rather than on an authored word, so
    left in they would earn a review for a figure the plan was merely being
    re-ordered by.

    ``fields`` names the section record keys dropped. The default is the present
    definition's bookkeeping set; a document digested under the earlier
    definition, which dropped the lifecycle ``status`` alone, is normalised by
    passing that one field, so both definitions run through this one body.

    A state whose keys are the wrong shape is returned with only what can be
    recognised removed: the normalisation never hides content it cannot classify.
    """
    dropped = frozenset(fields)
    cleaned = {
        key: value for key, value in state.items() if key != "section_declarations"
    }
    sections = cleaned.get("sections")
    if isinstance(sections, list):
        cleaned["sections"] = [
            {k: v for k, v in record.items() if k not in dropped}
            if isinstance(record, Mapping)
            else record
            for record in sections
        ]
    return cleaned


def _digest(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# The section records dropped by the earlier digest definition: it normalised
# out the per-section lifecycle status alone, before the effort estimate and the
# dispatch attempt count joined it. A review stored under that definition was
# keyed to its digest, and comparing it against the present digest alone would
# orphan a review of bytes nobody has edited, so coverage accepts both.
_PREVIOUS_SECTION_FIELDS: tuple[str, ...] = ("status",)


def _digest_state(plan, *, keep_declarations=False, previous_definition=False):
    excluded = frozenset(PLAN_METADATA_SCALARS) | frozenset(PLAN_DERIVED_SCALARS)
    if not previous_definition:
        excluded |= frozenset(PLAN_ORDERING_KEYS)
    state = {
        str(key): value
        for key, value in _without_comments_and_followups(_as_state(plan)).items()
        if key not in excluded
    }
    if keep_declarations:
        return state
    if previous_definition:
        return _without_section_bookkeeping(state, fields=_PREVIOUS_SECTION_FIELDS)
    return _without_section_bookkeeping(state)


def _prose_texts(plan: Mapping[str, Any] | str | Path) -> dict[str, str]:
    """Return each authored unit's prose, whitespace-normalised, in one read.

    This is the one reader the unit digests and the change measure share: a
    section's prose or the remaining document prose, taken through the one
    section-prose reader, so the measure extracts no text of its own and both
    texts it compares come from here. A parsed-state input carries no document
    text, so it yields no prose rather than an invented one.
    """
    document = _as_document(plan)
    buckets: dict[str, list[str]] = {DOCUMENT_UNIT: []}
    if document is not None:
        for identity, prose in _plan_html.section_prose(document):
            buckets.setdefault(identity, []).append(prose)
    return {
        identity: " ".join(" ".join(parts).split())
        for identity, parts in buckets.items()
    }


def _section_digests(
    plan: Mapping[str, Any] | str | Path, *, previous_definition: bool = False
) -> dict[str, str]:
    """Digest authored sections and the remaining document independently.

    ``previous_definition`` digests the document unit the way it was digested
    before the ordering keys left it, which coverage accepts beside the present
    digest so a stored review without a snapshot is not orphaned by that change.
    Section digests are prose alone and read the same either way.
    """
    payloads = {
        identity: {"prose": prose} for identity, prose in _prose_texts(plan).items()
    }
    payloads[DOCUMENT_UNIT]["state"] = _digest_state(
        plan, previous_definition=previous_definition
    )
    return {identity: _digest(payload) for identity, payload in payloads.items()}


def _unit_digest_forms(
    plan: Mapping[str, Any] | str | Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """The per-unit digests under the present and the previous definition."""
    return _section_digests(plan), _section_digests(plan, previous_definition=True)


def plan_fingerprint(plan: Mapping[str, Any] | str | Path) -> str:
    """Return the identity of the sorted authored-unit digest mapping.

    Section digests let a review continue covering outstanding authored work
    after another section lands. Metadata and lifecycle declarations are
    normalised out, and so are comments and followups — the authored ones and
    the landing ones a promotion writes alike. Decisions, gates, the summary
    and the other remaining authored state belong to the document unit; a
    plan's dependency wiring and effort figures do not, so a queue edit earns
    no review.
    """
    return _digest(_section_digests(plan))


# The store's plan-file grammar: a plan review is stored at
# ``plan-<slug>.v<N>.json`` (with a ``.at-<blob8>`` sibling when one version is
# reviewed twice). The walk that enumerates the store and any count that
# cross-checks it must name the same pattern, so it is spelled here once and
# read by the reader and its callers rather than restated as a literal.
PLAN_REVIEW_FILE_GLOB = "plan-*.v*.json"


def _review_run_tail(review_run_id: str) -> str:
    """Return the filesystem-safe token that distinguishes one review run.

    A run id is ``r-<mint-stamp>-<node>``; two review runs of one plan share a
    node slug, so the mint stamp near the front of the id — not its trailing
    slug — is what separates them. The token is the sanitised id bounded in
    length, which keeps it path-safe and bounds the staging name it extends. A
    run id sanitising to nothing still yields a token rather than a dangling
    separator, so a caller that reaches here names its record a file.
    """
    sanitised = re.sub(r"[^A-Za-z0-9._-]+", "-", str(review_run_id or "")).strip("-.")
    return sanitised[:40] or "unknown"


def plan_review_path(
    project: str,
    plan_slug: str,
    plan_version: int,
    base_dir: str | Path | None = None,
    *,
    reviewed_blob_sha: str | None = None,
    committed_root: str | Path | None = None,
    review_run_id: str | None = None,
) -> Path:
    """Return the durable path of a plan review, keyed by version and blob.

    ``reviews/<project>/plan-<slug>.v<N>.json`` is the primary path. A named
    ``reviewed_blob_sha`` selects the ``.at-<blob8>`` sibling the second review
    of one version lands on, so a re-review never overwrites its predecessor. A
    ``review_run_id`` named beside the blob extends that sibling with the run's
    own token — ``.at-<blob8>-<review-run-tail>`` — the name a review takes when
    the plain path or the blob sibling already holds a record from a different
    review run, so two runs of one version with identical bytes never share a
    file. Either sibling stays inside the ``.at-*.json`` family the version-keyed
    readers glob. An invalid blob naming is refused rather than silently
    normalised into a path.

    ``committed_root`` selects the committed tree instead:
    ``<committed_root>/plan/<plan-slug>/<review-id>.json``, the plan directory
    named for the reviewed plan and the file named for the review run that
    produced it (``review_run_id``). The committed file is keyed by the review
    run rather than by version or blob — a re-review is a new review run and the
    record it carries names the version it read. A committed path carrying no
    review run id is refused rather than given a name it was never told.
    """
    if committed_root is not None:
        name = str(review_run_id or "").strip()
        if not name:
            raise ValueError(
                "a committed plan review path needs the review run id that names it"
            )
        return (
            Path(committed_root)
            / _review_store.COMMITTED_PLAN_DIRNAME
            / plan_slug
            / f"{name}.json"
        )
    suffix = (
        ""
        if reviewed_blob_sha is None
        else _review_store._blob_suffix(str(reviewed_blob_sha), length=8)
    )
    run_name = str(review_run_id or "").strip()
    if suffix and run_name:
        suffix = f"{suffix}-{_review_run_tail(run_name)}"
    version = int(plan_version)
    return (
        _review_store.review_store_root(base_dir)
        / project
        / f"plan-{plan_slug}.v{version}{suffix}.json"
    )


def _record_blob8(record: Any) -> str | None:
    """Return the first eight hex characters of a record's reviewed blob sha."""
    if not isinstance(record, Mapping):
        return None
    blob = str(record.get("reviewed_blob_sha") or "").strip()
    return blob.lower()[:8] or None


def _record_run_id(record: Any) -> str:
    """Return the review run id a record names, or ``""`` when it names none."""
    if not isinstance(record, Mapping):
        return ""
    return str(record.get("review_run_id") or "").strip()


def _stored_record(path: Path) -> Mapping[str, Any] | None:
    """Return the mapping a stored file holds, or ``None`` when unreadable."""
    if not path.is_file():
        return None
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return stored if isinstance(stored, Mapping) else None


def _stored_blob8(path: Path) -> str | None:
    """Return the blob8 a stored file holds, or ``None`` if it is unreadable."""
    stored = _stored_record(path)
    return None if stored is None else _record_blob8(stored)


def _stored_run_id(path: Path) -> str:
    """Return the review run a stored file names, or ``""`` if it is unreadable."""
    stored = _stored_record(path)
    return "" if stored is None else _record_run_id(stored)


def _holds_run(path: Path, run_id: str, blob8: str) -> bool:
    """Whether ``path`` already holds this review run's record for this blob.

    This is the idempotency test the store keys on: a re-store of one review
    run names the same blob and the same run id, so it finds the file it owns
    and rewrites it rather than minting another sibling.
    """
    return (
        bool(run_id) and _stored_blob8(path) == blob8 and _stored_run_id(path) == run_id
    )


def _holds_other_run(path: Path, run_id: str) -> bool:
    """Whether ``path`` holds a stored record from a different review run.

    A record naming no run id is read as a different run: it cannot be shown to
    be this one, so the file it occupies is not displaced by a write that would
    otherwise overwrite a record nobody compared.
    """
    return path.is_file() and _stored_run_id(path) != run_id


def _target_path(
    project: str,
    plan_slug: str,
    plan_version: int,
    record: Mapping[str, Any],
    base_dir: str | Path | None,
) -> Path:
    """Return where a record lands: the plain path or a run-owned sibling.

    The first review of a version takes the plain path. Re-storing the same
    content and run there is idempotent, so a duplicate write overwrites its own
    bytes and no `.at-` sibling is minted for a review that changed nothing. A
    second review of the same version carrying different content moves to the
    ``.at-<blob8>`` sibling, so both files survive and the earlier review is not
    displaced by the later one.

    A second review of a version whose bytes are unchanged is the case the plain
    and blob-keyed names cannot separate: both reviews hash to one blob, so the
    blob-keyed sibling would collide too. When the plain path or that sibling
    already holds a record from a **different** review run, the review is
    written to a further sibling its own run names:
    ``.at-<blob8>-<review-run-tail>``. The name stays inside the ``.at-*.json``
    family the version-keyed readers glob, so every round is found without a
    reader change, and storing the same run again resolves to the file it owns.

    A record naming no review run can be separated only by content, so it keeps
    the earlier rule: an identical blob is idempotent and a different blob takes
    the blob sibling.
    """
    blob8 = _record_blob8(record)
    plain = plan_review_path(project, plan_slug, plan_version, base_dir)
    if blob8 is None:
        return plain
    run_id = _record_run_id(record)
    blob_sibling = plan_review_path(
        project, plan_slug, plan_version, base_dir, reviewed_blob_sha=blob8
    )
    run_sibling = plan_review_path(
        project,
        plan_slug,
        plan_version,
        base_dir,
        reviewed_blob_sha=blob8,
        review_run_id=run_id or None,
    )
    # An already-owned file is rewritten in place, so a re-store is idempotent.
    if _holds_run(plain, run_id, blob8):
        return plain
    if _holds_run(run_sibling, run_id, blob8):
        return run_sibling
    if not run_id and plain.is_file() and _stored_blob8(plain) == blob8:
        return plain
    # A different review run already holds the plain path or the blob sibling:
    # this review takes a name its own run owns rather than displacing it.
    if run_id and (
        _holds_other_run(plain, run_id) or _holds_other_run(blob_sibling, run_id)
    ):
        return run_sibling
    if not plain.is_file():
        return plain
    if not blob_sibling.is_file():
        return blob_sibling
    return run_sibling


def store_plan_review(
    record: Mapping[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Persist one plan review and return the path it was written to.

    The record must name ``project``, ``plan_slug`` and ``plan_version``, which
    key the file. A missing ``timestamp`` is stamped with the current UTC moment
    so every stored record carries one; an existing timestamp is preserved. The
    ``plan_version`` is normalised to an integer and a missing status to
    :data:`DEFAULT_STATUS` on the stored copy. The write is atomic: it goes
    through the shared writer's temporary-and-rename, so a reader never sees a
    half-written record.
    """
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    plan_version = record.get("plan_version")
    if not project:
        raise ValueError("plan review record is missing project")
    if not plan_slug:
        raise ValueError("plan review record is missing plan_slug")
    if not _review_store.names_a_review_subject(record):
        raise ValueError(
            "plan review record names no plan subject: a plan slug with a "
            "usable integer version is required"
        )
    if not _review_store.carries_review_material(record):
        raise ValueError(
            "plan review record carries no review material — findings, scores, "
            "a rubric or a reviewed revision — so it is not a review"
        )
    stored = dict(record)
    stored["project"] = project
    stored["plan_slug"] = plan_slug
    stored["plan_version"] = int(plan_version)
    if not stored.get("status"):
        stored["status"] = DEFAULT_STATUS
    if not stored.get("timestamp"):
        stored["timestamp"] = datetime.now(UTC).isoformat()
    path = _target_path(project, plan_slug, int(plan_version), stored, base_dir)
    _review_store.record_written(path, stored)
    return path


def _candidate_paths(
    project: str,
    plan_slug: str,
    plan_version: int | None,
    base_dir: str | Path | None,
) -> list[Path]:
    """Return the plain and blob-keyed files a plan review could occupy.

    A named version restricts the search to that version's staging files; an
    unnamed version spans every version of the plan, so a caller asking "is this
    plan reviewed at this fingerprint?" searches across versions rather than
    guessing which one the stored review named.

    The project's committed plan-review tree is searched beside the staging
    root, so a review promoted out of staging is still found. A committed file
    is keyed by the review run that produced it rather than by version or blob,
    so it is enumerated by plan slug alone; the version filter is applied to the
    record's own ``plan_version`` in :func:`read_plan_review`, where the record
    content is in hand.
    """
    found: dict[str, Path] = {}
    root = _review_store.review_store_root(base_dir) / project
    if root.is_dir():
        if plan_version is not None:
            patterns = [f"plan-{plan_slug}.v{int(plan_version)}.json"]
            patterns.append(f"plan-{plan_slug}.v{int(plan_version)}.at-*.json")
        else:
            patterns = [f"plan-{plan_slug}.v*.json"]
        for pattern in patterns:
            for path in root.glob(pattern):
                found[str(path)] = path
    committed = _review_store.committed_review_root(project)
    if committed is not None:
        plan_dir = committed / _review_store.COMMITTED_PLAN_DIRNAME / plan_slug
        if plan_dir.is_dir():
            for path in sorted(plan_dir.glob("*.json")):
                found[str(path)] = path
    return sorted(found.values())


def _wanted_fingerprints(value: str | Iterable[str] | None) -> frozenset[str] | None:
    """The set of fingerprints a filter accepts, or ``None`` when unfiltered.

    A plan is joined to its review by one fingerprint, but a change to the
    fingerprint's definition means the content of a plan can carry two digests
    at once: the current one and the legacy one a review may have been stored
    under. A caller passes either a single digest or the handful that select the
    review of the content it is asking about, so a stored review equal to the
    legacy digest still counts as current and no plan is reviewed solely because
    the definition moved.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return frozenset({value})
    return frozenset(str(item) for item in value)


def _fingerprint_forms(plan: Mapping[str, Any] | str | Path) -> tuple[str, str]:
    """The unit fingerprint and the whole-document digest of one snapshot.

    The first is the per-unit fingerprint, which digests each authored unit
    independently, so a review stored under it keeps covering the units it read
    after another section lands. The second digests the remaining document as
    one unit, so a review stored before unit digests existed still matches while
    the document is unchanged; a parsed-state input carries no document text, so
    the document is digested from its state alone.

    Both drop what a landing beat writes on its own: the section's lifecycle
    declaration, and the interior of a landed card, whose body is the section's
    own landed form. Keeping either would make a landing demand a fresh review
    of content nobody authored, which is the one change the beat must not force
    on a reader.

    A caller that must also match a review stored under the earlier digest
    definition forms that digest separately, through
    :func:`_section_digests`'s ``previous_definition``.
    """
    document = _as_document(plan)
    content = document if document is not None else plan
    forms = [plan_fingerprint(content)]
    payloads = [{"state": _digest_state(content)}]
    if document is not None:
        # Drop the interior of a landed card: its body is the section's own
        # landed form, so counting it would re-arm the fingerprint on the
        # landing beat that wrote it. A document with no landed card carries
        # no card interior and is digested whole.
        keep_cards = not bool(landed_section_ids(document))
        prose = " ".join(
            part
            for _, part in _plan_html.section_prose(
                document, keep_landed_cards=keep_cards
            )
            if part
        )
        for payload in payloads:
            payload["prose"] = prose
    forms.extend(_digest(payload) for payload in payloads)
    return tuple(forms)


def _review_snapshot(
    project: str, plan_slug: str, record: Mapping[str, Any]
) -> Path | None:
    """The ``plan.html`` snapshot the review read, or ``None`` without one.

    A review's own snapshot is the text it actually read, held beside the report
    it composed, so a reader wanting that text reads a file rather than walking
    the plan's history for the commit that carried the same bytes.
    """
    run_id = str(record.get("review_run_id") or "").strip()
    if not run_id:
        return None
    snapshot = (
        review_report_directory(project, plan_slug, run_id) / _REVIEW_SNAPSHOT_NAME
    )
    return snapshot if snapshot.is_file() else None


#: Persisted store holding one snapshot's whole evidence, keyed by the
#: snapshot's content digest. The identity is the content alone, because two
#: reviews of one plan that read the same bytes carry the same evidence.
_SNAPSHOT_EVIDENCE_MEMO = "plan-review-snapshot-evidence"
_SNAPSHOT_EVIDENCE_VERSION = 1


def _snapshot_evidence_payload(text: str) -> dict[str, Any]:
    """The three parts of a snapshot's evidence, in their stored shape."""
    return {
        "digests": _section_digests(text),
        "prose": _prose_texts(text),
        "declarations": _snapshot_declarations(text),
    }


def _snapshot_evidence(
    project: str, plan_slug: str, record: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, str], Mapping[str, Any] | None] | None:
    """Recompute a stored review's snapshot evidence, or ``None`` without one.

    The stored record names the run that composed the review; that run's report
    directory holds the ``plan.html`` snapshot the reviewer read. Recomposing
    the unit digests and prose from that snapshot under the present definition
    is what makes a definition change re-review nothing — the review still
    covers the content it read, measured the way the definition measures it now
    — and the snapshot's own declarations let the predicate ask whether a
    section was implementable when the review read it. ``None`` means the record
    names no run or the snapshot is missing, so the caller falls back to the
    stored digests and reads the threshold as zero for that review alone.

    The three parts are computed and persisted together under the snapshot's
    content digest, carrying the source digests of this module and
    ``_plan_html``, so a snapshot the store has already parsed is read from the
    store rather than parsed again by either parser — in this process or in a
    later one. A stored entry written by another revision of either producer is
    treated as absent.
    """
    snapshot = _review_snapshot(project, plan_slug, record)
    if snapshot is None:
        return None
    text = snapshot.read_text(encoding="utf-8", errors="replace")
    from reckon import metadata_index

    identity = hashlib.sha256(text.encode("utf-8")).hexdigest()
    held = metadata_index.persisted_memo(
        _SNAPSHOT_EVIDENCE_MEMO,
        _SNAPSHOT_EVIDENCE_VERSION,
        (identity,),
        (sys.modules[__name__], _plan_html),
        compute=lambda: _snapshot_evidence_payload(text),
    )
    if not isinstance(held, Mapping):
        return None
    digests = held.get("digests")
    prose = held.get("prose")
    declarations = held.get("declarations")
    if not isinstance(digests, dict) or not isinstance(prose, dict):
        return None
    return (
        digests,
        prose,
        declarations if isinstance(declarations, Mapping) else None,
    )


def _snapshot_declarations(document: str) -> Mapping[str, Any] | None:
    """Return a snapshot document's own section declarations, if it carries any."""
    try:
        state = _plan_html.read_state(document)
    except Exception:  # noqa: BLE001 - an unreadable snapshot yields no evidence
        return None
    declarations = state.get("section_declarations")
    return declarations if isinstance(declarations, Mapping) else None


# The section's closing done-when paragraph, located within its prose by this
# one locator. A done-when lives in section prose where a one-word edit falls
# far under any fraction, so the two texts are compared directly, whitespace
# already normalised by :func:`_prose_texts`, rather than measured.
_DONE_WHEN_MARKER = re.compile(r"\bdone when\b", re.IGNORECASE)


def _done_when_paragraph(prose: str) -> str | None:
    """Return the closing done-when text of a unit's prose, or ``None``."""
    normalised = " ".join(prose.split())
    match = _DONE_WHEN_MARKER.search(normalised)
    if match is None:
        return None
    return normalised[match.start() :]


def _edit_share(reviewed: str, present: str) -> float:
    """The share of the larger text's words that differ between two prose texts.

    The words are those the package's one word tokeniser yields, the same one
    the done-when overlap warning reads, so the measure adds a comparison and
    no second tokeniser. The result is the longest-common-subsequence changed
    word count over the larger word count, so a section that replaces a third
    of its words reads as a third changed against the review that read it.
    """
    from reckon.crew.dispatch import _normalised_words

    left, _ = _normalised_words(reviewed)
    right, _ = _normalised_words(present)
    larger = max(len(left), len(right))
    if larger == 0:
        return 0.0
    matcher = difflib.SequenceMatcher(a=left, b=right, autojunk=False)
    matching = sum(block.size for block in matcher.get_matching_blocks())
    return (larger - matching) / larger


def _plan_goals(plan: Mapping[str, Any] | str | Path) -> dict[str, str]:
    """The goals a plan's work serves, as the review-need judge is shown them."""
    state = _as_state(plan)
    return {
        "plan": str(state.get("title") or ""),
        "summary": str(state.get("summary") or ""),
    }


def _review_is_incomplete(record: Mapping[str, Any]) -> bool:
    """Whether a stored record is a review marked as an incomplete one.

    The mark is set at delivery on a report that left out an item its own brief
    listed, and it is absent from every record stored before the mark existed.
    Only the exact status counts: a record carrying another status, or none, is
    a review of its day.
    """
    return str(record.get("status") or "").strip().lower() == INCOMPLETE_STATUS


def _record_plan_commit(record: Mapping[str, Any]) -> str:
    """The plan commit a stored review recorded reading, or ``""``."""
    return str(record.get("plan_commit") or "").strip()


def _commit_is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool | None:
    """Whether ``ancestor`` is reachable from ``descendant``, or ``None``.

    The probe is the velocity module's ancestry reader rather than a second copy
    of the git call. ``None`` means the walk itself could not run — a git that
    will not start, a checkout that is gone — so a caller falls back to another
    key rather than trusting nothing. The reader reports an object the checkout
    cannot resolve as "no", which the caller treats exactly as ``None``: it
    falls through to the same fallback.
    """
    if not ancestor or not descendant:
        return None
    if ancestor == descendant:
        return True
    # An ancestry answer never changes, and an admission pass judges the review
    # gate for every request it considers over the same store, so the answer is
    # held for the length of the pass rather than re-walked per request.
    cache = _REVIEW_READ_PASS.get()
    key = ("ancestry", str(repo), ancestor, descendant)
    if cache is not None and key in cache:
        return cache[key]
    # A definite answer about two commits holds for as long as both exist, so
    # it is also kept across passes; sorting a plan's stored reviews asks the
    # same pairs on every pass that judges the plan.
    settled = _SETTLED_ANCESTRY.get(key)
    if settled is not None:
        return settled
    from reckon.velocity import _is_ancestor

    try:
        answer: bool | None = _is_ancestor(repo, ancestor, descendant)
    except (OSError, subprocess.SubprocessError):
        return None
    if cache is not None:
        cache[key] = answer
    if answer is not None:
        if len(_SETTLED_ANCESTRY) >= _SETTLED_ANCESTRY_LIMIT:
            _SETTLED_ANCESTRY.clear()
        _SETTLED_ANCESTRY[key] = answer
    return answer


#: Definite ancestry answers, kept across passes because they never change.
_SETTLED_ANCESTRY: dict[tuple[str, str, str, str], bool] = {}
_SETTLED_ANCESTRY_LIMIT = 65536


def _record_is_newer(
    left: Mapping[str, Any], right: Mapping[str, Any], repo: Path | None
) -> bool:
    """Whether ``left`` read a later plan commit than ``right``.

    Reviews at successive plan commits can carry equal or non-monotonic version
    integers, so the commits are compared by ancestry rather than by version.
    Where either commit is unreachable or the two have diverged, the review's
    own timestamp decides, so a store with no checkout to walk still answers.
    """
    left_commit = _record_plan_commit(left)
    right_commit = _record_plan_commit(right)
    if (
        repo is not None
        and left_commit
        and right_commit
        and left_commit != right_commit
    ):
        left_is_older = _commit_is_ancestor(repo, left_commit, right_commit)
        if left_is_older is True:
            return False
        right_is_older = _commit_is_ancestor(repo, right_commit, left_commit)
        if right_is_older is True:
            return True
    return str(left.get("timestamp") or "") > str(right.get("timestamp") or "")


def _newest_by_plan_commit(
    records: Iterable[Mapping[str, Any]], project: str
) -> Mapping[str, Any] | None:
    """The review that read the newest plan commit, or ``None``.

    This is the selector a covering set is reduced by: which review a reader
    serves and which one an answer lands on follows the plan's commit order,
    not the version integer the review happened to record.
    """
    repo = _project_repo_root(project)
    newest: Mapping[str, Any] | None = None
    for record in records:
        if newest is None or _record_is_newer(record, newest, repo):
            newest = record
    return newest


def newest_covering_review(
    records: Iterable[Mapping[str, Any]], project: str
) -> Mapping[str, Any] | None:
    """The newest of the covering reviews, or ``None`` when none is newest.

    A lone covering review is the answer whatever it carries: there is no
    second record to place it against, so an ambiguous answer needs two. Of
    several, a review is placed by the plan commit it read, or by the moment
    the store wrote it; a set holding a record with neither names no newest and
    is answered with ``None`` rather than ordered by whatever a read happened to
    reach first, because only a hand-written record carries no timestamp — the
    store stamps every record it writes.
    """
    pool = list(records)
    if len(pool) <= 1:
        return pool[0] if pool else None
    repo = _project_repo_root(project)
    for record in pool:
        if str(record.get("timestamp") or "").strip():
            continue
        if repo is not None and _record_plan_commit(record):
            continue
        return None
    return _newest_by_plan_commit(pool, project)


def _records_oldest_first(
    records: Iterable[Mapping[str, Any]], project: str
) -> list[Mapping[str, Any]]:
    """The reviews ordered oldest first by the plan commit each read."""
    repo = _project_repo_root(project)
    pool = list(records)
    newest_first: list[Mapping[str, Any]] = []
    while pool:
        best = 0
        for index in range(1, len(pool)):
            if _record_is_newer(pool[index], pool[best], repo):
                best = index
        newest_first.append(pool.pop(best))
    newest_first.reverse()
    return newest_first


def review_coverage(
    project: str,
    plan_slug: str,
    *,
    plan: Mapping[str, Any] | str | Path,
    base_dir: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], set[str], dict[str, float | None]]:
    """Share one coverage decision for the exact content and review evidence.

    A judge can answer a write and be unavailable when admission reads it.
    Holding the complete decision, including deterministic fallback answers,
    keeps both readers on that answer until an input changes. Plan bytes,
    review records, snapshot bytes and resolved configuration all participate
    in its identity; an absent snapshot cannot reuse a measured decision.
    The judge's policy key carries its instructions, criteria, checklist and
    model identity, so a covered decision cannot outlive the policy it used.
    """
    from reckon import _store, metadata_index

    if config is None:
        config = runs.resolved_tick_config(project)
    document = _as_document(plan)
    content = document if document is not None else plan
    records = list_plan_reviews(project, plan_slug, base_dir=base_dir)
    snapshots = []
    for record in records:
        snapshot = _review_snapshot(project, plan_slug, record)
        snapshots.append(
            None if snapshot is None else file_memo.content_digest(snapshot)
        )
    prompt = review_need._prompt_for(review_need.PLAN_SUBJECT)
    # The judge owns policy identity; the outer key carries the plan-specific
    # inputs, so only that key's policy portion needs to be represented here.
    policy_key = review_need._cache_key(
        review_need.PLAN_SUBJECT,
        prompt["checks"][review_need.PLAN_SUBJECT],
        {},
        {},
    )
    identity = _digest(
        {
            "plan": content,
            "reviews": records,
            "snapshots": snapshots,
            "config": config,
            "review_policy": policy_key,
        }
    )

    def compute() -> list[Any]:
        contributing, uncovered, changes = _compute_coverage(
            project,
            plan_slug,
            plan=content,
            base_dir=base_dir,
            config=config,
            _records=records,
        )
        return [contributing, sorted(uncovered), changes]

    memo_args = (
        "plan-review-coverage",
        1,
        (project, plan_slug, str(_review_store.review_store_root(base_dir)), identity),
        (sys.modules[__name__], _plan_html, review_need),
    )
    cache_path = metadata_index._persisted_cache_path(*memo_args[:2], *memo_args[2])
    # Concurrent readers share the first decision, and a write can promise it
    # only once the durable receipt is readable by the next process.
    with _store._serialized_path_lock(cache_path, "plan-review-coverage"):
        held = metadata_index.persisted_memo(*memo_args, compute=compute)
        if (
            metadata_index.persisted_memo(*memo_args)
            is metadata_index._PERSISTED_MISSING
        ):
            raise OSError("the review coverage decision could not be persisted")
    contributing, uncovered, changes = held
    return copy.deepcopy(contributing), set(uncovered), dict(changes)


def _compute_coverage(
    project: str,
    plan_slug: str,
    *,
    plan: Mapping[str, Any] | str | Path,
    base_dir: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
    _records: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], set[str], dict[str, float | None]]:
    """Return contributing reviews, uncovered units and their measured change.

    A unit is covered by a stored review when it existed in that review and its
    authored prose still matches, exactly or through the digest recomputed from
    the review's snapshot. A section whose prose changed since the newest review
    that read it is judged by :mod:`reckon.crew.review_need`, which reads the
    diff, what the review checks and the plan's goals, and covers the section
    when the change is judged not to need a new review. A section the judge
    leaves unanswered falls back to the word-share rule: covered when its
    done-when is unchanged and its words changed by less than the change
    threshold. A review without a snapshot has only its stored digests, so
    neither applies to it. A unit absent from the review is never covered, a
    section the review's snapshot did not declare implementable counts as new,
    and the document unit, whose digest carries decisions, gates and the
    summary, is covered only by an exact match. A unit an acceptance recorded
    on a review names is covered by that review while its digest still matches
    the one the acceptance recorded, so an edit that only answers a review owes
    no review of its own until a later edit changes the unit again. A stored
    review marked
    :data:`INCOMPLETE_STATUS` covers nothing at all, so every unit it would
    have covered is left uncovered and the coordinator composes the review the
    plan is actually owed rather than building on a partial one.

    Both thresholds come from the project's own resolved flight config when the
    caller passes none, so a host or project layer that retunes one changes
    every caller's verdict rather than only a caller handed a config.
    """
    from reckon import flight
    from reckon.roadmap import implementable_sections

    if config is None:
        config = runs.resolved_tick_config(project)
    threshold = flight.plan_review_change_threshold(config)

    document = _as_document(plan)
    content = document if document is not None else plan
    records = [
        record
        for record in (
            list_plan_reviews(project, plan_slug, base_dir=base_dir)
            if _records is None
            else _records
        )
        if not _review_is_incomplete(record)
    ]
    forms = _fingerprint_forms(content)
    # A scoped review read the whole document but traced only the units it was
    # asked about, so it names the whole plan's fingerprint while covering none
    # of the sections it merely read for consistency. It is therefore never a
    # whole-plan cover; the per-unit loop below reads its scope.
    whole = [
        record
        for record in records
        if record.get("plan_fingerprint") in forms and not _traced_units(record)
    ]
    outstanding = {
        _plan_html.section_record_id(section)
        for section in implementable_sections(
            _as_state(content).get("section_declarations")
        )
    } | {DOCUMENT_UNIT}
    if whole:
        # The whole-plan fingerprint is unchanged, so every unit is covered
        # except a section that became implementable since the review: a
        # declaration is normalised out of the fingerprint, so a change of
        # declaration alone reaches here and must still be caught.
        newest = _newest_by_plan_commit(whole, project)
        if newest is None:
            return [], set(), {}
        evidence = _snapshot_evidence(project, plan_slug, newest)
        snapshot_declarations = None if evidence is None else evidence[2]
        if snapshot_declarations is None:
            return [newest], set(), {}
        implemented = {
            _plan_html.section_record_id(section)
            for section in implementable_sections(snapshot_declarations)
        }
        became_implementable = {
            identity
            for identity in outstanding
            if identity != DOCUMENT_UNIT and identity not in implemented
        }
        changes = dict.fromkeys(became_implementable)
        return [newest], became_implementable, changes
    digests, previous_digests = _unit_digest_forms(content)
    present_prose = _prose_texts(content)
    covered: set[str] = set()
    contributing: list[dict[str, Any]] = []
    newest_evidence: dict[str, float | None] = {}
    # A section whose prose changed since a review read it is judged rather than
    # counted: the newest review that read it supplies the text the review-need
    # judge compares with the present one. The word-share rule is kept beside it
    # for a section the judge leaves unanswered.
    judged: dict[str, tuple[dict[str, Any], str]] = {}
    within_share: dict[str, dict[str, Any]] = {}
    # A unit this review asked a fix for and was answered ``acted`` on: the edit
    # that followed is the one its own finding asked for, so the review covers it
    # while the edit stays under the change threshold. The answer records the
    # edit's commit, so the covering record carries the evidence for its
    # verdict.
    answered: dict[str, dict[str, Any]] = {}
    # Resolving an anchor against the text its review read walks the plan's
    # history, so the text is resolved once per reviewed revision for the whole
    # call: reviews of one revision read the same bytes, and this predicate runs
    # on every dispatch, plan edit and admission pass rather than once.
    reviewed_texts: dict[tuple[str, str], str | None] = {}

    def reviewed_text_of(record: Mapping[str, Any]) -> str | None:
        key = (
            str(record.get("plan_path") or base_dir or ""),
            str(record.get("reviewed_blob_sha") or ""),
        )
        if key not in reviewed_texts:
            snapshot = _review_snapshot(project, plan_slug, record)
            reviewed_texts[key] = (
                snapshot.read_text(encoding="utf-8", errors="replace")
                if snapshot is not None
                else _reviewed_plan_text(record)
            )
        return reviewed_texts[key]

    # The plan's own path, when the caller named one: an answered edit is read
    # from the commit its answer cites, which needs the file's history. A
    # caller that passed the document text instead has no path to walk, so the
    # history lookup is skipped rather than given the text as a path.
    plan_hint = plan if isinstance(plan, Path) else None
    for record in _records_oldest_first(records, project):
        evidence = _snapshot_evidence(project, plan_slug, record)
        if evidence is None:
            snapshot_digests, snapshot_prose, snapshot_declarations = None, None, None
        else:
            snapshot_digests, snapshot_prose, snapshot_declarations = evidence
        record_digests = (
            snapshot_digests
            if snapshot_digests is not None
            else record.get("section_digests")
        )
        if not isinstance(record_digests, Mapping):
            continue
        implemented = (
            None
            if snapshot_declarations is None
            else {
                _plan_html.section_record_id(section)
                for section in implementable_sections(snapshot_declarations)
            }
        )
        matched = False
        # A scoped review covers exactly the units it traced. Every other unit
        # was read for consistency with them, which is not a review of its own,
        # so an acceptance recorded on it cannot cover one either.
        traced = _traced_units(record)
        # An acceptance recorded on this review stands in for an edit that only
        # answers it. Each entry names the units it covers and the digest each
        # held when it was accepted, so a unit whose content has moved since is
        # not covered by it and the review is owed again for that unit alone.
        for identity in _accepted_edit_units(record, digests) & outstanding:
            if traced and identity not in traced:
                continue
            covered.add(identity)
            matched = True
        # An answer this review received names the units its finding blocks and
        # cites the commit of the edit it answers for. That edit's copy of a
        # unit still holding it is covered by this review whatever its size, and
        # a unit that has moved since is not. A section the review's snapshot
        # never declared implementable was not reviewed, so it cannot be
        # covered this way.
        for identity in (
            _answered_edit_units(record, digests, plan_path=plan_hint) & outstanding
        ):
            if traced and identity not in traced:
                continue
            if identity == DOCUMENT_UNIT:
                covered.add(identity)
                matched = True
                continue
            if implemented is not None and identity not in implemented:
                continue
            covered.add(identity)
            matched = True
        # Resolved on the first unit of this review that lands under the
        # threshold: reading a finding's unit resolves its anchor against the
        # reviewed text, which is a git lookup, so a review with nothing near
        # the threshold never pays for it.
        acted_units: set[str] | None = None
        for identity in outstanding:
            if identity not in digests:
                continue
            if traced and identity not in traced:
                # The review read this unit for consistency only. Its digest
                # matching says the text was there, not that anyone reviewed it.
                continue
            if identity == DOCUMENT_UNIT:
                # The document unit carries decisions, gates and the summary in
                # its digest, which are material whatever their size, so an
                # exact digest match is its only cover. A review stored under
                # the previous definition matches on that definition's digest
                # of the present content, so the definition moving orphans no
                # review of text nobody has edited.
                if record_digests.get(identity) in {
                    digests[identity],
                    previous_digests[identity],
                }:
                    covered.add(identity)
                    matched = True
                continue
            if implemented is not None and identity not in implemented:
                # The review's snapshot did not declare this section
                # implementable — absent, deferred or done there — so the
                # section is new to this review and it never covers it.
                continue
            if record_digests.get(identity) == digests[identity]:
                covered.add(identity)
                matched = True
                continue
            if snapshot_prose is None or identity not in snapshot_prose:
                continue
            reviewed_text = snapshot_prose[identity]
            present_text = present_prose.get(identity, "")
            judged[identity] = (record, reviewed_text)
            if _done_when_paragraph(reviewed_text) != _done_when_paragraph(
                present_text
            ):
                continue
            share = _edit_share(reviewed_text, present_text)
            newest_evidence[identity] = share
            if share < threshold:
                within_share[identity] = record
                if acted_units is None:
                    acted_units = _acted_finding_units(
                        record,
                        covered=covered,
                        reviewed_text=lambda record=record: reviewed_text_of(record),
                    )
                if identity in acted_units:
                    answered[identity] = record
        if matched:
            contributing.append(record)
    pending = {
        identity: entry for identity, entry in judged.items() if identity not in covered
    }
    if pending:
        verdicts = review_need.judge(
            [
                review_need.Change(
                    identity=identity,
                    reviewed=reviewed_text,
                    present=present_prose.get(identity, ""),
                    goal=_done_when_paragraph(present_prose.get(identity, "")) or "",
                )
                for identity, (_record, reviewed_text) in sorted(pending.items())
            ],
            subject=review_need.PLAN_SUBJECT,
            goals=_plan_goals(content),
            threshold=flight.review_need_threshold(config),
        )
        for identity, (record, _reviewed_text) in pending.items():
            verdict = verdicts.get(identity)
            if verdict is not None and verdict.required is not None:
                if verdict.required and identity not in answered:
                    continue
                cover = answered.get(identity, record)
            elif identity in within_share:
                cover = within_share[identity]
            else:
                continue
            covered.add(identity)
            if all(cover is not item for item in contributing):
                contributing.append(cover)
    uncovered = outstanding - covered
    changes = {identity: newest_evidence.get(identity) for identity in uncovered}
    return contributing, uncovered, changes


def _load(path: Path) -> dict[str, Any] | None:
    """Return a stored record, or ``None`` when the file is missing or unreadable.

    Inside an admission pass the record is read once and handed out as a copy:
    the gate judges every request the pass considers, and each request naming
    the same plan must not cost another read of the same file. The entry is
    keyed by the path and its own modification time, so a record written during
    the pass is read rather than answered from the copy taken before it.
    """
    cache = _REVIEW_READ_PASS.get()
    key: tuple[Any, ...] | None = None
    if cache is not None:
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        key = ("record", str(path), stamp)
        if key in cache:
            return copy.deepcopy(cache[key])
    record = _read_record(path)
    if cache is not None and key is not None:
        cache[key] = copy.deepcopy(record)
    return record


def _read_record(path: Path) -> dict[str, Any] | None:
    """Return a mutable copy of a stored record, decoding it once per change."""

    def read() -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return dict(payload) if isinstance(payload, Mapping) else None

    return file_memo.memoized("plan_review_record", path, read, mutable=True)


def read_plan_review(
    project: str,
    plan_slug: str,
    plan_version: int | None = None,
    *,
    base_dir: str | Path | None = None,
    plan_fingerprint: str | Iterable[str] | None = None,
    plan: Mapping[str, Any] | str | Path | None = None,
    reviewed_blob_sha: str | None = None,
) -> dict[str, Any] | None:
    """Return the newest stored plan review matching the given filters.

    ``plan_version`` restricts the search to one version when named. A
    ``plan_fingerprint`` filter selects the review of the content being asked
    about, which is how the caller joins a review to the plan it will build:
    the fingerprint, not the version integer, is the key that survives an impl
    bump. A ``reviewed_blob_sha`` filter selects a named content revision.
    Among the records that pass the filters the newest by file mtime is
    returned; ``None`` means no stored review matches. A covering set is
    reduced instead by the plan commits the reviews read, because reviews at
    successive commits can carry equal or non-monotonic version integers.
    ``plan`` accepts a path, document or state and selects the review of the
    content being asked about by the coverage predicate rather than by the whole
    document, so a plan covered section by section reads as reviewed here as the
    gate reads it there; with ``plan`` given, the newest among the covering
    records — the one whose findings a caller checks — is returned, and
    ``plan_fingerprint`` is ignored.
    """
    if plan is not None:
        contributing = review_coverage(
            project, plan_slug, plan=plan, base_dir=base_dir
        )[0]
        covering = [
            record
            for record in contributing
            if (
                plan_version is None
                or int(record.get("plan_version") or 0) == int(plan_version)
            )
            and (
                reviewed_blob_sha is None
                or _review_blob_matches(record, reviewed_blob_sha)
            )
        ]
        if not covering:
            return None
        return _newest_by_plan_commit(covering, project)
    records: list[tuple[Path, dict[str, Any]]] = []
    wanted = _wanted_fingerprints(plan_fingerprint)
    for path in _candidate_paths(project, plan_slug, plan_version, base_dir):
        record = _load(path)
        if record is None:
            continue
        # A committed file is keyed by review run rather than by version, so a
        # named version is enforced against the record's own ``plan_version``
        # here; the staging filename already restricts a named version.
        if (
            plan_version is not None
            and record.get("plan_version") is not None
            and int(record.get("plan_version") or 0) != int(plan_version)
        ):
            continue
        if (
            wanted is not None
            and str(record.get("plan_fingerprint") or "") not in wanted
        ):
            continue
        if reviewed_blob_sha is not None and not _review_blob_matches(
            record, reviewed_blob_sha
        ):
            continue
        records.append((path, record))
    if not records:
        return None
    return max(records, key=lambda item: item[0].stat().st_mtime_ns)[1]


def _review_blob_matches(record: Mapping[str, Any], reviewed_blob_sha: str) -> bool:
    """Whether a stored review carries the named content revision, by prefix."""
    named = str(reviewed_blob_sha).strip().lower()
    carried = _record_blob8(record) or ""
    return bool(carried) and (carried.startswith(named) or named.startswith(carried))


def _plan_review_identity(record: Mapping[str, Any]) -> str:
    """Return the identity that marks one review present in both trees.

    A review is the same record whether it is read from the staging store, where
    it is keyed by plan version and blob, or from the committed tree, where it
    is keyed by the review run that produced it. The review run id names it
    across both trees, and the plan slug, version and reviewed blob distinguish
    two reviews that share a run id — a hand-written store may reuse one — so a
    listing counts a promoted review once rather than once per tree. A record
    naming no review run cannot be known to be the same as another and returns
    an empty identity, which the caller reads as "do not deduplicate".
    """
    run_id = str(record.get("review_run_id") or "").strip()
    if not run_id:
        return ""
    return "|".join(
        (
            run_id,
            str(record.get("plan_slug") or ""),
            str(record.get("plan_version") or ""),
            str(record.get("reviewed_blob_sha") or ""),
        )
    )


#: The stored reviews each project's store has yielded during one pass, keyed
#: by the project, its store root and a cheap stamp of the store's two trees.
#: Admission asks the review gate once per queued request, and every one of
#: those questions used to re-read the same review files; the pass holds the
#: answer while the store's stamp is unchanged.
_REVIEW_READ_PASS: ContextVar[dict[tuple[Any, ...], Any] | None] = ContextVar(
    "plan_review_read_pass", default=None
)


@contextmanager
def review_read_pass() -> Iterator[None]:
    """Read each project's stored reviews once for the length of one pass.

    Entered by an admission pass, which judges the review gate for every request
    it considers. A caller outside such a pass reads the store itself, so a
    direct dispatch always sees the store as it is now.
    """

    token = _REVIEW_READ_PASS.set({})
    try:
        yield
    finally:
        _REVIEW_READ_PASS.reset(token)


def _review_store_stamp(root: Path, project: str) -> tuple[int, int]:
    """A cheap identity for one project's review store.

    The staging directory's and the committed plan tree's own modification
    times: adding or removing a record moves one of them, so a pass that
    observes a store change misses its cached read rather than answering from
    it. Reading them costs two stats rather than one per stored record, which is
    the cost the pass cache exists to avoid.
    """

    stamp = [0, 0]
    directories = [root / project]
    committed = _review_store.committed_review_root(project)
    if committed is not None:
        directories.append(committed / _review_store.COMMITTED_PLAN_DIRNAME)
    for index, directory in enumerate(directories):
        try:
            stamp[index] = directory.stat().st_mtime_ns
        except OSError:
            stamp[index] = 0
    return (stamp[0], stamp[1])


#: Each project's stored-record summaries, keyed by ``(project, store root)``:
#: ``{record path: ((mtime ns, size), identity, review run id)}``. A pass needs
#: the runs the store holds and which records carry them, and neither needs a
#: record's body — reading every body is what the pass used to cost. A record
#: whose stat identity is the one summarised here answers without a read, so a
#: pass over an unchanged store reads no record; one that moved is read once.
_RECORD_SUMMARIES: dict[
    tuple[str, str], dict[str, tuple[tuple[int, int], str, str]]
] = {}


def _record_files(project: str, *, base_dir: str | Path | None = None) -> list[Path]:
    """The stored plan-review files of one project, committed tree first.

    The committed tree is listed before the staging store, as
    :func:`list_plan_reviews` lists it, so a review promoted out of staging is
    summarised once rather than once per tree.
    """
    committed_paths: list[Path] = []
    committed = _review_store.committed_review_root(project)
    if committed is not None:
        plan_root = committed / _review_store.COMMITTED_PLAN_DIRNAME
        if plan_root.is_dir():
            slug_dirs = sorted(
                (entry for entry in plan_root.iterdir() if entry.is_dir()),
                key=lambda entry: entry.name,
            )
            for slug_dir in slug_dirs:
                committed_paths.extend(sorted(slug_dir.glob("*.json")))
    staging_paths: list[Path] = []
    staging = _review_store.review_store_root(base_dir) / project
    if staging.is_dir():
        staging_paths = sorted(staging.glob(PLAN_REVIEW_FILE_GLOB))
    return [*committed_paths, *staging_paths]


def _stored_record_summaries(
    project: str, *, base_dir: str | Path | None = None
) -> list[tuple[Path, str, str]]:
    """Every stored plan review's path, identity and review run id.

    The summary is what a pass answers from when it does not need a record's
    body: the runs the store already holds, and which records carry a run stays
    one lookup rather than one read of the store. A record file whose stat
    identity is the one it was last summarised at answers without being
    decoded, so a pass over a store that has not changed reads no record body;
    a new or rewritten record is decoded once and its identity and run id are
    kept for the passes that follow. A store entry that disappears is dropped.
    """
    key = (project, str(_review_store.review_store_root(base_dir)))
    held = _RECORD_SUMMARIES.get(key) or {}
    current: dict[str, tuple[tuple[int, int], str, str]] = {}
    summaries: list[tuple[Path, str, str]] = []
    seen: set[str] = set()
    for path in _record_files(project, base_dir=base_dir):
        try:
            info = path.stat()
        except OSError:
            continue
        stamp = (int(info.st_mtime_ns), int(info.st_size))
        summary = held.get(str(path))
        if summary is not None and summary[0] == stamp:
            identity, run_id = summary[1], summary[2]
        else:
            record = _read_record(path)
            if record is None:
                continue
            identity = _plan_review_identity(record)
            run_id = str(record.get("review_run_id") or "").strip()
        current[str(path)] = (stamp, identity, run_id)
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        summaries.append((path, identity, run_id))
    _RECORD_SUMMARIES[key] = current
    return summaries


def _records_carrying(
    summaries: Iterable[tuple[Path, str, str]],
    run_ids: Iterable[str],
    project: str,
) -> list[dict[str, Any]]:
    """The stored records that carry any of ``run_ids``, decoded and annotated.

    Only the records a pass actually asks about are read: the findings this
    reflex raised are carried by the reviews it dispatched, so a pass over a
    store of thousands of records reads the handful whose run id it holds and no
    other. A record is annotated the way :func:`list_plan_reviews` annotates the
    ones it lists, so a reader cannot tell which of the two handed it the
    record.
    """
    wanted = {str(run_id) for run_id in run_ids if str(run_id)}
    records: list[dict[str, Any]] = []
    for path, identity, run_id in summaries:
        if not identity or run_id not in wanted:
            continue
        record = _load(path)
        if record is None:
            continue
        record.setdefault("project", project)
        record["review_path"] = str(path)
        records.append(record)
    return records


def list_plan_reviews(
    project: str | None = None,
    plan_slug: str | None = None,
    *,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return every stored plan review, newest last.

    Code reviews share the store root with plan reviews; only files named
    ``plan-<slug>.v<N>.json`` (and their ``.at-`` siblings) are staging plan
    reviews, so a listing never mixes the two populations. The project's
    committed plan-review tree is listed beside the staging root, so a review
    promoted out of staging is still found. ``project`` restricts the walk to
    one project directory; omitted, every project directory under the root is
    read. Each returned record carries its ``review_path`` so a caller can
    rewrite the very file it read.

    ``plan_slug`` restricts each project's walk to one plan: the committed
    ``plan/<slug>/*.json`` directory and the staging ``plan-<slug>.v*.json``
    glob, whose ``.v`` immediately follows the slug so a slug that prefixes
    another plan's does not read that plan's records. A caller asking about one
    plan reads that plan's reviews rather than every review in the project.

    A record present in both trees is listed once, as the committed copy: the
    committed tree is read first and the staging enumeration skips a review run
    id the committed tree already supplied. Records are identified by the review
    run that produced them, the one key the two trees share — a staging file is
    named for the plan version and blob, a committed file for the review run.

    A project with no staging directory is still listed when it is mounted: its
    reviews may all be committed, so the staging root no longer names it even
    though its committed tree holds every one. The mounted projects are
    enumerated beside the staging directories for that reason.
    """
    from reckon import flight

    root = _review_store.review_store_root(base_dir)
    cache = _REVIEW_READ_PASS.get()
    cache_key: tuple[str, str, str, int, int] | None = None
    if cache is not None and project is not None:
        cache_key = (
            project,
            str(plan_slug or ""),
            str(base_dir or ""),
            *_review_store_stamp(root, project),
        )
        cached = cache.get(cache_key)
        if cached is not None:
            # A caller sets keys on the records it holds, so the pass hands out
            # copies: one request's annotation is not the next request's answer.
            return [copy.deepcopy(record) for record in cached]
    if project is not None:
        directories = [root / project]
    else:
        names: set[str] = set()
        if root.is_dir():
            names.update(entry.name for entry in root.iterdir() if entry.is_dir())
        names.update(flight.mounted_project_docs())
        directories = sorted(root / name for name in names)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _collect(path: Path, default_project: str) -> None:
        record = _load(path)
        if record is None:
            return
        identity = _plan_review_identity(record)
        if identity and identity in seen:
            return
        if identity:
            seen.add(identity)
        record.setdefault("project", default_project)
        record["review_path"] = str(path)
        records.append(record)

    for directory in directories:
        committed = _review_store.committed_review_root(directory.name)
        if committed is None:
            continue
        plan_root = committed / _review_store.COMMITTED_PLAN_DIRNAME
        if not plan_root.is_dir():
            continue
        if plan_slug is None:
            slug_dirs = sorted(entry for entry in plan_root.iterdir() if entry.is_dir())
        else:
            slug_dirs = [plan_root / plan_slug]
        for slug_dir in slug_dirs:
            if not slug_dir.is_dir():
                continue
            for path in sorted(slug_dir.glob("*.json")):
                _collect(path, directory.name)
    staging_glob = (
        PLAN_REVIEW_FILE_GLOB if plan_slug is None else f"plan-{plan_slug}.v*.json"
    )
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(staging_glob)):
            _collect(path, directory.name)
    records.sort(
        key=lambda item: (str(item.get("timestamp") or ""), item["review_path"])
    )
    if cache is not None and cache_key is not None:
        cache[cache_key] = records
    return [copy.deepcopy(record) for record in records]


def is_design_review(record: Mapping[str, Any]) -> bool:
    """Whether a stored record was composed under the design rubric.

    A record spells its rubric as the verb's flag or as the item-set name the
    report parser resolves it to; both spellings are read. A record naming no
    rubric is not counted, because nothing shows a reviewer searched the
    codebase for it.
    """
    rubric = str(record.get("rubric") or "").strip()
    return rubric in _DESIGN_RUBRIC_NAMES


def counts_for_rubric(record: Mapping[str, Any], rubric: str) -> bool:
    """Whether a stored review spends the review budget of the rubric asked about.

    A content review is the read of prose an edit earns and a design review is
    the prior-art read a plan carries once, so one never spends the other's
    budget: a plan whose single design review sits beside one content review on
    the same content has had one content review, not two. A record naming no
    rubric counts with the content rubric, which is the one a composition
    defaults to, so an older record is neither dropped from the count nor able
    to refuse a design composition.
    """
    wanted = str(rubric or CONTENT_RUBRIC).strip().lower()
    if wanted in _DESIGN_RUBRIC_NAMES:
        return is_design_review(record)
    return not is_design_review(record)


def newest_design_review(
    project: str,
    plan_slug: str,
    *,
    base_dir: str | Path | None = None,
    records: Iterable[Mapping[str, Any]] | None = None,
) -> Mapping[str, Any] | None:
    """The newest stored design review of a plan at any version, or None.

    A plan carries one prior-art and depth review before its first
    implementation node, and it is not repeated for each later edit: an edit
    is a revision of a design already searched against the codebase, which the
    content review that covers it reads. So any version counts here, while
    coverage of the content about to be built is judged separately.

    ``records`` supplies reviews already read for this project. The selector
    narrows them to this plan without reading the store again; an explicit
    empty iterable selects nothing.
    """
    if records is None:
        records = list_plan_reviews(project, plan_slug, base_dir=base_dir)
    else:
        records = (record for record in records if record.get("plan_slug") == plan_slug)
    return max(
        (record for record in records if is_design_review(record)),
        key=lambda record: int(record.get("plan_version") or 0),
        default=None,
    )


# The answered findings a scoped review is shown, newest first. Enough for the
# reviewer to see what was already raised about the units it is asked to read,
# bounded so a plan with a long review history does not crowd the brief.
SCOPE_ANSWERED_FINDINGS = 20
# The characters of each answered finding's text the scope quotes: enough to
# recognise the finding, while a reviewer's long evidence stays in its record.
SCOPE_FINDING_CHARS = 280
# The characters of plan diff and of each unit's full text the scope carries.
# A review reads the change and the units it is asked about, not the whole
# plan, so the material is bounded by what a reviewer can hold rather than by
# the size of the document: a diff past this bound and a unit past this bound
# are truncated with an elision, and the reviewer still holds the plan path.
SCOPE_DIFF_CHARS = 12000
SCOPE_UNIT_CHARS = 8000

# The record key naming the units a review traced against the code. A review
# composed with a section scope reads the whole plan but traces only the units
# it was asked about, so the coverage predicate counts it as covering those
# units and no others: a section read for consistency has had no read of its
# own. A record without the key is a whole-plan review and covers what its
# digests match, which is what every review composed before the scope existed is.
TRACED_UNITS_KEY = "traced_units"

# The section scope a review is being composed under. The composer reads the
# plan and writes the brief, and the section scope is named on the command that
# started it rather than on the plan record the composer is handed, so it rides
# a context variable the way the answer override does. It is set only by a
# composition, never by a read, so a caller that composes nothing sees the
# stored behaviour.
_REVIEW_SECTIONS: ContextVar[tuple[str, ...] | None] = ContextVar(
    "plan_review_sections", default=None
)

# What the composition in progress decided to trace, which is the asked-for
# scope only where there is a history to narrow against. A first review widens
# to every unit because no section can be known settled, and the record must
# keep what the round traced rather than what it was asked about: a record
# narrowed to the asking would report the sections the brief widened past as
# uncovered, and the round that read them would cover nothing it read. The
# holder is made and discarded by the composing block, so the decision lives no
# longer than the composition that made it.
_COMPOSED_UNITS: ContextVar[dict[str, tuple[str, ...]] | None] = ContextVar(
    "plan_review_composed_units", default=None
)


def _decided_units() -> tuple[str, ...]:
    """The units the composition in progress decided to trace, or ``()``."""
    holder = _COMPOSED_UNITS.get()
    if not holder:
        return ()
    return tuple(holder.get("units") or ())


def _record_decided_units(units: Iterable[str]) -> None:
    """Note the units this composition traces, for the sidecar to keep."""
    holder = _COMPOSED_UNITS.get()
    if holder is not None:
        holder["units"] = tuple(sorted(units))


def _normalise_sections(sections: Iterable[Any] | None) -> tuple[str, ...]:
    """The section units a ``--section`` spelling names, in the order given.

    Every spelling the parser derives an identity for is accepted — the ``s``
    prefix, the section symbol, and a bare number all name one section — and a
    repeated name is dropped rather than read twice. Each spelling resolves
    through the one section-number derivation in :mod:`reckon._plan_html`, so
    this module owns no grammar of its own. A name that no plan section
    carries is refused downstream by :func:`review_scope`, whose message names
    the sections the plan does carry — a better refusal than one here could
    give, because only that caller holds the plan.
    """
    units: list[str] = []
    for raw in sections or ():
        token = str(raw or "").strip()
        if not token:
            continue
        unit = _plan_html.section_record_id(token)
        if unit not in units:
            units.append(unit)
    return tuple(units)


@contextmanager
def reviewing_sections(sections: Iterable[Any] | None) -> Iterator[None]:
    """Compose the review inside this block as scoped to the sections named.

    The scope is read by :func:`review_scope` and by :func:`write_review_sidecar`
    while the block runs, so the brief the reviewer reads and the record the
    store keeps are narrowed by one declaration rather than by threading a
    parameter through every composer between the command and the writer.
    """
    token = _REVIEW_SECTIONS.set(_normalise_sections(sections) or None)
    composed = _COMPOSED_UNITS.set({})
    try:
        yield
    finally:
        _COMPOSED_UNITS.reset(composed)
        _REVIEW_SECTIONS.reset(token)


def _traced_units(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The units a stored review traced against the code, or ``()``.

    An empty tuple means the review read the whole plan, which is every record
    stored before a review could be scoped.
    """
    named = record.get(TRACED_UNITS_KEY)
    if not isinstance(named, (list, tuple)):
        return ()
    return tuple(str(unit).strip() for unit in named if str(unit).strip())


def _plan_section_units(plan: Mapping[str, Any] | str | Path) -> set[str]:
    """Every section identity the plan itself carries, the document excluded."""
    units = {identity for identity in _prose_texts(plan) if identity != DOCUMENT_UNIT}
    declarations = _as_state(plan).get("section_declarations")
    if isinstance(declarations, Mapping):
        units |= {str(name) for name in declarations}
    return units


def _plan_document_path(project: str, plan_slug: str) -> Path | None:
    """The plan file a project's slug resolves to, or ``None`` when it does not."""
    from reckon._store import _docs_dir_for_project
    from reckon.resources import ResourceCollision, resolve_resource

    docs = _docs_dir_for_project(project)
    if docs is None:
        return None
    try:
        resource = resolve_resource(
            docs, project, plan_slug, "plan", include_archived=False
        )
    except (OSError, ResourceCollision):
        return None
    return None if resource is None else Path(resource.path)


def _git(repo: Path, *args: str) -> str | None:
    """Run one read-only git command in ``repo``, or answer ``None``."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace")


def _plan_location(
    project: str, plan_slug: str, plan_path: str | Path | None
) -> tuple[Path, Path, str] | None:
    """The repository, the plan path and the path relative to the repository."""
    repo = _project_repo_root(project)
    path = (
        Path(plan_path)
        if plan_path is not None
        else _plan_document_path(project, plan_slug)
    )
    if path is None or repo is None:
        return None
    try:
        relative = path.resolve().relative_to(repo.resolve())
    except (OSError, ValueError):
        return None
    return repo, path, str(relative)


def plan_commit_for(
    project: str,
    plan_slug: str,
    reviewed_blob_sha: str,
    *,
    plan_path: str | Path | None = None,
) -> str | None:
    """The commit of the plan file that carried the reviewed bytes.

    A review records the bytes the reviewer actually read rather than whatever
    the plan says later, so the commit a later review diffs from is the one
    that wrote those bytes. The lookup is by object: ``git log --find-object``
    lists the commits that changed how many times the blob occurs at the path,
    and the oldest of them is the one that added it, whichever revisions have
    since written the file past it. A plan edited but never committed, a
    project with no resolvable checkout and a git failure all answer ``None``
    rather than a guessed revision, so a caller can tell "no commit" from "the
    current one".
    """
    sha = str(reviewed_blob_sha or "").strip()
    if not sha:
        return None
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    repo, _path, relative = location
    key = (str(repo), relative, sha)
    found = _PLAN_COMMIT_FOR_BLOB.get(key)
    if found is not None:
        return found
    output = _git(repo, "log", "--format=%H", f"--find-object={sha}", "--", relative)
    if output is None:
        return None
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    # The commit that added a blob is fixed once it exists, so a found answer
    # is kept for the life of the process: the lookup walks the plan file's
    # whole history, and a coverage pass asks it once per stored finding. An
    # answer of no commit is not kept, because the plan may be committed later.
    if len(_PLAN_COMMIT_FOR_BLOB) >= _PLAN_COMMIT_MEMO_LIMIT:
        _PLAN_COMMIT_FOR_BLOB.clear()
    _PLAN_COMMIT_FOR_BLOB[key] = lines[-1]
    return lines[-1]


#: Found answers of :func:`plan_commit_for`, keyed by repository, plan path and
#: reviewed blob. Bounded so a long-lived process holds a working set, not a
#: history.
_PLAN_COMMIT_FOR_BLOB: dict[tuple[str, str, str], str] = {}
_PLAN_COMMIT_MEMO_LIMIT = 8192


def _plan_head_commit(
    project: str, plan_slug: str, plan_path: str | Path | None
) -> str | None:
    """The newest commit that wrote the plan file, or ``None``.

    An answer to a finding records the edit it answers for: the coordinator
    applies the fix a finding asked for, commits it, and answers the finding, so
    the newest commit touching the plan's path is that edit. A project with no
    resolvable checkout, a plan that has never been committed and a git failure
    all answer ``None`` rather than a guessed revision.
    """
    from reckon.crew import promotion_scope

    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    repo, _path, relative = location
    return promotion_scope._newest_commit_touching_path(repo, relative)


def _answer_instant(when: str) -> datetime | None:
    """The instant an answer was recorded at, or ``None`` when it is unreadable.

    A stored answer's ``when`` is an ISO stamp, timezone-carrying when this
    module wrote it. A stamp without one is read as UTC so a comparison against a
    commit's own time is never between two different zones.
    """
    from reckon._timestamps import parse_utc

    return parse_utc(when)


def _commit_time(
    project: str, plan_slug: str, commit: str, plan_path: str | Path | None
) -> datetime | None:
    """When ``commit`` landed, or ``None`` when it cannot be read."""
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    repo, _path, _relative = location
    output = _git(repo, "show", "-s", "--format=%cI", commit)
    if not output or not output.strip():
        return None
    from reckon._timestamps import parse_utc

    return parse_utc(output)


def _plan_text_at(
    project: str,
    plan_slug: str,
    commit: str,
    *,
    plan_path: str | Path | None = None,
) -> str | None:
    """The plan file's text at ``commit``, or ``None`` when it cannot be read."""
    if not commit:
        return None
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    repo, _path, relative = location
    return _git(repo, "show", f"{commit}:{relative}")


def _unit_line_pairs(text: str) -> list[tuple[str, str]]:
    """Each line of a plan file with the authored unit it belongs to.

    A section's extent comes from the same structural spans the prose reader
    attributes text with, so a line belongs to the unit whose section contains
    it however the markup is laid out — heading, section element and prose
    each on their own line, as the plan writer emits them, or all on one.
    Lines outside every section belong to the document unit. Both readers of
    that attribution — the per-unit line buckets and the line-to-unit map a
    finding anchor resolves through — are folds over this one walk.
    """
    spans = [
        (heading.span[0], heading.span[1], heading.identity)
        for heading in _plan_html.plan_headings(text)
        if heading.level == 2 and heading.identity and not heading.machinery
    ]
    pairs: list[tuple[str, str]] = []
    offset = 0
    for raw in text.splitlines(keepends=True):
        identity = next(
            (unit for low, high, unit in spans if low <= offset < high),
            DOCUMENT_UNIT,
        )
        pairs.append((identity, raw.rstrip("\r\n")))
        offset += len(raw)
    return pairs


def _unit_lines(text: str) -> dict[str, list[str]]:
    """Each authored unit's own lines, in document order, out of file text."""
    buckets: dict[str, list[str]] = {DOCUMENT_UNIT: []}
    for identity, line in _unit_line_pairs(text):
        buckets.setdefault(identity, []).append(line)
    return buckets


def _diff_for_units(old_text: str, new_text: str, uncovered: Iterable[str]) -> str:
    """The changed lines of each unit asked about, taken from its own text.

    A line of a plan file's diff is not the line a change is on: the plan
    writer puts a section's heading, its section element and its prose on
    separate lines, and only the element names the section, so filtering a
    whole-file diff by the unit's identity keeps an empty element and drops
    every word the unit actually says. Each unit's lines are read out of the
    text as reviewed and out of the text now, and the two compared, so the
    block carries the change to the units asked about and no other unit's
    text.
    """
    old = _unit_lines(old_text)
    new = _unit_lines(new_text)
    blocks: list[str] = []
    for unit in sorted(str(item) for item in uncovered):
        change = list(
            difflib.unified_diff(
                old.get(unit, []),
                new.get(unit, []),
                fromfile=f"{unit} as reviewed",
                tofile=f"{unit} now",
                lineterm="",
                n=2,
            )
        )
        if change:
            blocks.append("\n".join(change))
    return "\n".join(blocks)


def _clip(text: str, limit: int) -> str:
    """Bound a block of review material, marking what was left out."""
    squeezed = text.rstrip()
    if len(squeezed) <= limit:
        return squeezed
    return squeezed[:limit].rstrip() + "\n… (truncated)"


def _changed_material(
    project: str,
    plan_slug: str,
    *,
    plan: Mapping[str, Any] | str | Path,
    uncovered: Iterable[str],
    prior: Iterable[Mapping[str, Any]],
) -> str:
    """The change a composed review reads, as a block of its brief.

    A review of an edited plan reads what changed rather than the whole plan:
    the changed lines of each unit the coverage predicate left uncovered,
    taken between the commit the last review read and the file as it stands,
    then the full text of those units and of no other unit. The commit comes
    from the newest prior review that recorded
    one, and a review composed before any record carried a commit falls back
    to the commit that wrote the bytes that review read, so a plan reviewed
    under either record shape is read as a change.
    """
    path = (
        Path(plan)
        if isinstance(plan, (str, Path)) and Path(plan).is_file()
        else _plan_document_path(project, plan_slug)
    )
    if not path:
        return ""
    commit = ""
    for record in sorted(
        prior, key=lambda item: int(item.get("plan_version") or 0), reverse=True
    ):
        recorded = str(record.get("plan_commit") or "").strip()
        if recorded:
            commit = recorded
            break
        commit = (
            plan_commit_for(
                project,
                plan_slug,
                str(record.get("reviewed_blob_sha") or ""),
                plan_path=path,
            )
            or ""
        )
        if commit:
            break
    lines: list[str] = []
    reviewed = (
        _plan_text_at(project, plan_slug, commit, plan_path=path) if commit else None
    )
    present = path.read_text(encoding="utf-8") if path.is_file() else None
    if reviewed is not None and present is not None:
        focused = _diff_for_units(reviewed, present, uncovered)
        if focused:
            lines.append(
                f"The plan file's change since the review read it ({commit}), "
                "changed lines of the units this review is asked to read:"
            )
            lines.append("```diff")
            lines.append(_clip(focused, SCOPE_DIFF_CHARS))
            lines.append("```")
    prose = _prose_texts(path)
    for unit in sorted(uncovered):
        text = prose.get(unit) or ""
        lines.append(f"Full text of {unit}, the unit this review is asked to read:")
        lines.append(_clip(text, SCOPE_UNIT_CHARS) or "(no authored text)")
    return "\n".join(lines) + ("\n" if lines else "")


def _whole_plan_block(plan: Mapping[str, Any] | str | Path) -> list[str]:
    """The plan's own text, so a review reads the whole document each round.

    A review is composed against a snapshot it is told to open, and a scoped
    one names only the units it traces beside it, so the plan's text is carried
    in the brief as well: a reviewer reading the brief alone still holds every
    section it must read for consistency with the ones in scope. A parsed-state
    input carries no document text, so it contributes no block rather than an
    invented one.
    """
    document = _as_document(plan)
    if not document:
        return []
    return [
        "The whole plan this review reads, which is the snapshot named above:",
        "```html",
        document.rstrip(),
        "```",
    ]


def _scope_plan_path(plan: Mapping[str, Any] | str | Path) -> Path | None:
    """The plan file a scope resolves anchors against, when it was given one.

    A string plan is the document's own text rather than a location, so it
    names no path a reviewed snapshot is found beside.
    """
    return plan if isinstance(plan, Path) else None


def _scoped_history(
    prior: Iterable[Mapping[str, Any]],
    units: set[str],
    *,
    plan_path: str | Path | None = None,
) -> list[str]:
    """Every prior finding on the units in scope, in full, with its answer.

    A finding is carried whole — its id, its anchor, its text and the account
    of its answer — because a reviewer that has to re-derive a settled fix
    reads the code a second time and cannot tell a defect its own round
    introduced from one the previous round missed. Nothing is capped: a plan
    with thirty findings on one section shows all thirty. A finding is in
    scope when any unit it blocks is one of the units this review traces, and a
    finding on the document unit is in scope for every review, because the
    document unit blocks every section.
    """
    wanted = set(units) | {DOCUMENT_UNIT}
    lines: list[str] = []
    for record in sorted(
        prior, key=lambda item: int(item.get("plan_version") or 0), reverse=True
    ):
        read = _memoised_reviewed_text(record, None, plan_path)
        for finding in record.get("findings") or ():
            if not isinstance(finding, Mapping):
                continue
            blocked = _finding_units(record, finding, reviewed_text=read)
            if not wanted.intersection(blocked):
                continue
            response = _stored_response(record, finding)
            text = " ".join(str(finding.get("text") or "").split())
            if response is None:
                lines.append(
                    f"- {finding.get('id')} [{finding.get('anchor') or 'plan'}] "
                    f"{text} -> (unanswered)"
                )
                continue
            account = " ".join(
                part
                for part in (
                    str(response.get("reason") or "").strip(),
                    str(response.get("note") or "").strip(),
                )
                if part
            )
            lines.append(
                f"- {finding.get('id')} [{finding.get('anchor') or 'plan'}] "
                f"{text} -> {response.get('action')}{': ' + account if account else ''}"
            )
    return lines


def review_scope(
    project: str,
    plan_slug: str,
    *,
    plan: Mapping[str, Any] | str | Path,
    rubric: str,
    base_dir: str | Path | None = None,
    sections: Iterable[Any] | None = None,
) -> str:
    """The scope a review of a plan is given, as a paragraph of its brief.

    A plan's first review under a rubric reads the whole plan, so the scope is
    empty. A later one reads what the earlier reviews no longer cover — the
    units the coverage predicate reports uncovered, each with its measured
    change — and is shown the findings already answered, newest first, so it
    neither re-reads settled content nor raises a finding a second time. A
    review composed when nothing is uncovered also reads the whole plan, since
    its author asked for one.

    ``sections`` scopes the review to the units it names: the review reads the
    whole plan, traces the backing code only for those units, and is shown
    every prior finding on them in full. A plan with no stored review under the
    rubric widens the scope to every unit and says so, because a first review
    cannot know which sections are settled. A scope that names a section the
    plan does not carry is refused rather than narrowed to nothing.
    """
    design = rubric == DESIGN_RUBRIC
    prior = [
        record
        for record in list_plan_reviews(project, plan_slug, base_dir=base_dir)
        if is_design_review(record) == design
    ]
    named = (
        _normalise_sections(sections)
        if sections is not None
        else (_REVIEW_SECTIONS.get() or ())
    )
    if named:
        unknown = sorted(set(named) - _plan_section_units(plan) - {DOCUMENT_UNIT})
        if unknown:
            raise ValueError(
                f"plan {plan_slug!r} carries no section "
                f"{', '.join(unknown)}; it names "
                f"{', '.join(sorted(_plan_section_units(plan)))}"
            )
    if named:
        units = set(named)
        if not prior:
            units = _plan_section_units(plan)
            _record_decided_units(units | {DOCUMENT_UNIT})
            lines = [
                (
                    f"Scope: this plan has no stored {rubric} review yet, so this "
                    "review reads the whole plan and traces every unit of it "
                    f"against the code: {', '.join(sorted(units))}. The narrow "
                    "scope asked for widens to the whole plan, because nothing "
                    "has been reviewed and no section can be known settled."
                ),
                (
                    "Read the whole plan, trace the backing code for every unit "
                    "above, and raise a finding wherever it would change the plan."
                ),
            ]
            return "\n".join([*lines, *_whole_plan_block(plan)]) + "\n"
        _record_decided_units(units)
        lines = [
            (
                f"Scope: this {rubric} review is scoped to "
                f"{', '.join(sorted(units))}. Read the whole plan, which follows: "
                "trace the backing code only for the units named below, and read "
                "every other section for consistency with them. Raise a finding "
                "outside those units only when it would change the plan."
            ),
            (
                "The units whose code this review traces, and the only ones: "
                f"{', '.join(sorted(units))}."
            ),
            *_whole_plan_block(plan),
        ]
        history = _scoped_history(prior, units, plan_path=_scope_plan_path(plan))
        if history:
            lines.append(
                "Findings earlier reviews raised about the units this review "
                "traces, each in full with the answer it was given; do not raise "
                "one again unless the plan has since changed what it describes:"
            )
            lines.extend(history)
        return "\n".join(lines) + "\n"
    if not prior:
        return ""
    _records, uncovered, changes = review_coverage(
        project, plan_slug, plan=plan, base_dir=base_dir
    )
    if not uncovered:
        return ""
    units = []
    for unit in sorted(uncovered):
        share = changes.get(unit)
        units.append(
            f"{unit} (changed)"
            if share is None
            else f"{unit} ({round(share * 100)}% of its words changed)"
        )
    answered = []
    for record in sorted(
        prior, key=lambda item: int(item.get("plan_version") or 0), reverse=True
    ):
        for finding in record.get("findings") or ():
            if not isinstance(finding, Mapping):
                continue
            response = _stored_response(record, finding)
            text = " ".join(str(finding.get("text") or "").split())
            if len(text) > SCOPE_FINDING_CHARS:
                text = text[: SCOPE_FINDING_CHARS - 1].rstrip() + "…"
            if response is None:
                answered.append(
                    f"- {finding.get('id')} [{finding.get('anchor') or 'plan'}] "
                    f"{text} -> (unanswered)"
                )
                continue
            # A decline's reason and an act's note are both the account of the
            # answer, so the brief prints whichever the response carries. An
            # answer given as nothing but its action tells the reviewer what to
            # re-derive, which is the work the note exists to spare.
            account = " ".join(
                part
                for part in (
                    str(response.get("reason") or "").strip(),
                    str(response.get("note") or "").strip(),
                )
                if part
            )
            answered.append(
                f"- {finding.get('id')} [{finding.get('anchor') or 'plan'}] "
                f"{text} -> {response.get('action')}{': ' + account if account else ''}"
            )
        # An accepted edit stands beside the findings it answered, so a reader of
        # the brief learns that these units were settled by an acceptance rather
        # than by a later review. A unit whose edit was accepted is not asked
        # about again until its content moves.
        for entry in record.get(ACCEPTED_EDITS_KEY) or ():
            if not isinstance(entry, Mapping):
                continue
            named = entry.get("units")
            accepted_units = ", ".join(
                str(unit) for unit in (named if isinstance(named, list) else ())
            )
            account = " ".join(str(entry.get("reason") or "").split())
            answered.append(
                f"- accepted-edits [{accepted_units}] -> accepted by "
                f"{entry.get('by') or 'unknown'}"
                f"{': ' + account if account else ''}"
            )
    lines = [
        (
            f"Scope: an earlier {rubric} review of this plan read it before these "
            f"units changed: {', '.join(units)}. Review those units. Read the rest "
            "for context only: it is unchanged since a review read it, or its "
            "change was judged not to need one. Raise a finding outside these "
            "units only when it would change the plan."
        ),
    ]
    if answered:
        lines.append(
            "Findings earlier reviews raised and how they were answered; do not "
            "raise one again unless the plan has since changed what it describes:"
        )
        lines.extend(answered[:SCOPE_ANSWERED_FINDINGS])
    material = _changed_material(
        project, plan_slug, plan=plan, uncovered=uncovered, prior=prior
    )
    if material:
        lines.append(material.rstrip())
    return "\n".join(lines) + "\n"


def finding_ids(record: Mapping[str, Any]) -> list[str]:
    """Return the ids of the findings a review record carries, in order.

    A finding is a mapping with an ``id``; one without an id cannot be answered
    or counted, so it is skipped rather than given an invented identity that
    would not survive a re-read of the same record.
    """
    findings = record.get("findings")
    if not isinstance(findings, list):
        return []
    ids: list[str] = []
    for finding in findings:
        if isinstance(finding, Mapping):
            found = str(finding.get("id") or "").strip()
            if found:
                ids.append(found)
    return ids


def _stored_response(
    record: Mapping[str, Any], finding: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The response stored for a finding, or ``None`` when it carries none.

    A finding's answer is keyed in the record's ``responses`` map by the
    finding's id, stripped of surrounding space — the same key
    :func:`finding_ids` reads. Every reader of an answer goes through here: the
    recurrence folds compare its ``action``, and the re-review scope shows its
    ``action`` and ``reason``. A record with no ``responses`` map, a finding
    with no id, or an id with no entry has no stored response, so all of them
    read a missing answer the same way.
    """
    responses = record.get("responses")
    if not isinstance(responses, Mapping):
        return None
    finding_id = str(finding.get("id") or "").strip()
    if not finding_id:
        return None
    response = responses.get(finding_id)
    return response if isinstance(response, Mapping) else None


def unanswered_findings(record: Mapping[str, Any]) -> list[str]:
    """Return the finding ids that carry no response yet.

    The dispatch gate keys on this: a review satisfies the gate when this list
    is empty. A response is present when it names an action; a response with no
    action is not an answer, so it does not close its finding.
    """
    responses = record.get("responses")
    answered = set(responses) if isinstance(responses, Mapping) else set()
    return [
        finding_id for finding_id in finding_ids(record) if finding_id not in answered
    ]


def _committed_copy_of(record: Mapping[str, Any]) -> Path | None:
    """The committed file a stored plan review already has, or ``None``.

    A promoted plan review lives in the project's committed tree, keyed by the
    review run that produced it. An answer written to a staging file would be
    skipped by every reader that prefers the committed copy — ``list_plan_reviews``
    lists a record held in both trees once, as the committed copy — so the answer
    is written where the reader reads. A review with no committed copy is not yet
    promoted and answers to staging as before.
    """
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    review_run_id = str(record.get("review_run_id") or "").strip()
    if not project or not plan_slug or not review_run_id:
        return None
    committed_root = _review_store.committed_review_root(project)
    if committed_root is None:
        return None
    path = plan_review_path(
        project,
        plan_slug,
        int(record.get("plan_version") or 0),
        committed_root=committed_root,
        review_run_id=review_run_id,
    )
    return path if path.is_file() else None


def record_response(
    record: Mapping[str, Any],
    finding_id: str,
    *,
    action: str,
    reason: str | None = None,
    by: str = "",
    when: str | None = None,
    commit: str | None = None,
    base_dir: str | Path | None = None,
    note: str = "",
) -> Path:
    """Answer one finding on a stored review and persist the updated record.

    ``action`` is ``acted``, ``declined``, ``carried`` or ``noted``. A decline
    must carry a one-line ``reason``: the decision makes the reason the record, so a
    reasonless decline is refused before anything is written — the stored file
    is left untouched and the raise names what was missing. A carried answer
    records every unit the finding blocks under ``sections``, and the first of
    them under ``section``, so a later dispatch of any of those sections reads
    it back and a reader that takes one unit still finds it under ``section``. The response is keyed by
    ``finding_id``, which must name a finding the record carries, so an answer
    can never attach to a finding nobody can read back. An ``acted`` answer also
    records the commit of the edit it answers for — named by ``commit`` or, when
    the caller names none, the newest commit touching the plan — so the coverage
    that answer earns carries its own evidence. An ``acted`` answer also carries
    its ``note``, the one- or two-sentence account of what the fix changed, so a
    reader of the answer learns what was done rather than only that something
    was; the note is stored on the response and read back by
    :func:`_stored_response`. That commit records beside it
    what it is evidence of: an answer given before its edit landed cites the
    plan's newest commit at that moment, which is recorded as the plan commit at
    answer time rather than presented as the edit's commit. The returned path is the
    record whose ``responses`` now carries the answer.

    A record that has been promoted is answered on its committed copy, which is
    committed in one commit, so the answer reaches every committed-first reader
    and is not left as a modified tracked file; a record not yet promoted is
    written to the staging store as before.
    """
    action_value = str(_ANSWER_OVERRIDE.get() or action or "").strip().lower()
    if action_value not in ANSWER_ACTIONS:
        raise ValueError(f"response action {action!r} is not one of {ANSWER_ACTIONS}")
    known = finding_ids(record)
    if str(finding_id) not in known:
        raise ValueError(
            f"finding {finding_id!r} is not on this review; known: {known}"
        )
    reason_value = str(reason or "").strip()
    if action_value == "declined" and not reason_value:
        raise ValueError("a declined finding needs a one-line reason")
    response = {
        "action": action_value,
        "reason": reason_value,
        "by": str(by or ""),
        "when": when or datetime.now(UTC).isoformat(),
    }
    # What the fix changed travels with the answer, so the next review brief
    # says what was done rather than only that something was. A caller that
    # names no note leaves the key out, which reads the same as an answer given
    # before the note was recorded.
    note_value = str(note or "").strip()
    if note_value:
        response["note"] = note_value
    if action_value == "carried":
        # A finding can block several sections, so every one is recorded. The
        # first stays under ``section`` for readers that take a single unit.
        blocked = finding_units(record, str(finding_id))
        response["sections"] = blocked
        response["section"] = blocked[0]
    elif action_value == "acted":
        # The edit is what the answer is evidence of, so the answer names the
        # commit that wrote it. A caller may name the commit outright; otherwise
        # the newest commit touching the plan is the edit the finding asked for.
        project = str(record.get("project") or "")
        plan_slug = str(record.get("plan_slug") or "")
        named = str(commit or "").strip()
        edit = named or _plan_head_commit(project, plan_slug, record.get("plan_path"))
        if edit:
            response["commit"] = edit
            landed = _commit_time(project, plan_slug, edit, record.get("plan_path"))
            answered_at = _answer_instant(str(response["when"]))
            if (
                not named
                and landed is not None
                and answered_at is not None
                and landed > answered_at
            ):
                # The cited commit landed after the answer was given, so it is
                # the plan's newest commit at answer time rather than evidence
                # of the fix the answer asks for.
                response["commit_basis"] = PLAN_COMMIT_AT_ANSWER
            else:
                response["commit_basis"] = EDIT_COMMIT
    # A carried answer hands the finding to a node; it is not an answer about
    # the plan's prose, so it never displaces one. A finding already answered
    # ``acted`` or ``declined`` keeps that answer: the earlier decision is the
    # record, and a later carry would otherwise erase it from the map the
    # dispatch gate reads while leaving it in the event list alone.
    earlier = _stored_response(record, {"id": str(finding_id)})
    if (
        action_value == CARRIED_ACTION
        and isinstance(earlier, Mapping)
        and str(earlier.get("action") or "").strip().lower() in RESPONSE_ACTIONS
    ):
        committed = _committed_copy_of(record)
        if committed is not None:
            return committed
        return store_plan_review(dict(record), base_dir=base_dir)
    updated = dict(record)
    responses = dict(updated.get("responses") or {})
    responses[str(finding_id)] = response
    updated["responses"] = responses
    # The answer is appended to an event list as well as written into the
    # latest-per-finding map. The map is what the dispatch gate reads, but it
    # rewrites an answer in place, so the history of what was answered and when
    # survives only here. The record's findings and every other body field are
    # carried through untouched: only these two keys move.
    events = list(updated.get(RESPONSE_EVENTS_KEY) or [])
    events.append({"finding": str(finding_id), **response})
    updated[RESPONSE_EVENTS_KEY] = events
    committed = _committed_copy_of(updated)
    if committed is not None:
        # The record is promoted: writing a modified staging file would leave the
        # answer invisible to every committed-first reader, so the committed copy
        # is rewritten and committed in one commit through the same helper a
        # promotion uses.
        _review_store.record_written(committed, updated)
        _commit_record_write(str(updated.get("project") or ""), committed)
        from reckon.crew.findings import note_record_written

        note_record_written(committed, project=str(updated.get("project") or ""))
        return committed
    return store_plan_review(updated, base_dir=base_dir)


def _accepted_edit_units(
    record: Mapping[str, Any], digests: Mapping[str, str]
) -> set[str]:
    """The units an acceptance on this review still covers at the present content.

    An entry covers a unit only while the digest it recorded is that unit's
    present digest: the edit it accepted is unchanged. A unit the entry does not
    name, and a unit whose content has moved since, are not covered by it.
    """
    covered: set[str] = set()
    entries = record.get(ACCEPTED_EDITS_KEY)
    if not isinstance(entries, list):
        return covered
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        recorded = entry.get("digests")
        if not isinstance(recorded, Mapping):
            continue
        named = entry.get("units")
        for unit in named if isinstance(named, list) else ():
            identity = str(unit)
            if identity in digests and recorded.get(identity) == digests[identity]:
                covered.add(identity)
    return covered


def _answered_edit_units(
    record: Mapping[str, Any],
    digests: Mapping[str, str],
    *,
    plan_path: str | Path | None = None,
) -> set[str]:
    """The units an ``acted`` answer covers, from the edit its answer cites.

    An answer names the units its finding blocks, and an answer given after its
    edit cites that edit's commit. The plan's copy of each named unit at that
    commit is the text the answer is evidence of, so a unit whose present digest
    equals the digest that copy holds is covered by this review; a unit that has
    moved since is not, because the later edit answers nothing the review
    raised.

    An answer that cites the plan's newest commit at answer time rather than the
    edit was given before its fix landed, so it is no evidence of a fix and
    covers nothing. Neither does a ``declined`` answer, which asks for no edit,
    nor a ``carried`` or ``noted`` one, which is not an answer about the plan's
    prose. A history that cannot be read covers nothing rather than guessing,
    and a unit the review never read is left to the caller's own checks.
    """
    covered: set[str] = set()
    responses = record.get("responses")
    if not isinstance(responses, Mapping):
        return covered
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    if not project or not plan_slug:
        return covered
    by_commit: dict[str, dict[str, str | None]] = {}
    for finding_id, response in responses.items():
        if not isinstance(response, Mapping):
            continue
        if str(response.get("action") or "").strip().lower() != "acted":
            continue
        if str(response.get("commit_basis") or "") != EDIT_COMMIT:
            continue
        commit = str(response.get("commit") or "").strip()
        if not commit:
            continue
        pending = [
            unit
            for unit in finding_units(record, str(finding_id), plan_path=plan_path)
            if unit in digests and unit not in covered
        ]
        if not pending:
            continue
        if commit not in by_commit:
            text = _plan_text_at(project, plan_slug, commit, plan_path=plan_path)
            by_commit[commit] = {} if text is None else _section_digests(text)
        answered = by_commit[commit]
        for unit in pending:
            if answered.get(unit) == digests[unit]:
                covered.add(unit)
    return covered


def _review_read_units(
    project: str, plan_slug: str, record: Mapping[str, Any]
) -> set[str]:
    """The units a stored review read, from its snapshot or its stored digests."""
    evidence = _snapshot_evidence(project, plan_slug, record)
    if evidence is not None:
        return set(evidence[1])
    stored = record.get("section_digests")
    return set(stored) if isinstance(stored, Mapping) else set()


def _acceptance_refusal(record: Mapping[str, Any]) -> str | None:
    """Why this review cannot carry an acceptance, or ``None`` when it can.

    One reader serves both the command that writes an acceptance and the dry
    run that reports one, so a dry run refuses for exactly the reasons the
    write refuses and cannot report an acceptance the write would reject.
    """
    if _review_is_incomplete(record):
        return (
            "a review marked incomplete covers nothing; compose the review the "
            "plan is owed instead of accepting edits against it"
        )
    outstanding = unanswered_findings(record)
    if outstanding:
        return (
            "every finding this review raised must be answered before its edits "
            f"are accepted; still unanswered: {', '.join(outstanding)}"
        )
    return None


def _acceptance_units(
    record: Mapping[str, Any],
    plan: Mapping[str, Any] | str | Path,
    *,
    base_dir: str | Path | None = None,
) -> tuple[list[str], dict[str, str]]:
    """The units an acceptance would cover, and every unit's present digest.

    The units are the ones the coverage predicate reports uncovered and this
    review read; a unit whose edit never reached this review, or whose content
    the predicate already covers, is not one an acceptance may claim.
    """
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    if not project or not plan_slug:
        raise ValueError("an accepted edit needs the review's project and plan")
    _records, uncovered, _changes = review_coverage(
        project, plan_slug, plan=plan, base_dir=base_dir
    )
    present = _section_digests(plan)
    read = _review_read_units(project, plan_slug, record)
    units = sorted(unit for unit in uncovered if unit in read and unit in present)
    if not units:
        raise ValueError(
            "nothing this review read has changed since it; there is no edit to accept"
        )
    return units, present


def acceptable_edit_units(
    record: Mapping[str, Any],
    *,
    plan: Mapping[str, Any] | str | Path,
    base_dir: str | Path | None = None,
) -> list[str]:
    """The units an acceptance would cover, without recording one.

    This is what a dry run reports. It raises exactly what
    :func:`accept_edits` raises, so a preview never promises an acceptance the
    write would refuse, and it writes nothing.
    """
    refusal = _acceptance_refusal(record)
    if refusal:
        raise ValueError(refusal)
    units, _present = _acceptance_units(record, plan, base_dir=base_dir)
    return units


def accept_edits(
    record: Mapping[str, Any],
    *,
    plan: Mapping[str, Any] | str | Path,
    reason: str,
    by: str = "",
    when: str | None = None,
    base_dir: str | Path | None = None,
) -> Path:
    """Record that the plan's edits since this review answer its findings.

    The units those edits changed are the ones the coverage predicate reports
    uncovered and this review read; each is recorded with the digest it held at
    acceptance, which is what a later edit moves. Coverage treats those units as
    this review's until that happens, so an edit that does no more than answer
    what the review asked for owes no review of its own. The entry carries the
    session that accepted it and its reason, so an accepted edit is never
    silent.

    It applies only when every finding the review raised is answered: an
    acceptance over a review still owed a decision would cover content nobody
    has ruled on. A review marked :data:`INCOMPLETE_STATUS` covers nothing, so
    accepting its edits would record a verdict that can never take effect; that
    is refused rather than stored.
    """
    reason_value = " ".join(str(reason or "").split())
    if not reason_value:
        raise ValueError("an accepted edit needs a one-line reason")
    refusal = _acceptance_refusal(record)
    if refusal:
        raise ValueError(refusal)
    project = str(record.get("project") or "").strip()
    units, present = _acceptance_units(record, plan, base_dir=base_dir)
    entry = {
        "by": str(by or ""),
        "when": when or datetime.now(UTC).isoformat(),
        "reason": reason_value,
        "units": units,
        "digests": {unit: present[unit] for unit in units},
    }
    updated = dict(record)
    accepted = list(updated.get(ACCEPTED_EDITS_KEY) or [])
    accepted.append(entry)
    updated[ACCEPTED_EDITS_KEY] = accepted
    committed = _committed_copy_of(updated)
    if committed is not None:
        _review_store.record_written(committed, updated)
        _commit_record_write(project, committed)
        return committed
    return store_plan_review(updated, base_dir=base_dir)


def declined_recurrence(
    *,
    base_dir: str | Path | None = None,
    threshold: int = RECURRENCE_THRESHOLD,
) -> dict[str, dict[str, Any]]:
    """Count, per finding type, the distinct plans whose author declined it.

    A finding type declined across ``threshold`` or more distinct plans is
    surfaced — the repeated decline means either the rubric or a practice is
    wrong, and the lead rules on it. Distinct plans are counted, not declines:
    two declines of one type in one plan are one plan's judgement, not
    recurrence, so the same plan contributes once whatever it carries. Each
    returns ``{plans, plan_count, surfaced}``.
    """
    declined: dict[str, set[str]] = {}
    for record in list_plan_reviews(base_dir=base_dir):
        findings = record.get("findings")
        if not isinstance(findings, list):
            continue
        plan_key = f"{record.get('project')}/{record.get('plan_slug')}"
        for finding in findings:
            if not isinstance(finding, Mapping):
                continue
            finding_type = str(finding.get("type") or "").strip()
            response = _stored_response(record, finding)
            if not finding_type or response is None:
                continue
            if str(response.get("action") or "").strip().lower() != "declined":
                continue
            declined.setdefault(finding_type, set()).add(plan_key)
    recurrence: dict[str, dict[str, Any]] = {}
    for finding_type in sorted(declined):
        plans = sorted(declined[finding_type])
        recurrence[finding_type] = {
            "plans": plans,
            "plan_count": len(plans),
            "surfaced": len(plans) >= threshold,
        }
    return recurrence


# ── Carried findings and the two-review burst cap ───────────────────────────
# A finding answered ``carried`` is not acted on in the plan: it is handed to
# the node that builds the section it is about, appended to that node's
# done-when, and checked there by the landed-work review like any other clause.
# The alternative — answering in the plan — reopens the review gate, whose next
# review raises the next finding, so a section can loop. The heading a carried
# finding is delivered under, and the number of composed reviews one edit burst
# of a unit may spend before its open findings must be answered instead.
CARRIED_HEADING = "Carried review findings:"
MAX_REVIEWS_PER_EDIT = 2

# The answer verbs read ``--acted`` and ``--declined`` into one call that
# records ``acted`` or ``declined``; a carried answer is the third action and
# reaches the same resolution through this override rather than a second copy
# of it.
_ANSWER_OVERRIDE: ContextVar[str | None] = ContextVar(
    "plan_review_answer_override", default=None
)


@contextmanager
def answering_as(action: str) -> Iterator[None]:
    """Record the next answers on this thread as ``action``.

    The answer verb resolves the covering review, refuses an ambiguous one and
    writes the response in one place. A caller that answers a finding in a
    different way reuses that resolution and names its action here, so the
    covering-review rules exist once.
    """
    token = _ANSWER_OVERRIDE.set(action)
    try:
        yield
    finally:
        _ANSWER_OVERRIDE.reset(token)


# Answers written inside this region are committed together rather than one
# commit each. A pass that answers the notes of a composed review writes them
# all in one turn, and one commit per answer puts a dozen commits in a
# project's history for one reflex action.
_DEFERRED_RECORD_COMMITS: ContextVar[list[Path] | None] = ContextVar(
    "plan_review_deferred_record_commits", default=None
)


@contextmanager
def _deferring_record_commits() -> Iterator[list[Path]]:
    """Hold the record paths a block would commit, so the caller commits once."""
    pending: list[Path] = []
    token = _DEFERRED_RECORD_COMMITS.set(pending)
    try:
        yield pending
    finally:
        _DEFERRED_RECORD_COMMITS.reset(token)


def _commit_record_write(project: str, path: Path) -> None:
    """Commit one answered record, or hold it when the block defers commits."""
    pending = _DEFERRED_RECORD_COMMITS.get()
    if pending is not None:
        pending.append(Path(path))
        return
    _review_store.commit_record_write(project, path)


def _commit_record_writes_once(project: str, paths: Iterable[Path]) -> int:
    """Commit every answered record under one commit, and return how many.

    Only the records that live in the project's committed tree are committed
    here, which is the same filter a single answer applies: a staging record is
    not a tracked file and is left where the host store keeps it. A commit that
    fails leaves nothing staged, and the caller records it as the pass's
    failure rather than losing the answers already on disk.
    """
    committed = _review_store.committed_review_root(project)
    if committed is None:
        return 0
    root = Path(committed).resolve()
    inside: list[Path] = []
    for path in paths:
        try:
            Path(path).resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        inside.append(Path(path))
    if not inside:
        return 0
    from reckon import ledger

    ledger._commit_state_write(
        project,
        "fix(review): note the findings a composed review would not act on",
        "Answer the would-not-change findings of a plan review the reflex "
        "composed, in one commit for the whole pass.",
        inside,
        "review",
    )
    return len(inside)


def _line_unit_map(text: str) -> dict[int, str]:
    """Map each 1-based line number of a plan document to the unit it belongs to.

    A section's extent comes from the same structural spans the prose reader
    attributes text with, so a line inside a section's heading-to-next-heading
    span belongs to that section and a line outside every section belongs to
    the document unit. The map is what turns a finding's ``<path>:<line>``
    anchor into the unit the finding is about.
    """
    return {
        number: identity
        for number, (identity, _line) in enumerate(_unit_line_pairs(text), start=1)
    }


def _reviewed_plan_text(
    record: Mapping[str, Any], plan_path: str | Path | None = None
) -> str | None:
    """The plan file's text as the review read it, else its text now.

    A finding's anchor line was written against the bytes the reviewer read, so
    the reviewed commit is asked for first and the current file is the fallback
    for a record with no resolvable commit — an uncommitted plan, or a project
    with no checkout the plan resolves in. Both answer ``None`` rather than a
    guessed unit when neither text is readable.
    """
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    if not project or not plan_slug:
        return None
    commit = plan_commit_for(
        project,
        plan_slug,
        str(record.get("reviewed_blob_sha") or ""),
        plan_path=plan_path,
    )
    if commit:
        text = _plan_text_at(project, plan_slug, commit, plan_path=plan_path)
        if text is not None:
            return text
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    try:
        return location[1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


_SECTION_REFERENCE_GRAMMAR = (
    rf"§\s*({_plan_html.SECTION_NUMBER_PATTERN})"
    rf"|(?<![0-9A-Za-z_])s({_plan_html.SECTION_NUMBER_PATTERN})(?![0-9])"
)
_SECTION_REFERENCE = re.compile(_SECTION_REFERENCE_GRAMMAR)


def _fragment_unit(anchor: str) -> str | None:
    """The unit an anchor's ``#<name>`` fragment names, or ``None``.

    A fragment is written in whatever spelling the plan author used, so it is
    resolved through the parser's own identity derivation: ``#Delivery``
    addresses the section whose record id is ``delivery``, exactly as
    ``<h2 id="Delivery">`` does.
    """
    named = re.search(r"#([A-Za-z0-9][A-Za-z0-9_.-]*)\s*$", anchor or "")
    return _plan_html.section_record_id(named.group(1)) if named else None


def _line_locator(anchor: str) -> int | None:
    """The 1-based line an anchor names, or ``None`` when it names no line."""
    locator = re.search(r":(\d+)\s*$", anchor or "")
    return int(locator.group(1)) if locator else None


def _anchor_path(anchor: str) -> str:
    """The file part of a ``<path>:<line>`` or ``<path>#<unit>`` anchor."""
    return re.split(r"[:#]", str(anchor or ""), maxsplit=1)[0].strip()


def _anchor_names_plan(
    record: Mapping[str, Any], anchor: str, plan_path: str | Path | None
) -> bool:
    """Whether a line anchor names the plan file itself.

    Only the plan file's own lines have the section spans a line number is
    resolved through. A line number in a source file is that file's line, and a
    source file's line 567 says nothing about the plan's section 66.
    """
    named = _anchor_path(anchor).replace("\\", "/")
    if not named:
        return False
    location = _plan_location(
        str(record.get("project") or "").strip(),
        str(record.get("plan_slug") or "").strip(),
        plan_path,
    )
    if location is None:
        return False
    _repo, path, relative = location
    candidates = {str(path).replace("\\", "/"), relative.replace("\\", "/")}
    if "/" not in named:
        candidates = {candidate.rsplit("/", 1)[-1] for candidate in candidates}
    return any(
        named == candidate or named.endswith("/" + candidate.lstrip("/"))
        for candidate in candidates
    )


def _section_references(text: str | None) -> list[str]:
    """The section record ids a finding's text names, in the order it names them.

    Every spelling is resolved through the parser's identity derivation, so a
    dotted sub-section reference and its hyphenated record id are one section.
    """
    units: list[str] = []
    for match in _SECTION_REFERENCE.finditer(text or ""):
        unit = _plan_html.section_record_id("§" + (match.group(1) or match.group(2)))
        if unit not in units:
            units.append(unit)
    return units


def _section_identities(text: str | None) -> set[str] | None:
    """The record ids of the sections the reviewed snapshot carries.

    ``None`` when there is no readable snapshot, which is the answer that
    filters nothing: a name cannot be checked against sections nobody can see.
    """
    if text is None:
        return None
    return {
        heading.identity
        for heading in _plan_html.plan_headings(text)
        if heading.level == 2 and heading.identity and not heading.machinery
    }


def _units_named_in(text: str | None, known: set[str] | None) -> list[str]:
    """The sections a finding's text names, or the document unit when it names none.

    A finding anchored outside the plan has no line to resolve, so the sections
    it blocks are the ones it says it is about — the ones the plan actually
    carries, since a name that resolves to no section there blocks nothing. One
    that names none is about the document as a whole, which blocks every section
    rather than no section.
    """
    units = [
        unit for unit in _section_references(text) if known is None or unit in known
    ]
    return units or [DOCUMENT_UNIT]


def _finding_units(
    record: Mapping[str, Any],
    finding: Mapping[str, Any],
    *,
    plan_path: str | Path | None = None,
    reviewed_text: Callable[[], str | None] | None = None,
) -> list[str]:
    """Every unit a finding blocks, in the order its anchor and text name them.

    An anchor naming ``#<unit>`` blocks that unit outright. A line anchor
    blocks the section that line falls in only when it names the plan file
    itself: the reviewed snapshot's spans are the plan's, so a line number in a
    source file resolves to nothing of the plan's. A finding anchored in
    another file, at a line the plan's sections do not cover, or with no line
    at all blocks the sections its own text names, and one that names none
    belongs to the document unit, which blocks every section.
    """
    anchor = str(finding.get("anchor") or "")
    named = _fragment_unit(anchor)
    if named:
        return [named]
    if not _anchor_path(anchor):
        return [DOCUMENT_UNIT]
    finding_text = str(finding.get("text") or "")
    names = _section_references(finding_text)
    read = reviewed_text or (lambda: _reviewed_plan_text(record, plan_path))
    locator = _line_locator(anchor)
    if locator is not None and _anchor_names_plan(record, anchor, plan_path):
        text = read()
        unit = _line_unit_map(text).get(locator) if text is not None else None
        if unit:
            return [unit]
        if not names:
            return [DOCUMENT_UNIT]
        return _units_named_in(finding_text, _section_identities(text))
    if not names:
        return [DOCUMENT_UNIT]
    return _units_named_in(finding_text, _section_identities(read()))


def _memoised_reviewed_text(
    record: Mapping[str, Any],
    reviewed_text: Callable[[], str | None] | None,
    plan_path: str | Path | None,
) -> Callable[[], str | None]:
    """A reviewed-text reader that walks the plan's history at most once."""
    cache: list[str | None] = []

    def read() -> str | None:
        if not cache:
            cache.append(
                reviewed_text()
                if reviewed_text is not None
                else _reviewed_plan_text(record, plan_path)
            )
        return cache[0]

    return read


def _acted_findings(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The findings this review raised that carry a stored response of ``acted``.

    An ``acted`` answer is the review saying what the plan must change, so these
    are the findings whose unit and type the review has already spoken about. A
    finding answered ``declined``, or left unanswered, asked for no change and is
    absent here. The response is keyed by the finding's id, the same key
    :func:`unanswered_findings` reads.
    """
    findings = record.get("findings")
    if not isinstance(findings, list):
        return []
    acted: list[Mapping[str, Any]] = []
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        response = _stored_response(record, finding)
        if response is None:
            continue
        if str(response.get("action") or "").strip().lower() != "acted":
            continue
        acted.append(finding)
    return acted


def _acted_finding_types(record: Mapping[str, Any]) -> set[str]:
    """The types a review raised whose finding carries a stored response of ``acted``.

    A type counts only when one of its findings was answered with the ``acted``
    action: a type raised and declined, or raised and left unanswered, is not an
    act, so it is absent here.
    """
    return {
        str(finding.get("type") or "").strip()
        for finding in _acted_findings(record)
        if str(finding.get("type") or "").strip()
    }


def _acted_finding_units(
    record: Mapping[str, Any],
    *,
    covered: Iterable[str] = (),
    reviewed_text: Callable[[], str | None] | None = None,
) -> set[str]:
    """The units whose findings this review raised and was answered ``acted`` on.

    The unit is the one the finding's anchor names, so a line anchor resolves
    against the text the review read exactly as a carried answer resolves it.
    Reading that text walks the plan's history, so it is asked for only when a
    line anchor needs it — an anchor naming its section outright resolves
    without it — and a unit already covered is dropped before that read, since
    the caller only consults this set for a unit no digest has covered.
    """
    done = frozenset(covered)
    text = _memoised_reviewed_text(record, reviewed_text, None)
    units: set[str] = set()
    for finding in _acted_findings(record):
        for unit in _finding_units(record, finding, reviewed_text=text):
            if unit not in done:
                units.add(unit)
    return units


def finding_units(
    record: Mapping[str, Any],
    finding_id: str,
    *,
    plan_path: str | Path | None = None,
) -> list[str]:
    """Every unit the named finding blocks, the first being its primary unit.

    A finding can block more than one section: one anchored in a source file
    blocks each section its text names. A finding nobody can read back blocks
    the document unit, which blocks every section — the conservative answer for
    an id the record does not carry.
    """
    finding = _finding_by_id(record, finding_id)
    if finding is None:
        return [DOCUMENT_UNIT]
    return _finding_units(record, finding, plan_path=plan_path)


def finding_unit(
    record: Mapping[str, Any],
    finding_id: str,
    *,
    plan_path: str | Path | None = None,
) -> str:
    """The first unit the named finding blocks, as a carried answer records it.

    An anchor that names its section outright resolves without reading the
    reviewed text, so it costs no git lookup; only a line anchor into the plan
    file is resolved against the text the review read.
    """
    return finding_units(record, finding_id, plan_path=plan_path)[0]


def _observation_ids(
    record: Mapping[str, Any],
    reviewed_text: Callable[[], str | None],
    *,
    plan_path: str | Path | None = None,
) -> set[str]:
    """The record's findings that fall on units this review did not trace.

    A re-review is composed for the units an edit left uncovered, so a finding
    it raises on a unit an earlier review already covers is about content the
    round was not asked to judge: an observation rather than a finding. A
    review that traced no unit read the whole plan, and every finding is then
    its own. A finding on the document unit is never an observation, because
    the document unit is about the plan as a whole, which every review reads.
    A finding whose units cannot be read is left a finding, the conservative
    direction.
    """
    traced = _traced_units(record)
    if not traced:
        return set()
    observed: set[str] = set()
    for finding_id in finding_ids(record):
        finding = _finding_by_id(record, finding_id)
        if finding is None:
            continue
        units = _finding_units(
            record, finding, plan_path=plan_path, reviewed_text=reviewed_text
        )
        if DOCUMENT_UNIT in units or any(unit in traced for unit in units):
            continue
        observed.add(finding_id)
    return observed


def observation_findings(
    record: Mapping[str, Any],
    *,
    plan_path: str | Path | None = None,
) -> list[str]:
    """The record's findings on the units this review was not composed for.

    These are listed with the review and can be acted on or carried, but they
    ask for no change to the content the round was asked to read, so the
    dispatch gate does not count them as unanswered.
    """
    text = _memoised_reviewed_text(record, None, plan_path)
    observed = _observation_ids(record, text, plan_path=plan_path)
    return [finding_id for finding_id in finding_ids(record) if finding_id in observed]


def unanswered_findings_by_unit(
    record: Mapping[str, Any],
    *,
    plan_path: str | Path | None = None,
) -> dict[str, list[str]]:
    """The record's unanswered findings, grouped by every unit they block.

    A finding appears under each unit it blocks, so a finding naming two
    sections holds both and a finding naming none appears under the document
    unit, which holds every section. A finding the review raised on a unit it
    did not trace is an observation (:func:`observation_findings`) and is
    absent here: it did not ask for a change to the content under review, so
    it holds nothing. The reviewed plan text is read at most once however many
    line anchors the record carries.
    """
    text = _memoised_reviewed_text(record, None, plan_path)
    observed = _observation_ids(record, text, plan_path=plan_path)
    grouped: dict[str, list[str]] = {}
    for finding_id in unanswered_findings(record):
        if finding_id in observed:
            continue
        finding = _finding_by_id(record, finding_id)
        units = (
            _finding_units(record, finding, plan_path=plan_path, reviewed_text=text)
            if finding is not None
            else [DOCUMENT_UNIT]
        )
        for unit in units:
            ids = grouped.setdefault(unit, [])
            if finding_id not in ids:
                ids.append(finding_id)
    return grouped


def _review_order(record: Mapping[str, Any]) -> tuple[int, str]:
    """The (plan version, stamp) a stored review is ordered by, oldest first.

    A design review and a content review of one plan version are told apart by
    the moment each was stored, and reviews of successive versions by the
    version integer, so ordering on both lists the newest review last whatever
    order the store handed the records out in.
    """
    try:
        version = int(record.get("plan_version") or 0)
    except (TypeError, ValueError):
        version = 0
    return (version, str(record.get("timestamp") or ""))


def review_name(record: Mapping[str, Any]) -> str:
    """Return the id a stored review is named by, or an empty string.

    A review is named by the run that produced it. A hand-written record that
    carries no review run is named by the stem of the file it was read from, so
    a reader that must say which review raised a finding has a name for every
    record the store can hold.
    """
    name = str(record.get("review_run_id") or record.get("run_id") or "").strip()
    if name:
        return name
    return Path(str(record.get("review_path") or "")).stem


def unanswered_by_review(
    project: str,
    plan_slug: str,
    *,
    plan_path: str | Path | None = None,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Every live review's unanswered findings, each row naming its review.

    A plan can owe an answer on more than one stored review: a design review's
    findings stay live while a content review stored later reads the content
    about to be built. The plan-review view answers what the plan still owes, so
    it lists every stored review of the plan that still gates a section, not
    only the newest, and each row names the review the finding ids are answered
    on.

    A review still gates a section while its derived lifecycle is hot, which is
    the same predicate the dispatch gate reads; a landed or superseded review's
    findings are the archive and are not listed, so the view and the refusal
    cannot disagree about what is owed. The ids are the findings that block a
    unit, read through :func:`unanswered_findings_by_unit`, so a finding raised
    on a unit the review did not trace holds nothing and is not listed. Rows are
    newest review first.
    """
    from reckon.crew import review_lifecycle

    records = list_plan_reviews(project, plan_slug, base_dir=base_dir)
    if not records:
        return []
    path: Path | None = None
    state: Mapping[str, Any] | None = None
    if plan_path is not None and str(plan_path).strip():
        candidate = Path(plan_path)
        if candidate.is_file():
            path = candidate
            try:
                state = _as_state(candidate)
            except (OSError, ValueError):
                state = None
    rows: list[dict[str, Any]] = []
    for record in sorted(records, key=_review_order):
        if not review_lifecycle.is_hot(
            record, plan_state=state, later_records=records
        ):
            continue
        blocked = unanswered_findings_by_unit(record, plan_path=path)
        ids: list[str] = []
        for unit in sorted(blocked):
            for finding_id in blocked[unit]:
                if finding_id not in ids:
                    ids.append(finding_id)
        if not ids:
            continue
        rows.append(
            {
                "review_run_id": review_name(record),
                "rubric": str(record.get("rubric") or ""),
                "design": is_design_review(record),
                "plan_version": int(record.get("plan_version") or 0),
                "finding_ids": ids,
            }
        )
    rows.reverse()
    return rows


def _finding_by_id(
    record: Mapping[str, Any], finding_id: str
) -> Mapping[str, Any] | None:
    """The finding the id names, or ``None`` when the record carries none."""
    findings = record.get("findings")
    if not isinstance(findings, list):
        return None
    wanted = str(finding_id).strip()
    for finding in findings:
        if (
            isinstance(finding, Mapping)
            and str(finding.get("id") or "").strip() == wanted
        ):
            return finding
    return None


def _carried_records(
    project: str,
    plan_slug: str,
    *,
    base_dir: str | Path | None = None,
    plan_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """The stored reviews of one plan whose answers a dispatch of it may read.

    A carried answer is written on the review that raised the finding, which is
    the newest content review or, for a design finding answered after a later
    content review landed, the plan's one design review. Both are read, newest
    first, so a finding carried on either reaches the section it is about and a
    finding present on both is delivered once.
    """
    records: list[dict[str, Any]] = []
    newest: Mapping[str, Any] | None = None
    if plan_path is not None:
        try:
            newest = read_plan_review(
                project, plan_slug, plan=Path(plan_path), base_dir=base_dir
            )
        except (OSError, ValueError, KeyError):
            newest = None
    if newest is None:
        newest = read_plan_review(project, plan_slug, base_dir=base_dir)
    design = newest_design_review(project, plan_slug, base_dir=base_dir)
    records.extend(
        dict(candidate)
        for candidate in (newest, design)
        if isinstance(candidate, Mapping)
    )
    return records


def carried_findings_for_section(
    project: str,
    plan_slug: str,
    section: str,
    *,
    base_dir: str | Path | None = None,
    plan_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """The findings carried to one unit, in the order they were answered.

    Each returned row carries the finding's ``id``, ``text`` and ``anchor`` plus
    the stored ``response``. A finding carried to another unit is not returned:
    the dispatch of one section carries only what its own readers answered
    about it, so a finding is delivered where the reviewer raised it and never
    into an unrelated section's brief.
    """
    wanted = str(section or "").strip()
    if not wanted:
        return []
    carried: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in _carried_records(
        project, plan_slug, base_dir=base_dir, plan_path=plan_path
    ):
        responses = record.get("responses")
        if not isinstance(responses, Mapping):
            continue
        for finding_id, response in responses.items():
            if not isinstance(response, Mapping):
                continue
            if str(response.get("action") or "").strip().lower() != "carried":
                continue
            recorded = response.get("sections")
            units = (
                [str(unit) for unit in recorded]
                if isinstance(recorded, list) and recorded
                else [str(response.get("section") or DOCUMENT_UNIT)]
            )
            if wanted not in units:
                continue
            if finding_id in seen:
                continue
            seen.add(finding_id)
            finding = _finding_by_id(record, finding_id)
            carried.append(
                {
                    "id": str(finding_id),
                    "text": str((finding or {}).get("text") or "").strip(),
                    "anchor": str((finding or {}).get("anchor") or "").strip(),
                    "response": dict(response),
                }
            )
    return carried


def with_carried_findings(done_when: str, findings: Iterable[Mapping[str, Any]]) -> str:
    """Append carried findings to a node's done-when under their own heading.

    The heading is the marker a reviewer reads the carried clauses by, and a
    finding is appended once: a done-when that already names its id is
    returned unchanged, which keeps a re-dispatch or a queue edit from
    accumulating a second copy. A different finding carried later joins the
    same heading rather than being dropped, so two findings carried across two
    dispatches both reach the node.
    """
    rows = [row for row in findings if str(row.get("text") or "").strip()]
    if not rows:
        return done_when
    text = str(done_when or "").rstrip()
    present = CARRIED_HEADING in text
    known: set[str] = set()
    if present:
        tail = text.split(CARRIED_HEADING, 1)[1]
        for line in tail.splitlines():
            stripped = line.strip()
            if stripped.startswith("-") and ":" in stripped:
                known.add(stripped[1:].split(":", 1)[0].strip())
    fresh = [row for row in rows if str(row.get("id") or "").strip() not in known]
    if not fresh:
        return done_when
    lines = [
        f"- {row.get('id')}: {str(row.get('text') or '').strip()}" for row in fresh
    ]
    if present:
        return f"{text}\n" + "\n".join(lines)
    block = "\n".join([CARRIED_HEADING, *lines])
    return f"{text}\n\n{block}" if text else block


def _plan_revision(record: Mapping[str, Any]) -> str:
    """The plan content revision a stored review read, as one comparable token.

    The whole-plan fingerprint is the revision a review of the plan names; a
    record that predates it falls back to the reviewed blob and then to the
    plan version. A record naming none of them gets an empty token, which
    groups it with every other unnameable record rather than inventing a
    revision — grouping can only make the count smaller, so an unreadable
    record can never add a refusal.
    """
    return (
        str(record.get("plan_fingerprint") or "").strip()
        or str(record.get("reviewed_blob_sha") or "").strip()
        or str(record.get("plan_version") or "").strip()
    )


def _burst_records(
    project: str,
    *,
    base_dir: str | Path | None,
    records: Iterable[Mapping[str, Any]] | None,
) -> Iterable[Mapping[str, Any]]:
    """The stored reviews a burst check reads, listed once when none are given.

    A whole-plan burst check asks the same question of every unit, so a caller
    holding one listing passes it rather than making the store re-list itself
    per unit: a plan of twenty-eight sections otherwise reads a project's
    thousand stored reviews twenty-eight times to answer once.
    """
    if records is not None:
        return records
    return list_plan_reviews(project, base_dir=base_dir)


def reviews_for_unit_burst(
    project: str,
    plan_slug: str,
    unit: str,
    *,
    rubric: str = CONTENT_RUBRIC,
    base_dir: str | Path | None = None,
    plan_path: str | Path | None = None,
    records: Iterable[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The stored reviews that read one unit at the digest it carries now.

    A unit's digest is its authored prose, so two reviews of the same digest
    are two reviews of one edit burst and a fresh edit — a new digest — starts
    its count again. The whole-plan fingerprint counts as a review of every
    unit when it matches, because a review that read the whole document read
    that unit too.

    Only reviews of the rubric asked about count: a design review and a
    content review are two different reads, and neither spends the other's
    budget.

    A burst is bounded to one plan revision: only the reviews that read the
    same revision as the newest one carrying the unit's digest are counted. A
    unit whose prose has not changed survives many revisions of the plan around
    it, and a review of the plan after those later edits did not read that unit
    again — only the units its change touched. Counting one review per revision
    made a long-lived plan's unchanged sections refuse every composition the
    plan ever asked for, which is the defect this bound exists to prevent.
    """
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return []
    try:
        text = location[1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    digests, previous_digests = _unit_digest_forms(text)
    if unit not in digests:
        return []
    wanted = {digests[unit], previous_digests[unit]}
    whole = {_digest(digests), _digest(previous_digests)}
    hits: list[dict[str, Any]] = []
    for record in _burst_records(project, base_dir=base_dir, records=records):
        if record.get("plan_slug") != plan_slug:
            continue
        if not counts_for_rubric(record, rubric):
            continue
        if record.get("plan_fingerprint") in whole:
            # A whole-plan cover reads every unit. A scoped one read the whole
            # document but traced only the units it names, so it counts for
            # this unit only when this unit is one of them.
            traced = _traced_units(record)
            if not traced or unit in traced:
                hits.append(record)
                continue
        per_unit = record.get("section_digests")
        traced = _traced_units(record)
        if traced and unit not in traced:
            continue
        if isinstance(per_unit, Mapping) and per_unit.get(unit) in wanted:
            hits.append(record)
    # Order by the stamp the store writes. ``store_plan_review`` stamps
    # ``timestamp`` on every record; ``dispatched_at`` is carried only by a
    # committed record, so sorting on it alone leaves every key equal and makes
    # "newest" whichever record the listing happened to return last.
    hits.sort(
        key=lambda record: (
            str(record.get("timestamp") or ""),
            int(record.get("plan_version") or 0),
        )
    )
    if not hits:
        return []
    revision = _plan_revision(hits[-1])
    return [record for record in hits if _plan_revision(record) == revision]


def review_burst_refusal(
    project: str,
    plan_slug: str,
    unit: str,
    *,
    rubric: str = CONTENT_RUBRIC,
    base_dir: str | Path | None = None,
    plan_path: str | Path | None = None,
    records: Iterable[Mapping[str, Any]] | None = None,
) -> str | None:
    """The refusal a third review of one edit burst of a unit must carry, or None.

    A unit reviewed :data:`MAX_REVIEWS_PER_EDIT` times under one rubric for the
    same digest has had the reviews its edit owed; a further composed review
    would raise the next finding against prose that has already been reviewed
    twice, which is the loop the cap exists to stop. The refusal names the open
    findings the caller must carry or decline, because answering them — not
    reviewing again — is what closes the unit for dispatch.

    This is the per-unit predicate, and it judges the unit it is asked about
    under the rubric asked about. :func:`compose_burst_refusal` decides which
    units a composition is asked about: only those the composed review would
    read, so a unit a stored review already covers never reaches here.

    A finding is open only when no stored review of the plan answers it. An
    answer is written to the record the answering command resolved, which need
    not be the record the cap counted: a finding raised by an earlier review of
    the same burst is answered on that review, so reading answers from the
    counted record alone names a finding the author has already answered and no
    answer command can clear. For the same reason the answers are read from
    every stored review of the plan rather than from the counted ones alone: an
    answer to a content finding may sit on the design record, and vice versa.
    """
    hits = reviews_for_unit_burst(
        project,
        plan_slug,
        unit,
        rubric=rubric,
        base_dir=base_dir,
        plan_path=plan_path,
        records=records,
    )
    if len(hits) < MAX_REVIEWS_PER_EDIT:
        return None
    answered: set[str] = set()
    for record in _burst_records(project, base_dir=base_dir, records=records):
        if record.get("plan_slug") != plan_slug:
            continue
        responses = record.get("responses")
        if not isinstance(responses, Mapping):
            continue
        for finding_id, response in responses.items():
            if (
                isinstance(response, Mapping)
                and str(response.get("action") or "").strip()
            ):
                answered.add(str(finding_id))
    open_ids: list[str] = []
    for record in hits:
        for finding_id in unanswered_findings(record):
            if finding_id not in open_ids and finding_id not in answered:
                open_ids.append(finding_id)
    named = ", ".join(open_ids) if open_ids else "none"
    return (
        f"unit {unit} of {project}:{plan_slug} has had {len(hits)} reviews for "
        f"this edit, and a third is refused; carry or decline its open "
        f"findings: {named}"
    )


def compose_burst_refusal(
    project: str,
    plan_slug: str,
    *,
    rubric: str = CONTENT_RUBRIC,
    base_dir: str | Path | None = None,
    plan_path: str | Path | None = None,
    records: Iterable[Mapping[str, Any]] | None = None,
    coverage: tuple[list[dict[str, Any]], set[str], dict[str, float | None]]
    | None = None,
) -> str | None:
    """The refusal a composed plan review must carry, or None.

    A composed review reads the units the plan is still owed a review of —
    those :func:`review_coverage` reports uncovered — and no others, so the cap
    is judged for exactly those units. A section no edit has touched since a
    stored review covered it is not read again, and counting its stored reviews
    would refuse every composition of a long-lived plan: the first version of
    this cap counted forty-six stored reviews of one unchanged section and
    refused a plan that had been reviewed more than twice. The units are taken
    from coverage for that reason, and the reviews counted are those of the
    rubric being composed, so a plan's one design review beside one content
    review leaves the content review still owed.

    The sections are checked before the document unit so the refusal names the
    tightest limit first.
    """
    location = _plan_location(project, plan_slug, plan_path)
    if location is None:
        return None
    path = location[1]
    # Coverage, not the unit list: a composed review reads only the units the
    # plan still owes one, so only those can be over their limit.
    _contributing, uncovered, _change = (
        coverage
        if coverage is not None
        else review_coverage(project, plan_slug, plan=path, base_dir=base_dir)
    )
    if not uncovered:
        return None
    units = sorted(unit for unit in uncovered if unit != DOCUMENT_UNIT)
    if DOCUMENT_UNIT in uncovered:
        units.append(DOCUMENT_UNIT)
    # One listing for every unit: the question is the same for each and the
    # store is the expensive part.
    listed = (
        records
        if records is not None
        else list_plan_reviews(project, plan_slug, base_dir=base_dir)
    )
    for unit in units:
        refusal = review_burst_refusal(
            project,
            plan_slug,
            unit,
            rubric=rubric,
            base_dir=base_dir,
            plan_path=path,
            records=listed,
        )
        if refusal:
            return refusal
    return None


def _review_launch_kind(project: str) -> str:
    """How a composed review of this project is launched, or empty if unknown.

    The review role resolves to its backend through the routing the dispatch
    itself uses, overlays included, so a refusal answered before composition
    speaks for the launch that will carry it. An unreadable configuration
    answers empty: the review is then left to the verb, which reports the
    configuration it could not resolve rather than a delivery condition nobody
    measured.
    """
    from reckon import flight
    from reckon.crew import routing
    from reckon.crew.node import CrewError

    try:
        config = flight.resolve(project=project).config or {}
        _backend_name, backend = routing.resolve_role(config, "review")
    except (flight.FlightConfigError, OSError, CrewError):  # the verb reports
        return ""
    return str(backend.get("launch") or "")


def session_delivery_refusal(project: str, session: str) -> str | None:
    """The refusal a review of this session would meet once composed, or None.

    A plan review composes its brief, plan snapshot and sidecar into the plan's
    report directory before the dispatch that carries it away, and the dispatch
    is the first place a session's delivery is judged. So a session that would
    hear nothing was refused only after its report directory had been written:
    a composition refused that way leaves the directory behind when the caller
    stops before the dispatch can discard it, and the next attempt reads a
    report that no run backs.

    The conditions answered here are the session's own — no follower registered
    for it, a registered follower that is not delivering. The project's producer
    is a separate, project-global condition that
    :func:`_unmet_follower_conditions` also reports; it is judged where it is
    measured, at dispatch, so this refusal answers only for the session it is
    asked about.

    A session is judged only where the dispatch judges it: a backend that does
    not launch a command of its own — the calling harness's in-harness launch —
    has no follower to deliver to, so its dispatch refuses only for the
    project's producer and a review composed for it is not refused here. An
    unnamed session is left to the verb, which names the missing flag.

    Returns the text of the refusal the dispatch would raise, built by the same
    chooser the dispatch uses, so a caller reads one wording whichever stage
    refuses it.
    """
    from reckon.crew.dispatch_watch import (
        _FollowerAdmissionUnmet,
        _unmet_follower_conditions,
    )

    if not str(session or "").strip():
        return None
    if _review_launch_kind(project) != "cli":
        return None
    watch = runs.watch_state(project, session=session)
    conditions = _unmet_follower_conditions(
        project,
        {**watch, "watcher_live": True},
        session=session,
    )
    if not conditions:
        return None
    return str(
        _FollowerAdmissionUnmet(project, watch, session=session, conditions=conditions)
    )


# ── The composition a quiet plan owes, and its would-not-change answers ─────
# A coordinator must remember to compose a content review after authoring a
# plan, and one paused at a rate limit cannot. The producer pass composes the
# review such a plan owes on its own, and answers the findings its reviewer
# marked as not changing the plan, so the coordinator is woken only for the
# findings that would change it.
#
# The composition is scoped to an authoring burst on purpose. A pass that
# composed for every plan owing a review reviewed plans nobody was editing —
# one last changed eleven days earlier — under whichever session happened to
# run the sweep, so the findings landed in a coordinator's lap for a document
# it had not touched. A plan is the reflex's to review only while its author is
# still working on it and a run on it is recent enough to name that author.

# The plan must have been left alone this long before its review is composed.
# A coordinator authors a plan over several minutes, and a review composed
# between two edits reads half a document and raises findings against prose
# the author was about to replace.
PLAN_REVIEW_QUIET_SECONDS = 600

# The age past which a plan's edit is no longer an authoring burst. A plan left
# alone for a day is one its coordinator has finished with or moved away from,
# and a review of it would be read by nobody: it is the coordinator's to
# compose, with ``/reckon-build``, when it returns to the plan.
PLAN_REVIEW_BURST_SECONDS = 24 * 60 * 60

# The most plans one pass weighs. The pass runs on the follower's sweep, so its
# cost is a bound on the whole watch loop rather than on one review: weighing a
# single plan against the live store costs about twenty seconds, because the
# burst refusal and the standing-run reader each consult the store, so the
# budget is one plan per pass.
PLAN_REVIEW_PASS_LIMIT = 1

# How long a plan the pass did not weigh is left alone before it is weighed
# again. A plan filed unweighed here is one whose last visit answered "not this
# pass" — the limit was spent, another plan composed, or its own reason was one
# that can clear by itself — so the reason is revisited on a timer rather than
# by reading the plan on every tick. The interval is the quiet period: a plan
# whose review is composed after its author stops editing is composed within
# one quiet period of the pass that first saw it, which is the latency the
# composed review's own wait already imposes.
# How long a preview may spend weighing plans. A ``dry_run`` weighs every plan
# inside the burst window rather than one, so its cost is proportional to the
# plans being authored, not to the project; weighing one plan against the stored
# review set costs several seconds, so the bound is on the clock rather than on
# a plan count that would have to be guessed per project.
PLAN_REVIEW_PREVIEW_SECONDS = 20

# Who an automatic note is recorded as. The answers map carries a ``by``, and a
# reader of a noted finding can then tell the reflex's answer from an author's.
PLAN_REVIEW_REFLEX = "plan-review-reflex"


def plan_review_quiet_remaining(
    plan_path: str | Path, *, now_seconds: float | None = None
) -> int:
    """The seconds left before a plan's last edit is quiet enough to review.

    Zero means the quiet period has passed. The age comes from
    :func:`plan_review_edit_age`, which owns the measure, so the quiet period
    and the burst window cannot disagree about when the edit was. A file that
    cannot be read answers zero, because a plan whose edit time cannot be
    measured is not evidence that it is still being written.
    """
    age = plan_review_edit_age(plan_path, now_seconds=now_seconds)
    if age is None:
        return 0
    return max(0, int(PLAN_REVIEW_QUIET_SECONDS - age))


def _edit_moment(plan_path: str | Path) -> float | None:
    """When the plan file was last written, in epoch seconds, or ``None``."""
    try:
        return Path(plan_path).stat().st_mtime
    except OSError:
        return None


def plan_review_edit_age(
    plan_path: str | Path, *, now_seconds: float | None = None
) -> float | None:
    """How long ago the plan file was last written, or ``None`` when unreadable.

    ``None`` is not zero: a plan whose edit time cannot be measured is not a
    plan someone is editing now, so it fails the burst test rather than passing
    it. The two readers of an edit's age — the quiet period and the burst
    window — measure it here, so they cannot disagree about when the edit was.
    """
    edited = _edit_moment(plan_path)
    if edited is None:
        return None
    moment = time.time() if now_seconds is None else now_seconds
    return moment - edited


def _run_plan(record: Mapping[str, Any]) -> str:
    """The plan a live pointer or a ledger row is a run on, or empty.

    The two stores carry it in different places — a live pointer under its
    ``node``, a committed ledger row at the top level — and a run makes itself
    known by either, so a reader that wants "a run on this plan" reads both
    rather than one and calling it the record.
    """
    node = record.get("node")
    if isinstance(node, Mapping) and node.get("plan"):
        return str(node.get("plan") or "").strip()
    return str(record.get("plan") or "").strip()


def _run_moment(record: Mapping[str, Any]) -> float | None:
    """When a live pointer or a ledger row began, in epoch seconds, or ``None``.

    A live pointer is stamped when its dispatch was recorded and, again, when it
    launched; a committed row carries its dispatch and completion stamps. The
    newest stamp it has is the closest answer to "when did this run happen",
    and a row carrying none has no age a reader can weigh.
    """
    from reckon import ledger

    return ledger.run_activity_seconds(record)


def _authoring_row(payload: str, detail: str | None) -> dict[str, Any] | None:
    """Decode only the fields needed to select a plan's newest author."""
    record = {**json.loads(payload), **(json.loads(detail) if detail else {})}
    return _authoring_pointer(record)


def _authoring_pointer(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The author identity and activity shared by pointers and stored rows."""
    from reckon import ledger

    plan = _run_plan(record)
    moment = _run_moment(record)
    session = str(record.get("session") or "").strip()
    run_id = str(record.get("run_id") or "").strip()
    if not plan or moment is None or not session or not run_id:
        return None
    return {
        "plan": plan,
        "moment": moment,
        "session": session,
        "run_id": run_id,
        "order": ledger.promotion_order_key(record),
    }


def _stored_authoring_runs(project: str, moment: float) -> list[dict[str, Any]] | None:
    """Reuse stored author selections, decoding each row only when it changes.

    The store's change token invalidates the selection, and each encoded row's
    digest invalidates its parse. The time bucket includes the entire authoring
    window; the caller still checks exact ages on every pass. A new bucket or
    an archive edit refreshes selection without decoding unchanged rows. Only
    the newest eligible author per plan is retained in a selection's answer.
    """
    from reckon import run_store

    path = run_store.store_path()
    bucket = int(moment // PLAN_REVIEW_BURST_SECONDS)
    boundary = (bucket - 1) * PLAN_REVIEW_BURST_SECONDS
    snapshot = run_store.stored_run_payloads(
        project, path=path, activity_since=boundary
    )
    if snapshot is None:
        return None
    stamp, rows = snapshot

    def read() -> list[dict[str, Any]]:
        authors = []
        for run_id, payload, detail in rows:
            digest = hashlib.sha256(
                (payload + "\0" + (detail or "")).encode("utf-8")
            ).hexdigest()
            author = file_memo.memoized_key(
                "plan-authoring-row",
                (str(path), project, run_id, digest),
                lambda payload=payload, detail=detail: _authoring_row(payload, detail),
            )
            if author is not None:
                authors.append(author)
        newest = {}
        # Equal activity stamps retain the ledger's first promotion-order row.
        for author in sorted(authors, key=lambda row: row["order"]):
            held = newest.get(author["plan"])
            if held is None or author["moment"] > held["moment"]:
                newest[author["plan"]] = author
        return list(newest.values())

    return file_memo.memoized_key(
        "plan-authoring-selection",
        (str(path), project, stamp, bucket),
        read,
    )


def plan_authoring_runs(
    project: str,
    *,
    now_seconds: float | None = None,
    pointers: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, str]]:
    """The newest crew run on each plan under a day old, keyed by plan slug.

    A review composed by the reflex is dispatched under the session that will
    read its findings, and the store already records which session that is: the
    plan's own authoring run. The run is looked for in both places a run is kept
    — the live pointers, which hold a dispatch still in flight, and the
    committed ledger, which holds the runs that finished — because an author
    who has just stopped editing may be either.

    Every plan is answered from one reading of each store, because a pass weighs
    many plans and a ledger load per plan would cost more than the reviews it
    starts.

    A plan absent from the map is one no run has named in the last day, and that
    absence is a refusal to compose rather than a reason to invent a session:
    such a plan is one to leave to its coordinator.
    """
    from reckon import ledger

    moment = time.time() if now_seconds is None else now_seconds
    newest: dict[str, tuple[float, str, str]] = {}
    live = runs.list_live(project=project) if pointers is None else pointers
    candidates = [
        author
        for pointer in live
        if (author := _authoring_pointer(pointer)) is not None
    ]
    try:
        stored = _stored_authoring_runs(project, moment)
        if stored is None:
            rows, _version = ledger.read_records(
                project,
                with_figures=False,
                activity_since=moment - PLAN_REVIEW_BURST_SECONDS,
            )
            stored = [
                author
                for row in rows
                if (author := _authoring_pointer(row)) is not None
            ]
    except Exception:  # noqa: BLE001 — an unreadable ledger names no run
        stored = []
    candidates.extend(stored)
    for author in candidates:
        plan, started = author["plan"], author["moment"]
        if moment - started > PLAN_REVIEW_BURST_SECONDS:
            continue
        run_id, session = author["run_id"], author["session"]
        held = newest.get(plan)
        if held is None or started > held[0]:
            newest[plan] = (started, run_id, session)
    return {
        plan: {"run_id": run_id, "session": session}
        for plan, (_started, run_id, session) in newest.items()
    }


def plan_authoring_run(
    project: str, plan_slug: str, *, now_seconds: float | None = None
) -> dict[str, str] | None:
    """The newest crew run on this plan under a day old, or ``None``."""
    return plan_authoring_runs(project, now_seconds=now_seconds).get(str(plan_slug))


def noted_answer_reason(finding: Mapping[str, Any]) -> str:
    """The one-line reason a would-not-change finding is answered with.

    The reviewer's own ``REASON`` is the record when it stated one — it is what
    makes the note worth reading a month later — and a finding whose report
    carried no reason still gets a line naming the verdict that closed it, so
    no note is recorded without one.
    """
    reason = str(finding.get("reason") or "").strip()
    if reason:
        return reason
    return "the review recorded that this finding would not change the plan"


def _note_records(
    records: Iterable[Mapping[str, Any]],
    *,
    base_dir: str | Path | None,
    by: str,
    when: str | None,
    composed: Iterable[str],
) -> list[dict[str, str]]:
    """Answer each unanswered would-not-change finding of a composed review.

    A finding the reviewer marked ``WOULD_CHANGE_THE_PLAN: no`` needs no
    decision from the author, so leaving it open costs a coordinator a turn it
    cannot spend while paused at a rate limit. Only an explicit ``no`` is
    answered: a finding whose verdict the report never stated carries
    ``None``, which is not a no, so it waits for its author like any other.

    ``composed`` names the reviews this reflex dispatched, and only those are
    answered. A review a coordinator composed is the coordinator's: its
    findings are its author's to answer, and a reflex that answered them would
    be writing an answer nobody asked it for, into a repository whose owner has
    not seen the finding. The filter is by run id rather than by anything about
    the record's content, because who dispatched a review is not a property the
    record itself carries.
    """
    owned = {str(run_id) for run_id in composed if str(run_id)}
    noted: list[dict[str, str]] = []
    for stored in records:
        record: Mapping[str, Any] = stored
        if str(record.get("review_run_id") or "").strip() not in owned:
            continue
        for finding in list(record.get("findings") or []):
            if not isinstance(finding, Mapping):
                continue
            if finding.get("would_change") is not False:
                continue
            finding_id = str(finding.get("id") or "").strip()
            if not finding_id or _stored_response(record, finding) is not None:
                continue
            path = record_response(
                record,
                finding_id,
                action=NOTED_ACTION,
                reason=noted_answer_reason(finding),
                by=by,
                when=when,
                base_dir=base_dir,
            )
            noted.append({"finding": finding_id, "record": str(path)})
            record = json.loads(path.read_text(encoding="utf-8"))
    return noted


#: The plan listing each project's tree last yielded, keyed by project: the
#: directory identity the scan was taken at, the plans it found and the files it
#: dropped. A pass whose tree has gained or lost no document answers from the
#: listing without walking the tree, which is what keeps an unchanged pass off
#: the resource directories. The identity is the stat of each covered directory,
#: so a plan written in place does not miss the entry while a plan added or
#: removed does.
_PLAN_LISTINGS: dict[str, tuple[tuple, list[tuple[str, Path]], list[dict]]] = {}


def _plan_tree_identity(docs: Path, project: str) -> tuple | None:
    """The identity of a docs tree's directory set, or ``None`` when unknown.

    The tree's covered directories are the ones the resource walk records, and
    each carries the stat that moves when an entry is added to or removed from
    it. A tree that has never been walked has no recorded set, and ``None`` says
    so rather than reading as an unchanged tree.
    """
    from reckon import metadata_index

    try:
        reused = metadata_index._reuse_covered(docs, project)
    except (OSError, ValueError):
        return None
    if reused is None:
        return None
    identities = reused[2]
    if not identities:
        return None
    return tuple(
        sorted((name, tuple(identity)) for name, identity in identities.items())
    )


#: Each project's plan facts, keyed by project and then by slug: the edit the
#: facts were last read at and the plan's status. The listing's walk parses every
#: document in the tree already, so the status it read is kept rather than read
#: again when that plan's turn to be weighed comes. A plan whose edit has moved
#: is read once and refreshed — which is what lets a pass weigh a plan it has
#: visited before, on its rotation turn, without opening the file.
_PLAN_FACTS: dict[str, dict[str, tuple[float, str]]] = {}


def _plan_fact_map(project: str) -> dict[str, tuple[float, str]]:
    """The plan facts a project's last read left, replaced by every scan."""
    return _PLAN_FACTS.setdefault(project, {})


def plan_cache_snapshot() -> tuple[Any, ...]:
    """What the plan listing and fact caches still hold, for a memory census.

    Both are keyed by project and kept for the life of the process, so a
    long-lived service accumulates the listing and facts of every project it
    has weighed. A caller sizing the service's resident set reads them here
    rather than reaching into the module's own names.
    """
    return (list(_PLAN_LISTINGS.values()), dict(_PLAN_FACTS))


def clear_plan_caches() -> None:
    """Drop the listing and fact caches, so a later pass walks the tree again."""
    _PLAN_LISTINGS.clear()
    _PLAN_FACTS.clear()


def _plan_status(path: Path) -> str:
    """The status a plan declares, as the pass compares it."""
    return str(_plan_html.parse_meta(path).get("status") or "").strip().lower()


def _plan_fact(
    project: str, plan_slug: str, path: Path, edited: float
) -> tuple[str, bool]:
    """The plan's status at this edit, and whether it had to be read for it.

    A plan whose edit is the one its facts were read at answers from them; one
    that has been written since is read now, so the answer is the file's and not
    a stale copy of it. The second element is what tells the pass which plans
    have actually moved, which is the order it weighs them in.
    """
    facts = _plan_fact_map(project)
    held = facts.get(str(plan_slug))
    if held is not None and held[0] == edited:
        return held[1], False
    status = _plan_status(path)
    facts[str(plan_slug)] = (float(edited), status)
    return status, True


def _remember_plan_facts(project: str, plans: Iterable[tuple[str, Path]]) -> None:
    """Read every listed plan's facts once, replacing what the last scan held.

    The walk that found these plans found them by reading their heads, so this
    costs one read per plan and only when the tree's file set moved. A plan that
    has left the tree leaves the map with it.
    """
    facts: dict[str, tuple[float, str]] = {}
    for plan_slug, path in plans:
        edited = _edit_moment(path)
        if edited is None:
            continue
        facts[str(plan_slug)] = (float(edited), _plan_status(path))
    _PLAN_FACTS[project] = facts


def _project_plan_paths(project: str) -> tuple[list[tuple[str, Path]], list[dict]]:
    """The live plans of a project, and the files it dropped.

    A pass weighs the plans it is given, so the listing is the pass's one read
    of the tree. It is remembered against the tree's directory identity, and a
    pass that finds that identity unchanged answers from the listing it already
    has rather than walking the resources again.
    """
    from reckon._store import _docs_dir_for_project

    docs = _docs_dir_for_project(project)
    if docs is None:
        return [], []
    identity = _plan_tree_identity(docs, project)
    if identity is not None:
        held = _PLAN_LISTINGS.get(project)
        if held is not None and held[0] == identity:
            return list(held[1]), [dict(row) for row in held[2]]
    plans, failed = _scan_plan_paths(docs, project)
    _remember_plan_facts(project, plans)
    if identity is None:
        # The scan records the tree's shape as it walks it, so the next pass has
        # an identity to compare against even though this one started without.
        identity = _plan_tree_identity(docs, project)
    if identity is not None:
        _PLAN_LISTINGS[project] = (identity, list(plans), [dict(row) for row in failed])
    return plans, failed


def _scan_plan_paths(
    docs: Path, project: str
) -> tuple[list[tuple[str, Path]], list[dict]]:
    """Walk a project's resources once and return the live plans it holds.

    One document whose location disagrees with its declared type makes a strict
    catalogue raise for the whole tree, which would stop the pass for every
    plan in the project. The scan is taken in its tolerant mode instead, and
    the files it dropped are read from the scope's own record, so the pass
    names the offending document and weighs the rest.
    """
    from reckon.resources import iter_resources, resource_scan_scope

    try:
        with resource_scan_scope() as dropped:
            resources = iter_resources(
                Path(docs), project, include_archived=False, ignore_invalid=True
            )
    except OSError:
        return [], []
    failed = [
        {"plan": Path(path).stem, "error": str(reason)}
        for path, reason in (dropped.get((str(Path(docs)), project)) or [])
    ]
    return [
        (str(resource.slug), Path(resource.path))
        for resource in resources
        if str(resource.type) == "plan"
    ], failed


def _reflex_state_path(project: str) -> Path:
    """Where the reflex records the edit it last weighed each plan at."""
    from reckon.crew.run_paths import crew_home

    readable = "".join(
        character if character.isalnum() or character in "._-" else "-"
        for character in str(project)
    ).strip("-")
    return crew_home() / PLAN_REVIEW_REFLEX / f"{readable or 'project'}.json"


# The key the state file holds the rotation cursor under. It is not a plan
# slug: a slug is recorded with a float mtime, which is what tells them apart.
_REFLEX_CURSOR_KEY = "__cursor__"

# The key the state file holds the reviews the reflex dispatched under, keyed
# by plan slug. It is what lets a later pass answer a composed review's
# would-not-change findings and leave every other review alone: the record the
# reviewer writes names its own run, so the reflex's own dispatches are the
# only set it may answer.
_REFLEX_COMPOSED_KEY = "__composed__"

# The key the state file holds the edit each plan carried when the pass last
# looked at the tree, keyed by plan slug. It is what tells a pass which plans
# have actually been written since the one before: a plan whose edit is the one
# recorded here has not moved, and a plan it does not name is one this pass is
# seeing for the first time. The record survives the process, so a restarted
# station weighs the plan edited while it was down first, exactly as one that
# never stopped would have.
_REFLEX_OBSERVED_KEY = "__observed__"

# The key the state file holds, per plan slug, why the pass could not compose
# the review a held request is waiting on. A request an admission pass held on
# ``plan-review-owed`` cannot be released until a review the plan owes is
# composed, so a plan holding one is never recorded as settled: each pass either
# composes the review or records here the plan, its version and the reason it
# did not, for the session that owns the request. The map is written whole on
# every pass: a reason for a plan the pass does not weigh is carried forward
# while that plan still holds a request, and drops out the moment its hold ends.
_REFLEX_OBLIGATIONS_KEY = "__obligations__"


def _reflex_state(project: str) -> dict:
    """The stored state of the last pass: plan mtimes and the rotation cursor."""
    try:
        stored = json.loads(_reflex_state_path(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(stored) if isinstance(stored, Mapping) else {}


def _weighed_edits(project: str) -> dict[str, float]:
    """The plan mtimes the last pass weighed, or empty when there is none."""
    return {
        str(slug): float(stamp)
        for slug, stamp in _reflex_state(project).items()
        if isinstance(stamp, (int, float))
    }


def _weighed_cursor(project: str) -> str:
    """The plan the last pass stopped at, so the next pass starts after it."""
    cursor = _reflex_state(project).get(_REFLEX_CURSOR_KEY)
    return cursor if isinstance(cursor, str) else ""


def _observed_edits(project: str) -> dict[str, float]:
    """The edit each plan carried when the pass last looked at the tree."""
    stored = _reflex_state(project).get(_REFLEX_OBSERVED_KEY)
    if not isinstance(stored, Mapping):
        return {}
    return {
        str(slug): float(stored[slug])
        for slug in stored
        if isinstance(stored[slug], (int, float))
    }


def _reflex_obligations(project: str) -> dict[str, dict[str, Any]]:
    """Why the pass could not compose each held plan's review, keyed by plan.

    Read by the obligations view so the session that owns a held request is
    told the reason its plan's review is still owed — a unit at its review cap,
    or an unanswered finding with its id — rather than only that a review is
    owed. A plan absent from the map owes nothing the pass could not compose.
    """
    stored = _reflex_state(project).get(_REFLEX_OBLIGATIONS_KEY)
    if not isinstance(stored, Mapping):
        return {}
    return {
        str(slug): dict(row) for slug, row in stored.items() if isinstance(row, Mapping)
    }


def _composed_reviews(project: str) -> dict[str, list[str]]:
    """The review runs the reflex dispatched, keyed by the plan they review."""
    stored = _reflex_state(project).get(_REFLEX_COMPOSED_KEY)
    if not isinstance(stored, Mapping):
        return {}
    return {
        str(slug): [str(run_id) for run_id in run_ids if isinstance(run_ids, list)]
        for slug, run_ids in stored.items()
    }


def _record_weighed_edits(
    project: str,
    weighed: Mapping[str, float],
    *,
    cursor: str = "",
    composed: Mapping[str, Iterable[str]] | None = None,
    observed: Mapping[str, float] | None = None,
    obligations: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Write the mtimes the pass weighed, the plan it stopped at, and its reviews."""
    path = _reflex_state_path(project)
    stored: dict[str, Any] = dict(sorted(weighed.items()))
    if cursor:
        stored[_REFLEX_CURSOR_KEY] = cursor
    held = {
        str(slug): sorted({str(run_id) for run_id in run_ids if str(run_id)})
        for slug, run_ids in (composed or {}).items()
    }
    held = {slug: run_ids for slug, run_ids in held.items() if run_ids}
    if held:
        stored[_REFLEX_COMPOSED_KEY] = held
    if observed is not None:
        stored[_REFLEX_OBSERVED_KEY] = {
            str(slug): float(edit) for slug, edit in sorted(observed.items())
        }
    if obligations is not None:
        # Written whole, empty map included, so a plan that no longer holds a
        # request drops its reason rather than keeping its last one.
        stored[_REFLEX_OBLIGATIONS_KEY] = {
            str(slug): dict(row) for slug, row in sorted(obligations.items())
        }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    except OSError:
        # The record is an optimisation: a pass that cannot write it reads
        # every plan next time, which is slow but never wrong. A pass that
        # cannot record a review it dispatched answers nothing on that review
        # later, which is the safe direction: an unanswered finding waits.
        pass


def _plan_review_holds(
    pointers: Iterable[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """The plans holding a request on ``plan-review-owed``, and its owner.

    A request an admission pass held because a plan unit it reads carries no
    stored review is held on ``plan-review-owed``, and no lane will release it
    until the review it waits on is composed. Such a plan is the one the reflex
    may not record as settled: its request outlives an unchanged edit, so a
    pass that skipped it as already weighed would leave it held indefinitely.
    The hold is read through the one rule the obligations view reads, so the
    pass weighs exactly the requests that view reports.
    One entry per plan; where several requests hold, the first named session
    owns the obligation, because one composed review answers them all.
    """
    from reckon.crew import queue_admission

    held: dict[str, dict[str, Any]] = {}
    for pointer in pointers:
        if not isinstance(pointer, Mapping):
            continue
        if not queue_admission.held_on_plan_review(pointer):
            continue
        plan = _run_plan(pointer)
        if not plan:
            continue
        row = held.setdefault(
            plan,
            {"session": "", "run_id": pointer.get("run_id")},
        )
        session = str(pointer.get("session") or "").strip()
        if not row["session"] and session:
            row["session"] = session
    return held


def _plan_version_of(path: Path) -> int:
    """The plan's version integer, or 0 when it declares none."""
    try:
        return int(_plan_html.parse_meta(path).get("version") or 0)
    except (OSError, TypeError, ValueError):
        return 0


def _held_plan_obligation(
    project: str,
    plan_slug: str,
    path: Path,
    *,
    base_dir: str | Path | None = None,
    coverage: Callable[[], tuple[Any, ...]] | None = None,
) -> dict[str, Any] | None:
    """Why the pass cannot compose a held plan's review, or ``None``.

    A held request means the plan owes a review the reflex is responsible for,
    so ``None`` answers that the review is composable now and the caller
    composes it. Otherwise the answer that is returned is the reason it could
    not be: a unit at its review cap, or the ids of the unanswered findings
    that are the plan's outstanding review business.

    ``coverage`` answers the decision the pass already read for this plan, so a
    pass over a held plan does not walk the review store a second time for a
    reason it has just measured.

    The answer carries no session: the caller adds the session that owns the
    request.
    """
    _contributing, uncovered, _change = (
        coverage()
        if coverage is not None
        else review_coverage(project, plan_slug, plan=path, base_dir=base_dir)
    )
    if uncovered:
        refusal = compose_burst_refusal(
            project,
            plan_slug,
            base_dir=base_dir,
            plan_path=path,
            coverage=(_contributing, uncovered, _change),
        )
        if refusal is None:
            return None
        return {
            "plan": plan_slug,
            "version": _plan_version_of(path),
            "reason": "a unit at its review cap",
            "detail": refusal,
        }
    open_ids: list[str] = []
    for record in _contributing:
        for finding_id in unanswered_findings(record):
            if finding_id not in open_ids:
                open_ids.append(str(finding_id))
    if not open_ids:
        return None
    return {
        "plan": plan_slug,
        "version": _plan_version_of(path),
        "reason": "an unanswered finding",
        "finding_ids": open_ids,
    }


def _owed_review_skip_reason(
    project: str,
    plan_slug: str,
    path: Path,
    *,
    base_dir: str | Path | None,
    now_seconds: float | None,
    authors: Mapping[str, Mapping[str, str]],
    status: str,
    pointers: Iterable[Mapping[str, Any]] | None = None,
    include_design: bool = False,
    coverage: Callable[[], tuple[Any, ...]] | None = None,
) -> str | None:
    """Why the reflex must not compose this plan's review now, or ``None``.

    The checks run cheapest first and each answers a different reason the plan
    is not the reflex's to review yet: a finished plan owes nothing, a plan
    still being authored has not settled, one whose edit is no longer an
    authoring burst has no reader for a review, one no recent run names is left
    to its coordinator, one whose review is already running is being reviewed,
    and one that has had the reviews its edit allowed must have its findings
    answered rather than reviewed again.
    """
    from reckon.crew import recovery_review_dispatch
    from reckon.lifecycle import TERMINAL_STATUSES

    if status in TERMINAL_STATUSES:
        return f"the plan is {status}, so it owes no review"
    quiet_remaining = plan_review_quiet_remaining(path, now_seconds=now_seconds)
    if quiet_remaining > 0:
        return (
            f"the plan was edited less than {PLAN_REVIEW_QUIET_SECONDS // 60} "
            f"minutes ago; its review is composed after {quiet_remaining}s more "
            "without an edit"
        )
    edited_age = plan_review_edit_age(path, now_seconds=now_seconds)
    if edited_age is None:
        return "the plan file's last edit cannot be read, so its burst cannot be judged"
    if edited_age > PLAN_REVIEW_BURST_SECONDS:
        hours = int(edited_age // 3600)
        return (
            f"the plan was last edited {hours}h ago, longer than the "
            f"{PLAN_REVIEW_BURST_SECONDS // 3600}h authoring burst this pass "
            "reviews within; its review is its coordinator's to compose"
        )
    if str(plan_slug) not in authors:
        return (
            "no crew run has named the plan in the last "
            f"{PLAN_REVIEW_BURST_SECONDS // 3600}h, so no session would read "
            "its review; it is left to its coordinator"
        )
    standing = recovery_review_dispatch._standing_plan_review(
        project, plan_slug, pointers=pointers
    )
    if standing:
        return f"a plan review is already in flight as the live run {standing}"
    # Coverage, not the existence of a covering record: a stored review that
    # read one section of the plan still answers ``read_plan_review``, so asking
    # whether any record covers anything refuses a plan whose other sections
    # were never reviewed. What settles the plan is whether the stored reviews
    # leave no unit uncovered.
    contributing, uncovered, _change = (
        coverage()
        if coverage is not None
        else review_coverage(project, plan_slug, plan=path, base_dir=base_dir)
    )
    design = (
        newest_design_review(project, plan_slug, base_dir=base_dir)
        if include_design
        else None
    )
    design_owed = include_design and (design is None or _review_is_incomplete(design))
    if contributing and not uncovered and not design_owed:
        return "a stored review already covers the plan's current content"
    refusal = compose_burst_refusal(
        project,
        plan_slug,
        base_dir=base_dir,
        plan_path=path,
        coverage=(contributing, uncovered, _change),
    )
    if refusal:
        return refusal
    return None


# The longest the owed-plan-review pass is left unrun while its inputs sit
# still. The pass reads the project's plans, its stored plan reviews and its
# authoring runs, and each of those changes on the scale of minutes rather than
# of one tick, so the pass runs when one of them has moved since the pass before
# and on this interval when none has. The interval is also the promise made to a
# change that the gate does not see — a stored record rewritten in place keeps
# its directory's stamp — because the interval ticks on the clock rather than on
# the footprint: a review the ungated pass would have composed is composed at
# most this much later.
OWED_PLAN_REVIEW_PASS_SECONDS = 60.0


def _owed_review_pass_state_path(project: str) -> Path:
    """Where the gate records the footprint and moment of the last pass."""
    return _reflex_state_path(project).with_suffix(".pass.json")


def _owed_review_pass_state(project: str) -> dict[str, Any]:
    """The gate's record of the last pass: its moment and what it read."""
    try:
        stored = json.loads(
            _owed_review_pass_state_path(project).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return dict(stored) if isinstance(stored, Mapping) else {}


def _live_authoring_identities(
    pointers: Iterable[Mapping[str, Any]],
) -> list[list[str]]:
    """The runs in a live listing that would name a plan's author, as identities.

    This is the live half of :func:`plan_authoring_runs`'s input. It is answered
    from the listing the sweep already holds rather than from a second read of
    the store, so a dispatch still in flight is a change the gate sees for the
    cost of walking a list.
    """
    identities: list[list[str]] = []
    for pointer in pointers:
        if not isinstance(pointer, Mapping):
            continue
        author = _authoring_pointer(pointer)
        if author is None:
            continue
        identities.append(
            [str(author["plan"]), str(author["run_id"]), str(author["session"])]
        )
    return sorted(identities)


def _owed_plan_edit_identity(info: Any) -> list[int]:
    """What a plan file's edit moves: its modification moment and its size.

    Two fields rather than one, because a shared filesystem's timestamps are
    coarser than the writes it records: a plan rewritten inside the second its
    previous edit is stamped with can keep that stamp, and its new size is what
    tells the gate the write happened.
    """
    return [int(info.st_mtime_ns), int(info.st_size)]


#: Each project's plan-edit reading — one ``[slug, moment, size]`` row per plan
#: — held against the cheap stamp that says it may be reused: the project's
#: generation its plan writer advances, together with its docs tree's directory
#: identity. Emptied with the rest of the memo, so a reader asking for a cold
#: reading gets one.
_PLAN_EDITS = file_memo.bounded_map("owed_plan_review_plan_edits", limit=512)

#: Each project's review-store reading — its record count and the digest of its
#: record names — held against the stat identities of the directories that hold
#: those records. A sweep whose directories have not moved answers without
#: listing a single record name.
_REVIEW_STORE_EDITS = file_memo.bounded_map("owed_plan_review_store_edits", limit=512)


def _directory_identity(path: Path) -> list[int] | None:
    """A directory's entry-set identity, from the index's one owner of that rule.

    The rule is the metadata index's: mtime and ctime move on an entry added or
    removed, and inode and size distinguish a replaced directory from one with a
    reused name. Delegating rather than restating it keeps the two readers
    agreeing on what "unchanged" means, and lets the identity a pass already
    observed be reused rather than statted a second time.
    """
    from reckon import metadata_index

    return metadata_index.covered_dir_identity(path)


def _plan_edit_stamp(project: str) -> tuple | None:
    """The cheap stamp a plan-edit reading is reused against, or ``None``.

    Two signals. The project's plan-write generation moves on every write its
    store makes, so a plan edited through the writer is a change on the next
    sweep. The docs tree's directory identity moves when a plan file is added to
    or removed from the tree, so a file that appears or leaves by any route is a
    change too. ``None`` means the project keeps no generation or has no recorded
    tree shape, so neither signal is trustworthy and the caller must read every
    plan — slower, never wrong.

    A plan rewritten in place by a byte-level write that bypasses the store
    moves neither signal, so it is seen at the interval rather than on the next
    sweep. That is the same bound the review store's in-place rewrite has, and
    it is the price of not stating every plan: the supported write path is the
    store's, and it advances the generation.
    """
    from reckon import _store

    try:
        generation = _store.read_write_generation(project)
    except Exception:  # noqa: BLE001 — an unreadable counter is not "unchanged"
        return None
    if generation in (None, "", "none"):
        return None
    docs = _store._docs_dir_for_project(project)
    if docs is None:
        return (generation, ())
    identity = _plan_tree_identity(docs, project)
    if identity is None:
        return None
    return (generation, identity)


def _plan_edit_identities(
    project: str, plans: Iterable[tuple[str, Path]], stamp: tuple | None
) -> list[Any]:
    """Each plan's edit moment and size, read unless ``stamp`` says they are held.

    A stamp that matches the one the reading was taken at means no plan was
    written and the tree gained or lost no file since, so the reading is served
    from the project's entry and no plan file is stated. Without a stamp every
    plan is read, which is the reading a from-scratch computation makes.
    """
    if stamp is not None:
        held = _PLAN_EDITS.get(project)
        if held is not None and held["stamp"] == stamp:
            return [list(row) for row in held["edits"]]
    edits: list[Any] = []
    for plan_slug, path in plans:
        try:
            info = path.stat()
        except OSError:
            edits.append([str(plan_slug), None, None])
            continue
        edits.append([str(plan_slug), *_owed_plan_edit_identity(info)])
    edits = sorted(edits)
    if stamp is not None:
        _PLAN_EDITS.put(
            project, {"stamp": stamp, "edits": [list(row) for row in edits]}
        )
    return edits


def _review_store_directories(project: str) -> list[Path]:
    """The review store directories whose entry set moves on a record change.

    A record added to or removed from the staging store moves the staging
    directory's identity, and a committed record moves its subject's directory.
    The committed plan root is watched beside the subject directories, so a
    subject that appears for the first time moves an identity this reading
    holds and the reading is retaken rather than the new subject being missed.
    """
    directories: list[Path] = []
    try:
        committed = _review_store.committed_review_root(project)
    except Exception:  # noqa: BLE001 — an unreadable root reads as no subject dirs
        committed = None
    if committed is not None:
        plan_root = committed / _review_store.COMMITTED_PLAN_DIRNAME
        directories.append(plan_root)
        try:
            subject_dirs = sorted(
                (entry for entry in plan_root.iterdir() if entry.is_dir()),
                key=lambda entry: entry.name,
            )
        except OSError:
            subject_dirs = []
        directories.extend(subject_dirs)
    directories.append(_review_store.review_store_root() / project)
    return directories


def _review_store_fingerprint(project: str) -> list[Any] | None:
    """The store's record count and a digest of its record names, or ``None``.

    Held against the stat identities of the directories that hold the records,
    so a sweep over a store that gained or lost no record answers from the held
    reading and lists no name. A directory whose identity moved, or one the held
    reading does not know, is listed again, and the reading it returns is the
    count and digest a from-scratch listing gives.
    """
    held = _REVIEW_STORE_EDITS.get(project)
    if held is not None:
        identities = [_directory_identity(Path(path)) for path in held["directories"]]
        if identities == held["identities"]:
            return list(held["reading"])
    try:
        directories = _review_store_directories(project)
        identities = [_directory_identity(path) for path in directories]
        names = "\n".join(str(path) for path in _record_files(project))
        reading: list[Any] = [
            names.count("\n") + 1 if names else 0,
            hashlib.sha256(names.encode("utf-8")).hexdigest()[:16],
        ]
    except Exception:  # noqa: BLE001 — an unreadable store is not "unchanged"
        return None
    _REVIEW_STORE_EDITS.put(
        project,
        {
            "directories": [str(path) for path in directories],
            "identities": identities,
            "reading": reading,
        },
    )
    return reading


def owed_plan_review_footprint(
    project: str, *, pointers: Iterable[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """A cheap identity of everything one owed-plan-review pass reads.

    The pass reads three things: the project's plan files, its stored plan
    reviews, and the runs that name a plan's author. Each is read here by its
    own cheap reading rather than by the pass's expensive one — the plan-write
    generation and the tree's directory identity for the plans, the identities
    of the store's own directories for the reviews, and the run store's change
    token with the ledger's write generation for the runs — so a sweep can tell
    whether the pass has anything new to read without stating each plan and
    without listing the store's record names.

    ``plans`` carries each plan's edit moment and size. It is read from the
    plan files only when the generation or the tree's identity has moved since
    the reading the gate last held; otherwise the held reading is served, which
    is the same answer a from-scratch computation gives while neither signal has
    moved. A store that keeps no generation states every plan, because without
    it an in-place edit is not something the gate can see cheaply.
    ``reviews`` carries the store's record count and a digest of its record
    names; a record added or removed moves one of the store's directories'
    identities and the reading is retaken, while a record rewritten in place
    keeps its name and is left to the interval, which is what the interval is
    for. ``runs`` carries the run store's token, the ledger's write generation
    and, when a caller supplies the listing the sweep already holds, the live
    runs that would author a plan.

    A reading that cannot be taken is ``None`` and compares unequal to a reading
    that was, so an unreadable store makes the pass due rather than keeping it
    away.
    """
    from reckon import ledger, run_store

    try:
        plans, _failed = _project_plan_paths(project)
        edits: list[Any] | None = _plan_edit_identities(
            project, plans, _plan_edit_stamp(project)
        )
    except Exception:  # noqa: BLE001 — an unreadable tree is not "unchanged"
        edits = None
    reviews = _review_store_fingerprint(project)
    try:
        ledger_generation: str | None = ledger.ledger_generation(project)
    except Exception:  # noqa: BLE001 — an unreadable ledger is not "unchanged"
        ledger_generation = None
    try:
        store_token = list(run_store.store_stamp() or ())
    except Exception:  # noqa: BLE001 — an unreadable store is not "unchanged"
        store_token = None
    runs_read: dict[str, Any] = {
        "store": store_token,
        "ledger": ledger_generation,
    }
    if pointers is not None:
        runs_read["live"] = _live_authoring_identities(pointers)
    return {"plans": edits, "reviews": reviews, "runs": runs_read}


def owed_plan_review_pass_due(
    project: str,
    *,
    now_seconds: float | None = None,
    pointers: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Whether the owed-plan-review pass must run now, and why it must or not.

    The pass is due when anything it reads has moved since the pass before, or
    when :data:`OWED_PLAN_REVIEW_PASS_SECONDS` have passed since it, whichever
    comes first. The first pass for a project is due because nothing records one
    having run.

    This reads; it never records a pass. A caller that runs the pass it was told
    to run calls :func:`record_owed_plan_review_pass` afterwards, so a preview
    that consulted the gate and wrote nothing leaves the next real pass due.
    """
    moment = time.time() if now_seconds is None else now_seconds
    footprint = owed_plan_review_footprint(project, pointers=pointers)
    state = _owed_review_pass_state(project)
    recorded = state.get("inputs")
    ran_at = state.get("at")
    elapsed = moment - float(ran_at) if isinstance(ran_at, (int, float)) else None
    answer: dict[str, Any] = {
        "inputs": footprint,
        "since_seconds": elapsed,
        "due": True,
    }
    if not isinstance(recorded, Mapping):
        answer["reason"] = "no owed-plan-review pass is recorded for this project"
        return answer
    changed = sorted(
        key
        for key in set(footprint) | set(recorded)
        if footprint.get(key) != recorded.get(key)
    )
    if changed:
        answer["reason"] = "the pass's inputs changed since its last run: " + ", ".join(
            changed
        )
        return answer
    if elapsed is None or elapsed >= OWED_PLAN_REVIEW_PASS_SECONDS:
        answered = int(elapsed) if elapsed is not None else 0
        answer["reason"] = (
            f"{answered} s have passed since the last pass, at the "
            f"{int(OWED_PLAN_REVIEW_PASS_SECONDS)} s interval"
        )
        return answer
    answer["due"] = False
    answer["reason"] = (
        "nothing the pass reads has changed and "
        f"{int(elapsed)} s of its {int(OWED_PLAN_REVIEW_PASS_SECONDS)} s "
        "interval have passed"
    )
    return answer


def record_owed_plan_review_pass(
    project: str,
    *,
    now_seconds: float | None = None,
    pointers: Iterable[Mapping[str, Any]] | None = None,
) -> None:
    """Record that the pass ran now, with the footprint it ran against.

    The footprint is taken after the pass rather than before it, because the
    pass writes: a note it answers into a stored record moves the store it read,
    and a footprint stamped before that write would report the pass's own write
    as a change and run it again on the next sweep. Recording after the pass
    costs one more cheap reading on the sweeps that run it, and buys the sweeps
    that follow.

    The record is an optimisation: a gate that cannot write it runs the pass
    every sweep, which is slow but never wrong.
    """
    moment = time.time() if now_seconds is None else now_seconds
    state = {
        "at": moment,
        "inputs": owed_plan_review_footprint(project, pointers=pointers),
    }
    path = _owed_review_pass_state_path(project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def compose_owed_plan_reviews(
    project: str,
    *,
    config: Mapping[str, Any] | None = None,
    only_plan: str | None = None,
    include_design: bool = False,
    launcher: Callable[..., Any] | None = None,
    base_dir: str | Path | None = None,
    now_seconds: float | None = None,
    dry_run: bool = False,
    pointers: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compose the review a plan owes after its author's burst, and note its own.

    The producer pass: called from the crew watch sweep, it is what makes a
    plan's review compose itself after its author stops editing, with no
    coordinator command in between and no lane named by this caller. Every
    plan in the project is weighed by :func:`_owed_review_skip_reason`, so a
    plan still being authored, one past its authoring burst, one no recent run
    names, one already under review and one whose edit has had the reviews it
    allowed are each reported with their reason rather than composed.

    The review is dispatched under the session of the run that last named the
    plan, never under whichever session happens to run the sweep. That session
    is the plan's author: it holds the lane and the member the review runs on,
    and its coordinator is the reader the findings are for.

    The would-not-change notes are answered before composition, on the reviews
    this reflex composed and no others. A coordinator's own review is answered
    by its coordinator; a reflex that answered it would be writing a decision
    into a repository on the strength of a finding its owner had not read.

    A ``dry_run`` reports what the pass would compose and answers nothing: a
    preview that wrote a note would be a preview that acted.
    """
    from reckon.crew import recovery

    report: dict[str, Any] = {
        "project": project,
        "dry_run": bool(dry_run),
        "composed": [],
        "skipped": [],
        "failed": [],
        "read": [],
        "notes": [],
        "obligations": [],
    }
    plans, failed = _project_plan_paths(project)
    report["failed"].extend(failed)
    selected_plan = only_plan
    if selected_plan is not None:
        plans = [(slug, path) for slug, path in plans if slug == selected_plan]
    if not plans:
        return report
    # The reviews this reflex dispatched, carried across passes: a review's
    # record is written by the review run, so the pass that composed it is
    # never the pass that reads it. An id is dropped once its record is in the
    # store, which is the moment its notes have been answered.
    held = _composed_reviews(project) if not dry_run else {}
    answered: list[Path] = []
    # One listing of the store for the whole pass, carrying each record's run id
    # and the stat it was read at rather than its body. The pass needs to know
    # which runs the store already holds and which records answer its own
    # findings; a record whose file has not moved since the last pass is not
    # read at all, and one that moved is read once.
    summaries = _stored_record_summaries(project, base_dir=base_dir)
    if not dry_run:
        owned = {run_id for run_ids in held.values() for run_id in run_ids}
        try:
            with _deferring_record_commits() as pending:
                try:
                    report["notes"] = _note_records(
                        _records_carrying(summaries, owned, project),
                        base_dir=base_dir,
                        by=PLAN_REVIEW_REFLEX,
                        when=None,
                        composed=owned,
                    )
                finally:
                    # A note written before the failure is already on disk, and
                    # a later pass reads it as answered rather than writing it
                    # again, so whatever reached the disk is committed even when
                    # the walk stops partway.
                    answered = list(pending)
        except Exception as exc:  # noqa: BLE001 — the notes written are on disk
            report["failed"].append(
                {"error": f"{type(exc).__name__}: {exc}", "stage": "notes"}
            )
        if answered:
            try:
                _commit_record_writes_once(project, answered)
            except Exception as exc:  # noqa: BLE001 — the notes are on disk
                report["failed"].append(
                    {
                        "error": f"{type(exc).__name__}: {exc}",
                        "stage": "notes commit",
                    }
                )
        stored_runs = {run_id for _path, _identity, run_id in summaries}
        held = {
            slug: [run_id for run_id in run_ids if run_id not in stored_runs]
            for slug, run_ids in held.items()
        }
        held = {slug: run_ids for slug, run_ids in held.items() if run_ids}
    weighed = _weighed_edits(project) if not dry_run else {}
    # The plans whose requests are held on their review. They are the one set
    # the reflex may not record as settled: a held request outlives an
    # unchanged edit, so skipping such a plan as already weighed is what left
    # it held forever. Read from the same live listing the authoring runs are,
    # so a held request that shares a plan with its author is found for free.
    live = list(runs.list_live(project=project)) if pointers is None else list(pointers)
    review_holds = _plan_review_holds(live) if not dry_run else {}
    # A held plan is carried over as weighed only when it no longer holds a
    # request; otherwise every held plan would read as settled before the pass
    # had composed anything, which is the record this change removes.
    passed = {
        slug: stamp for slug, stamp in weighed.items() if slug not in review_holds
    }
    # A reason recorded for a held plan is carried across a pass that does not
    # weigh it: the rotation and the one-plan limit reach one plan per pass, so
    # a reason the pass does not restate is not a reason that has cleared. Only
    # a plan still held keeps its reason; one whose request was released drops
    # out here even before the plan is weighed, which is what clears it when its
    # hold ends. A reason for a plan this pass does weigh is replaced below.
    recorded_before = _reflex_obligations(project) if not dry_run else {}
    obligations: dict[str, dict[str, Any]] = {
        slug: row for slug, row in recorded_before.items() if slug in review_holds
    }
    # The coverage decision this pass reads for each plan, held for the length
    # of the pass so the skip check, the held-plan reason and the composition
    # share one walk of the review store rather than repeating it.
    coverage_memo: dict[str, tuple[Any, ...]] = {}

    def plan_coverage(slug: str, plan_path: Path) -> tuple[Any, ...]:
        held = coverage_memo.get(slug)
        if held is None:
            held = review_coverage(project, slug, plan=plan_path, base_dir=base_dir)
            coverage_memo[slug] = held
        return held

    # One reading of each store for the whole pass, so the authoring run each
    # plan is dispatched under costs one lookup rather than one ledger load.
    authors = plan_authoring_runs(project, now_seconds=now_seconds, pointers=live)
    # A plan's edit age is one stat, so the burst window is applied to the whole
    # project before anything is weighed. Only a plan inside the window can owe
    # a review, and the read slot is spent on one of those rather than on
    # whichever plan the rotation happened to reach: a project carrying hundreds
    # of quiet plans would otherwise spend every pass on a document nobody has
    # touched and never reach the one being authored.
    moment = time.time() if now_seconds is None else now_seconds
    # The edit each plan carried when the pass last looked at the tree. A plan
    # whose file still carries it has not moved, and one this record does not
    # name is one this pass is seeing for the first time: both facts are about
    # the tree, not about the process, so a restarted station answers as the
    # running one would have.
    observed = _observed_edits(project) if not dry_run else {}
    observations: dict[str, float] = {}
    candidates: list[tuple[str, Path, float, bool]] = []
    for plan_slug, path in plans:
        edited = _edit_moment(path)
        if edited is not None:
            observations[plan_slug] = float(edited)
        if edited is None:
            report["skipped"].append(
                {"plan": plan_slug, "reason": "the plan file cannot be read"}
            )
            continue
        age = moment - edited
        if age < PLAN_REVIEW_QUIET_SECONDS:
            report["skipped"].append(
                {
                    "plan": plan_slug,
                    "reason": f"the plan was edited {int(age // 60)} minutes ago,"
                    " inside the quiet period",
                }
            )
            continue
        if age > PLAN_REVIEW_BURST_SECONDS:
            report["skipped"].append(
                {
                    "plan": plan_slug,
                    "reason": f"the plan was edited {age / 3600:.1f} hours ago,"
                    " outside the authoring burst",
                }
            )
            continue
        if (
            weighed.get(plan_slug) == edited
            and not include_design
            and plan_slug not in review_holds
        ):
            # The plan has not been written since the pass last weighed it, so
            # it owes nothing new. This is what keeps the pass proportional to
            # the edits since the last sweep rather than to the project. A plan
            # holding a request on its review is never passed over here: that
            # request waits on a review the reflex must compose, not on an
            # edit, so its unchanged stamp is not an answer to it.
            continue
        candidates.append((plan_slug, path, edited, observed.get(plan_slug) != edited))
    # A plan whose file has moved since the pass last read it goes first: it is
    # the one thing this pass knows has changed, and it owes an answer the
    # plans merely awaiting their turn do not. Otherwise the freshest edit
    # first, because the burst that has just ended is the one most likely to
    # belong to a session still holding its lane, and a preview that stops at
    # its time bound should have weighed that one rather than an older authoring
    # burst that happens to sort earlier.
    candidates.sort(key=lambda row: (0 if row[3] else 1, -row[2]))
    if not dry_run:
        # Start after the plan the last pass weighed, within each group. The pass
        # takes one plan, so a plan near the top whose reason never settles would
        # otherwise hold the only slot on every pass and starve every plan behind
        # it. A changed plan is not rotated away: there is usually one, and it is
        # the one this pass has a reason to weigh.
        cursor = _weighed_cursor(project)
        moved_first = [row for row in candidates if row[3]]
        unchanged = [row for row in candidates if not row[3]]

        def _after_cursor(group: list[tuple[str, Path, float, bool]]):
            names = [slug for slug, _path, _edited, _moved in group]
            if cursor not in names:
                return group
            begin = names.index(cursor) + 1
            return group[begin:] + group[:begin]

        candidates = _after_cursor(moved_first) + _after_cursor(unchanged)
    if not candidates:
        report["skipped"].append(
            {"reason": "no plan was edited inside the authoring burst"}
        )
    # A pass that weighs nothing keeps the cursor it was given, so a plan that
    # was pending stays pending instead of the rotation restarting at the top.
    stopped_at = "" if dry_run else _weighed_cursor(project)
    # A preview weighs every plan inside the window, so it is bounded by the
    # clock: the gate it feeds must finish inside thirty seconds whatever the
    # project's authoring activity.
    preview_stops_at = time.monotonic() + PLAN_REVIEW_PREVIEW_SECONDS
    for plan_slug, path, edited, _moved in candidates:
        if dry_run and time.monotonic() > preview_stops_at:
            report["skipped"].append({"reason": "the preview reached its time bound"})
            break
        if report["composed"]:
            # One review per pass: a burst that leaves a dozen plans owing a
            # review should start one, not twelve at once on a lane.
            report["skipped"].append(
                {"plan": plan_slug, "reason": "this pass already composed one"}
            )
            continue
        if not dry_run and len(report["read"]) >= PLAN_REVIEW_PASS_LIMIT:
            # Weighing a plan against the live store costs about twenty seconds,
            # because each plan is checked against the whole stored review set
            # and a large project carries thousands of records. A preview that
            # weighed every plan of such a project would not finish inside the
            # 30 s its gate allows. Weigh one and stop; the cursor carried into
            # the next pass means the rest are reached one per pass rather than
            # never.
            report["skipped"].append(
                {"reason": f"the pass weighed its {PLAN_REVIEW_PASS_LIMIT} plans"}
            )
            break
        report["read"].append(plan_slug)
        stopped_at = plan_slug
        # This pass now decides this plan's reason afresh, so a reason carried
        # in from an earlier pass is dropped before the decision is made: it is
        # replaced by what this pass measures, or by nothing.
        obligations.pop(plan_slug, None)
        status, _read_now = _plan_fact(project, plan_slug, path, edited)
        try:
            reason = _owed_review_skip_reason(
                project,
                plan_slug,
                path,
                base_dir=base_dir,
                now_seconds=now_seconds,
                authors=authors,
                status=status,
                pointers=pointers,
                include_design=include_design,
                coverage=lambda slug=plan_slug, plan_path=path: plan_coverage(
                    slug, plan_path
                ),
            )
            if reason is not None:
                report["skipped"].append({"plan": plan_slug, "reason": reason})
                if plan_slug in review_holds:
                    # A held request is answered by recording why the review it
                    # waits on was not composed, for the session that owns it,
                    # rather than by settling the plan. The plan stays out of
                    # the fast path until the request is released, so each pass
                    # either composes the review or restates the reason.
                    obligation = _held_plan_obligation(
                        project,
                        plan_slug,
                        path,
                        base_dir=base_dir,
                        coverage=lambda slug=plan_slug, plan_path=path: plan_coverage(
                            slug, plan_path
                        ),
                    )
                    if obligation is not None:
                        obligation["session"] = str(
                            review_holds[plan_slug].get("session") or ""
                        )
                        obligations[plan_slug] = obligation
                        report["obligations"].append(dict(obligation))
                    continue
                if reason.startswith(
                    ("a stored review already covers", "the plan is ")
                ):
                    # Settled without a review, and nothing short of an edit
                    # can unsettle it. Every other reason may clear on its own
                    # (a quiet period expires, a review in flight finishes), so
                    # those plans are revisited when their timer runs rather
                    # than read again on every pass.
                    passed[plan_slug] = edited
                continue
            if dry_run:
                report["composed"].append({"plan": plan_slug, "dispatched": False})
                continue
            author = authors.get(str(plan_slug))
            if author is None:
                # The skip reason above already refused this plan; reaching here
                # without an author means the run aged out between the two
                # reads, and a review with no session to run under is not one
                # this pass may start.
                report["skipped"].append(
                    {
                        "plan": plan_slug,
                        "reason": "no crew run names the plan under a day old",
                    }
                )
                continue
            rubrics = [CONTENT_RUBRIC]
            if include_design:
                design = newest_design_review(project, plan_slug, base_dir=base_dir)
                if design is None or _review_is_incomplete(design):
                    rubrics.insert(0, DESIGN_RUBRIC)
            contributing, uncovered, _changes = plan_coverage(plan_slug, path)
            if include_design and contributing and not uncovered:
                rubrics.remove(CONTENT_RUBRIC)
            composed_all = True
            for rubric in rubrics:
                subject = recovery.plan_review_subject(
                    project, plan_slug, author["session"], rubric=rubric
                )
                result = recovery.dispatch_review_for_run(
                    subject, config=config, launcher=launcher
                )
                entry = {
                    "plan": plan_slug,
                    "session": author["session"],
                    "rubric": rubric,
                    "dispatched": bool(result.get("dispatched")),
                    "queued": bool(result.get("queued")),
                    "review_run_id": str(result.get("review_run_id") or ""),
                }
                if result.get("reason"):
                    entry["reason"] = str(result["reason"])
                report["composed"].append(entry)
                composed_run = str(subject.get("run_id") or "")
                if composed_run and (result.get("dispatched") or result.get("queued")):
                    held[plan_slug] = sorted({*held.get(plan_slug, []), composed_run})
                else:
                    composed_all = False
            if composed_all and plan_slug not in review_holds:
                # A held plan is never recorded as settled: the request its
                # review answers is still held until the review is stored and
                # admission releases it, so the next pass must weigh it again
                # rather than answer its unchanged stamp.
                passed[plan_slug] = edited
        except Exception as exc:  # noqa: BLE001 — one plan's failure is that plan's
            report["failed"].append(
                {"plan": plan_slug, "error": f"{type(exc).__name__}: {exc}"}
            )
            continue

    if not dry_run:
        _record_weighed_edits(
            project,
            passed,
            cursor=stopped_at,
            composed=held,
            observed=observations,
            obligations=obligations,
        )
    return report


# ── The per-day review summary ──────────────────────────────────────────────
# The look-back surface a reader opens to ask what a day of reviewing cost and
# what the per-section rule would have spared. It is a fold over the committed
# records: the reviews run and their rubrics, and, for each re-review, the
# authored-prose change behind it measured with the module's own prose reader
# and edit-share rule rather than a second tokeniser or a second diff.


def _instant(value: Any) -> datetime | None:
    """Parse a window bound or a dispatch stamp into an aware UTC moment."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    from reckon._timestamps import parse_utc

    return parse_utc(value)


def _record_dispatch_instant(record: Mapping[str, Any]) -> datetime | None:
    """The moment a review was dispatched, from its stamp or its run id.

    A committed record carries the dispatch stamp resolved from the run that
    produced it; a record that carries none — an imported one, or one whose run
    resolved no time — still names the instant its own review run id encodes.
    Both are the dispatch, never the completion, so a window is an arrival
    window. A record resolving neither has no instant and cannot be placed in a
    window.
    """
    stamp = str(record.get("dispatched_at") or "").strip()
    if stamp:
        parsed = _instant(stamp)
        if parsed is not None:
            return parsed
    encoded = _review_store.run_id_dispatch_time(
        str(record.get("review_run_id") or "").strip()
    )
    return _instant(encoded) if encoded else None


def _project_repo_root(project: str) -> Path | None:
    """The project's checkout, whose object store holds its reviewed plan bytes."""
    from reckon._store import _docs_dir_for_project

    docs = _docs_dir_for_project(project)
    return None if docs is None else docs.parent


def _read_reviewed_blob_texts(
    project: str,
    records: Iterable[Mapping[str, Any]],
) -> dict[str, str | None]:
    """Read each record's reviewed plan bytes from the project's object store.

    ``reviewed_blob_sha`` names the bytes a reviewer read, written to the
    repository object store when the review was dispatched, so the text a
    review was taken against survives the plan being written past it. The bytes
    come from :func:`reckon.velocity.read_blobs`, whose one batched object read
    answers every blob in a single process rather than one subprocess per
    record. The mapping is keyed by the normalised blob sha;
    a value of ``None`` means git reports the object missing, which the caller
    falls back from rather than reading as absent content. A project with no
    resolvable checkout, or a git invocation that fails outright, yields an
    empty mapping and every review is measured from its snapshot instead.
    """
    shas = [
        str(record.get("reviewed_blob_sha") or "").strip().lower()
        for record in records
        if str(record.get("reviewed_blob_sha") or "").strip()
    ]
    unique = list(dict.fromkeys(shas))
    if not unique:
        return {}
    repo = _project_repo_root(project)
    if repo is None:
        return {}
    from reckon.velocity import read_blobs

    try:
        blobs = read_blobs(repo, unique)
    except (OSError, subprocess.CalledProcessError):
        return {}
    return {
        sha: None if blob is None else blob.decode("utf-8", "replace")
        for sha, blob in blobs.items()
    }


def _review_prose(
    project: str,
    plan_slug: str,
    record: Mapping[str, Any],
    blob_texts: Mapping[str, str | None],
) -> dict[str, str] | None:
    """A review's authored prose, from its object bytes then its snapshot.

    The reviewed bytes are preferred because they are the content the review
    read; when the object is missing the snapshot the review composed for,
    which :func:`_snapshot_evidence` already reads, is the fallback. ``None``
    means neither resolves, so the caller lists the review as unmeasured rather
    than reading a missing comparison as a zero change.
    """
    blob = str(record.get("reviewed_blob_sha") or "").strip().lower()
    if blob:
        text = blob_texts.get(blob)
        if text is not None:
            return _prose_texts(text)
    evidence = _snapshot_evidence(project, plan_slug, record)
    return None if evidence is None else dict(evidence[1])


def _finding_types(record: Mapping[str, Any]) -> set[str]:
    """The finding types a review carries, whatever their answers."""
    findings = record.get("findings")
    if not isinstance(findings, list):
        return set()
    return {
        str(finding.get("type") or "").strip()
        for finding in findings
        if isinstance(finding, Mapping) and str(finding.get("type") or "").strip()
    }


def _finding_type_recurrence(
    history: Mapping[str, list[tuple[datetime, Mapping[str, Any]]]],
    start: datetime,
    end: datetime,
) -> dict[str, dict[str, Any]]:
    """Two shares per finding type over the window's consecutive review pairs.

    Each review in the window is compared only with the review of the same plan
    immediately before it — the consecutive pairs
    ``docs/figures/plan-review-cycles/measure_review_cycles.py`` walks — and each
    of its findings is counted once. ``any_share`` is the share of a type's
    findings whose preceding review raised the same type; ``acted_share`` is the
    share whose preceding review carries a same-type finding with a stored
    response of action ``acted``. The predecessor is the plan's preceding review
    even when it lies outside the window, so a window's first review still sees
    the review it follows. A review with no predecessor at all — the plan's
    first — has nothing to recur against, so its findings are excluded rather
    than counted as fresh. Each type returns ``findings``, ``any`` and ``acted``
    beside the two shares.
    """
    counts: dict[str, dict[str, int]] = {}
    for entries in history.values():
        for index, (instant, record) in enumerate(entries):
            if index == 0 or not (start <= instant < end):
                continue
            previous = entries[index - 1][1]
            previous_types = _finding_types(previous)
            acted_types = _acted_finding_types(previous)
            for finding in record.get("findings") or ():
                if not isinstance(finding, Mapping):
                    continue
                finding_type = str(finding.get("type") or "").strip()
                if not finding_type:
                    continue
                bucket = counts.setdefault(
                    finding_type, {"findings": 0, "any": 0, "acted": 0}
                )
                bucket["findings"] += 1
                if finding_type in previous_types:
                    bucket["any"] += 1
                if finding_type in acted_types:
                    bucket["acted"] += 1
    return {
        finding_type: {
            **bucket,
            "any_share": bucket["any"] / bucket["findings"],
            "acted_share": bucket["acted"] / bucket["findings"],
        }
        for finding_type, bucket in sorted(counts.items())
    }


def review_day_summary(
    project: str,
    *,
    since: str | datetime,
    until: str | datetime,
    plan: str | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Summarise the plan reviews dispatched in a window, per plan.

    The window is inclusive of ``since`` and exclusive of ``until``, taken over
    each review's dispatch instant — the stamp the committed record carries, or
    the instant its review run id encodes. A review is placed by its dispatch,
    never its completion, so a window is an arrival window. ``plan`` narrows
    the fold to one plan slug.

    For each plan with a review in the window the summary reports the reviews
    run split by rubric, and, for every re-review — a review that has any
    earlier review of the same plan, under any rubric, at any time — the
    previous review it is compared with, the sections new since it, the largest
    share any existing section changed, and whether the per-section rule fires:
    a new section, or any section changed by at least the project's
    ``plan_change_threshold``. The per-section totals are re-reviews, re-reviews
    with a new section, firings, and re-reviews whose change could not be
    measured because neither their bytes nor their snapshot resolve. A review
    the rule would not have fired on is reported, never refused or rewritten.

    Under ``finding_type_recurrence`` the summary carries, per finding type, two
    shares over the window's consecutive review pairs: the share whose preceding
    review raised the same type, and the share whose preceding review carries a
    same-type finding that was answered ``acted``. It follows the same pairs the
    per-section fold does, so a type's recurrence and the change behind it are
    read off one ordering.
    """
    from reckon import flight

    start = _instant(since)
    if start is None:
        raise ValueError(f"since names no instant: {since!r}")
    end = _instant(until)
    if end is None:
        raise ValueError(f"until names no instant: {until!r}")

    records = list_plan_reviews(project, plan, base_dir=base_dir)
    # Each plan's whole review history, ordered by dispatch instant, so a
    # re-review's predecessor is resolved over every review of the plan and not
    # only those inside the window.
    history: dict[str, list[tuple[datetime, Mapping[str, Any]]]] = {}
    for record in records:
        instant = _record_dispatch_instant(record)
        if instant is None:
            continue
        slug = str(record.get("plan_slug") or "")
        history.setdefault(slug, []).append((instant, record))
    for entries in history.values():
        entries.sort(
            key=lambda item: (
                item[0],
                str(item[1].get("review_run_id") or ""),
            )
        )

    # Only the window's reviews and the predecessors they are compared with are
    # read, so the summary's object-store pass lists exactly the blobs it folds.
    read_records: list[Mapping[str, Any]] = []
    for entries in history.values():
        for index, (instant, record) in enumerate(entries):
            if start <= instant < end:
                read_records.append(record)
                if index > 0:
                    read_records.append(entries[index - 1][1])
    blob_texts = _read_reviewed_blob_texts(project, read_records)

    threshold = flight.plan_review_change_threshold(
        flight.resolve(project=project).config
    )
    plans: list[dict[str, Any]] = []
    totals = {
        "re_reviews": 0,
        "re_reviews_with_new_section": 0,
        "firings": 0,
        "unmeasured": 0,
    }
    for slug in sorted(history):
        entries = history[slug]
        reviews: list[dict[str, Any]] = []
        plan_totals = dict.fromkeys(totals, 0)
        for index, (instant, record) in enumerate(entries):
            if not (start <= instant < end):
                continue
            entry: dict[str, Any] = {
                "review_run_id": str(record.get("review_run_id") or ""),
                "rubric": str(record.get("rubric") or ""),
                "design": is_design_review(record),
                "at": instant.isoformat(),
                "re_review": index > 0,
                "previous_run_id": None,
                "new_sections": [],
                "max_section_change": None,
                "fires": None,
                "measured": False,
            }
            if index > 0:
                previous = entries[index - 1][1]
                entry["previous_run_id"] = str(previous.get("review_run_id") or "")
                plan_totals["re_reviews"] += 1
                current_prose = _review_prose(project, slug, record, blob_texts)
                previous_prose = _review_prose(project, slug, previous, blob_texts)
                if current_prose is None or previous_prose is None:
                    plan_totals["unmeasured"] += 1
                else:
                    new_sections = sorted(
                        identity
                        for identity in current_prose
                        if identity != DOCUMENT_UNIT and identity not in previous_prose
                    )
                    shares = [
                        _edit_share(previous_prose[identity], current_prose[identity])
                        for identity in current_prose
                        if identity in previous_prose
                    ]
                    largest = max(shares) if shares else 0.0
                    fires = bool(new_sections) or largest >= threshold
                    entry["new_sections"] = new_sections
                    entry["max_section_change"] = largest
                    entry["fires"] = fires
                    entry["measured"] = True
                    if new_sections:
                        plan_totals["re_reviews_with_new_section"] += 1
                    if fires:
                        plan_totals["firings"] += 1
            reviews.append(entry)
        design = sum(1 for entry in reviews if entry["design"])
        plans.append(
            {
                "plan_slug": slug,
                "reviews_run": len(reviews),
                "by_rubric": {"design": design, "content": len(reviews) - design},
                "reviews": reviews,
                "totals": plan_totals,
            }
        )
        for key in totals:
            totals[key] += plan_totals[key]
    return {
        "project": project,
        "plan": plan,
        "since": start.isoformat(),
        "until": end.isoformat(),
        "threshold": threshold,
        "plans": plans,
        "totals": totals,
        "finding_type_recurrence": _finding_type_recurrence(history, start, end),
    }


# ── Delivered review reports ────────────────────────────────────────────────
# A plan review is dispatched as a run that emits its RUBRIC and FINDING lines
# into a report file, with a sidecar beside it naming the plan content it
# composed for. The report is the reviewer's raw output and the sidecar is what
# joins it to the plan; the record the dispatch gate reads is built from the
# two. Storing is keyed to the run that produced the report and is idempotent,
# so the gate can store a delivered report the coordinator never stored itself.

_REVIEW_REPORT_NAME = "report.md"
_REVIEW_SIDECAR_NAME = "plan-review.json"
# The snapshot is the plan's ``plan.html`` copied beside the report when a
# review is dispatched. It is the one durable copy of the plan content a stored
# review composed for, so coverage recomputes a review's unit digests from it
# and the store's definition of what a digest covers can change without
# re-reviewing a plan nobody touched. The writer in :mod:`reckon.crew.recovery`
# reads this spelling rather than restating it.
_REVIEW_SNAPSHOT_NAME = "plan.html"

# The report grammar (RUBRIC and FINDING lines) is parsed by
# reckon.crew.review.parse_plan_review_report, re-exported above, so the
# code-review and plan-report grammars read reviewer text through one reader.


def _plan_review_report_root(project: str, plan_slug: str) -> Path:
    """Return the plan-level review-report directory both readers build on.

    One owner for the report-directory layout: :func:`review_report_directory`
    extends it with a run id and :func:`delivered_reports` lists it, so the
    ``plan-review`` path segment is spelled here alone.
    """
    from reckon.crew.runs import reports_dir

    return reports_dir() / project / "plan-review" / plan_slug


def review_report_directory(project: str, plan_slug: str, run_id: str) -> Path:
    """Return the directory a review run writes its report and sidecar into."""
    return _plan_review_report_root(project, plan_slug) / run_id


def write_review_sidecar(
    directory: Path,
    *,
    project: str | None = None,
    plan_slug: str | None = None,
    plan_version: int | None = None,
    reviewed_blob_sha: str | None = None,
    document: Mapping[str, Any] | str | Path | None = None,
    rubric: str | None = None,
    report_path: Path | None = None,
    payload: Mapping[str, Any] | None = None,
    plan_path: str | Path | None = None,
    store_error: str | None = None,
    name: str = _REVIEW_SIDECAR_NAME,
    traced_units: Iterable[str] | None = None,
) -> Path:
    """Write the sidecar that joins a report to the plan content it read.

    The sidecar names what the review composed for — the plan slug, version,
    reviewed blob sha and content fingerprint, and the rubric — so the record is
    keyed to what the reviewer read rather than to what the plan says later. It
    is written beside the report through the shared atomic writer, so a reader
    never meets a half-written sidecar.

    The shape is built from the named fields, or carried back verbatim when
    ``payload`` is given, which is how a later reader that only adds a key
    rewrites the delivery's own bytes rather than re-deriving them. A store
    that refuses the delivery records its reason under ``store_error``; a
    delivery stored cleanly carries no such key.

    ``name`` is the sidecar's file name, so a code delivery's sidecar is written
    by this one writer under the name its own report kind is read by.

    ``traced_units`` records the units the review traced against the code. It
    defaults to what the completed :func:`review_scope` decided for this
    composition, falling back to the scope the composing block declared, so a
    first review that widened past the sections asked for records every unit it
    widened to; a whole-plan review carries no key.
    """
    directory = Path(directory)
    if payload is None:
        payload = {
            "project": str(project),
            "plan_slug": str(plan_slug),
            "plan_version": int(plan_version),
            "reviewed_blob_sha": str(reviewed_blob_sha),
            "plan_fingerprint": plan_fingerprint(document),
            "section_digests": _section_digests(document),
            "rubric": str(rubric),
            "report_path": str(Path(report_path)),
        }
        traced = (
            _normalise_sections(traced_units)
            if traced_units is not None
            else (_decided_units() or _REVIEW_SECTIONS.get() or ())
        )
        if traced:
            payload[TRACED_UNITS_KEY] = list(traced)
        commit = plan_commit_for(
            str(project),
            str(plan_slug),
            str(reviewed_blob_sha),
            plan_path=plan_path,
        )
        if commit:
            payload["plan_commit"] = commit
    else:
        payload = dict(payload)
    if store_error is not None:
        payload["store_error"] = str(store_error)
    path = directory / name
    write_json_atomically(path, payload, indent=2, sort_keys=True, mode=None)
    return path


def _stored_review_run_ids(project: str, plan_slug: str | None = None) -> set[str]:
    """Return the review-run ids the stored records for ``project`` carry.

    A caller that knows the plan names it, so the read takes that plan's
    records rather than every plan's: a promotion asks about one plan's
    reviews and the store holds every plan's. Omitted, the walk covers the
    whole project.
    """
    ids: set[str] = set()
    for record in list_plan_reviews(project=project, plan_slug=plan_slug):
        run_id = str(record.get("review_run_id") or "").strip()
        if run_id:
            ids.add(run_id)
    return ids


def _delivered_report_sidecars(
    root: Path,
    *,
    keep: Callable[[Mapping[str, Any]], bool],
    stored: set[str],
    sidecar_name: str | None = None,
) -> list[dict[str, Any]]:
    """Return the delivered reports under a report root, newest first.

    One walker serves both report roots. A delivered report is a directory
    carrying the report file and a sidecar beside it, and the caller supplies
    the predicate that recognises the kind it is reading, so the plan-review and
    code-review deliveries are enumerated the same way rather than by two walks
    that can disagree. Each returned dict is the sidecar plus ``report_path``
    (the report file's path), ``sidecar_path``, ``review_run_id`` (the
    directory's name unless the sidecar names its own) and ``stored`` — whether
    a stored record already carries that run id, so a composed report is not
    re-stored.
    """
    if not root.is_dir():
        return []
    name = sidecar_name or _REVIEW_SIDECAR_NAME
    found: list[dict[str, Any]] = []
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        sidecar_path = directory / name
        report_path = directory / _REVIEW_REPORT_NAME
        if not (sidecar_path.is_file() and report_path.is_file()):
            continue
        sidecar = _load(sidecar_path)
        if sidecar is None or not keep(sidecar):
            continue
        entry = dict(sidecar)
        entry["report_path"] = str(report_path)
        entry["sidecar_path"] = str(sidecar_path)
        entry["review_run_id"] = str(
            sidecar.get("review_run_id") or directory.name
        ).strip()
        entry["stored"] = entry["review_run_id"] in stored
        entry["_mtime_ns"] = report_path.stat().st_mtime_ns
        found.append(entry)
    found.sort(key=lambda item: item["_mtime_ns"], reverse=True)
    for entry in found:
        entry.pop("_mtime_ns", None)
    return found


def delivered_reports(
    project: str,
    plan_slug: str,
    *,
    plan_fingerprint: str | Iterable[str] | None = None,
    plan: Mapping[str, Any] | str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return the delivered review reports under a plan, newest first.

    A delivered report is a run directory carrying both ``report.md`` and its
    ``plan-review.json`` sidecar. Each returned dict is the sidecar plus
    ``report_path`` (the report file's path), ``review_run_id`` (the run
    directory's name), and ``stored`` — whether a stored record already carries
    that run id, so a composed report is not re-stored. A named
    ``plan_fingerprint`` — one digest or a set of digests, so a report stored
    under the legacy definition is still found — keeps only the reports whose
    sidecar carries one of them, which is how the gate finds the report for the
    content about to be built.
    ``plan`` accepts a path, document or state and selects both current and
    legacy fingerprints, taking precedence over ``plan_fingerprint``.
    """
    root = _plan_review_report_root(project, plan_slug)
    wanted = (
        _fingerprint_forms(plan)
        if plan is not None
        else _wanted_fingerprints(plan_fingerprint)
    )
    return _delivered_report_sidecars(
        root,
        keep=lambda sidecar: (
            wanted is None or str(sidecar.get("plan_fingerprint") or "") in wanted
        ),
        stored=_stored_review_run_ids(project, plan_slug),
    )


def delivered_code_reviews(project: str) -> list[dict[str, Any]]:
    """Return the delivered code-review reports under a project, newest first.

    A delivered code review is a neighbourhood directory carrying both
    ``report.md`` and its ``code-review.json`` sidecar, enumerated by the walker
    the plan deliveries use, so both kinds of delivery are read one way. Each
    returned dict is the sidecar plus ``report_path``, ``sidecar_path``,
    ``review_run_id`` and ``stored``, under the same keys a plan delivery
    carries.
    """
    return _delivered_report_sidecars(
        _code_review_report_root(project),
        keep=lambda sidecar: str(sidecar.get("subject") or "") == "code",
        stored=_stored_code_review_run_ids(project),
        sidecar_name=CODE_REVIEW_SIDECAR_NAME,
    )


def _stored_code_review_run_ids(project: str) -> set[str]:
    """Return the review-run ids the stored code reviews for ``project`` carry."""
    ids: set[str] = set()
    for record in list_code_reviews(project=project):
        run_id = str(record.get("review_run_id") or "").strip()
        if run_id:
            ids.add(run_id)
    return ids


def _delivered_status(parsed: Mapping[str, Any]) -> str:
    """The status a delivered report's record carries, at the moment it is stored.

    A report that leaves out one of its brief's items has not answered a check
    it owed, whatever rubric it was delivered under — content and design alike:
    its record is marked :data:`INCOMPLETE_STATUS` rather than stored as a
    finished review, and it covers nothing. A report that answered every item
    of its rubric stores as :data:`DEFAULT_STATUS`, exactly as before. The mark
    is decided here, from the parse's absent items, because that is where the
    rubric's shortfall is known.
    """
    return INCOMPLETE_STATUS if parsed["absent_items"] else DEFAULT_STATUS


def delivered_report_record(sidecar: Mapping[str, Any]) -> dict[str, Any]:
    """Build the store record a delivered review's sidecar and report describe.

    The sidecar's subject is read here, in one place, and selects the grammar
    the report is parsed under: a ``code`` subject through
    :func:`_code_review_record`, every other subject through
    :func:`parse_review_report`. The sidecar supplies the plan identity, the
    reviewed blob sha and the content fingerprint; the report named by
    ``report_path`` supplies the rubric's verdicts and findings. A parse that
    holds no rubric item and no finding was composed and never delivered — a
    snapshot and a sidecar with none of the reviewer's output beside it — so it
    is refused here as not a review rather than stored as an empty one, and the
    refusal names the grammar it read the report under. A parse that holds the
    brief's template placeholders in the place a verdict and a finding go is
    refused as unfinished, which is the state a reviewer writes its report in
    before it has read anything: storing it takes a record with no verdict and
    no finding back to the gate. The record carries an
    empty ``responses``, so its findings arrive unanswered and the
    gate refuses until each is answered. ``review_run_id`` is the report
    directory's name, which is what makes a re-read of the same delivered report
    idempotent.
    """
    subject = str(sidecar.get("subject") or "").strip()
    if subject == "code":
        return _code_review_record(sidecar)
    if subject == PORTFOLIO_SUBJECT:
        return _portfolio_review_record(sidecar)
    report_path = Path(str(sidecar.get("report_path") or ""))
    if not report_path.is_file():
        raise ValueError(f"delivered review report {report_path} does not exist")
    plan_version = sidecar.get("plan_version")
    if plan_version is None:
        raise ValueError("delivered review sidecar is missing plan_version")
    text = report_path.read_text(encoding="utf-8", errors="replace")
    rubric = str(sidecar.get("rubric") or "").strip()
    parsed = parse_review_report(text, rubric=rubric)
    if parsed["placeholders"]:
        raise UnfinishedReviewReportError(report_path, parsed["placeholders"])
    if not parsed["rubric_items"] and not parsed["findings"]:
        raise ValueError(
            f"delivered review report {report_path} carries no RUBRIC or "
            "FINDING line of the plan grammar, so it is not a review"
        )
    record = {
        "project": str(sidecar.get("project") or "").strip(),
        "plan_slug": str(sidecar.get("plan_slug") or "").strip(),
        "plan_version": int(plan_version),
        "rubric": rubric,
        "reviewed_blob_sha": str(sidecar.get("reviewed_blob_sha") or ""),
        "plan_fingerprint": str(sidecar.get("plan_fingerprint") or ""),
        "section_digests": dict(sidecar.get("section_digests") or {}),
        "findings": parsed["findings"],
        "responses": {},
        "status": _delivered_status(parsed),
        "review_run_id": report_path.parent.name,
        "rubric_items": parsed["rubric_items"],
        "absent_items": parsed["absent_items"],
        "plan_commit": str(sidecar.get("plan_commit") or ""),
    }
    traced = _traced_units(sidecar)
    if traced:
        record[TRACED_UNITS_KEY] = list(traced)
    return record


def _code_review_record(sidecar: Mapping[str, Any]) -> dict[str, Any]:
    """Build the store record a delivered code review's sidecar and report describe.

    The sidecar names the neighbourhood the review read; the report named by
    ``report_path`` supplies the item verdicts, the findings and the one
    treatment through :func:`reckon.crew.review.parse_health_review`, the
    health rubric's own reader, so a delivered report is read by the grammar it
    was emitted under rather than re-parsed here. The record is keyed by the
    neighbourhood rather than a plan version, so two reviews of one
    neighbourhood land under one key and a changed neighbourhood earns its own;
    ``review_run_id`` is the report directory the delivery was read from, which
    is what makes a re-read of the same delivered report idempotent. A parse
    that holds no rubric item and no finding was composed and never delivered,
    so it is refused here as not a review, and the refusal names the grammar it
    read the report under; a report that breaks the rubric's one-treatment rule
    is refused by :func:`reckon.crew.review.parse_health_review` rather than
    being stored as a review nobody made.
    """
    report_path = Path(str(sidecar.get("report_path") or ""))
    if not report_path.is_file():
        raise ValueError(f"delivered code review report {report_path} does not exist")
    key = str(sidecar.get("neighbourhood_key") or "").strip()
    if not key:
        raise ValueError("delivered code review sidecar is missing neighbourhood_key")
    text = report_path.read_text(encoding="utf-8", errors="replace")
    parsed = _review_store.parse_health_review(text)
    if not parsed["rubric_items"] and not parsed["findings"]:
        raise ValueError(
            f"delivered code review report {report_path} carries no RUBRIC or "
            "FINDING line of the health grammar, so it is not a review"
        )
    return {
        "subject": "code",
        "project": str(sidecar.get("project") or "").strip(),
        "neighbourhood_key": key,
        "around": str(sidecar.get("around") or ""),
        "reviewed_revision": str(sidecar.get("reviewed_revision") or ""),
        "named_paths": [str(path) for path in sidecar.get("named_paths") or ()],
        "modules": [str(module) for module in sidecar.get("modules") or ()],
        "rubric": parsed["rubric"],
        "rubric_items": parsed["rubric_items"],
        "absent_items": parsed["absent_items"],
        "findings": parsed["findings"],
        "treatment": parsed["treatment"],
        "responses": {},
        "status": DEFAULT_STATUS,
        "review_run_id": str(sidecar.get("review_run_id") or report_path.parent.name),
    }


def _store_delivered_report(
    sidecar: Mapping[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Parse the report a sidecar names and store its record, returning the path.

    The record is built by :func:`delivered_report_record`, so the staging store
    and the commit importer build one record from one reader. The write goes
    through the store that owns the record's subject — :func:`store_code_review`
    for a code review, :func:`store_plan_review` otherwise — so it is atomic and
    keyed the way every stored review of that kind is.
    """
    record = delivered_report_record(sidecar)
    if str(record.get("subject") or "") == "code":
        return store_code_review(record, base_dir=base_dir)
    if str(record.get("subject") or "") == PORTFOLIO_SUBJECT:
        return store_portfolio_review(record, base_dir=base_dir)
    path = store_plan_review(record, base_dir=base_dir)
    _commit_record_when_run_promoted(record)
    return path


def _commit_record_when_run_promoted(
    record: Mapping[str, Any],
) -> Path | None:
    """Commit a staging record whose delivering run has already promoted.

    A promotion commits the reviews it finds staged before it appends the run's
    ledger row, so the row's commit carries them. A delivery that reaches the
    store later — a pass over a plan whose review already landed — writes its
    record with no promotion left to commit it, and the record then stays in the
    host staging store and never travels with the tree. So the store commits
    such a record itself, through the same committed writer a promotion uses,
    whenever the crew run that produced it already holds a ledger row.

    A record whose run has not promoted is left staged: its own promotion is the
    one write that commits it, so nothing is committed twice. A project with no
    committed reviews tree, or a record that needs no run of its own, resolves
    nowhere to commit and is left as the store wrote it.

    A commit that fails raises out of this pass rather than being swallowed: the
    record is still staged and otherwise nothing would commit it, so a delivery
    that could not land its record must fail loudly where its caller can see it.
    """
    project = str(record.get("project") or "").strip()
    plan_slug = str(record.get("plan_slug") or "").strip()
    composed = str(record.get("review_run_id") or "").strip()
    crew_run = _review_store._plan_review_crew_run_id(project, plan_slug, composed)
    if not crew_run:
        return None
    from reckon.crew.open_run_index import has_row

    if not has_row(project, crew_run):
        return None
    if _review_store.committed_review_root(project) is None:
        return None
    from reckon.crew import review_records

    path = review_records.store_committed_review(record, project=project)
    review_records.commit_record_write(project, path)
    return path


def store_delivered_reviews(
    project: str,
    plan_slug: str,
    *,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Store every unstored delivered review for a plan, recording refusals.

    A delivered review is a report a review run left on the durable report path
    with a sidecar beside it. It is stored at the moment the plan is built, so
    the coordinator never runs a store step. Every delivered code review for
    the project is stored on the same pass, whether its subject was a plan
    (``--around``) or one or more paths (``--path``), keyed by the
    neighbourhood it read, so a code review takes the plan-build route a plan
    review does rather than needing a store step of its own. A delivery the
    store refuses is recorded on its own
    sidecar, under ``store_error``, with the reason, rather than skipped, so the
    next reader sees why the review did not take rather than the review's own
    absence. A delivery that stores on a later pass has that reason cleared from
    its sidecar, so the file never contradicts the stored review beside it. The
    returned list names each refused delivery and its reason, for a caller that
    reports them.
    """
    refused = _store_deliveries(
        delivered_reports(project, plan_slug), base_dir=base_dir
    )
    refused += _store_deliveries(delivered_code_reviews(project), base_dir=base_dir)
    refused += _store_deliveries(
        delivered_portfolio_reviews(project), base_dir=base_dir
    )
    return refused


class UnfinishedReviewReportError(ValueError):
    """A delivered report still carries the brief's template placeholders.

    A reviewer writes its report into the file its dispatch granted, and the
    brief hands it the line shapes to emit. A report read while that is still
    being written carries the placeholders where a verdict and a finding go, and
    the grammar reads it as a finished review — the placeholder is non-empty
    text and the FINDING line carries a claim of nothing — so storing it takes a
    record with no verdict and no finding back to the gate. The error is its own
    type because the store's pass must tell the two states apart: a report held
    by a live reviewer is read again later, while the same report once its
    reviewer has ended is a delivery defect.

    ``placeholders`` names the tokens the report still carries, in the order
    they appear, so the refusal says which places to fill rather than that the
    report is unfinished.
    """

    def __init__(self, path: str | Path, placeholders: Iterable[str]) -> None:
        self.path = Path(path)
        self.placeholders = list(placeholders)
        super().__init__(
            f"delivered review report {self.path} still carries the brief's "
            f"placeholders {', '.join(self.placeholders)} where its verdicts "
            "and findings go"
        )


def _review_run_is_live(sidecar: Mapping[str, Any]) -> bool:
    """Whether the run that writes this delivery's report still has a worker.

    A plan review's report directory is named for the composed review, which is
    not a crew run, so the run that actually wrote the report is the one its
    ``dispatch.json`` sidecar names. That run's own pointer and the process it
    records are what every liveness decision on this host is taken from. A
    directory naming no run, or a pointer that cannot be read, answers not live:
    a report nothing is writing is finished however it reads, and reading an
    unknown liveness as live would hold a review open forever.
    """
    project = str(sidecar.get("project") or "").strip()
    plan_slug = str(sidecar.get("plan_slug") or "").strip()
    composed = str(sidecar.get("review_run_id") or "").strip()
    crew_run = _review_store._plan_review_crew_run_id(project, plan_slug, composed)
    if not crew_run:
        return False
    from reckon.crew.node import CrewError
    from reckon.crew.process_liveness import record_process_alive

    try:
        record = runs.read_pointer(crew_run)
    except (CrewError, OSError, ValueError):
        return False
    return record_process_alive(record) is True


def _store_deliveries(
    sidecars: Iterable[Mapping[str, Any]],
    *,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Store each delivered review, recording a refusal on its own sidecar.

    One loop serves both delivery kinds, so a plan report and a code report are
    stored, refused and cleared the same way. An already-stored delivery is
    skipped. A report that still carries the brief's template placeholders is
    held rather than refused while the run that writes it is live: the reviewer
    is still reading, the file is half-written, and a refusal recorded against a
    live reviewer would send a coordinator to repair a review that is mid-turn.
    The same report once that reviewer has ended is a delivery defect, recorded
    on the sidecar and returned, because nothing will finish it and the review
    the plan owed never arrived. The returned list names each refused delivery
    and its reason.
    """
    refused: list[dict[str, Any]] = []
    for sidecar in sidecars:
        if sidecar.get("stored"):
            continue
        try:
            _store_delivered_report(sidecar, base_dir=base_dir)
        except UnfinishedReviewReportError as exc:
            if _review_run_is_live(sidecar):
                # The reviewer may finish the report this pass read, so a
                # reason recorded now would name a defect that is not one yet.
                _clear_store_error(sidecar)
                continue
            _record_store_error(sidecar, f"{type(exc).__name__}: {exc}")
            refused.append(
                {
                    "review_run_id": sidecar.get("review_run_id"),
                    "store_error": f"{type(exc).__name__}: {exc}",
                }
            )
        except (OSError, ValueError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            _record_store_error(sidecar, reason)
            refused.append(
                {"review_run_id": sidecar.get("review_run_id"), "store_error": reason}
            )
        else:
            _clear_store_error(sidecar)
    return refused


def _delivery_sidecar_path(sidecar: Mapping[str, Any]) -> Path:
    """Return a delivery's own sidecar file, whatever its report kind named it.

    The walker records the sidecar path it read, so a code delivery's
    ``code-review.json`` is amended through the same helpers a plan delivery's
    ``plan-review.json`` is; a sidecar dict that carries no path falls back to
    the plan-review name beside its report.
    """
    named = str(sidecar.get("sidecar_path") or "")
    if named:
        return Path(named)
    return Path(str(sidecar.get("report_path") or "")).parent / _REVIEW_SIDECAR_NAME


def _record_store_error(sidecar: Mapping[str, Any], reason: str) -> None:
    """Write a refused delivery's reason onto its own sidecar.

    The delivery's existing payload is read back and rewritten through the one
    sidecar writer with ``store_error`` added, so the shape keeps one spelling
    and a later reader reads the cause off the file rather than its absence. A
    sidecar that cannot be read leaves nothing to amend and is skipped.
    """
    report_path = Path(str(sidecar.get("report_path") or ""))
    directory = report_path.parent
    sidecar_path = _delivery_sidecar_path(sidecar)
    payload = _load(sidecar_path)
    if payload is None:
        return
    write_review_sidecar(
        directory, payload=payload, store_error=reason, name=sidecar_path.name
    )


def _clear_store_error(sidecar: Mapping[str, Any]) -> None:
    """Remove a stale ``store_error`` from a delivery that has now stored.

    A delivery refused once and stored cleanly on a later pass would otherwise
    keep a reason for a refusal that no longer holds, contradicting the stored
    review beside it. The sidecar is read back and rewritten through the one
    sidecar writer without the key; a sidecar that carries no ``store_error`` is
    left untouched, so a clean store writes nothing.
    """
    report_path = Path(str(sidecar.get("report_path") or ""))
    directory = report_path.parent
    sidecar_path = _delivery_sidecar_path(sidecar)
    payload = _load(sidecar_path)
    if payload is None or "store_error" not in payload:
        return
    payload.pop("store_error", None)
    write_review_sidecar(directory, payload=payload, name=sidecar_path.name)


# ── Code reviews: one neighbourhood as the subject ──────────────────────────
# A plan review reads a plan and is keyed by the plan's content; a code review
# reads the production modules a plan (or a set of paths) names together with
# the modules one import away from them, so its brief names a neighbourhood
# rather than a document and its record is keyed by that neighbourhood. The
# import adjacency comes from the reachability instrument on
# :mod:`reckon.served_code`, the findings from the findings reader on
# :mod:`reckon.crew.findings`, and the four interface figures from
# :mod:`reckon.interface_counts` — this module composes the brief and keys the
# report directory, and reuses the reviewer grammars the store already owns.

# A code review run's node id carries this prefix, so a live run is recognisable
# as a code review rather than a run review or a plan review.
CODE_REVIEW_NODE_PREFIX = "review-code-"
# The report directory a code review writes into, beside the plan-review root
# under the crew reports directory: ``<reports>/<project>/code-review/<key>``,
# where ``<key>`` is the neighbourhood it read.
CODE_REVIEW_REPORTS_DIRNAME = "code-review"
# The sidecar a code review's report directory carries, named for its kind so a
# reader of the directory is not told the report is a plan review, and so the
# delivery walker finds it by the name this kind writes.
CODE_REVIEW_SIDECAR_NAME = "code-review.json"
# The name a stored code review occupies in the review store, which it shares
# with plan reviews: ``code-<neighbourhood>.json`` beside the
# ``plan-<slug>.v<N>.json`` family, so the plan-review listing — which takes
# only that family — never mixes the two populations.
CODE_REVIEW_FILE_PREFIX = "code-"

# The write-path sentence a plan section carries, and the path-shaped tokens it
# names. A section's write paths are authored prose rather than markup, so the
# composer reads the sentence that states them and takes the ``.py`` paths from
# it rather than guessing at any path-like token in the prose. The label ends in
# a colon or a full stop: both are authored as a bold lead-in, and a section
# that writes "Write paths." rather than "Write paths:" states the same paths.
_WRITE_PATHS_SENTENCE = re.compile(r"write\s+paths?\s*[.:]", re.IGNORECASE)
_PY_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")


def code_review_paths_from_plan(plan: Mapping[str, Any] | str | Path) -> list[str]:
    """The production paths a plan's implementable sections name as write paths.

    Only the sections still declared implementable contribute: a landed or
    deferred section's write paths describe work already done, so its modules
    are not the neighbourhood about to be built. The paths are read from the
    "Write paths" sentence each such section carries, in document order and
    without duplicates, so the composer and a reader of the plan agree on what
    the section claims. A plan whose input carries no document text, or names
    no implementable section, yields no path rather than an invented one.
    """
    from reckon.roadmap import implementable_sections

    document = _as_document(plan)
    if document is None:
        return []
    implementable = set(
        implementable_sections(_as_state(plan).get("section_declarations"))
    )
    if not implementable:
        return []
    found: list[str] = []
    for identity, prose in _plan_html.section_prose(document):
        if identity not in implementable:
            continue
        match = _WRITE_PATHS_SENTENCE.search(prose)
        if match is None:
            continue
        for token in _PY_PATH_TOKEN.findall(prose[match.end() :]):
            if token not in found:
                found.append(token)
    return found


def landed_run_paths(project: str, plan: str, repository: str | Path) -> list[str]:
    """The paths a plan's landed runs changed, in promotion order.

    A section that names no write paths leaves the composer nothing to resolve
    from the plan text, but the plan still has a history: each landed run
    recorded the commits it produced, and the paths those commits changed are
    the production surface a review of that plan has to cover. The paths are
    read from the committed ledger and the runs' own commit range, so the
    neighbourhood is measured rather than inferred. An unreadable ledger or a
    commit git can no longer show contributes nothing rather than failing the
    composition: the caller still refuses a plan with no readable history.
    """
    from reckon import ledger
    from reckon.clones import changed_paths

    if not project or not plan:
        return []
    try:
        records = ledger.runs(project, plan=plan) or []
    except (ledger.LedgerError, OSError, ValueError):
        return []
    tree = Path(repository)
    found: list[str] = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        base = str(record.get("base_sha") or "").strip()
        commits = [
            str(commit).strip()
            for commit in record.get("commits") or ()
            if str(commit).strip()
        ]
        tip = commits[-1] if commits else ""
        for path in changed_paths(tree, base, tip):
            if path not in found:
                found.append(path)
    return found


def code_review_key(named: Iterable[str], modules: Iterable[str]) -> str:
    """A filesystem-safe key for a neighbourhood, so its report dir is stable.

    The key digests the union of the named paths and the adjacent modules, so
    two reviews of one neighbourhood share a directory and a changed
    neighbourhood earns its own — the neighbourhood is the identity a code
    review is stored under.
    """
    return _digest(sorted({str(item) for item in named} | {str(m) for m in modules}))[
        :12
    ]


def _project_repository(project: str) -> str:
    """The checkout a project's code review reads, resolved from its mount."""
    from reckon.crew.dispatch import resolve_project_repository

    return str(resolve_project_repository(project, None))


def _module_probes(path: str, package: str) -> list[str]:
    """The dotted module a ``--path`` token names, as absolute candidates.

    ``neighbourhood`` reads a module name or a package-relative ``.py`` file
    path, so the token is normalised by the same owner: strip a ``.py`` suffix,
    drop a leading ``<package>/`` path prefix, turn separators into dots, and
    try the token both as given and under the package. The caller pops trailing
    components to fall back to an enclosing module, mirroring the reachability
    instrument's resolution.
    """

    from reckon import served_code

    dotted = served_code.dotted_token(path, package)
    if not dotted:
        return []
    return [dotted, f"{package}.{dotted}"]


def _modules_beneath(path: str, modules: frozenset[str], package: str) -> list[str]:
    """The production modules strictly beneath ``path`` when it names a directory.

    The modules come from the package snapshot :func:`neighbourhood` reads, so a
    file outside the package or untracked at the reviewed revision is not
    admitted. A path that names a plain file or a leaf module has no module
    beneath it and yields the empty list, as does a directory carrying no
    ``.py`` module.
    """

    for probe in _module_probes(path, package):
        beneath = sorted(m for m in modules if m.startswith(f"{probe}."))
        if beneath:
            return beneath
    return []


def _names_a_module(path: str, modules: frozenset[str], package: str) -> bool:
    """Whether ``path`` names a production module exactly in the snapshot.

    A file or leaf-module token resolves to the module it spells; the search
    does not fall back to an enclosing module, so a directory carrying no
    ``.py`` module is not silently read as the package around it.
    """

    return any(probe in modules for probe in _module_probes(path, package))


def _expand_code_review_paths(
    repository: str, head: str, paths: Iterable[str]
) -> list[str]:
    """Expand each ``--path`` to the production modules it names.

    A path naming a directory expands to every production module beneath it in
    the package snapshot at ``head``, so naming a directory reviews its modules
    rather than matching nothing. A path naming a file or a leaf module is kept
    verbatim, so a single-file subject composes as it did before directories
    were accepted. A path resolving to no production module is refused by name
    rather than composing a brief with no neighbourhood. The tokens also settle
    the reviewed package when the repository declares several candidates, so
    ``--path nova/equilibrium/topology.py`` reads ``nova`` rather than being
    refused.
    """
    from reckon import served_code
    from reckon.crew.node import CrewError

    requested = [str(path).strip() for path in paths]
    modules = served_code.package_modules(repository, head, requested)
    package = next((m.split(".", 1)[0] for m in modules), "")
    named: list[str] = []
    for path in requested:
        text = path
        if not text:
            continue
        expanded = _modules_beneath(text, modules, package)
        if expanded:
            for module in expanded:
                if module not in named:
                    named.append(module)
        elif _names_a_module(text, modules, package):
            if text not in named:
                named.append(text)
        else:
            raise CrewError(
                f"--path {text!r} matched no production module at the reviewed head"
            )
    return named


def code_review_subject(
    project: str,
    session: str,
    *,
    around: str = "",
    paths: Iterable[str] = (),
    local: bool = False,
    repo: str | None = None,
    revision: str = "",
) -> dict[str, Any]:
    """Resolve a code subject: the neighbourhood of a plan's or a named path's modules.

    The named paths come from ``--path`` when given, otherwise from the
    implementable sections' write paths of the plan named by ``--around``,
    falling back to the paths that plan's landed runs changed when its sections
    name none. The neighbourhood is those paths' modules plus every production
    module one import away in either direction, read from the reachability
    instrument so
    the composer adds no second import walker. The subject carries the resolved
    repository and head, so the brief and the record describe one revision.
    """
    from reckon.crew.node import CrewError

    named: list[str] = []
    if around:
        from reckon import flight

        docs = flight.mounted_project_docs().get(project)
        if docs is None:
            raise CrewError(f"project {project!r} has no mounted docs")
        plan_path = docs / "plans" / f"{around}.html"
        if not plan_path.is_file():
            raise CrewError(f"plan {around!r} does not exist at {plan_path}")
        named = code_review_paths_from_plan(plan_path)
    repository = str(repo or _project_repository(project))
    if around and not named:
        named = landed_run_paths(project, around, repository)
    if around and not named:
        raise CrewError(
            f"plan {around!r} names no implementable section write paths and its "
            "landed runs changed no path a review can read"
        )
    from reckon import fleet_index

    head = revision or str(fleet_index._git_head(Path(repository)) or "")
    requested = [str(path).strip() for path in paths if str(path).strip()]
    if requested:
        for module in _expand_code_review_paths(repository, head, requested):
            if module not in named:
                named.append(module)
    if not named:
        raise CrewError("a code review names a plan (--around) or one or more --path")
    adjacent = sorted(neighbourhood(repository, head, named))
    return {
        "subject": "code",
        "project": project,
        "session": session,
        "local": local,
        "repo": repository,
        "head": head,
        "around": around,
        "named_paths": named,
        "modules": adjacent,
        "run_id": runs.new_run_id(
            f"{CODE_REVIEW_NODE_PREFIX}{code_review_key(named, adjacent)}"
        ),
    }


def _named_finding_roots(named: Iterable[str]) -> list[str]:
    """The repository paths a review's named paths cover.

    A named path arrives in one of two shapes. A plan's section write paths are
    repository paths — a file or a directory — and are taken as they are. The
    paths a ``--path`` names are resolved to production modules at the reviewed
    head, so they arrive dotted, and a stored finding is keyed by the file it
    names rather than by the module that file holds. A dotted name therefore
    contributes the module's file and the package directory of the same name, so
    a finding on a module named either way is found. Matching a named directory
    is by path boundary rather than by a bare string prefix, so a sibling whose
    name merely begins with the directory's is not stored beneath it.
    """
    roots: list[str] = []
    for name in named:
        text = str(name).strip()
        if not text:
            continue
        if "/" not in text and "." in text:
            module_path = text.replace(".", "/")
            roots.extend((module_path + ".py", module_path))
        else:
            roots.append(text.rstrip("/"))
    return roots


def _open_findings_for(subject: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The open findings the stored reviews carry against the named paths.

    ``None`` is the store that exists and could not be read: no row was
    measured, so a caller reporting a count must say so rather than report the
    empty list an unread store and an empty one both produce.
    """
    from reckon.crew import findings as findings_reader

    roots = _named_finding_roots(subject.get("named_paths") or ())
    try:
        grouped = findings_reader.findings_by_path(
            str(subject["project"]), root=str(subject["repo"])
        )
    except (OSError, ValueError):
        return None
    if grouped.get("unreadable"):
        return None
    return [
        row
        for group in grouped.get("paths") or ()
        if any(
            _domain_rules.path_at_or_beneath(str(group.get("path")) or "", root)
            for root in roots
        )
        for row in group.get("rows") or ()
        if row.get("disposition") == "open"
    ]


def _interface_figure_line(subject: Mapping[str, Any]) -> str:
    """The four interface figures at the reviewed revision, as one brief line."""
    from reckon import interface_counts

    figures = interface_counts.count_revision(
        str(subject["repo"]), str(subject.get("head") or "")
    )
    rendered = ", ".join(
        f"{name} {figures.get(name, 0)}" for name in interface_counts.COUNT_KEYS
    )
    return f"Interface figures: {rendered}"


def code_review_brief(subject: Mapping[str, Any]) -> str:
    """Compose the health-review brief for a code subject.

    The brief is the health rubric verbatim — so a reviewer in any mounted
    project reads the same six items — followed by what the neighbourhood is:
    the named paths, the modules one import away, the open findings already
    stored against the named paths, and the four interface figures. The reviewer
    is told the report path so its emission lands where the store reads it.
    """
    prompt = _review_store.load_health_review_prompt().rstrip("\n")
    modules = list(subject.get("modules") or ())
    lines = [
        prompt,
        "",
        f"Reviewed revision: {subject.get('head') or '<unresolved>'}",
        "Named paths: " + ", ".join(subject.get("named_paths") or ()),
        "Neighbourhood modules (one import away): "
        + (", ".join(modules) if modules else "none"),
        _interface_figure_line(subject),
    ]
    open_findings = _open_findings_for(subject)
    if open_findings is None:
        # The store exists and could not be read: no row was measured, so a
        # count or "none" here would report an absence the reader never saw.
        lines.append(
            "Open findings: the stored findings could not be read for the named "
            "paths, so this brief carries no count; treat the store as unknown "
            "rather than empty."
        )
    elif open_findings:
        lines.append(
            "Open findings already stored against the named paths; cite these by "
            "their row rather than re-reporting them:"
        )
        for row in open_findings:
            where = f"{row.get('path')}:{row.get('line')}".rstrip(":")
            severity = row.get("severity") or "finding"
            lines.append(f"- {where} [{severity}] {row.get('text') or ''}".rstrip())
    else:
        lines.append("Open findings already stored against the named paths: none.")
    report_path = code_review_report_directory(subject) / "report.md"
    lines.append(f"Report path: {report_path}")
    return "\n".join(lines) + "\n"


def _code_review_report_root(project: str) -> Path:
    """The directory a project's code-review report keys live under.

    One owner for the report-root layout: :func:`code_review_report_directory`
    extends it with a neighbourhood key and :func:`delivered_code_reviews` lists
    it, so the ``code-review`` path segment is spelled here alone.
    """
    return runs.reports_dir() / project / CODE_REVIEW_REPORTS_DIRNAME


def code_review_report_directory(
    subject: Mapping[str, Any] | None = None,
    *,
    project: str | None = None,
    key: str | None = None,
) -> Path:
    """The report directory a code review writes into, keyed by its neighbourhood.

    The directory is ``<crew reports root>/<project>/code-review/<key>``, the
    code-review sibling of the plan-review report root, keyed by the
    neighbourhood the review read so two reviews of one neighbourhood share a
    directory.
    """
    resolved_project = str(project or (subject or {}).get("project") or "")
    resolved_key = str(
        key
        or code_review_key(
            (subject or {}).get("named_paths") or (),
            (subject or {}).get("modules") or (),
        )
    )
    return _code_review_report_root(resolved_project) / resolved_key


def code_review_fields(
    subject: Mapping[str, Any], *, write: bool = False
) -> dict[str, Any]:
    """The dispatch fields a code subject composes, with or without writing them.

    ``write`` False returns the fields and the composed brief text a preview
    needs while creating nothing; ``write`` True materialises the brief so a
    real dispatch hands its reviewer one durable path.
    """
    directory = code_review_report_directory(subject)
    brief = directory / "brief.md"
    brief_text = code_review_brief(subject)
    if write:
        directory.mkdir(parents=True, exist_ok=True)
        brief.write_text(brief_text, encoding="utf-8")
        write_review_sidecar(
            directory,
            payload=_code_review_sidecar(subject),
            name=CODE_REVIEW_SIDECAR_NAME,
        )
    key = code_review_key(
        subject.get("named_paths") or (), subject.get("modules") or ()
    )
    return {
        "subject": "code",
        "run_id": str(subject.get("run_id") or ""),
        "project": str(subject.get("project") or ""),
        "repo": str(subject.get("repo") or ""),
        "head": str(subject.get("head") or ""),
        "session": str(subject.get("session") or SESSION_PLACEHOLDER),
        "node_id": f"{CODE_REVIEW_NODE_PREFIX}{key}",
        "time_budget": "20m",
        "brief": str(brief),
        "brief_text": brief_text,
        "goal": (
            f"health-review the neighbourhood of {subject.get('project')} modules "
            + ", ".join(subject.get("named_paths") or ())
        ),
        "done_when": (
            f"{directory / 'report.md'} carries a RUBRIC line for each of the six "
            "health items, one FINDING line per defect, and exactly one TREATMENT "
            "line; the manifest names the delivered report"
        ),
        "write_path": str(directory),
        "write_paths": [str(directory)],
    }


def _code_review_sidecar(subject: Mapping[str, Any]) -> dict[str, Any]:
    """The sidecar payload that joins a code report to the neighbourhood it read.

    The identity a code review is stored under is its neighbourhood, so the
    sidecar carries the key together with the paths and modules it was taken
    over, the revision the reviewer read and the plan it was composed around.
    ``review_run_id`` is carried so the report directory, which is keyed by the
    neighbourhood rather than by the run, still tells the store which delivery a
    record came from and a re-read of one report stores idempotently.
    """
    key = code_review_key(
        subject.get("named_paths") or (), subject.get("modules") or ()
    )
    return {
        "subject": "code",
        "project": str(subject.get("project") or ""),
        "around": str(subject.get("around") or ""),
        "neighbourhood_key": key,
        "reviewed_revision": str(subject.get("head") or ""),
        "named_paths": [str(path) for path in subject.get("named_paths") or ()],
        "modules": [str(module) for module in subject.get("modules") or ()],
        "report_path": str(code_review_report_directory(subject) / _REVIEW_REPORT_NAME),
        "node_id": f"{CODE_REVIEW_NODE_PREFIX}{key}",
        "session": str(subject.get("session") or ""),
        "review_run_id": str(subject.get("run_id") or ""),
    }


def dispatch_code_review(
    subject: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    launcher: Any = None,
    priority: int = 0,
) -> dict[str, Any]:
    """Dispatch one read-only review node for a code subject, or preview it.

    The node carries the composed brief and writes only its report directory, so
    the run is read-only: it proposes a treatment rather than changing code. A
    preview resolves the same command and brief a dispatch would use and creates
    nothing, so a ``--dry-run`` leaves the reports root untouched.
    """
    import importlib

    from reckon.crew.node import TaskNode
    from reckon.crew.recovery_review_subject import _review_dispatch_tokens

    fields = code_review_fields(subject, write=not dry_run)
    node = TaskNode(
        id=str(fields["node_id"]),
        goal=str(fields["goal"]),
        plan="",
        section="",
        brief=str(fields["brief"]),
        role="review",
        spec_level="exact",
        done_when=str(fields["done_when"]),
        write_paths=list(fields["write_paths"]),
        time_budget=str(fields["time_budget"]),
    )
    if dry_run:
        return {
            "dispatched": False,
            "dry_run": True,
            "brief_text": fields["brief_text"],
            "node": node.as_dict(),
            "argv": _review_dispatch_tokens(
                fields, ["--local"] if subject.get("local") else []
            ),
        }
    resolved = (
        config
        if config is not None
        else runs.resolved_tick_config(str(fields["project"]))
    )
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    result = dispatch_module.dispatch(
        node=node,
        project=str(fields["project"]),
        repo=str(fields["repo"]),
        config=resolved,
        session=str(fields["session"]),
        launcher=launcher,
        watch_required=True,
        unreconciled_override=True,
        route="deterministic",
        local=bool(subject.get("local")),
        # A review the lane holds is recorded as a queued request and relaunched
        # later by the admission pass, which rebuilds the unreconciled waiver
        # from these options: the waiver passed above is not carried onto the
        # queued request, so the option must be recorded here or the relaunch
        # refuses the review for the run it exists to reconcile.
        dispatch_options={
            "allow_unreconciled_runs": True,
            **({"priority": int(priority)} if priority > 0 else {}),
        },
    )
    return {**result, "brief_text": fields["brief_text"]}


def _code_review_store_dir(project: str, base_dir: str | Path | None = None) -> Path:
    """The directory a project's stored code reviews occupy.

    The store root is the one plan reviews use; a code review's file is named
    ``code-<neighbourhood>.json``, so both populations share the root without
    the plan-review readers seeing a code review as one of theirs.
    """
    return _review_store.review_store_root(base_dir) / project


def code_review_path(
    project: str, key: str, base_dir: str | Path | None = None
) -> Path:
    """Return the durable path of the code review a neighbourhood key names."""
    return (
        _code_review_store_dir(project, base_dir)
        / f"{CODE_REVIEW_FILE_PREFIX}{key}.json"
    )


def store_code_review(
    record: Mapping[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Persist one code review keyed by its neighbourhood, returning the path.

    A code review's record is keyed by the neighbourhood it read rather than by
    a plan version, so two reviews of one neighbourhood land under one key and a
    changed neighbourhood earns its own record. The record must name a subject:
    a neighbourhood key with the findings or the rubric verdicts of a review, so
    a file that carries no review material is refused here rather than read
    later as an empty review. A missing ``timestamp`` is stamped with the
    current UTC moment. The write is atomic, through the shared writer's
    temporary-and-rename.
    """
    project = str(record.get("project") or "").strip()
    key = str(record.get("neighbourhood_key") or "").strip()
    if not project:
        raise ValueError("code review record is missing project")
    if not key:
        raise ValueError("code review record is missing neighbourhood_key")
    if not _review_store.carries_review_material(record):
        raise ValueError(
            "code review record carries no review material — findings, rubric "
            "verdicts a treatment or a reviewed revision — so it is not a review"
        )
    stored = dict(record)
    stored["project"] = project
    stored["neighbourhood_key"] = key
    if not stored.get("status"):
        stored["status"] = DEFAULT_STATUS
    if not stored.get("timestamp"):
        stored["timestamp"] = datetime.now(UTC).isoformat()
    path = code_review_path(project, key, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _review_store.record_written(path, stored)
    from reckon.crew.findings import note_record_written

    note_record_written(path, project=project)
    return path


def list_code_reviews(
    project: str | None = None,
    *,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return every stored code review, newest last.

    Code reviews share the store root with plan reviews; only files named
    ``code-<neighbourhood>.json`` are read here, so a listing never returns a
    plan review as a code review. ``project`` restricts the walk to one project
    directory; omitted, every project directory under the root is read. Each
    record carries its ``review_path`` so a caller can rewrite the file it read.
    """
    root = _review_store.review_store_root(base_dir)
    if project is None:
        directories = (
            sorted(child for child in root.iterdir() if child.is_dir())
            if root.is_dir()
            else []
        )
    else:
        directories = [root / project]
    found: list[dict[str, Any]] = []
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(f"{CODE_REVIEW_FILE_PREFIX}*.json")):
            record = _load(path)
            if record is None:
                continue
            record["review_path"] = str(path)
            found.append(record)
    found.sort(key=lambda record: str(record.get("timestamp") or ""))
    return found


def code_review_record(
    project: str,
    key: str,
    *,
    base_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Read one stored code review by the neighbourhood it is keyed under.

    The store is keyed by the neighbourhood rather than by a plan version, so
    this is the whole lookup: a review of a neighbourhood that has not changed
    is the record this returns, and no fingerprint comparison is involved.
    """
    return _load(code_review_path(project, key, base_dir))


# ── Portfolio reviews: one disposition per live plan ────────────────────────
# A plan review reads one plan and a code review reads one neighbourhood; a
# portfolio review reads every non-shipped plan of a project, or of one sprint,
# so its brief carries one figure row per plan in scope and the reviewer emits
# one DISPOSITION line per plan. The figures come from the readers that already
# own them — the plan parse, the roadmap rows and the derived plan age — and the
# composer computes none of them itself. The parser refuses a reviewer's output
# that omits a plan in scope and names the plan it omitted, because a
# disposition round that silently skips a plan has not read the portfolio.

PORTFOLIO_REVIEW_RUBRIC = "currency"
PORTFOLIO_SUBJECT = "portfolio"
PORTFOLIO_NODE_PREFIX = "review-portfolio-"
PORTFOLIO_REPORTS_DIRNAME = "portfolio-review"
PORTFOLIO_SIDECAR_NAME = "portfolio-review.json"
PORTFOLIO_FILE_PREFIX = "portfolio-"
_PORTFOLIO_REVIEW_PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "portfolio_review.md"
)

# The disposition verbs a portfolio reviewer may emit. A verb that names a
# target carries it after the verb; the rest stand alone.
PORTFOLIO_DISPOSITIONS: tuple[str, ...] = (
    "keep",
    "close",
    "merge-into",
    "retire",
    "re-sprint",
)
PORTFOLIO_TARGETED_DISPOSITIONS: tuple[str, ...] = ("merge-into", "re-sprint")

# The scope spellings a portfolio subject resolves from: every non-shipped plan
# of the project, one sprint's member plans, or a single plan.
PORTFOLIO_SCOPE_PROJECT = "portfolio"
PORTFOLIO_SCOPE_SPRINT = "sprint"
PORTFOLIO_SCOPE_PLAN = "plan"

# ``DISPOSITION <slug>: <verb> [target] — <evidence>`` is the one line shape the
# reviewer emits per plan. The evidence separator is an em dash, with the plain
# double-hyphen accepted as the same separator.
_DISPOSITION_LINE_RE = re.compile(r"^DISPOSITION\s+(\S+?)\s*:\s*(.+)$", re.IGNORECASE)
_EVIDENCE_SEPARATORS: tuple[str, ...] = ("—", " -- ", "-- ")


class PortfolioReviewError(ValueError):
    """A reviewer's portfolio output cannot be read into dispositions.

    ``missing`` names the plans in scope the output failed to dispose of, so a
    caller reports the omitted plan by name rather than as a shape failure.
    """

    def __init__(self, message: str, *, missing: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.missing = list(missing)


def load_portfolio_review_prompt() -> str:
    """Read the portfolio-review rubric from disk at call time."""
    return _PORTFOLIO_REVIEW_PROMPT_PATH.read_text(encoding="utf-8")


def _split_evidence(tail: str) -> tuple[str, str]:
    """Split a disposition tail into its action text and its evidence."""
    for separator in _EVIDENCE_SEPARATORS:
        if separator in tail:
            action, _, evidence = tail.partition(separator)
            return action.strip(), evidence.strip()
    return tail.strip(), ""


def _parse_disposition(text: str) -> tuple[str, str, str]:
    """Parse one DISPOSITION tail into ``(verb, target, evidence)``."""
    action_text, evidence = _split_evidence(text)
    verb, _, target = action_text.partition(" ")
    verb = verb.strip().lower()
    target = target.strip()
    if verb not in PORTFOLIO_DISPOSITIONS:
        raise PortfolioReviewError(
            f"disposition {verb!r} is not one of {PORTFOLIO_DISPOSITIONS}"
        )
    if verb in PORTFOLIO_TARGETED_DISPOSITIONS and not target:
        raise PortfolioReviewError(f"disposition {verb!r} names no target")
    return verb, target, evidence


def parse_portfolio_review(text: str, *, plans: Iterable[str]) -> dict[str, Any]:
    """Parse a delivered portfolio report into one disposition per plan in scope.

    Every plan named in ``plans`` must carry exactly one ``DISPOSITION`` line;
    an output that omits a plan is refused, and the refusal names the omitted
    plan rather than reporting a body that merely parsed short.
    """
    in_scope = [str(plan) for plan in plans]
    dispositions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in _review_store._review_text_lines(text):
        match = _DISPOSITION_LINE_RE.match(line)
        if match is None:
            continue
        slug = match.group(1)
        verb, target, evidence = _parse_disposition(match.group(2).strip())
        dispositions.append(
            {
                "plan_slug": slug,
                "disposition": verb,
                "target": target,
                "evidence": evidence,
            }
        )
        seen.add(slug)
    missing = [plan for plan in in_scope if plan not in seen]
    if missing:
        raise PortfolioReviewError(
            "portfolio review omits "
            f"{len(missing)} plan(s) in scope: {', '.join(missing)}",
            missing=missing,
        )
    return {
        "rubric": PORTFOLIO_REVIEW_RUBRIC,
        "plans": in_scope,
        "dispositions": dispositions,
    }


# ── The figures, from the readers that own them ─────────────────────────────


def _project_docs_dir(project: str) -> Path:
    """The mounted docs directory of a project, or a refusal naming it."""
    from reckon import flight
    from reckon.crew.node import CrewError

    docs = flight.mounted_project_docs().get(project)
    if docs is None:
        raise CrewError(f"project {project!r} has no mounted docs")
    return Path(docs)


def _plan_paths(docs_dir: Path) -> list[tuple[str, Path]]:
    """Every plan file under a project's ``plans`` directory, slug order."""
    plans_dir = docs_dir / "plans"
    if not plans_dir.is_dir():
        return []
    return [(path.stem, path) for path in sorted(plans_dir.glob("*.html"))]


def _open_followups(state: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The followups a plan carries that are not yet resolved."""
    return [
        followup
        for followup in state.get("followups") or ()
        if isinstance(followup, Mapping)
        and str(followup.get("status") or "").strip().lower() != "resolved"
    ]


def project_section_readiness(
    project: str, docs_dir: Path
) -> dict[str, dict[str, Any]]:
    """Build the roadmap once and expose every implementable section verdict."""
    try:
        from reckon.mcp_discovery import _discover_project, _inventory_row
        from reckon.roadmap import (
            build_roadmap,
            roadmap_build_scope,
            section_verdicts_by_plan,
        )

        with roadmap_build_scope(
            resolve_coordinators=False, audit_landings=False
        ) as scope:
            discovered = _discover_project(project, None)
            roadmap = scope.built
            if roadmap is None:
                inventory = [
                    _inventory_row(item) for item in discovered.get("inventory", [])
                ]
                roadmap = build_roadmap(
                    project,
                    inventory,
                    list(discovered.get("sprints", [])),
                    active_sprint_id=discovered.get("active_sprint_id"),
                    docs_dir=docs_dir,
                )
    except Exception:  # noqa: BLE001 - an unbuildable roadmap yields no verdict
        return {}
    return section_verdicts_by_plan(roadmap)


def _plan_inventory_item(
    project: str, docs_dir: Path, slug: str
) -> dict[str, Any] | None:
    """One plan's inventory row, read from its own document.

    The row carries the fields the roadmap judges a plan's readiness by — its
    status and relations, its gates, decisions, followups and section
    declarations — assembled the way the project discovery assembles them, so a
    bounded read gives the roadmap the same row a whole-project read would. A
    plan file that is absent yields nothing, and the roadmap then reports the
    plan the way it reports any plan it does not find.
    """
    from reckon import _plan_html
    from reckon._schema import decision_sections, section_depends_on
    from reckon.serve import _read_readiness_state, edge_row

    path = docs_dir / "plans" / f"{slug}.html"
    if not path.is_file():
        return None
    rec = _plan_html.parse_meta(path)
    gates, decisions, followups, declarations = _read_readiness_state(path)
    text = _plan_html.read_state_and_text_file(path)[1]
    item: dict[str, Any] = {
        "slug": slug,
        "project": project,
        "type": rec.get("type", "plan"),
        "title": rec.get("title") or slug,
        "status": rec.get("status", ""),
        "archived": rec.get("archived") or "",
        "summary": rec.get("summary", ""),
        "owner": rec.get("owner", ""),
        "modified": rec.get("modified", ""),
        "version": int(rec.get("version") or 0),
        "sprint": rec.get("sprint") or None,
        "roi": rec.get("roi", "mid"),
        "effort": rec.get("effort", "M"),
        "effort_hours": rec.get("effort_hours"),
        "wall_clock_hours": rec.get("wall_clock_hours"),
        "effort_calibrated": rec.get("effort_calibrated"),
        "capability": rec.get("capability"),
        "tier": rec.get("tier"),
        "graph_handle": rec.get("graph_handle") or None,
        "impl": rec.get("impl", 0),
        "dec_open": rec.get("dec_open", 0),
        "decisions": decisions,
        "followups": followups,
        "blockers": list(rec.get("blockers") or []),
        "gates": gates,
        "section_declarations": declarations,
        "section_depends_on": section_depends_on(text) or {},
        "decision_sections": decision_sections(text) or {},
        **edge_row(rec),
    }
    if rec.get("north_star"):
        item["north_star"] = rec["north_star"]
    return item


def section_readiness_rows(
    project: str,
    docs_dir: Path,
    plan: str,
    *,
    refs: Iterable[str] = (),
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """One plan's readiness rows, read from its document and its waits' documents.

    A dispatch checks the readiness of its own section, and that verdict depends
    on the plan's own holds and on whether the sections it waits on have landed.
    Both live in plan documents, so this reads ``plan`` and the plans its
    declared waits name — the section waits the plan carries and the whole-plan
    ``depends_on`` edges — plus any plan an extra wait ref names, and derives
    their verdicts through the roadmap's own verdict function. Nothing else in
    the project is read.

    The returned inventory holds the plans actually read, keyed by slug, so a
    caller asked about a section on a plan outside this set can tell the
    difference between "not ready" and "not read".
    """
    from reckon.roadmap import section_readiness_rows as _rows_for

    inventory = _readiness_inventory(project, docs_dir, plan, refs=refs)
    rows = _rows_for(project, inventory, docs_dir=docs_dir)
    return rows, {str(item["slug"]): item for item in inventory}


def _readiness_inventory(
    project: str,
    docs_dir: Path,
    plan: str,
    *,
    refs: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Read one plan and the plans its declared or extra waits name."""
    from reckon import _plan_html
    from reckon._schema import parse_plan_ref, section_depends_on

    slugs: list[str] = [plan]

    def add(slug: str) -> None:
        if slug and slug not in slugs:
            slugs.append(slug)

    path = docs_dir / "plans" / f"{plan}.html"
    if path.is_file():
        state = _plan_html.read_state_file(path)
        for ref in state.get("depends_on") or ():
            parsed = parse_plan_ref(str(ref))
            if parsed is not None:
                add(parsed.slug)
        declared = section_depends_on(
            path.read_text(encoding="utf-8", errors="replace")
        )
        for wait_refs in (declared or {}).values():
            for ref in wait_refs if isinstance(wait_refs, list) else ():
                parsed = parse_plan_ref(str(ref))
                if parsed is not None:
                    add(parsed.slug)
    for ref in refs:
        parsed = parse_plan_ref(str(ref))
        if parsed is not None:
            add(parsed.slug)

    return [
        item
        for slug in slugs
        if (item := _plan_inventory_item(project, docs_dir, slug)) is not None
    ]


def _readiness_by_slug(project: str, docs_dir: Path) -> dict[str, str]:
    """Each plan's readiness from the shared project and section read."""

    return {
        slug: verdict["readiness"]
        for slug, verdict in project_section_readiness(project, docs_dir).items()
    }


def _plan_figure(
    slug: str,
    path: Path,
    *,
    docs_dir: Path,
    repo_dir: Path,
    readiness: str,
) -> dict[str, Any]:
    """One plan's portfolio figures, each from the reader that owns it."""
    from reckon.doccheck import derived_plan_age
    from reckon.roadmap import implementable_sections

    state = _plan_html.parse_plan(path, slug)
    modified = str(state.get("modified") or "")
    age_days, age_source = derived_plan_age(
        modified, fallback_path=path, repo_dir=repo_dir, docs_dir=docs_dir
    )
    declarations = state.get("section_declarations") or {}
    return {
        "plan_slug": slug,
        "status": str(state.get("status") or ""),
        "impl": float(state.get("impl") or 0.0),
        "impl_source": str(state.get("impl_source") or ""),
        "sprint": str(state.get("sprint") or ""),
        "age_days": age_days,
        "age_source": age_source,
        "open_sections": implementable_sections(declarations),
        "open_followups": _open_followups(state),
        "readiness": readiness,
    }


def _all_plans(project: str, docs_dir: Path, *, repo_dir: Path) -> list[dict[str, Any]]:
    """Every plan of a project with its figures, plans only, document order."""
    readiness = _readiness_by_slug(project, docs_dir)
    figures: list[dict[str, Any]] = []
    for slug, path in _plan_paths(docs_dir):
        state = _plan_html.parse_plan(path, slug)
        if str(state.get("type") or "plan") != "plan":
            continue
        figures.append(
            _plan_figure(
                slug,
                path,
                docs_dir=docs_dir,
                repo_dir=repo_dir,
                readiness=readiness.get(slug, "unknown"),
            )
        )
    return figures


def _sprint_member_slugs(project: str, sprint_id: str) -> set[str]:
    """The plan slugs a sprint names as its items."""
    from reckon._store import sprint_item_slug

    members: set[str] = set()
    try:
        from reckon.mcp_discovery import _discover_project

        discovered = _discover_project(project, None)
    except Exception:  # noqa: BLE001 - an unreadable sprint yields no members
        return members
    for sprint in discovered.get("sprints", []) or ():
        if str(sprint.get("id") or "") != sprint_id:
            continue
        for item in sprint.get("items") or ():
            slug = sprint_item_slug(item)
            if slug:
                members.add(slug)
    return members


def portfolio_review_subject(
    project: str,
    session: str,
    *,
    scope: str = PORTFOLIO_SCOPE_PROJECT,
    sprint: str = "",
    plan: str = "",
    local: bool = False,
) -> dict[str, Any]:
    """Resolve a portfolio subject: the plans in scope and their figures.

    The scope is every non-shipped plan of the project (``portfolio``), one
    sprint's member plans (``sprint``), or a single plan (``plan``). Only plans
    whose status is not shipped are read, so a plan already delivered does not
    earn a disposition it cannot need. Every figure comes from a reader that
    already owns it; none is derived here.
    """
    from reckon.crew.dispatch import resolve_project_repository
    from reckon.doccheck import SHIPPED_PLAN_STATUSES

    docs_dir = _project_docs_dir(project)
    repo_dir = Path(resolve_project_repository(project, None))
    figures = _all_plans(project, docs_dir, repo_dir=repo_dir)
    if scope == PORTFOLIO_SCOPE_PLAN:
        figures = [figure for figure in figures if figure["plan_slug"] == plan]
        if not figures:
            from reckon.crew.node import CrewError

            raise CrewError(f"plan {plan!r} does not exist in project {project!r}")
    elif scope == PORTFOLIO_SCOPE_SPRINT:
        members = _sprint_member_slugs(project, sprint)
        figures = [
            figure
            for figure in figures
            if figure["plan_slug"] in members or figure["sprint"] == sprint
        ]
    else:
        scope = PORTFOLIO_SCOPE_PROJECT
    figures = [
        figure
        for figure in figures
        if figure["status"].strip().lower() not in SHIPPED_PLAN_STATUSES
    ]
    plan_slugs = [figure["plan_slug"] for figure in figures]
    scope_key = _digest(
        {"scope": scope, "sprint": sprint, "plan": plan, "plans": sorted(plan_slugs)}
    )[:12]
    return {
        "subject": PORTFOLIO_SUBJECT,
        "project": project,
        "session": session,
        "local": local,
        "scope": scope,
        "sprint": sprint,
        "plan": plan,
        "scope_key": scope_key,
        "plans": figures,
        "run_id": runs.new_run_id(f"{PORTFOLIO_NODE_PREFIX}{scope_key}"),
    }


def _figure_line(figure: Mapping[str, Any]) -> str:
    """One plan's figures as a single brief line."""
    age = figure.get("age_days")
    age_text = "unknown" if age is None else f"{age}d"
    return (
        f"PLAN {figure['plan_slug']}: status={figure['status']} "
        f"impl={figure['impl']:g} ({figure['impl_source'] or 'unknown'}) "
        f"sprint={figure['sprint'] or 'none'} age={age_text} "
        f"({figure['age_source']}) "
        f"open_sections={len(figure['open_sections'])} "
        f"open_followups={len(figure['open_followups'])} "
        f"readiness={figure['readiness']}"
    )


def portfolio_review_brief(subject: Mapping[str, Any]) -> str:
    """Compose the portfolio-review brief for a portfolio subject.

    The brief is the portfolio rubric verbatim, followed by one figure line per
    plan in scope — status, derived impl and its source, sprint, commit age,
    open section declarations and followups, and the roadmap readiness verdict —
    and the report path the reviewer's emission must land on.
    """
    prompt = load_portfolio_review_prompt().rstrip("\n")
    figures = list(subject.get("plans") or ())
    lines = [
        prompt,
        "",
        f"Plans in scope ({len(figures)}):",
    ]
    lines.extend(_figure_line(figure) for figure in figures)
    report_path = portfolio_review_report_directory(subject) / _REVIEW_REPORT_NAME
    lines.append(f"Report path: {report_path}")
    return "\n".join(lines) + "\n"


def _portfolio_review_report_root(project: str) -> Path:
    """The directory a project's portfolio-review report keys live under."""
    return runs.reports_dir() / project / PORTFOLIO_REPORTS_DIRNAME


def portfolio_review_report_directory(
    subject: Mapping[str, Any] | None = None,
    *,
    project: str | None = None,
    key: str | None = None,
) -> Path:
    """The report directory a portfolio review writes into, keyed by its scope."""
    resolved_project = str(project or (subject or {}).get("project") or "")
    resolved_key = str(key or (subject or {}).get("scope_key") or "")
    return _portfolio_review_report_root(resolved_project) / resolved_key


def _portfolio_review_sidecar(subject: Mapping[str, Any]) -> dict[str, Any]:
    """The sidecar that joins a portfolio report to the scope it read."""
    return {
        "subject": PORTFOLIO_SUBJECT,
        "project": str(subject.get("project") or ""),
        "scope": str(subject.get("scope") or ""),
        "sprint": str(subject.get("sprint") or ""),
        "plan": str(subject.get("plan") or ""),
        "scope_key": str(subject.get("scope_key") or ""),
        "plans": [figure["plan_slug"] for figure in subject.get("plans") or ()],
        "report_path": str(
            portfolio_review_report_directory(subject) / _REVIEW_REPORT_NAME
        ),
        "node_id": f"{PORTFOLIO_NODE_PREFIX}{subject.get('scope_key')}",
        "session": str(subject.get("session") or ""),
        "review_run_id": str(subject.get("run_id") or ""),
    }


def portfolio_review_fields(
    subject: Mapping[str, Any], *, write: bool = False
) -> dict[str, Any]:
    """The dispatch fields a portfolio subject composes, with or without writing."""
    directory = portfolio_review_report_directory(subject)
    brief = directory / "brief.md"
    brief_text = portfolio_review_brief(subject)
    if write:
        directory.mkdir(parents=True, exist_ok=True)
        brief.write_text(brief_text, encoding="utf-8")
        write_review_sidecar(
            directory,
            payload=_portfolio_review_sidecar(subject),
            name=PORTFOLIO_SIDECAR_NAME,
        )
    count = len(subject.get("plans") or ())
    return {
        "subject": PORTFOLIO_SUBJECT,
        "run_id": str(subject.get("run_id") or ""),
        "project": str(subject.get("project") or ""),
        "plan": "",
        "section": "",
        "session": str(subject.get("session") or SESSION_PLACEHOLDER),
        "node_id": f"{PORTFOLIO_NODE_PREFIX}{subject.get('scope_key')}",
        "time_budget": "30m",
        "brief": str(brief),
        "brief_text": brief_text,
        "goal": (
            f"dispose of the {count} plan(s) in scope of {subject.get('project')}"
        ),
        "done_when": (
            f"{directory / _REVIEW_REPORT_NAME} carries one DISPOSITION line per "
            "plan in scope; the manifest names the delivered report"
        ),
        "write_path": str(directory),
        "write_paths": [str(directory)],
    }


def dispatch_portfolio_review(
    subject: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    launcher: Any = None,
    priority: int = 0,
) -> dict[str, Any]:
    """Dispatch one read-only portfolio review node, or preview it."""
    import importlib

    from reckon.crew.node import TaskNode
    from reckon.crew.recovery_review_subject import _review_dispatch_tokens

    fields = portfolio_review_fields(subject, write=not dry_run)
    node = TaskNode(
        id=str(fields["node_id"]),
        goal=str(fields["goal"]),
        plan="",
        section="",
        brief=str(fields["brief"]),
        role="review",
        spec_level="exact",
        done_when=str(fields["done_when"]),
        write_paths=list(fields["write_paths"]),
        time_budget=str(fields["time_budget"]),
    )
    if dry_run:
        return {
            "dispatched": False,
            "dry_run": True,
            "brief_text": fields["brief_text"],
            "node": node.as_dict(),
            "argv": _review_dispatch_tokens(
                fields, ["--local"] if subject.get("local") else []
            ),
        }
    resolved = (
        config
        if config is not None
        else runs.resolved_tick_config(str(fields["project"]))
    )
    dispatch_module = importlib.import_module("reckon.crew.dispatch")
    result = dispatch_module.dispatch(
        node=node,
        project=str(fields["project"]),
        repo=str(_project_repository(str(fields["project"]))),
        config=resolved,
        session=str(fields["session"]),
        launcher=launcher,
        watch_required=True,
        unreconciled_override=True,
        route="deterministic",
        local=bool(subject.get("local")),
        dispatch_options={
            "allow_unreconciled_runs": True,
            **({"priority": int(priority)} if priority > 0 else {}),
        },
    )
    return {**result, "brief_text": fields["brief_text"]}


def delivered_portfolio_reviews(project: str) -> list[dict[str, Any]]:
    """Return the delivered portfolio-review reports under a project, newest first."""
    return _delivered_report_sidecars(
        _portfolio_review_report_root(project),
        keep=lambda sidecar: str(sidecar.get("subject") or "") == PORTFOLIO_SUBJECT,
        stored=_stored_portfolio_run_ids(project),
        sidecar_name=PORTFOLIO_SIDECAR_NAME,
    )


def _stored_portfolio_run_ids(project: str) -> set[str]:
    """Return the review-run ids the stored portfolio reviews carry."""
    return {
        run_id
        for record in list_portfolio_reviews(project)
        if (run_id := str(record.get("review_run_id") or "").strip())
    }


def portfolio_review_path(
    project: str, scope_key: str, base_dir: str | Path | None = None
) -> Path:
    """Return the durable path of the portfolio review a scope key names."""
    return (
        _review_store.review_store_root(base_dir)
        / project
        / f"{PORTFOLIO_FILE_PREFIX}{scope_key}.json"
    )


def store_portfolio_review(
    record: Mapping[str, Any],
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Persist one portfolio review keyed by its scope, returning the path.

    The record is keyed by the scope it read rather than by a plan version, so
    two reviews of one scope land under one key and a changed scope earns its
    own record. A record carrying no disposition is refused here rather than
    read later as an empty review.
    """
    project = str(record.get("project") or "").strip()
    key = str(record.get("scope_key") or "").strip()
    if not project:
        raise ValueError("portfolio review record is missing project")
    if not key:
        raise ValueError("portfolio review record is missing scope_key")
    if not record.get("dispositions"):
        raise ValueError("portfolio review record carries no disposition")
    stored = dict(record)
    stored["project"] = project
    stored["scope_key"] = key
    if not stored.get("status"):
        stored["status"] = DEFAULT_STATUS
    if not stored.get("timestamp"):
        stored["timestamp"] = datetime.now(UTC).isoformat()
    path = portfolio_review_path(project, key, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomically(
        path, stored, indent=2, sort_keys=True, fsync=False, mode=None
    )
    return path


def list_portfolio_reviews(
    project: str | None = None,
    *,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return every stored portfolio review, newest last."""
    root = _review_store.review_store_root(base_dir)
    if project is None:
        directories = (
            sorted(child for child in root.iterdir() if child.is_dir())
            if root.is_dir()
            else []
        )
    else:
        directories = [root / project]
    found: list[dict[str, Any]] = []
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob(f"{PORTFOLIO_FILE_PREFIX}*.json")):
            record = _load(path)
            if record is None:
                continue
            record["review_path"] = str(path)
            found.append(record)
    found.sort(key=lambda record: str(record.get("timestamp") or ""))
    return found


def _portfolio_review_record(sidecar: Mapping[str, Any]) -> dict[str, Any]:
    """Build the store record a delivered portfolio report describes."""
    report_path = Path(str(sidecar.get("report_path") or ""))
    if not report_path.is_file():
        raise ValueError(f"delivered portfolio report {report_path} does not exist")
    key = str(sidecar.get("scope_key") or "").strip()
    if not key:
        raise ValueError("delivered portfolio sidecar is missing scope_key")
    plans = [str(plan) for plan in sidecar.get("plans") or ()]
    text = report_path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_portfolio_review(text, plans=plans)
    return {
        "subject": PORTFOLIO_SUBJECT,
        "project": str(sidecar.get("project") or "").strip(),
        "scope": str(sidecar.get("scope") or ""),
        "sprint": str(sidecar.get("sprint") or ""),
        "plan": str(sidecar.get("plan") or ""),
        "scope_key": key,
        "plans": plans,
        "rubric": PORTFOLIO_REVIEW_RUBRIC,
        "dispositions": parsed["dispositions"],
        "responses": {},
        "status": DEFAULT_STATUS,
        "review_run_id": str(sidecar.get("review_run_id") or report_path.parent.name),
    }
