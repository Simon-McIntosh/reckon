from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reckon._timestamps import parse_iso
from reckon.crew.node import (
    NEEDS_HELP_MARKER,
    TaskNode,
    is_test_path,
    negative_control_is_none,
    parse_duration,
    role_may_write_repository_paths,
)

# The commit-and-manifest-early contract, embedded in every composed prompt.
# It lives here so it reaches a worker who never reads a reference document:
# the prompt embeds no protocol reference by design, so a discipline carried
# only by a reference file reaches nobody. Kept as a standalone constant so a
# test can compose with it masked out and diff against the live prompt, which
# proves the addition is removable and nothing else changed. The reason states
# loss recovery, never prevention: a durable write before a long generation
# survives that generation failing.
DURABLE_WRITE_CONTRACT = (
    "CONTRACT — DURABLE WRITES\n"
    "  Commit each deliverable as it completes rather than once at the end, and\n"
    "  write your manifest carrying whatever you already hold before beginning\n"
    "  any long output. This is recovery, not death prevention: a durable write\n"
    "  preceding a long generation survives that generation failing."
)


def _resolved_exclusive_patterns(project: str, worktree: str) -> tuple[str, ...]:
    """The classes git cannot reconcile in this checkout, for the scope block.

    The brief states what the fence seals, so it reads the list the launch's
    fence is composed from (``unmergeable_patterns``) rather than the shipped
    defaults alone: a project's own declared patterns name paths its worker is
    refused for, and a brief that left them out would describe a narrower seal
    than the one in force.

    A declaration that cannot be read, and a worktree that does not exist, fall
    back to the shipped classes. Composing a prompt must not fail on a fence
    declaration another surface already reports, and the shipped classes are
    what such a fence seals anyway.
    """
    from reckon.crew.runs import DEFAULT_EXCLUSIVE_PATHS, unmergeable_patterns

    try:
        return tuple(unmergeable_patterns(project or None, Path(worktree)))
    except (OSError, ValueError):
        return tuple(DEFAULT_EXCLUSIVE_PATHS)


# The heading the scope fence is carried under. One spelling, so a reader
# handed two briefs compares the same marker, and a test can find the block
# without parsing prose.
SCOPE_HEADING = (
    "FENCE — SCOPE (the worktree is writable; the declared paths say where the "
    "change is expected)"
)


def scope_block(
    node: TaskNode, *, paths: Iterable[str] = (), patterns: Iterable[str] = ()
) -> str:
    """Compose the scope fence: what may be written, and what is expected.

    A dispatched node may change any file in its repository that git can
    reconcile, so the fence states the worktree as writable and the declared
    paths as the place its change is expected. Only the classes git cannot
    reconcile are writable when declared, and those are named here so a worker
    learns the rule from the brief it was handed rather than from a refusal at
    promotion.

    ``paths`` and ``patterns`` are the declarations to state. A caller that
    composes with nothing reads the node's own write paths and the shipped
    classes alone, which is what a node declaring no write path is fenced
    against. ``compose_prompt`` passes the resolved list, so a project's own
    exclusive patterns — the ones its fence actually seals — are named beside
    the shipped ones rather than left out of the brief. A
    declaration written absolutely names a location outside the checkout — a
    role's own delivery root — so it is stated as a delivery grant rather than
    as an expected edit.

    A node that declares no repository path is stated that way rather than as an
    empty list: the repository is its writable scope, and printing "none" under
    a heading that reads "nothing outside them" is what told a worker its whole
    scope was an evidence fragment.
    """
    from reckon.crew.runs import DEFAULT_EXCLUSIVE_PATHS

    declared = [str(path) for path in (paths or node.write_paths) if str(path).strip()]
    repository_paths = [path for path in declared if not Path(path).is_absolute()]
    delivery = [path for path in declared if Path(path).is_absolute()]
    lines = [
        SCOPE_HEADING,
        "  Writable: the whole worktree — any file git can merge, declared or not.",
        "  The declared paths are where this node's change is expected, and a review",
        "  compares your diff against them; editing a mergeable file outside them",
        "  neither refuses nor blocks the node.",
    ]
    if repository_paths:
        lines.append("  Expected:")
        lines.extend(f"  {path}" for path in repository_paths)
    else:
        lines.extend(
            [
                "  Expected: the repository itself. No write path is declared, so",
                "  nothing narrows what this node is expected to change.",
            ]
        )
    if delivery:
        lines.append(
            "  Delivery grants outside the repository (named, not expected edits):"
        )
        lines.extend(f"  {path}" for path in delivery)
    exclusive = list(patterns) or list(DEFAULT_EXCLUSIVE_PATHS)
    lines.extend(
        [
            "  Writable only when a dispatch declares it: a path a merge cannot",
            "  reconcile — a plan document, a cumulative evidence record, generated",
            "  state, a figure topic directory, a dependency manifest, a dependency",
            "  lock, a generated or binary receipt, or a directory claim. In this",
            "  checkout",
            f"  those patterns are: {', '.join(exclusive)} — plus any pattern this",
            "  project adds.",
            "  The fence holds those read-only where none is declared.",
        ]
    )
    return "\n".join(lines)


# The falsifiable-evidence contract, embedded in every composed prompt beside
# the durable-write one. It lives here for the same reason its sibling does:
# the prompt embeds no protocol reference by design, so a discipline carried
# only by a reference file reaches nobody. Every clause states a mechanical
# rule and names no repository, path, tool, model or project, because this text
# reaches workers on every project that syncs this package. Kept as a
# standalone constant so a test can compose with it masked out and diff against
# the live prompt, which proves the addition is removable and nothing else
# changed.
FALSIFIABLE_EVIDENCE_CONTRACT = (
    "CONTRACT — EVIDENCE THAT COULD HAVE FAILED\n"
    "  Confirm a previously recorded defect still reproduces before repairing it and\n"
    "  quote the reproduction; where the behaviour is already correct, verify it and\n"
    "  add the missing test rather than reimplementing a working guard.\n"
    "  A passing suite never shows that a guard fires, so make the guarded thing\n"
    "  happen and show the refusal.\n"
    "  Treat an implausible measurement as a claim about the instrument first: a\n"
    "  zero, an empty result or a uniform column needs the check shown to see\n"
    "  something known present before an absence is reported.\n"
    "  Read the receipt rather than the absence of an error, and verify a change\n"
    "  landed by a marker it introduced rather than one it removed.\n"
    "  Record the commits and paths you changed; a coordinator cannot see your\n"
    "  tree, so an unfilled field reads as no work."
)

# The rubric self-check contract. A delivery is judged against a rubric of
# dimensions, and a worker that records its own reading of each one before it
# delivers gives a reviewer the same answers while the work is still in the
# worker's hands, when a gap costs one more turn rather than a whole round.
# The manifest is the store because the manifest is the record a coordinator
# and a repair already read, so the self-check travels with the delivery rather
# than in a channel nobody inspects. An absent line is reported as absent, not
# as a passing verdict: a rubric that credits silence is one that always
# passes. Kept as a standalone constant so a test can compose with it masked
# out and diff against the live prompt, which proves the addition is removable
# and scoped.
RUBRIC_SELF_CHECK_CONTRACT = (
    "CONTRACT — YOUR RUBRIC SELF-CHECK BEFORE DELIVERY\n"
    "  Before you deliver, record one line per review dimension in your manifest:\n"
    "  `rubric.<dimension>: <state>`. State each dimension against the work you\n"
    "  are about to deliver rather than against what you intended to do. Write\n"
    "  `rubric.<dimension>: answered` for a dimension you have answered; for one\n"
    "  you have not, write what is missing. A dimension with no line is reported\n"
    "  as no self-check at all, never as a passing one."
)

# The write-fence rule, embedded in every composed prompt beside the two
# contracts above. It lives here for the same reason its siblings do: the
# prompt embeds no protocol reference by design, so a rule carried only by a
# reference file reaches nobody. Both halves are stated — the rule the worker
# obeys, and the mechanical reason it holds — so a worker that never reads the
# fence's own plan still learns why a write outside its grants fails rather
# than merely that it must not try. Kept as a standalone constant so a test can
# compose with the rule sentence deleted and diff against the live prompt,
# which proves the rule arrives only through this text.
FENCE_WRITE_GRANT_CONTRACT = (
    "FENCE — WRITE GRANTS\n"
    "  Never write the operator's memory directory or any path outside your\n"
    "  granted write paths. The fence enforces this: a write outside your\n"
    "  grants is refused as a read-only file system."
)

# The small-node rule, embedded beside the landing sentence in each landing
# contract so a worker knows when its node is small and what a small node owes.
# Both carriers read it: a brief node is small on the same terms, and its
# `landing:` line lands on the run's record rather than on a plan section. It
# lives here for the same reason its siblings do: the prompt
# embeds no protocol reference by design, so a discipline carried only by a
# reference file reaches nobody. Every clause states a mechanical threshold and
# names no repository, path, tool, model or project, because this text reaches
# workers on every project that syncs this package. The two limbs of the size
# test are disjoint by construction — a diff reaching product source or tests
# answers the first limb's 50-line bound, while a record-only diff answers the
# second's wider 300-line bound — so the pair is one rule with one verdict per
# node rather than two that could disagree. Kept as a standalone constant so a
# test can compose with it masked out and diff against the live prompt, which
# proves the addition is removable and scoped.
SMALL_NODE_RULE = (
    "  A node is small when its diff has at most 50 changed lines (added plus\n"
    "  deleted), or when it changes no product source or tests and has at most\n"
    "  300 changed lines. A small node writes one `landing:` line in its manifest,\n"
    "  stating what changed and its measure's figure. Any single data file above\n"
    "  300,000 bytes belongs in the run directory, not the repository.\n"
)

# The evidence rule, stated in one place and composed into every landing
# contract. The rule it replaces was carried in four constants — the small-node
# rule, both landing contracts and the artifact clause — and they drifted into
# telling one worker both to draw a figure and to withhold one. A worker obeys
# the withholding clause and writes a fragment of prose, so the figure reflex
# has to be the only clause on the subject rather than one of two that disagree.
EVIDENCE_FIGURE_RULE_HEADER = "EVIDENCE — WHAT A RESULT OWES\n"

# The obligations that hold whichever side of the figure condition the node is
# on. This is the text a change edits, and because every landing contract reads
# it through the one producer below, editing it here composes into every prompt.
EVIDENCE_FIGURE_RULE_COMMON = (
    "  Keep evidence prose to the landing line, and write an evidence fragment\n"
    "  only for a negative result; the landing fragment is always permitted at\n"
    "  its scope path.\n"
)

# The figure sentence, composed only where the done-when states a measure. It
# asks for the figure and names where the node's own fence puts it; the location
# is a format field so the plan carrier and the brief carrier state the same
# rule with the directory each actually grants.
EVIDENCE_FIGURE_ANNOUNCED = (
    "  Your done-when states a measure, so draw the figure that shows it — or an\n"
    "  animation where the result is a sequence in time — wherever the result is\n"
    "  one a figure shows more clearly than prose, and name it on the manifest's\n"
    "  `figures:` line.\n"
)
EVIDENCE_FIGURE_WITHHELD = (
    "  Your done-when states no measure, so this node has no figure to draw.\n"
)

# The figure-location sentence, composed beside the figure sentence so a worker
# that does not draw this node still learns where a figure its work warrants
# belongs. Carried in the plan carrier naming the node's own directory, which is
# the directory its fence grants.
FIGURE_LOCATION_SENTENCE = (
    "  A figure goes under the topic directory {directory} with the\n"
    "  project-absolute {src}; never an image of what is naturally a table.\n"
)

# The words a done-when uses to name a figure artifact. A word-boundary match
# keeps a longer word that merely contains one of them — "paragraph" holding
# "graph" — from being read as the node naming a figure.
FIGURE_NAME_PATTERN = re.compile(
    r"\b(?:figures?|diagrams?|plots?|charts?|graphs?)\b", re.IGNORECASE
)

# The forms a done-when uses to state a measure rather than name a figure
# artifact: a number carrying a unit, a count of anything, or a word of
# proportion or comparison. A gate that cuts runtime by 30 percent states a
# measure whether or not it says "figure", and so does one that reduces 120
# sequential calls to 3 batched ones or halves the runtime; the clause composed
# from the done-when has to read that way, or the node is told it states no
# measure while its own done-when states one. A bare number is a count of
# something, a proportional verb compares two quantities, and a fraction noun is
# read against what follows it ("a tenth of") so an ordinal such as "the third
# helper" is not mistaken for a measure.
MEASURE_PATTERN = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:%|per\s?cent\b|percentage\s+points?\b|"
    r"ms\b|milli\s?seconds?\b|µs\b|micro\s?seconds?\b|ns\b|"
    r"nano\s?seconds?\b|seconds?\b|minutes?\b|hours?\b|days?\b|times\b|"
    r"x\b|bytes?\b|[kmg]b\b|lines?\b|rows?\b|tests?\b|nodes?\b|"
    r"runs?\b|points?\b)"
    r"|\b\d+(?:[.,]\d+)?\b"
    r"|\b(?:halve[sd]?|halving|double[sd]?|triple[sd]?|quadruple[sd]?"
    r"|(?:(?:two|three|four|five|ten|hundred|thousand)fold))\b"
    r"|\b(?:one\s+)?(?:half|third|quarter|fifth|tenth)s?\s+of\b",
    re.IGNORECASE,
)


def _evidence_figure_rule(done_when: str, *, directory: str, src: str) -> str:
    """Compose the evidence rule for this node's own done-when.

    The rule's text is stated once in the constants above; this function is the
    one producer every landing contract reads, so a change to the rule's wording
    changes it in every composed contract rather than in one of four copies. A
    done-when stating a measure — naming a figure artifact, or stating a
    measured quantity such as a percentage or a duration — gets the figure asked
    for; one stating neither is told it has no figure to draw, and is asked for
    none. The node's done-when is the only input, so the clause states which side
    this node is on rather than asking the worker to apply a conditional to a
    node it cannot see from the inside.
    """
    text = str(done_when or "")
    if FIGURE_NAME_PATTERN.search(text) or MEASURE_PATTERN.search(text):
        figure = EVIDENCE_FIGURE_ANNOUNCED
    else:
        figure = EVIDENCE_FIGURE_WITHHELD
    return (
        EVIDENCE_FIGURE_RULE_HEADER
        + EVIDENCE_FIGURE_RULE_COMMON
        + figure
        + FIGURE_LOCATION_SENTENCE.format(directory=directory, src=src)
    )


# The worktree-landing contract, embedded only when the worker can write its
# assigned worktree and the plan landing contract is stated only when its
# fragment is in the node's own write scope, so the record goes to a path the
# worker can both write and land. It lives here for the same reason its siblings
# do: the prompt embeds no protocol reference by design, so a discipline carried
# only by a reference file reaches nobody. The read-only tiers (review,
# investigate) operate in a delivery directory and receive no instruction to edit
# a repository they cannot write - the same condition that raises the RUNTIME
# FILESYSTEM note. A role that can write the worktree but whose fence withholds
# the fragment reads the run-record carrier instead. The record goes to the
# node's own fragment and its landing to a single manifest line rather than to
# the plan, so two nodes on one plan never edit the same file and their merged
# records need no manual union. The fragment itself is optional — a routine
# landing leaves only its `landing:` line, its run record and its gate log —
# and the clause names the two cases it is written for, a negative result and a
# mechanism that does not fit a landing line. Nothing splices a fragment into a
# plan's landed record: the landed record is synthesized once at closure, which
# links the fragment from the node's row and reproduces none of its text.
# The meta-line ban is stated
# because a worker still edits the plan in its tree when it must. Kept as a
# standalone constant so a test can compose with it masked out and diff against
# the live prompt, which proves the addition is removable and scoped.
PLAN_LANDING_CONTRACT = (
    "CONTRACT — LANDING YOUR RECORD\n"
    "  Exactly one `landing:` line in your manifest is the record of this node,\n"
    "  stating what changed and its measure's figure, and promotion lands it on\n"
    "  your plan section. A per-node evidence fragment is optional: it is not the\n"
    "  record and a routine landing writes none, so the landing line is the whole\n"
    "  prose account of the node. Write a fragment only in one of the two cases\n"
    "  it is for — you have a negative result, or a mechanism that does not fit a\n"
    "  landing line — and when you write one, place it as follows. Write your\n"
    "  landing record to your own fragment path and never to the plan: your\n"
    "  evidence anchor to your scope's fragment under\n"
    "  docs/evidence/fragments/<plan>/<node-id>.html, and\n"
    "  exactly one `landing:` line in your manifest in place of a plan edit. The\n"
    "  fragment goes into your final commit; promotion lands the `landing:` line on your plan section.\n"
    + SMALL_NODE_RULE
    + "  Nothing splices a fragment into the plan's landed record: that record is\n"
    "  synthesized once at closure and links the fragment from your node's row\n"
    "  without reproducing its text.\n"
    + "  Every element id in the fragment begins with the node id, so sibling\n"
    "  fragments composed into one record cannot claim the same anchor.\n"
    "  Do not edit the plan-version or plan-modified meta lines: every worker\n"
    "  touching them makes every merge conflict there."
)

# The landing contract a brief dispatch receives, in place of the plan-target
# one. A brief names no committed plan section, so the plan-placement sentence
# would send the worker to a plan the run was never given; the run's own
# directory is the store its record belongs in. That directory is
# crew_home()/runs/<run_id> under the config home, which lies outside the
# worktree and is never committed, so this contract states where the record
# goes without telling the worker to commit it: a commit instruction naming a
# path outside the repository is refused by git, and a worker following it has
# no way to comply. The repository files the node changes are what it commits,
# and the manifest carries the record's absolute path so a reader can open it
# without knowing the run id. The `landing:` line is named here too, because a
# brief node is small on the same terms as a plan node and the small-node rule
# below reaches both carriers; with no plan section to land on, that line stays
# on the run's own record. The header and the meta-line ban are shared, the
# figure convention is composed beside either carrier from the one evidence rule
# below, so the two landing contracts differ only in where the record goes,
# whether it is committed, and where the landing line lands. Kept
# as a standalone constant so a test can compose with it masked out and diff
# against the live prompt, which proves the substitution is removable and
# scoped.
BRIEF_LANDING_CONTRACT = (
    "CONTRACT — LANDING YOUR RECORD\n"
    "  Write your landing record and your evidence anchor into this run's own\n"
    "  directory rather than into a plan section. That directory is the record's\n"
    "  home and lies outside the worktree, so it is never committed: commit only\n"
    "  the repository files your node changes, and name the record's absolute path\n"
    "  in your manifest so a later reader can open it without the run id.\n"
    "  The `landing:` line lands on this run's own record, because a brief names\n"
    "  no plan section for a promotion to land it on. A per-node evidence\n"
    "  fragment is optional: write one only when you have a negative result or a\n"
    "  mechanism that does not fit a landing line, and a routine landing writes\n"
    "  none, its `landing:` line being then the whole prose account of the node.\n"
    "  Nothing splices a fragment into a plan's landed record.\n"
    + SMALL_NODE_RULE
    + "  Do not edit the plan-version or plan-modified meta lines: every worker\n"
    "  touching them makes every merge conflict there."
)

# The closure-authority contract, embedded only beside the landing contract, so a
# worker told how to land a record is also told what it may never close. It lives
# here for the same reason its siblings do: the prompt embeds no protocol reference
# by design, so a discipline carried only by a reference file reaches nobody. Both
# statements are about what the worker can see rather than about merge mechanics:
# only the coordinator observes the other nodes, so a worker knows its node landed
# but not whether the section closed. Kept as a standalone constant so a test can
# compose with it masked out and diff against the live prompt, which proves the
# addition is removable and scoped.
CLOSURE_AUTHORITY_CONTRACT = (
    "CONTRACT — WHO CLOSES THE NODE\n"
    "  A worker does not close its own node: it must not resolve its own\n"
    "  driving followup, must not set the plan's terminal status, and must not\n"
    "  move its section's declaration, because only the coordinator observes\n"
    "  the other nodes — a worker knows its node landed, not whether the\n"
    "  section closed. The manifest's `status:` line is the worker's own\n"
    "  verdict: write it `complete`, `blocked` or `failed` when you finish,\n"
    "  which reports your node and never closes the plan."
)

# The write-time manifest check, placed where the worker still holds the pen.
# The promotion gate reads the same file minutes to hours after the worker's
# process has ended, so a field it refuses can only be satisfied by a
# coordinator editing a record it did not author — and a repaired field and a
# fabricated one are the same bytes. A refusal that reaches the writer costs one
# edit inside the turn it is already having. The command carries the run's own
# id rather than naming the check bare, because an instruction to look for
# something is not an instruction to run it. The two fields are named because
# they refused four promotions on shape alone while the work was sound, and
# because the reader's status vocabulary is not guessable from the block alone.
# Kept as a standalone constant so a test can compose with it masked out and
# diff against the live prompt, proving the block is removable and scoped.
MANIFEST_CHECK_CONTRACT = (
    "CONTRACT — CHECK YOUR OWN RECORD BEFORE YOU CLOSE IT\n"
    "  Before you set status to a terminal value, run this and repair what it\n"
    "  reports — the write-time audit of your manifest against your own node\n"
    "  and worktree:\n"
    "  `{command}`\n"
    "  The same refusal at promotion reaches a coordinator hours later, after\n"
    "  you have ended, and a record repaired then is indistinguishable from a\n"
    "  fabricated one.\n"
    "  Two fields have refused promotions on shape alone while the work behind\n"
    "  them was sound. `status` must be one of the recognised values: a value\n"
    "  outside that vocabulary leaves the whole record unreadable and every\n"
    "  other field unread with it. `negative_control_log` must be the bare path\n"
    "  and nothing else on that line: an empty field, or one carrying a\n"
    "  description or a quoted first line, names nothing a reader can open."
)

# A node that writes a check declares the mutation that check must fail against,
# and the declaration is discharged by the red log that mutation's run produced.
# Promotion judges that log on the facts it records — a non-zero exit line and a
# failing test id the head arm does not fail, with the baseline's ids deciding
# only when no readable head arm is recorded — and reads no wording, so the
# declaration is not a string the log has to repeat: it is what the worker
# applies and what a reader compares the delivered log against. The declaration
# was never shown to the worker, so the requirement it answers arrived as a
# paraphrase; interpolating it here lets the worker copy a string rather than
# invent one. It is rendered as written and never reflowed or re-indented, so
# the prompt, the manifest and the node record carry one string. A node that
# declares nothing keeps the subject and is told so, because an omitted subject
# reads as a requirement that does not apply.
NEGATIVE_CONTROL_DECLARATION_HEADER = (
    "CONTRACT — THE NEGATIVE CONTROL THIS NODE DECLARES\n"
)

NEGATIVE_CONTROL_DECLARED_RULE = (
    "  This node writes a check, so it declares the mutation that check must\n"
    "  fail against. Apply the declared mutation and keep the log its run\n"
    "  produced: admission is judged on the facts the runner's own output\n"
    "  records — a non-zero `EXIT=` line and at least one failing test id the\n"
    "  head arm does not fail, falling back to the baseline's failing ids only\n"
    "  when the manifest records no readable head arm, an arm being readable\n"
    "  only when it declares its run complete — and never on the log's wording.\n"
    "  A terminal `EXIT=` line is one way the log shows the run failed and is\n"
    "  not required: a pytest `FAILED <id>` list beside the runner's `N failed`\n"
    "  summary shows the same fact when no capture line was appended. The\n"
    "  declared string is what you apply and what a reader compares the log\n"
    "  against, not a string any gate matches.\n"
    "  Name that log's path in the `negative_control_log` line. Declared string:\n"
)

# The same declaration on a node whose scope reaches no test path. Promotion
# discharges a declared mutation only for a node that writes a check — it exempts
# a node whose write paths hold no test path with `node-writes-no-test-path`
# before it reads the declaration — so telling this worker it writes a check sends
# it to produce a red log nothing consumes. The branch is selected on the same
# predicate promotion applies, so the prompt states the property the node actually
# holds; the declaration is still rendered, because it is the node's record and a
# mutation the worker applies of its own accord belongs in the manifest.
NEGATIVE_CONTROL_DECLARED_NO_CHECK_RULE = (
    "  This node declares a mutation, but its write paths reach no test path, so\n"
    "  promotion reads no red log for it and no log is required. If you apply this\n"
    "  or another mutation to falsify a check you add, record it in the manifest\n"
    "  anyway. Declared string:\n"
)

NEGATIVE_CONTROL_NONE_RULE = (
    "  This node declares that no mutation applies. Such a declaration is expected\n"
    "  to carry its reason after `none:`; for a node that writes a check, promotion\n"
    "  refuses a bare one on a passing gate. No string is required for a red log's\n"
    "  first line to repeat, and no red log is required; the declaration stands\n"
    "  recorded for a later reader to judge.\n"
    "  Declared negative control:\n"
)

NEGATIVE_CONTROL_UNDECLARED = (
    "CONTRACT — THE NEGATIVE CONTROL THIS NODE DECLARES\n"
    "  None was declared on this node, so this dispatch states no string for a red\n"
    "  log's first line to repeat. If you apply a mutation of your own to falsify a\n"
    "  check you add, record it in the manifest anyway.\n"
)


def _negative_control_declaration(node: TaskNode) -> str:
    """Render this node's declared negative control where the worker can copy it.

    The declaration is interpolated as written and never reflowed or re-indented,
    so the string the worker applies, the string the node record carries and the
    string a reader compares a delivered log against are one string. Promotion
    judges that log on the facts it records — that the run failed, whether from
    a non-zero capture exit line or from the runner's own failure output, and a
    failing test id the head arm does not fail, falling back to the baseline's
    ids only when the manifest records no readable head arm — and reads no
    wording. A
    node that declares nothing is told so rather than having the subject
    dropped. A
    declared mutation is stated as a required red log only when the node's write
    paths reach a test path — the predicate promotion applies before it reads
    the declaration — so a node whose scope holds no test path is not told a
    property of its own node that is false.
    """
    declaration = str(node.negative_control or "").strip()
    if not declaration:
        return NEGATIVE_CONTROL_UNDECLARED
    if negative_control_is_none(declaration):
        rule = NEGATIVE_CONTROL_NONE_RULE
    elif any(is_test_path(path) for path in node.write_paths):
        rule = NEGATIVE_CONTROL_DECLARED_RULE
    else:
        rule = NEGATIVE_CONTROL_DECLARED_NO_CHECK_RULE
    return NEGATIVE_CONTROL_DECLARATION_HEADER + rule + "  " + declaration + "\n"


def _delivers_no_commit(role: str) -> bool:
    """Whether a role's delivery carries no commit for its manifest to cite.

    The role set is the one every other reader of the ``commits`` field holds
    to — promotion's, the write-time check's and the scope check's — and it is
    imported rather than restated so the prompt, the check whose refusal a
    worker reads and the gate that runs hours later agree about which roles
    have nothing to commit. Imported at the use because promotion's modules
    import this one.
    """
    from reckon.crew.promotion_evidence import _COMMITLESS_ROLES

    return str(role or "").strip() in _COMMITLESS_ROLES


# The one heading the repository's declared domain rules are carried under.
# It is a constant so a reader, a test and a reviewer all name the same
# heading, and so the brief a run stored can be searched for it.
DOMAIN_RULES_HEADING = "DOMAIN RULES — declared for the paths this node writes"


def domain_rules_block(
    *,
    project: str,
    node: TaskNode,
    project_path: str | None = None,
    host_path: str | None = None,
    shipped_path: str | None = None,
    checkout_path: str | None = None,
) -> str:
    """Render the domain rules one node touches, under the fixed heading.

    The match is taken from the one module that answers it, so the brief, the
    review and the promotion checks cannot disagree about which rules a node
    touches. A node that matches nothing, and a project that declares no
    ``domain`` block, both render the empty string, which leaves every
    repository that has not opted in reading exactly as it did before.
    """
    from reckon.crew.domain_rules import rules_for

    if not project:
        return ""
    rules = rules_for(
        project,
        node,
        project_path=project_path,
        host_path=host_path,
        shipped_path=shipped_path,
        checkout_path=checkout_path,
    )
    return render_domain_rules(rules)


def render_domain_rules(rules: object) -> str:
    """Render one matched rule set under the heading, or nothing.

    Split from the matcher so a caller that has already matched the rules — the
    brief's own composer, which needs the invariant ids as well as the text —
    renders them through this function rather than a second spelling of the
    heading. An empty match, and a match that declares only where a repository's
    models live, both compose nothing: the heading names a rule set a reader
    would then look for and not find, so it is emitted only when a rule or a
    review check is there to carry.
    """
    if not rules:
        return ""
    invariants = tuple(getattr(rules, "invariants", ()) or ())
    review_checks = tuple(getattr(rules, "review_checks", ()) or ())
    if not invariants and not review_checks:
        return ""
    lines = [DOMAIN_RULES_HEADING]
    for invariant in invariants:
        lines.append(f"  {invariant.id}: {invariant.rule}")
        if invariant.check:
            lines.append(f"    check: {invariant.check}")
    lines.extend(render_review_check(check) for check in review_checks)
    return "\n".join(lines)


def render_review_check(check: object) -> str:
    """The one spelling of a declared review check's line in a domain block.

    The review a node receives renders each check it must answer through this
    function, so the check a brief names and the check a review asks about are
    the same line rather than two renderings of one declaration.
    """
    return f"  {check.id}: {check.question}"


# This portion is deliberately constant for every worker, regardless of the
# project, node, role, or delivery configuration.  Its declared length is the
# boundary where per-node material may begin.
def _invariant_prompt_prefix() -> str:
    """Build the shared opening from the current contract constants."""
    return (
        "You are a worker on one node. Read the live plan first; it is the\n"
        "semantic authority for context, decisions, evidence inputs and constraints.\n\n"
        + DURABLE_WRITE_CONTRACT
        + "\n\n"
        + FALSIFIABLE_EVIDENCE_CONTRACT
        + "\n\n"
        + RUBRIC_SELF_CHECK_CONTRACT
        + "\n\n"
        + FENCE_WRITE_GRANT_CONTRACT
        + "\n\nNODE     "
    )


INVARIANT_PROMPT_PREFIX = _invariant_prompt_prefix()
INVARIANT_PROMPT_BOUNDARY = len(INVARIANT_PROMPT_PREFIX)

# A rubric self-check line, matched on the manifest text. The state must carry
# something: an empty value is the same silence as an absent line, and reading
# it as a check would credit the worker for a heading.
_RUBRIC_SELF_CHECK_LINE = re.compile(
    r"^rubric\.([A-Za-z0-9_.-]+):[ \t]*\S", re.MULTILINE
)


def missing_rubric_self_checks(
    manifest_text: str, dimensions: Iterable[str]
) -> list[str]:
    """Return the dimensions a manifest records no rubric self-check for.

    The reader a delivery's reviewer consults, so the same function answers for
    the prompt that asks for the lines and for anyone auditing a delivered
    manifest. A dimension whose line is absent or carries no state is reported;
    the call never turns silence into a pass.
    """
    recorded = set(_RUBRIC_SELF_CHECK_LINE.findall(manifest_text or ""))
    return [dimension for dimension in dimensions if dimension not in recorded]


# ── Prompt composition ──────────────────────────────────────────────────────


def _utc_instant(moment: datetime) -> str:
    """Render an instant in the ISO-8601 UTC form attempt records write."""
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _continuation_multiple(value: float | None) -> float | None:
    """The grace multiple that lets a worker continue past its deadline.

    At or below one, and for a value that is not a number, the hard stop is the
    deadline itself and no step is continued past it, so nothing is returned.
    The multiple arrives already resolved to a number or nothing, so this applies
    the rule alone and never parses a raw configuration value.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 1.0 else None


def _seconds_left_command(*, deadline: str, hard_stop: str | None = None) -> str:
    """One shell command printing the seconds left by epoch arithmetic.

    Each instant is read as epoch seconds with ``date -d … +%s`` and the current
    epoch subtracted, so the printed figure carries no zone: the same number
    reads whatever ``TZ`` the host sets. The stated deadline carries this instant
    in its ``Z`` form, so the command spells the same instant with its numeric
    offset and the fence names the attempt's deadline once. When a hard stop
    differs from the deadline the command prints the seconds to each, the
    deadline's figure first.
    """
    deadline_left = f"$(( $(date -d {_numeric_offset(deadline)} +%s) - $(date +%s) ))"
    if hard_stop is None:
        return f"echo {deadline_left}"
    hard_stop_left = f"$(( $(date -d {_numeric_offset(hard_stop)} +%s) - $(date +%s) ))"
    return f"echo {deadline_left} {hard_stop_left}"


def _numeric_offset(instant: str) -> str:
    """The same instant with its UTC offset spelled numerically rather than as ``Z``."""
    return instant[:-1] + "+00:00" if instant.endswith("Z") else instant


def time_fence_statement(
    *,
    time_budget: str,
    launch_instant: str,
    grace_multiple: float | None = None,
) -> str:
    """State an attempt's launch instant, its deadline, and its hard stop.

    The deadline is the launch instant plus the declared budget, rendered in the
    same ISO-8601 UTC form the attempt record writes. The worker is given one
    command that prints the seconds left from epoch arithmetic, and told to judge
    the deadline only by that command rather than by a file time, a log stamp or
    a ``date`` reading, which may print in the host's local zone and leave the
    two readings hours apart. The hard stop is the deadline when the grace
    multiple is absent or at most one; above one it is the launch instant plus
    the budget times that multiple, the command prints its seconds beside the
    deadline's, and only then may the worker finish a bounded step the manifest
    named before the deadline.
    """
    launch = parse_iso(launch_instant)
    if launch is None:
        raise ValueError(f"Invalid isoformat string: {launch_instant!r}")
    budget_seconds = parse_duration(time_budget)
    deadline = _utc_instant(launch + timedelta(seconds=budget_seconds))
    grace = _continuation_multiple(grace_multiple)
    hard_stop = (
        _utc_instant(launch + timedelta(seconds=budget_seconds * grace))
        if grace is not None
        else None
    )
    command = _seconds_left_command(deadline=deadline, hard_stop=hard_stop)
    figures = (
        "The first figure is the seconds left to the deadline, the second the "
        "seconds left to the hard stop."
        if hard_stop is not None
        else "The figure it prints is the seconds left to the deadline."
    )
    statement = (
        f"Launched {launch_instant} UTC; deadline {deadline} — {time_budget} from "
        "launch. Judge the deadline only by this one command, which prints the "
        "seconds left from epoch arithmetic and reads the same whatever the "
        f"host's TZ is:\n    {command}\n{figures} "
        "Never judge the deadline by a file time, a log stamp or a `date -u` or "
        "`date` reading, which may print in the host's local zone."
    )
    if grace is None:
        return (
            f"{statement}\nThat deadline is also the hard stop, and no step is "
            "continued past it: write the checkpoint at the deadline — the "
            "manifest's status, checkpoint and remaining work current on disk — "
            "and stop and report."
        )
    return (
        f"{statement}\nWrite the checkpoint at the deadline: the manifest's "
        "status, checkpoint and remaining work are current on disk before "
        "anything else runs. Continue only through a bounded step the manifest "
        "named before the deadline — one command under its own timeout, or a "
        "stated number of them: a declared gate, its base arm or a named solver "
        f"batch. Finish it by the hard stop {hard_stop} — {time_budget} times "
        f"{grace:g} from launch — then update the manifest and end the turn. "
        "Never start new work, a fresh fix or an unnamed step past the deadline."
    )


def worker_gate_commands(
    *, project: str, run_id: str, worktree: str, done_when: str
) -> str:
    """Compose executable gate calls using the run's own identity and partition."""
    from reckon.crew.standing_suite import node_gate_partition

    prefix = [sys.executable, "-c", "from reckon.cli import main; main()", "crew"]
    options = [
        "--project",
        project,
        "--run",
        run_id,
        "--checkout-path",
        worktree,
        "--partition",
        node_gate_partition(done_when),
    ]
    source = shlex.quote(str(Path(__file__).resolve().parents[2]))
    gate = f"PYTHONPATH={source} " + shlex.join(
        [*prefix, "verify-gate", "--worker", *options]
    )
    arms = f"PYTHONPATH={source} " + shlex.join([*prefix, "suite", "run", *options])
    return (
        "\nFENCE — COMPOSED GATE CALLS\n"
        "  Commit the measured work first: each call measures committed revisions.\n"
        "  Scoped gate (add --command with a quoted command for a different scoped check):\n"
        f"    {gate}\n"
        "  Base and head arms (each resolves the declared suite over its own tree):\n"
        f"    {arms}\n"
        "  Each call creates its own logs and returns JSON. Copy tests and test_logs\n"
        "  from the scoped gate, and baseline_suite and after_suite from the arms,\n"
        "  into your manifest. Keep the returned revision, command and receipt.\n"
    )


def named_gate_partition(done_when: str) -> str:
    """The partition a done-when names for its gate, or ``""`` when it names none.

    ``node_gate_partition`` answers a CPU default when the text names no
    partition, because a gate call needs one. That default is the dispatch's
    own convenience rather than a partition the done-when chose, so it is not
    an instruction a resume can carry: only a partition the text itself names
    is returned here.
    """
    from reckon.crew.standing_suite import node_gate_partition

    named = node_gate_partition(done_when)
    if named == "all_debug" and not re.search(r"\ball_debug\b", done_when):
        return ""
    return named


def compute_partition_block(done_when: str) -> str:
    """The compute instruction a resume carries from its dispatch.

    A dispatch names the partition its heavy gate runs on in the gate calls it
    composes. A reflex resume carries the reflex's advice and no gate calls, so
    a worker that runs its gate where the resume landed puts heavy work on the
    launch node. The block restates the partition the done-when named and what
    the worker does with it. A done-when that named no partition composes
    nothing, so the resume invents no instruction its dispatch never gave.
    """
    partition = named_gate_partition(done_when)
    if not partition:
        return ""
    from reckon import nested_launch as nested

    return (
        "\nFENCE — COMPUTE PARTITION (where this run's gate runs)\n"
        f"  This run's dispatch named {partition} for its heavy gate.\n"
        "  Run the gate there, not on the host this resume landed on: it goes to\n"
        f"  {nested.PARTITION_ROUTE} naming --partition {partition}, and its log\n"
        "  stays under this run's directory.\n"
    )


def compose_prompt(
    *,
    node: TaskNode,
    project: str,
    worktree: str,
    working_directory: str,
    manifest_path: str,
    time_budget: str,
    launch_instant: str = "",
    needs_help_after_failures: int,
    grace_multiple: float | str | None = None,
    peer_scopes: Mapping[str, Iterable[str]] | None = None,
    run_id: str = "",
    peer_channels: Mapping[str, Mapping[str, str]] | None = None,
    peer_channel_path: str = "",
    suite_command: str = "",
    suite_gate: str = "",
    can_write_worktree: bool | None = None,
    writes_landing_fragment: bool | None = None,
    host_line: str = "",
    brief: str = "",
) -> str:
    """Compose a worker prompt from the four fences and its task authority.

    Deliberately short. Anything the live plan already says is omitted, because
    a copied brief drifts between workers and sessions while the plan does not.
    A node names its authority in one of three shapes, and the worker's first
    act is to read whichever one appears as the task authority. A plan section
    alone: the task line is the plan pointer naming the project, plan and
    section. A brief alone: the brief names no committed plan section, so the
    plan pointer is replaced by the brief text and the landing contract sends
    the record to the run directory rather than to a plan section. A brief
    beside a plan section: the plan stays the authority, so the plan pointer is
    kept first and the brief follows it verbatim under its own heading, and the
    landing stays plan-carried, because a node naming a plan lands on its
    section however it was briefed. Each shape carries its authority verbatim,
    so a later reader can diff the brief's own bytes against the prompt that
    read them.

    ``launch_instant`` is the attempt's own recorded start; the FENCE — TIME
    line states it, the deadline it sets, and the clock that checks them.

    ``suite_command`` is the body of the suite fence, already composed by the
    caller that recorded it: a scoped declaration is stated as the template
    with the rule resolving it over each arm's own tree, and an unscoped one as
    the single command both arms run. It is never the source placeholder, which
    no worker can run.
    ``suite_gate`` names what a resolved-nothing declaration means — ``unarmed``
    when the project declares a command this node's scope empties — and an
    unset value says nothing, which is the prompt an undeclared project gets.
    """
    peers = peer_scopes or {}
    peer_lines = (
        "\n".join(
            f"  {name} → {', '.join(sorted(paths))}"
            for name, paths in sorted(peers.items())
        )
        or "  none"
    )
    channel_peers = peer_channels or {}
    channel_line = (
        ", ".join(
            f"{name}=run {details['run_id']}"
            for name, details in sorted(channel_peers.items())
        )
        or "none yet; later adjacent dispatches appear in peers.json"
    )
    peer_channel = Path(
        peer_channel_path or Path(manifest_path).parent / "peer-channel"
    )
    # The client names the interpreter the composing process runs under, not a
    # bare name the worker's PATH must resolve: `python -c` puts only the cwd
    # on the import path, so a bare name works solely for a worker standing in
    # the package source tree and fails for the report roles whose delivery
    # directory is elsewhere. The composing interpreter can import the package
    # from any directory, which is the property being relied on; it is derived
    # at composition time, never written as a literal path.
    peer_client = (
        f"{sys.executable} -c 'from reckon.crew.dispatch import _peer_command; "
        "raise SystemExit(_peer_command())'"
    )
    scope_lines = scope_block(
        node, patterns=_resolved_exclusive_patterns(project, worktree)
    )
    section = f" {node.section}" if node.section else ""
    # The plan pointer is the plan-section read instruction, and the plan name
    # and section it names are the whole of it. A brief alone replaces that
    # block in place and verbatim, so a brief-only prompt carries no plan
    # pointer. A brief beside a plan is the coordinator's instructions for
    # that section: the pointer stays first, because the plan is the
    # authority, and the brief follows it verbatim under its own heading.
    # Every other part of the contract is composed for all three shapes.
    plan_pointer = f"PLAN     {project}:{node.plan}{section}"
    if brief and node.plan:
        task_authority = (
            f"{plan_pointer}\n"
            "BRIEF    (the coordinator's instructions for this section; the plan "
            "above stays the authority)\n"
            f"{brief}"
        )
    elif brief:
        task_authority = f"BRIEF\n{brief}"
    else:
        task_authority = plan_pointer
    # The repository's declared rules for the paths this node writes follow its
    # authority text, under one fixed heading. Composition is idempotent: a
    # caller that already composed the block into its brief text — which is what
    # ``_brief_text`` does when it is handed a project — is not given it twice,
    # so the prompt and the brief carry the same bytes.
    domain_block = domain_rules_block(project=project, node=node)
    if domain_block and DOMAIN_RULES_HEADING not in task_authority:
        task_authority = f"{task_authority}\n\n{domain_block}"
    # The landing carrier follows the plan, not the brief: a node naming a plan
    # lands on its section however it was briefed, and only a brief with no
    # plan behind it lands on the run's own record.
    brief_only = bool(brief) and not node.plan
    specification_guidance = {
        "exact": (
            "SPEC     exact — implement as written and run the named check; "
            "deviation is a blocker to report.\n"
        ),
        "guided": (
            "SPEC     guided — the plan fixes the design; derive the implementation.\n"
        ),
        "open": (
            "SPEC     open — the plan fixes the goal and measure; design and implement.\n"
        ),
    }.get(node.spec_level, "")
    host_context = f"{host_line}\n" if host_line else ""
    delivery_directory_note = ""
    if Path(working_directory) != Path(worktree):
        delivery_directory_note = f"""
RUNTIME FILESYSTEM
  The working directory is the delivery directory {working_directory}.
  The repository at the assigned worktree path {worktree} is read-only.
"""
    # The landing contract is a named slot in the template like its siblings,
    # gated to the shape where a repository change is the deliverable. Two
    # facts decide it: the worker can write its assigned worktree — the fact
    # that decides if a change is something it can commit — resolved by
    # dispatch and never by which dialect happens to relocate the process
    # directory, and the role may land repository paths, the same predicate the
    # promotion refusal reads. Both are required, so a role whose sandbox can
    # write the worktree but whose commits a promotion refuses is never
    # instructed to land, and no role that receives the contract is refused for
    # following it. Each slot is separated by blank lines so a test can mask
    # any one constant and recompose: the result must equal the live prompt
    # with that block deleted.
    if can_write_worktree is None:
        writable = Path(working_directory) == Path(worktree)
    else:
        writable = can_write_worktree
    can_land = bool(writable) and role_may_write_repository_paths(node.role)
    # The plan-target carrier states the record goes to the node's own fragment
    # inside the repository, so it is stated only when that fragment is in the
    # node's resolved write paths. A role whose fence withholds the fragment — a
    # verifier whose sandbox can still write the worktree — would otherwise be
    # told to write a path its fence withholds; its record goes to the run's own
    # directory, which is the carrier a brief already reads. A caller that
    # resolves no plan authority leaves the fact unset and keeps the plan
    # carrier for a writable node, the shape every direct composer has used.
    run_record_carrier = brief_only or writes_landing_fragment is False
    # The topic directory is the one this carrier's fence actually grants: the
    # plan carrier names the node's own directory, the brief carrier the
    # plan-wide topic a brief run writes into. It is resolved here, ahead of the
    # landing contract, so the figure-location sentence and the manifest
    # template's `figures:` line both read the one value and a prompt can never
    # name two different directories for its figure.
    if run_record_carrier:
        figure_directory = "docs/figures/<topic>/"
        figure_src = "src /<project>/figures/<topic>/"
    else:
        figure_directory = "docs/figures/<plan>/<node-id>/"
        figure_src = "src /<project>/figures/<plan>/<node-id>/"
    if not can_land:
        landing_contract = ""
    else:
        if run_record_carrier:
            landing_contract = BRIEF_LANDING_CONTRACT
        else:
            landing_contract = PLAN_LANDING_CONTRACT
        # The evidence rule ends on a conditional the worker cannot resolve from
        # inside its own node, so which side this node is on is composed per node
        # from its own done-when, by the one producer every carrier reads. It is
        # appended rather than spliced into either constant, so masking either
        # contract still reproduces the prompt with exactly that block removed.
        # The one producer: the rule's text is stated in a single place and
        # every composed contract reads it here.
        landing_contract += "\n" + _evidence_figure_rule(
            node.done_when, directory=figure_directory, src=figure_src
        )
    closure_authority_contract = CLOSURE_AUTHORITY_CONTRACT if can_land else ""
    # The fence names the project's template and the rule that resolves it over
    # each arm's own tree, beside the string this node's whole scope produces: a
    # worker given only a file list runs a list its own change invalidates, and
    # one handed the bare `{node_test_files}` token cannot run it at all. A
    # declaration this node's scope empties is named as unarmed so the worker
    # owes no pair rather than inventing one; an undeclared project says
    # nothing, which is the prompt every run had before the command was carried.
    if suite_command:
        suite_gate_block = (
            "\nFENCE — SUITE (the command promotion runs before and after your change)\n"
            f"{suite_command.rstrip()}\n"
        )
    elif suite_gate == "unarmed":
        suite_gate_block = (
            "\nFENCE — SUITE (unarmed for this node)\n"
            "  No test file lies in this node's write scope, so its promotion "
            "measures no suite pair.\n"
        )
    else:
        suite_gate_block = ""
    if suite_command and run_id:
        suite_gate_block += worker_gate_commands(
            project=project, run_id=run_id, worktree=worktree, done_when=node.done_when
        )
    # The check is composed with this run's own id so the worker can execute the
    # line as written. A composing caller that supplies no id still gets a
    # runnable instruction rather than a command that silently checks nothing.
    manifest_check_contract = MANIFEST_CHECK_CONTRACT.format(
        command=(
            f"reckon crew check --manifest --run {run_id}"
            if run_id
            else "reckon crew check --manifest --run <this run's id>"
        )
    )
    negative_control_declaration = _negative_control_declaration(node)
    # The commits line follows the role, because a role set answers it
    # everywhere else: promotion, the write-time check and the reviewer all
    # read the field through one predicate over the role set. A role that
    # delivers no commit writes the declaration instead of a citation list —
    # the shape the field's own reader recognises — and a role that commits
    # keeps the citation list. The prompt states the field the reader expects,
    # so a role that committed nothing is never left inventing a citation.
    commits_line = (
        "  commits: none — a read-only run has no commit to cite; state the "
        "absence here, with a reason in parentheses after it if you have one\n"
        if _delivers_no_commit(node.role)
        else "  commits: <sha list>\n"
    )
    orientation_scope = json.dumps(list(node.write_paths), separators=(",", ":"))
    # The landing line belongs to whichever carrier the node has: a plan node's
    # record is landed by promotion as a comment on its plan section, and a brief
    # node has no section, so its line stays on the run's own record. The key is
    # written either way, because the small-node rule tells both carriers a small
    # node writes exactly one such line.
    landing_key = (
        "  landing: <exactly one line recording your landing record; this run names "
        "no plan section, so it stays on the run's own record>\n"
        if brief_only
        else (
            "  landing: <exactly one line recording your landing record; promotion "
            "lands it as a comment on your plan section, so do not edit the plan>\n"
        )
    )
    if node.role == "test":
        evidence_role_note = (
            " Your deliverable is an attribution, not a verdict: list new "
            "failures against the stated base separately from pre-existing "
            "ones, and name the candidate commit each new failure is "
            "attributed to. Record the pre-existing set in baseline_suite, "
            "the merged-head result in after_suite, and every added failure "
            "in failure_attribution. The repository is read-only for this "
            "role; write only the manifest, report, and logs under the "
            "declared delivery scope."
        )
    else:
        evidence_role_note = (
            " This gate measures only this node's own change; verifying the "
            "merged result belongs to a separately dispatched test node, and "
            "a failure outside this node's declared scope is reported under "
            "outside_scope rather than triaged or fixed."
        )
    # The attempt's own launch instant is what the fence is measured against,
    # so it is stated beside the deadline it sets rather than only carried in
    # the record: a worker estimates elapsed time from the work it has done
    # when the fence gives it a duration and nothing to measure it against. A
    # caller that names no launch instant (a direct composition with no attempt
    # behind it) keeps the bare duration.
    time_fence = (
        time_fence_statement(
            time_budget=time_budget,
            launch_instant=launch_instant,
            grace_multiple=grace_multiple,
        )
        if launch_instant
        else f"{time_budget}."
    )
    return f"""{_invariant_prompt_prefix()}{node.id}
GOAL     {node.goal}
{task_authority}
ROLE     {node.role}
{specification_guidance}{host_context}{delivery_directory_note}

{landing_contract}

{closure_authority_contract}

{scope_lines}

CONCURRENT NODES (information only; overlapping source and test edits are allowed)
  Work in your own worktree. Git merge reconciles shared edits; a real conflict
  returns to the worker for a merge repair.
{peer_lines}

PEER CHANNEL — knowledge only; write scopes never transfer. Run {run_id}; endpoint {peer_channel}.
  Adjacent peers: {channel_line}
  Client prefix: {peer_client}
  List/ask operands: peer-list --run {run_id} OR peer-ask --run {run_id} --peer <run-or-node> --question "<question>"
  Read/reply operands: peer-read --run {run_id} --question-id <id> --wait <duration> OR peer-reply --run {run_id} --question-id <id> --answer "<answer>"
  Reads block on filesystem events; expiry writes NEEDS-HELP to the manifest.

FENCE — TIME
  {time_fence} Your process ends when this turn ends: never wait across a backgrounded command. Write your manifest with what you know now before starting one, and update it afterward if a later turn arrives — that is keyed to starting the wait, not to finishing the work. A run that ends mid-wait is resumable, so if you run out of turns, leave a record naming exactly what you were waiting for — set status: waiting and fill the wait_condition, wait_probe, wait_terminal and resume_brief keys in the manifest block so a resume sweep can wake you. Declaration is for a wait you hold: the wait block states something you are actually waiting on, never a note about where you are. A resumed worker whose wait is met has nothing left to wait on: record where work stands under the checkpoint key and continue, rather than writing the wait block again. So does any worker recording progress at any point, not only a resumed one.

FENCE — EVIDENCE (this measure is the done-when; state it quantitatively)
  {node.done_when}{evidence_role_note}
{suite_gate_block}
FENCE — DELIVERY
  Write your manifest to {manifest_path} BEFORE finishing, then reply with that path and a summary.
  If that exact path is not writable, STOP and report a blocker; a manifest written anywhere else means delivery cannot be found. Long output and logs go on disk.

{manifest_check_contract}

{negative_control_declaration}
MANIFEST (write exactly these keys; after reading the plan, observe path and revision in the assigned tree and make these first three lines your first write; those three lines are the orientation write — record them under status: in-progress with a checkpoint line, and leave the wait fields empty until you are actually waiting on an external condition)
  orientation_worktree: <output of pwd>
  orientation_base_sha: <output of git rev-parse HEAD>
  orientation_write_paths: {orientation_scope}
  node: {node.id}
  status: in-progress | waiting | complete | blocked | failed
  wait_condition: <only when an external condition is actually awaited — never at the orientation write: one line stating what is being waited on, and what must happen for the wait to end>
  wait_probe: <only when an external condition is actually awaited — never at the orientation write: the shell-free argument vector that answers the condition, run in your worktree; for example ["squeue","-h","-j","1271081"]>
  wait_terminal: <only when an external condition is actually awaited — never at the orientation write: the probe output values that mean the wait is over; they are matched against the probe's last line, with exit:<code> standing in when it prints nothing; for example exit:0>
  resume_brief: <only when an external condition is actually awaited — never at the orientation write: what the resumed self does next>
  checkpoint: <when you are recording progress and not setting status to waiting — any worker recording progress at any point, not only a resumed worker whose wait is met: one line recording where work stands and what comes next, so you leave a checkpoint rather than a wait block>
{commits_line}
  changed_paths: <explicit list>
  retry_failures: <failure ids for repeated runs of the same command, including unattributed failures; record each before applying the stop rule>
{landing_key}  figures: none | <each figure path the run commits, under {figure_directory}. A node with nothing to show names none; the composed evidence rule asks for a figure only where the done-when states a measure>
  tests: <the gate command that actually ran — the literal text a shell was handed, never a description of it and never a template command carrying an unsubstituted placeholder>. Promotion fills its gate receipt from this line, so a sentence naming the suite rather than the command cannot be re-run and is refused; the log's own `# command:` header line is the fallback when this line is absent
  test_logs: <paths on disk>. A gate log's first line names the revision it ran at, the tree, and the command; its last line is a bare `EXIT=<code>` line, which is where promotion reads the gate's exit status — a log without one leaves the status unread. A gate or base-arm measurement run in a scratch tree also names on its header lines the absolute path of the module under test as imported (`module.__file__`) and the resolved working directory the run resolved from
  measurement_module: <only for a gate or base-arm measurement run in a scratch tree: the absolute path of the module under test as imported — the value the run printed for `module.__file__`>
  measurement_cwd: <only for a gate or base-arm measurement run in a scratch tree: the resolved working directory the run resolved from>
  negative_control_log: <the path alone, and nothing else on this line — no description, note or continuation>. Required when the node's write paths include a test file and its negative_control is not `none: <reason>`. Admission is judged on the facts the run recorded — a non-zero `EXIT=` line and at least one failing test id the head arm does not fail, falling back to the baseline's failing ids only when the manifest records no readable head arm, an arm being readable only when it declares its run complete — never on the log's wording, and the `EXIT=` record is one way the run shows it failed rather than the only one: the runner's own `FAILED` ids and `N failed` summary show the same fact when no capture line was appended. A log that carries a capture `EXIT=` line ends with it as a bare line reading `EXIT=` followed by the exit code
  negative_control_note: <where an explanation goes: one line of commentary on the red log named above, since that value stands alone; omit when the log is self-explanatory>
  baseline_suite: <armed-only JSON: revision, command, exit_status, log_path or log_digest, completed, failure_count, failure_ids; completed is true only when the suite ran to its summary line; false, null or absent is unreadable; command is the literal command that ran, with absolute paths and no angle-bracket placeholder>
  after_suite: <armed-only JSON: revision, command, exit_status, log_path or log_digest, completed, failure_count, failure_ids; completed is true only when the suite ran to its summary line; false, null or absent is unreadable; command is the literal command that ran, with absolute paths and no angle-bracket placeholder>
  failure_attribution: <inline JSON {{failure_id: "scaffolding: cause"}} only when your own probe, measurement script or helper failed before reaching code under test; armed test-role suite failures still map failure ids to candidate commits>
  artifacts: <paths plus headline metrics; a metric quoted from a gate log is that log's own summary line, so the record reconciles with the log it cites>
  evidence_inputs: <facts the orchestrator needs for writeback>
  outside_scope: <work you found but were fenced out of, or none. Record it here and nowhere else: no bucket list and no plan write. The coordinator answers each entry as a plan section or as an instruction in the next dispatch's prompt>
  blockers: <none, or the exact unmet condition>
WORKTREE AND PARALLEL-SAFETY RULES (binding)
  1. Work only in {worktree}. Do not create, checkout or switch branches.
  2. Never use git stash, rebase, clean, reset --hard, or path restoration.
  3. Stage explicit assigned paths only. Never git add -A/./*, commit -a/-am.
  4. Never mutate the shared project index, sprint state, or a plan other
     than the one you are landing against. Return outcome data instead.
  5. Commit locally with a conventional subject AND a body. Do not merge or
     push the primary branch.
  6. No AI attribution, and no plan, sprint or ticket identifiers in commit
     messages, symbol names, filenames or comments.
  7. Stop and report unexpected dirty files or unsafe scope.
   8. A temporary tree — an extraction, a basetemp, a scratch checkout — goes
      under $TMPDIR, never a bare /tmp path, so it dies with the run's scratch.

IF YOU GET STUCK — stop and emit a report whose first line is
`{NEEDS_HELP_MARKER} <one line>` followed by all four of:
  tried:         what you attempted and the observable result
  options:       two or three concrete paths you can see
  leaning:       which one, and why
  cost-if-wrong: what must be redone if the wrong path is taken
Stop on any of: the same command has {needs_help_after_failures} counted failures with
different fixes attempted; count each retry_failures id unless its
failure_attribution entry is "scaffolding: <cause>" and the failure stayed in
your own probe, measurement script or helper without reaching code under test.
Record the cause before excluding it. A missing or unclear attribution counts;
a failure in code under test counts. A decision the plan does not settle is required;
the necessary change exceeds your write scope; the evidence cannot be produced
with the tools or data available; the hard stop is reached with the measure
still unmet, or the deadline has passed with remaining work that is not a named
bounded step. Asking costs one turn; thrashing costs the node.
"""
