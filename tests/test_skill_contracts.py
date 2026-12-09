import ast
import json
import re
from pathlib import Path
from typing import get_args

import pytest

from reckon import _plan_html
from reckon import mcp as mcp_module
from reckon._mcp_tools import CrewArgs
from reckon.cli import main
from reckon.crew.node import NODE_PROPERTIES
from reckon.crew.plan_review import plan_fingerprint
from reckon.crew.runs import _watch_attach_line
from reckon.mcp import _OP_VOCAB
from tests.test_skills_name_no_host_path import _skill_files

ROOT = Path(__file__).parents[1]


def normalized(text: str) -> str:
    return " ".join(text.split())


# A concrete model identifier or a provider name. Harness command names are
# matched only where a version-like suffix makes them a model rather than a tool.
ROUTING_IDENTIFIERS = re.compile(
    r"(gpt|claude|llama|mistral|gemini)[-_ ]?[0-9]|anthropic|openai"
    r"|\b(sonnet|opus|haiku)\b",
    re.IGNORECASE,
)

# The harness's own environment flag is a name the dispatch layer must speak to
# attribute a request to a run; it identifies the harness, not a routing choice.
# Stripping the whole flag name before scanning keeps a model identifier refused
# while a line that only carries the flag name is not a leak.
HARNESS_FLAGS = re.compile(r"\bANTHROPIC_CUSTOM_HEADERS\b")


def routing_identifier(line: str) -> str | None:
    """The routing identifier a line carries, or None if it carries none.

    A harness flag name is stripped first, so a line naming only the flag is
    clean while one naming a model or provider is still refused.
    """
    match = ROUTING_IDENTIFIERS.search(HARNESS_FLAGS.sub("", line))
    return match.group(0) if match else None


# Translation must name a harness to speak its flags, and the legacy tier map
# reads identifiers out of existing plan state without ever selecting a worker.
LEAKAGE_EXEMPT = {
    Path("reckon/_backends.py"),
    Path("reckon/capability.py"),
}


def test_ship_skill_supports_plan_sprint_and_graph_targets() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    assert "/reckon-build S1" in ship
    assert "/reckon-build <project>:S1" in ship
    assert "/reckon-build graph:<handle>" in ship
    assert "/reckon-build <handle>" in ship
    assert "plan:<slug>" in ship
    assert "sprint:<id>" in ship
    assert 'roadmap(project="graph:<handle>", view="raw")' in ship
    assert "Only the handle is authored on the endpoint" in ship
    assert "schedule_override.deferred" in ship
    assert "unambiguous long form" in ship
    assert "remains a single-plan target" in ship


def test_ship_routing_is_prompt_owned_and_worktree_first() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text().lower()
    reference = normalized(
        (ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md")
        .read_text()
        .lower()
    )
    assert "one-below" not in ship
    assert "isolated worktrees by default" in ship
    assert "runtime routing is prompt-owned" in reference
    assert "state the concrete model and effort" in reference
    assert "one-below" not in reference
    assert "haiku" not in ship
    assert "sonnet" not in ship
    assert "opus" not in ship


def test_fan_out_rule_lands_in_every_skill_a_session_holds() -> None:
    """The routing rule travels with the skill held at the spawn temptation.

    Each skill a session can be holding when it is tempted to spawn a
    background reviewer or investigator, plus the repository crew guidance,
    states the same boundary: fan-out is crew-dispatch work, and a
    harness-native background agent bypasses the run ledger, manifests and
    calibration and is refused by the guard. The line is asserted verbatim so
    a later rewrite cannot silently drop it.
    """
    fragments = [
        "reckon crew dispatch",
        "under the investigate and review roles",
        "harness-native background agents bypass the run ledger, manifests and calibration",
        "refused by the guard",
    ]
    targets = {
        ROOT / "reckon" / "crew" / "AGENTS.md": "reckon/crew/AGENTS.md",
        **{
            ROOT / "skills" / name / "SKILL.md": f"skills/{name}/SKILL.md"
            for name in (
                "reckon-status",
                "reckon-roadmap",
                "reckon-sprint",
                "reckon-create",
                "reckon-review",
                "reckon-plot",
            )
        },
    }
    for path, label in targets.items():
        text = normalized(path.read_text())
        for fragment in fragments:
            assert fragment in text, f"{label} missing fan-out rule: {fragment!r}"


# The retired term for a deferred-work bucket, in every spelling it was written
# in: the hyphenated prose word and the underscore field. No skill file is
# exempt, because a skill is read to decide what to do with work found beyond a
# node, and the term teaches a bucket that no roadmap reads.
RETIRED_DEFERRED_WORK_TERM = re.compile(r"follow[-_]ons?", re.IGNORECASE)

SKILLS_ROOT = ROOT / "skills"

# The six files that carry the rule for work found beyond a node. The walk that
# reaches them is the shared one in tests/test_skills_name_no_host_path.py,
# whose own control refuses an empty or renamed tree.
CONTINUATION_SKILL_FILES = [
    SKILLS_ROOT / "reckon-build" / "SKILL.md",
    SKILLS_ROOT / "reckon-build" / "references" / "worker-protocol.md",
    SKILLS_ROOT / "reckon-build" / "references" / "sprint-orchestration.md",
    SKILLS_ROOT / "reckon-build" / "references" / "coordinator-reference.md",
    SKILLS_ROOT / "reckon-build" / "references" / "conditional-guidance.md",
    SKILLS_ROOT / "reckon-edit" / "SKILL.md",
]


def test_no_skill_file_names_the_retired_deferred_work_term() -> None:
    """No skill teaches the retired bucket; the two routes are the whole rule.

    Work found beyond a node becomes a plan section, or an instruction in the
    next dispatch's prompt. A skill that still carries the retired term is
    teaching a third place for that work to sit, which is the thing retired.
    """
    offenders: list[str] = []
    for path in _skill_files():
        for number, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            if RETIRED_DEFERRED_WORK_TERM.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert offenders == [], "retired deferred-work term in skills:\n" + "\n".join(
        offenders
    )


def test_every_skill_teaching_continuation_names_the_two_names() -> None:
    """The six files that taught the bucket now teach the rule by its two names.

    ``non-blocking`` is the review severity from the finding vocabulary, and
    ``outside_scope`` is the worker manifest field. A file that states the rule
    but names neither leaves a reader without the word to record it under.
    """
    for path in CONTINUATION_SKILL_FILES:
        text = normalized(path.read_text(encoding="utf-8").lower())
        assert "plan section" in text, f"{path.name} does not name the section route"
        assert "instruction in the next dispatch" in text, (
            f"{path.name} does not name the prompt route"
        )
        assert "non-blocking" in text, f"{path.name} does not name the severity"
        assert "outside_scope" in text, f"{path.name} does not name the field"


def test_followup_handoffs_are_single_line_plan_invocations() -> None:
    edit = (ROOT / "skills" / "reckon-edit" / "SKILL.md").read_text().lower()
    create = (ROOT / "skills" / "reckon-create" / "SKILL.md").read_text().lower()
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text().lower()
    for text in (edit, create, ship):
        assert "/reckon-build <slug> [§n]" in text
    assert "is exactly one line" in edit
    assert "contains exactly one line" in create
    assert "is one line" in ship
    assert "the live plan owns all semantic guidance" in ship


def test_sprint_skill_hands_execution_to_ship() -> None:
    sprint = normalized((ROOT / "skills" / "reckon-sprint" / "SKILL.md").read_text())
    assert "This skill never dispatches workers" in sprint
    assert "/reckon-build S1" in sprint


# A skill body is loaded whole when its skill is invoked, so its size is a
# per-call cost. The review core is one loop per mode, not a procedure manual:
# the counts, ranks and dispositions it names live in the plan it cites, so the
# body stays a short index of what to run and when to stop.
SKILL_BODY_WORD_LIMIT = 1_500


def _skill_body(path: Path) -> str:
    """A skill's body: its text with the YAML frontmatter removed.

    The frontmatter names the skill and its trigger verbs rather than
    instructing a reader mid-loop, so it is not counted against the bound.
    """
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        _, _, rest = text.partition("\n---")
        text = rest.split("\n", 1)[1] if "\n" in rest else ""
    return text


def test_review_skill_is_discovered_beside_the_other_reckon_skills() -> None:
    """reckon-review ships as a peer skill, and its body stays within the bound.

    It is discovered the same way every reckon skill is — a directory under
    ``skills/`` holding a ``SKILL.md`` — so a session that has one has this one
    too, and no separate registration is owed. The body bound is what keeps the
    core from becoming the procedure manual the plan already holds: when the
    body grows, the fix is to move detail into the plan, not to widen the bound.
    """
    skill_root = ROOT / "skills"
    discovered = sorted(path.parent.name for path in skill_root.glob("*/SKILL.md"))

    assert "reckon-review" in discovered, (
        f"reckon-review is not discovered beside the other reckon skills: {discovered}"
    )
    assert len(discovered) > 1, discovered

    body = _skill_body(skill_root / "reckon-review" / "SKILL.md")
    words = len(body.split())
    assert words <= SKILL_BODY_WORD_LIMIT, (
        f"reckon-review's body is {words} words against a {SKILL_BODY_WORD_LIMIT} "
        "bound. This file is loaded whole on invocation, so growth costs every "
        "review; move procedural detail into the plan the skill cites rather "
        "than widening this bound."
    )


def test_plot_skill_owns_the_in_session_figure_loop() -> None:
    """reckon-plot is discovered, bounded, and the build skill hands figures to it.

    The figure loop is the one place a session edits product files itself, so
    both halves of that boundary are asserted: the plot skill says it does not
    dispatch, and the build skill's coordinator-only rule names it as the owner
    of figure redraws. Its rasteriser ships beside it and is invoked through
    bash, so a packager that drops executable bits cannot break the look step.
    """
    skill_root = ROOT / "skills"
    discovered = sorted(path.parent.name for path in skill_root.glob("*/SKILL.md"))
    assert "reckon-plot" in discovered, discovered

    plot = skill_root / "reckon-plot" / "SKILL.md"
    words = len(_skill_body(plot).split())
    assert words <= SKILL_BODY_WORD_LIMIT, (
        f"reckon-plot's body is {words} words against a {SKILL_BODY_WORD_LIMIT} bound"
    )
    text = normalized(plot.read_text())
    assert "not through reckon-build or crew dispatch" in text
    assert "bash <this skill>/scripts/look.sh" in text
    assert (skill_root / "reckon-plot" / "scripts" / "look.sh").is_file()

    ship = normalized((skill_root / "reckon-build" / "SKILL.md").read_text())
    assert "through `reckon-plot`, which owns that loop" in ship


def test_skills_use_progressive_reads_by_intent() -> None:
    skill_root = ROOT / "skills"
    status = (skill_root / "reckon-status" / "SKILL.md").read_text()
    edit = (skill_root / "reckon-edit" / "SKILL.md").read_text()
    sprint = (skill_root / "reckon-sprint" / "SKILL.md").read_text()
    ship = (skill_root / "reckon-build" / "SKILL.md").read_text()
    orchestration = (
        skill_root / "reckon-build" / "references" / "sprint-orchestration.md"
    ).read_text()

    assert 'view="summary"' in status
    assert 'view="summary"' in sprint
    assert 'view="summary"' in orchestration
    assert 'view="raw"' in edit
    assert 'view="raw"' in sprint
    assert 'view="raw"' in ship
    assert 'view="schema"' in ship
    assert "resource={" in status
    assert "resource={" in edit
    assert "resource={" in ship


def test_roadmap_skill_owns_dependency_analysis() -> None:
    skill_root = ROOT / "skills"
    roadmap = normalized((skill_root / "reckon-roadmap" / "SKILL.md").read_text())
    status = normalized((skill_root / "reckon-status" / "SKILL.md").read_text())
    sprint = normalized((skill_root / "reckon-sprint" / "SKILL.md").read_text())
    ship = normalized((skill_root / "reckon-build" / "SKILL.md").read_text())

    assert 'roadmap(project="*")' in roadmap
    assert "Lifecycle completion" in roadmap
    assert "stored implementation" in roadmap
    assert "non-executable-hard-dependency" in roadmap
    assert "Do not reproduce its graph traversal" in status
    assert "Call `roadmap(project)` before and after" in sprint
    assert "canonical plan-level graph" in ship


def test_create_and_edit_skills_guard_repository_allocation() -> None:
    skill_root = ROOT / "skills"
    create = (skill_root / "reckon-create" / "SKILL.md").read_text()
    edit = normalized((skill_root / "reckon-edit" / "SKILL.md").read_text())

    assert "Repository ownership precedes path selection" in create
    assert "link actionable work to a sprint in the same session" in create
    assert "cross-project relocation" in edit
    assert "Never leave two canonical live plans" in edit


def test_create_and_edit_skills_share_the_canonical_authoring_exemplar() -> None:
    skill_root = ROOT / "skills"
    exemplar = "docs/_exemplar-plan.html"

    for skill_name in ("reckon-create", "reckon-edit"):
        text = normalized((skill_root / skill_name / "SKILL.md").read_text())
        assert exemplar in text
        assert (
            "canonical annotated exemplar for plan, research, and evidence resources"
            in text
        )


def test_create_skill_reads_live_tag_inventory_before_choosing_tags() -> None:
    create = normalized((ROOT / "skills" / "reckon-create" / "SKILL.md").read_text())

    assert "tag_inventory" in create
    assert "before choosing `plan-tags`" in create
    assert "Reuse an existing canonical tag identity" in create
    assert "do not invent a near-duplicate spelling" in create


def test_no_routing_identifier_leaks_into_skills_or_source() -> None:
    """Routing is data, so no model or provider may be named in what agents read.

    The two exemptions are the translation module, which has to speak a harness's
    flags, and the legacy tier map, which reads identifiers out of plan state
    written before capability requests existed and never selects a worker with
    them. A harness flag name is allowed on any line, because the dispatch layer
    must speak it to attribute a request; a model or provider identifier is not.
    """
    offenders: list[str] = []
    for directory in ("skills", "reckon"):
        for path in sorted((ROOT / directory).rglob("*")):
            if not path.is_file() or path.suffix not in (
                ".py",
                ".md",
                ".yaml",
                ".json",
            ):
                continue
            relative = path.relative_to(ROOT)
            if relative in LEAKAGE_EXEMPT:
                continue
            for number, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if routing_identifier(line):
                    offenders.append(f"{relative}:{number}: {line.strip()}")
    assert offenders == [], "routing identifiers leaked:\n" + "\n".join(offenders)


def test_the_leak_guard_allows_the_harness_flag_and_refuses_a_model() -> None:
    """The carve-out narrows the scan to a named flag; it does not blind it.

    The refusal the guard exists for must survive the allowance, so plant a
    concrete model identifier and a provider name and assert each is still
    refused, beside the flag line that is not.
    """
    flag = 'runtime["ANTHROPIC_CUSTOM_HEADERS"] = ("\\n".join(headers))'
    assert routing_identifier(flag) is None, "the harness flag is not a leak"

    model = 'argv = ["claude-3-5-sonnet", "--effort", "high"]'
    assert routing_identifier(model) == "claude-3", (
        "a concrete model identifier must still be refused"
    )

    provider = "backend = 'openai'"
    assert routing_identifier(provider) == "openai", (
        "a provider name must still be refused"
    )


def test_ship_skill_carries_the_uniform_dispatch_instruction() -> None:
    """One instruction for every backend, and one branch on launch kind."""
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    assert "reckon crew dispatch" in ship
    assert "reckon crew attach" in ship
    assert "reckon crew observe" in ship
    assert "in-harness" in ship
    assert "Branch once, on the returned `launch` kind" in ship


def test_ship_integrate_step_names_the_port_443_push_route() -> None:
    """The integrate step names the port-443 route a landed merge's push falls to.

    A compute node refuses GitHub SSH on port 22, so the landing retries over
    the port-443 route — the caller's ``GIT_SSH_COMMAND`` or the stated
    fallback — and a head already in HEAD is pushed rather than re-merged.
    """
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    norm = normalized(ship)

    assert "port-443 route" in norm
    assert "ssh.github.com" in norm
    assert "Port=443" in norm
    assert "GIT_SSH_COMMAND" in ship
    assert "already in HEAD" in norm


def test_ship_skill_routes_local_requests_through_the_declared_flag() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()

    assert ship.count("`--local`") == 2
    assert "local_backend" in ship
    assert "refuses when it is unset" in normalized(ship)


def test_ship_skill_leaves_the_lane_to_the_picker_by_default() -> None:
    """A dispatch names no lane by default; the picker chooses or holds.

    The lane is no longer something the coordinator adds to every dispatch: an
    unnamed dispatch is routed by the picker, and a lane named with `--local`
    (or requested unprompted) is the exception rather than the rule. Reviews
    stay off metered lanes through the exclusion list, so an unnamed review runs
    locally or holds. The request-phrase contract is asserted again here so it
    survives a rewrite that touches only one side.
    """
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    norm = normalized(ship)

    # The picker chooses the lane or holds; naming one is the exception.
    assert "the picker's to choose" in norm
    assert "a dispatch that names no lane is routed by the picker" in norm
    assert "a lane a coordinator names is never overridden" in norm
    assert "Naming a lane is the exception, not the default" in norm

    # Reviews stay off metered lanes; an unnamed review runs locally or holds.
    assert "review_excluded_backends" in ship
    assert "an unnamed review runs locally or holds" in norm

    # Context-fit refusal rejects a node exceeding the lane's window before a
    # worktree exists rather than the node dying mid-run.
    assert "context-fit refusal" in norm.lower()
    assert "exceeding the lane's window" in norm
    assert "before a worktree exists" in norm
    assert "rather than the node dying mid-run" in norm

    # The request-phrase contract survives unchanged, asserted by this same test.
    assert "name the lane with `--local` on every dispatch" in norm
    assert "refuses when it is unset" in norm


def test_ship_skill_owns_the_pre_dispatch_checklist() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    for prop in (
        "Single goal",
        "Fully specified",
        "Demonstrable",
        "Closed",
        "Scoped",
        "Bounded",
        "Independently verifiable",
    ):
        assert prop in ship
    assert "--dry-run" in ship


def test_ship_skill_authors_the_gate_fence_rule_alone() -> None:
    """Two plans claiming one rule is how a worker rewrites a peer's text."""
    skill_root = ROOT / "skills"
    ship = normalized((skill_root / "reckon-build" / "SKILL.md").read_text())
    assert "Authored here and nowhere else" in ship
    assert (
        "refuse to dispatch work behind the gate until its measure has produced" in ship
    )
    others = [
        path
        for path in skill_root.rglob("SKILL.md")
        if path.parent.name != "reckon-build"
    ]
    for path in others:
        assert "gate fence" not in path.read_text().lower(), path


def test_ship_gate_fence_reads_computed_state() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    assert "computed gate state" in ship
    assert "`read_plan` and `roadmap`" in ship
    assert "returned `blocking` and `gate_blockers`" in ship
    assert '`crew(project, view="flight")`' in ship
    assert "resolved `gates.enforce`" in ship
    assert "strict enforcement refuses" in ship
    assert "advisory enforcement records a warning" in ship
    assert "evidence-gate table" not in ship


def test_ship_skill_carries_the_four_axis_summary_reflex() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    for axis in ("WHAT", "WHY", "HOW", "WHEN"):
        assert f"\n{axis}   " in ship
    assert "`WHY` axis carries that gate's evidence" in ship
    # The same discipline covers a held wave: a hold without a figure is not a
    # report a lead can act on, so WHY is quantitative on both occasions.
    assert "at completion or a hold it carries the figure" in ship


def test_worker_protocol_owns_the_backend_independent_contract() -> None:
    protocol = (
        ROOT / "skills" / "reckon-build" / "references" / "worker-protocol.md"
    ).read_text()
    assert "NEEDS-HELP:" in protocol
    for field in ("tried:", "options:", "leaning:", "cost-if-wrong:"):
        assert field in protocol
    for fence in ("Scope", "Time", "Evidence", "Delivery"):
        assert f"| {fence} |" in protocol
    assert "outside_scope" in protocol
    assert "reckon crew resume" in protocol


# The small-cardinal words the reference prose counts in. The count itself is
# always len(NODE_PROPERTIES); this map is only the presentation conversion to
# the word form the documents use ("all eight hold", not "all 8 hold").
_CARDINAL_WORDS = {
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    11: "eleven",
    12: "twelve",
}


def _count_word(n: int) -> str:
    try:
        return _CARDINAL_WORDS[n]
    except KeyError:  # a contract with this many properties needs a new word
        raise AssertionError(
            f"NODE_PROPERTIES has {n} entries, beyond the count vocabulary; "
            "extend _CARDINAL_WORDS of tests/test_skill_contracts.py"
        ) from None


def _property_table_title(property_name: str) -> str:
    """The worker-protocol table's row label that property_name must carry.

    Every row label is this derivation of the property key it stands for — the
    first hyphen-separated word capitalised, the remainder joined with spaces —
    so the row a property requires is mechanical and a hand-mapped alias can
    never drift from the tuple.
    """
    words = property_name.split("-")
    return " ".join((words[0].capitalize(), *words[1:]))


def test_worker_protocol_property_table_tracks_the_node_authority() -> None:
    """The task-definition table is one row per entry of NODE_PROPERTIES.

    The defect this guards is a number written down beside a set that grew: the
    table carried seven rows while NODE_PROPERTIES held eight — spec-level was
    missing entirely — and the counts in prose agreed with the stale table
    rather than with the authority. Every count below is derived from
    NODE_PROPERTIES at assertion time, never a literal, so the next time the
    tuple grows this test fails and forces the references to move with it.
    """
    protocol = (
        ROOT / "skills" / "reckon-build" / "references" / "worker-protocol.md"
    ).read_text()
    orchestration = (
        ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
    ).read_text()

    # Section 1 only: the rows between the "## 1." heading and the next "## "
    # heading, minus the header and separator rows.
    section = protocol.split("## 1.", 1)[1].split("\n## ", 1)[0]
    rows = [
        row
        for row in section.splitlines()
        if row.startswith("|") and "| Property |" not in row and "---" not in row
    ]
    expected = [_property_table_title(name) for name in NODE_PROPERTIES]
    labels = [row.split("|")[1].strip() for row in rows]
    disagreements: list[str] = []
    for index, label in enumerate(labels):
        authority = expected[index] if index < len(expected) else "<no row>"
        if authority != label:
            disagreements.append(f"  table {label!r} vs authority {authority!r}")
    assert labels == expected, (
        "the task-definition table must carry exactly one row per "
        "NODE_PROPERTIES entry, matched by name and in the same order (order is "
        "part of the contract):\n"
        + "\n".join(disagreements)
        + f"\n  table has {len(labels)} rows, authority has {len(expected)}"
    )

    # No prose count in either reference may disagree with the authority's size.
    count = _count_word(len(NODE_PROPERTIES))
    assert f"all {count} hold:" in protocol
    assert f"enforces the same {count}" in protocol
    assert f"{count}-property task contract" in orchestration

    # The spec-level row states what dispatch actually tests: the declaration
    # is mandatory and the level is one of the three accepted values.
    spec_row = next(
        row
        for row in rows
        if row.split("|")[1].strip() == _property_table_title("spec-level")
    )
    for fragment in ("exact", "guided", "open", "calibration", "refused"):
        assert fragment in spec_row, (
            "the spec-level row does not state what dispatch tests; missing "
            f"{fragment!r}: {spec_row}"
        )


def test_worker_backends_reference_stays_about_mechanics() -> None:
    """The ownership test for the maintainer note, asserted rather than trusted."""
    backends = (
        ROOT / "skills" / "reckon-build" / "references" / "worker-backends.md"
    ).read_text()
    assert "Not agent-facing" in backends
    assert "Ownership test" in backends
    for topic in ("session", "observation", "budget", "launch"):
        assert topic in backends.lower()


# Primitives and commands that belong to one HOST harness the orchestrator runs
# inside. Naming any of them in the skill or a process reference couples the whole
# skill to that host, which is the portability the single-skill design preserves.
HARNESS_LOCAL_PRIMITIVES = re.compile(
    r"run_in_background|ScheduleWakeup|CronCreate|CronList|TaskOutput"
    r"|\bcodex (app-server|exec|resume|fork)\b|\bclaude -p\b|--output-format",
)

# The four capabilities an orchestrator's behaviour actually turns on. Each host
# file states all four, so a capability this host lacks is recorded as absent
# rather than left out — an omission reads as "not investigated".
HOST_CAPABILITIES = (
    "Background dispatch",
    "Wake on completion",
    "Self-scheduling",
    "Budget visibility to itself",
)


def _harness_reference_dir():
    return ROOT / "skills" / "reckon-build" / "references" / "orchestrator-harness"


def test_harness_local_primitives_appear_only_in_the_host_references() -> None:
    """The quarantine, asserted rather than trusted to reviewer attention."""
    quarantined = _harness_reference_dir()
    offenders: list[str] = []
    for path in sorted((ROOT / "skills").rglob("*.md")):
        if quarantined in path.parents:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if HARNESS_LOCAL_PRIMITIVES.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert offenders == [], (
        "harness-local primitives leaked out of orchestrator-harness/:\n"
        + "\n".join(offenders)
    )


def test_every_host_reference_records_all_four_capabilities() -> None:
    """Two hosts minimum, and neither may stay silent about what it cannot do."""
    files = sorted(_harness_reference_dir().glob("*.md"))
    assert len(files) >= 2, "a second host file is what proves the shape generalises"
    for path in files:
        text = path.read_text()
        for capability in HOST_CAPABILITIES:
            assert capability in text, f"{path.name} does not state {capability!r}"
        assert "Ownership test" in text, path.name


def test_ship_skill_authors_the_budget_fence_alone() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    assert "Authored here and nowhere else" in ship
    assert "reckon crew budget --check" in ship
    assert "Unknown never holds" in ship
    assert "orchestrator-harness/<harness>.md" in ship
    others = [
        path
        for path in (ROOT / "skills").rglob("SKILL.md")
        if path.parent.name != "reckon-build"
    ]
    for path in others:
        assert "budget fence" not in path.read_text().lower(), path


def test_ship_budget_fence_states_the_all_excluded_bookend_rule() -> None:
    """The fence must state the rule the code enforces, not its contrary.

    A wallet whose every member the configuration removes from review routing
    withholds no bookend reserve, because the review role the reserve is sized
    for can never run there. The sentence is checked beside the function it
    describes, so the prose and the code are held to one figure.
    """
    from reckon.crew import budget_group as budget_group_module
    from reckon.crew import reserve as reserve_module

    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    assert (
        "is not withheld on a group whose every member `review_excluded_backends` lists"
        in ship
    )

    block = {reserve_module.RESERVE_KEY: 0.2}
    all_excluded = {
        "review_excluded_backends": ["codex"],
        "backends": {"codex": {"budget_group": "codex-sub"}},
    }
    resolved = budget_group_module.reserve_block_for_group(
        block, all_excluded, "codex-sub"
    )
    assert resolved[reserve_module.RESERVE_KEY] == 0.0
    # A wallet that can still serve a bookend keeps the reserve it was given.
    can_serve = {"backends": {"codex": {"budget_group": "codex-sub"}}}
    served = budget_group_module.reserve_block_for_group(block, can_serve, "codex-sub")
    assert served[reserve_module.RESERVE_KEY] == 0.2


def test_ship_crew_surface_lists_each_budget_lift_form_on_its_own_line() -> None:
    """The crew-surface inventory shows each budget-lift form on its own line."""
    text = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    surface = text.split("```text", 1)[1].split("```", 1)[0]
    forms = [
        line.strip()
        for line in surface.splitlines()
        if line.strip().startswith("reckon crew budget --lift ")
    ]
    assert len(forms) == 2
    assert sum("--clear" in line for line in forms) == 1
    assert all(not ("--multiple" in line and "--clear" in line) for line in forms)


def test_continuation_closes_at_three_altitudes_in_the_skills() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    orchestration = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )
    assert "THREE altitudes" in ship
    assert "feeds_sprints" in ship
    assert "report the sprints this one feeds" in orchestration.lower()


def test_ship_writes_plan_state_in_the_same_beat_as_run_promotion() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    assert "Immediately after EACH `reckon crew complete`" in ship
    assert "Immediately after each `reckon crew complete`" in reference
    assert "Do not promote another run" in reference
    assert (
        "dispatching an unrelated ready node is outside this freeze"
        in reference.lower()
    )
    assert "dispatching an unrelated ready node is outside this freeze" in ship.lower()


def test_ship_refills_members_without_crossing_unverified_dependencies() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    assert "Concurrency — the router gate is the bound; the queue holds the rest" in ship
    assert "requests past it wait in the router's queue and hold no card" in ship
    assert "Do not ration dispatch to the running count" in ship
    assert "The fleet node's cores are reported, not enforced" in ship
    assert "Codex launches at once when its lane is open" in ship
    assert "reuse the members a project already has and register none" in ship
    assert "Priority: set it on what others wait for, change it while it waits" in ship
    assert "Any priority sorts ahead of every request without one" in ship
    assert "Change it in flight." in ship
    assert "Take work out of the queue when it is no longer wanted." in ship
    assert "independent refill may start" in reference


# No skill file may tell a session to register a roster member: every dispatch
# gets a disposable worker, and concurrency comes from the members a project
# already has. The pattern carries the verb forms and objects that instruction
# takes, and the spellings below pin it to each phrasing it has to keep
# detecting. "registers a" and the participle "registered members" stay outside
# it: the harness reference describes the CLI registering a descriptor, and the
# roster tally counts members already registered — neither instructs a session.
RETIRED_MEMBER_REGISTRATION_PHRASES = (
    "register one",
    "register another member",
    "register a fresh roster member",
    "registering members",
    "registered on demand",
    "registers enough members",
)
MEMBER_REGISTRATION_INSTRUCTION = re.compile(
    r"\bregister(?:ing|ed)?\s+(?:one|a|an|another|more|new|fresh|enough)\b"
    r"|\bregisters\s+(?:one|an|another|more|new|fresh|enough)\b"
    r"|\bregister(?:s|ing)?\s+members?\b"
    r"|\bregistered\s+on\s+demand\b",
    re.IGNORECASE,
)


def _build_skill_read_set() -> list[Path]:
    """Every file under skills/reckon-build/ an orchestrator session loads.

    SKILL.md is loaded in full at the start of every session, and the
    references are the files its pointers lead a session into, so an
    instruction moved into a reference is still inside what a session reads.
    Both whole-tree censuses below walk this one definition, so a read set
    narrowed in one of them cannot pass with a scope the other does not share.
    """
    root = ROOT / "skills" / "reckon-build"
    return [
        root / "SKILL.md",
        *(path for path in sorted((root / "references").rglob("*")) if path.is_file()),
    ]


def test_no_build_skill_file_instructs_member_registration() -> None:
    """The census reads every file in the fixed read set, not just SKILL.md.

    A member-registration instruction rewritten into a reference file is
    inside the read set the orchestrator loads, so the absence check has to
    read the same set, and the set itself is asserted before the census — a
    read set narrowed back to SKILL.md alone fails here rather than passing
    with a narrower scope than the contract. The pattern is checked against
    each phrasing before the census runs, so a weakened pattern fails loudly
    here rather than passing the census by matching nothing.
    """
    root = ROOT / "skills" / "reckon-build"
    paths = _build_skill_read_set()

    # An absence check is only as wide as the set it reads, so the set is
    # pinned: SKILL.md and the references its pointers lead a session into.
    # Reading fewer files would report a clean census over material the
    # session still loads.
    for required in (
        root / "SKILL.md",
        root / "references" / "sprint-orchestration.md",
        root / "references" / "conditional-guidance.md",
    ):
        assert required in paths, (
            f"{required.relative_to(ROOT)} has dropped out of the registration "
            "census read set. The census has to read every file an orchestrator "
            "session loads — SKILL.md and the references it points at — because "
            "an instruction moved into an unread file would pass unseen."
        )

    for phrase in RETIRED_MEMBER_REGISTRATION_PHRASES:
        assert MEMBER_REGISTRATION_INSTRUCTION.search(phrase), (
            f"the census pattern no longer detects {phrase!r}, so the check "
            "below would pass without testing for it"
        )
    for path in paths:
        text = normalized(path.read_text(encoding="utf-8", errors="replace"))
        match = MEMBER_REGISTRATION_INSTRUCTION.search(text)
        assert match is None, (
            f"{path.relative_to(ROOT)} instructs member registration "
            f"({match.group(0)!r}): every dispatch gets a disposable worker, "
            "and concurrency comes from the members a project already has"
        )


# The retired allocation rule: keep two workers off one file, and give every
# node its own exclusive write scope. The ruling it replaces dispatches
# concurrent edits to one source file, which meet at the merge, so a skill still
# teaching the claim holds a node the ruling says to dispatch. The pattern is
# anchored on the mutual-exclusion claim rather than on the words "shared" or
# "exclusive", because a skill must still be able to name a shared root, an
# exclusive class and `shared-write-paths.json`.
RETIRED_SHARED_FILE_CLAIM_PHRASES = (
    "never dispatch two workers that write the same file",
    "No two workers share a file.",
    "no two concurrent workers share a file",
    "no concurrent node shares a path",
    "each node its own exclusive write scope",
    "If two items share a file, serialise them",
)
SHARED_FILE_CLAIM = re.compile(
    r"never dispatch two workers"
    r"|no two (?:concurrent )?(?:workers|nodes) share"
    r"|no concurrent node shares"
    r"|own exclusive write scope"
    r"|if two items share a file"
    r"|exclusive (?:write )?scope is exclusive",
    re.IGNORECASE,
)

# The exclusive classes a textual merge cannot reconcile, plus the directory
# claim. A `scope-conflict` remedy that names none of them tells a coordinator
# to wait on a claim for a source file, which is the rule this replaces.
EXCLUSIVE_PATH_CLASSES = (
    "plan document",
    "cumulative evidence record",
    "generated state",
    "figure topic directory",
    "dependency lock",
    "directory claim",
)

# The two refusal tables that carry a `scope-conflict` remedy. Pinned so a file
# that drops the row fails here rather than leaving the class check vacuous.
SCOPE_CONFLICT_REMEDY_FILES = (
    SKILLS_ROOT / "reckon-build" / "SKILL.md",
    SKILLS_ROOT / "reckon-build" / "references" / "coordinator-reference.md",
)


def _scope_conflict_remedy(path: Path) -> str:
    """The remedy cell of a file's `scope-conflict` refusal row, or ""."""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("| `scope-conflict` |"):
            return normalized(line)
    return ""


def test_no_build_skill_file_keeps_two_workers_off_one_source_file() -> None:
    """Concurrent edits to one source file are dispatched, not held apart.

    The census reads the whole build-skill read set, because the retired rule
    was taught in SKILL.md and in two references and a rewrite that leaves it
    in any one of them still holds a node the ruling dispatches. The pattern is
    pinned against each phrasing before the census runs, so a weakened pattern
    fails loudly here rather than passing by matching nothing. The second half
    reads the other direction of the same rule: the remedy a refused
    `scope-conflict` sends a coordinator to names the classes that remain
    exclusive, so a reader is never left waiting on a claim for a source file.
    """
    paths = _build_skill_read_set()
    assert len(paths) > 1, "the census read set is empty or narrowed to nothing"

    for phrase in RETIRED_SHARED_FILE_CLAIM_PHRASES:
        assert SHARED_FILE_CLAIM.search(phrase), (
            f"the census pattern no longer detects {phrase!r}, so the check "
            "below would pass without testing for it"
        )
    offenders: list[str] = []
    for path in paths:
        text = normalized(path.read_text(encoding="utf-8", errors="replace"))
        match = SHARED_FILE_CLAIM.search(text)
        if match is not None:
            offenders.append(f"{path.relative_to(ROOT)}: {match.group(0)!r}")
    assert offenders == [], (
        "the build skill keeps two workers off one source file:\n"
        + "\n".join(offenders)
        + "\nconcurrent edits to one source file are dispatched and meet at the "
        "merge; only a path a textual merge cannot reconcile is exclusive"
    )

    for path in SCOPE_CONFLICT_REMEDY_FILES:
        remedy = _scope_conflict_remedy(path)
        assert remedy, (
            f"{path.relative_to(ROOT)} carries no `scope-conflict` remedy row, "
            "so the exclusive-class check would pass without reading it"
        )
        for path_class in EXCLUSIVE_PATH_CLASSES:
            assert path_class in remedy, (
                f"{path.relative_to(ROOT)}'s `scope-conflict` remedy does not "
                f"name {path_class!r}: a coordinator is left to wait on a "
                "claim without knowing which paths stay exclusive"
            )


# The closed list of edits a coordinator commits itself, and the sentence that
# keeps product source and tests off that list. The list is the whole boundary:
# a coordinator with no written boundary reaches for the nearest edit, and the
# sentence is what stops a worker's diff becoming a hand commit. Pinned row by
# row because a rewrite that keeps the heading and loses one row still leaves
# the boundary open.
COORDINATOR_COMMIT_ROWS = (
    "correcting a recorded sha, heading or path string",
    "the union of a conflict in plan, evidence or sprint HTML",
    "the union of a JSON conflict confined to append-only arrays or disjoint keys",
    "correcting a path field inside a manifest",
    "plan and sprint state",
)
COORDINATOR_NEVER_INLINED = (
    "Product source and tests, including test fixtures, are never edited inline, "
    "and a `.py` conflict is resolved only in a scratch worktree."
)


def test_coordinator_reference_states_the_closed_commit_list() -> None:
    """What a coordinator commits itself is stated once, and nothing more.

    Every other change reaches the primary branch as a reviewed worker commit.
    A rewrite of the reference as a rule digest dropped the table and the
    never-inlined sentence, leaving no written boundary at all; this pin makes
    that loss fail here rather than reach a coordinator who then hand-commits
    product source.
    """
    path = SKILLS_ROOT / "reckon-build" / "references" / "coordinator-reference.md"
    text = normalized(path.read_text(encoding="utf-8", errors="replace"))
    for row in COORDINATOR_COMMIT_ROWS:
        assert row in text, f"{path.relative_to(ROOT)} drops the commit row {row!r}"
    assert COORDINATOR_NEVER_INLINED in text, (
        f"{path.relative_to(ROOT)} drops the never-inlined sentence"
    )


def test_ship_has_one_advisory_fleet_size_table() -> None:
    root = ROOT / "skills" / "reckon-build"
    texts = {path: path.read_text() for path in root.rglob("*.md")}
    tables = [path for path, text in texts.items() if "| Items | Strategy |" in text]

    assert tables == [root / "SKILL.md"]
    ship = texts[root / "SKILL.md"]
    reference = texts[root / "references" / "sprint-orchestration.md"]
    assert "Advisory fleet-size guide" in ship
    assert "This table is advisory" in ship
    assert "none of them is a slot pool" in normalized(ship.lower())
    assert "single advisory fleet-size table in `../SKILL.md`" in normalized(reference)


# reckon-build SKILL.md is loaded in full at the start of every session, so its size
# is a per-run cost. The ceiling reserves room for new core rules, while requiring
# explanatory history, exhaustive mechanics, and worked procedures to live in
# conditional references. A word-count proxy is enough to make that review
# visible; extracting material comes before widening this bound.
#
# Raised from 15_000 when §4d and §5 each gained the two-sentence rule that the
# obligations view is the coordinator's inbox, worked to empty or acknowledged
# with `reckon crew ack` before the turn ends and enforced by the installed hook.
# Both are dispatch-time rules — an orchestrator decides against them mid-beat and
# cannot read them conditionally — so they stay in the file rather than moving to
# a reference, and the file had 64 tokens of room against the old bound.
#
# Raised from 15_200 when §6b and §7 named the three landing-beat write ops —
# `collapse_section`, `append_evidence` and `insert_section` — each with the
# fields its implementation accepts, alongside the rule that a direct HTML edit
# is the announced exception. The landing beat is decided mid-write, so the op
# names have to be in hand before the edit and cannot be read conditionally.
#
# Raised from 15_350 when §7 added a copyable example per op, including the
# capability object insert_section's record requires. A coordinator copies one
# of these into an edit_plan call at the landing beat, so a wrong or partial
# form returns op_error at exactly the moment there is no time to open the
# source; a test applies each example verbatim, which is what keeps it correct.
#
# Raised from 15_500 when the compact CLI inventory gained the pick verb. The
# inventory is the action surface a coordinator reads to learn which verb answers
# a decision, and the verb census requires every registered crew command to be
# named there, so the line is a rule the decision point needs rather than
# reference that can be read conditionally.
#
# Raised from 15_600 to admit the repair verb, whose inventory line
# costs 27 estimated tokens and names the state a coordinator reads before
# restating a manifest's status word. Raised only as far as that line requires
# against the base reading, not rounded up for headroom.
# The outcome read costs 9 estimated tokens in the fixed command inventory;
# the coordinator needs the flag when choosing the dispatch read surface.
FIXED_READ_SET_TOKEN_BUDGET = 15_625


def test_engine_generated_dispatch_keeps_fixed_read_set_bounded() -> None:
    root = ROOT / "skills" / "reckon-build"
    ship = (root / "SKILL.md").read_text()
    references = [
        (root / "references" / "sprint-orchestration.md").read_text(),
        (root / "references" / "worker-protocol.md").read_text(),
    ]

    assert all("only when hand-composing" in text for text in references)
    assert "only when hand-composing" in ship
    estimated_tokens = (len(ship.split()) * 4 + 2) // 3
    assert estimated_tokens < FIXED_READ_SET_TOKEN_BUDGET, (
        f"reckon-build SKILL.md is {estimated_tokens} estimated tokens against a "
        f"{FIXED_READ_SET_TOKEN_BUDGET} budget. This file is loaded in full every "
        "session, so growth costs every run. The fix is to move REFERENCE material "
        "into references/ (read conditionally), not to shave sentences off a rule "
        "that is worth stating. Telling the two apart: a rule changes what an "
        "orchestrator does mid-dispatch and has to be in hand before the decision, "
        "so it stays; vocabulary, formats, enumerations, worked examples and "
        "anything consulted only once a decision is made are reference, so they "
        "move. This ceiling is a ratchet on attention, not a hard limit: raise "
        "it with a reason recorded here rather than shaving a rule that earned "
        "its place."
    )


def test_fixed_read_set_conditional_links_resolve() -> None:
    """Every extracted passage remains reachable from its decision point."""
    root = ROOT / "skills" / "reckon-build"
    ship = (root / "SKILL.md").read_text()
    links = re.findall(r"\]\((references/[a-z0-9_./-]+)(?:#[^)]+)?\)", ship)

    assert links, "conditional guidance must stay reachable from SKILL.md"
    for relative in links:
        assert (root / relative).is_file(), f"unresolved reference link: {relative}"

    guidance = (root / "references" / "conditional-guidance.md").read_text()
    for section in (
        "## Continuity, stopping, and prerequisite diagnosis",
        "## Local-lane specification and capacity rationale",
        "## Dispatch lifecycle, read views, and integrated gates",
        "## Follower mechanics and stalled-fleet recovery",
        "## Verification depth and incomplete worker reports",
    ):
        assert section in guidance


def test_ship_leaves_impl_to_the_derivation() -> None:
    """impl is derived from the section declarations on every read.

    The skill must not tell a coordinator to set it: the store refuses the write
    once records cover the declarations, and otherwise accepts a figure the read
    never serves.
    """
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())

    assert "Do not set `impl`" in ship
    assert "derived on every read" in ship
    assert "Set it on EVERY node landing" not in ship
    assert "never wait for section closure to record earlier nodes" in ship


def test_ship_persists_the_dag_build_section_classification() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())

    assert "Persist that DAG-build classification before dispatch" in ship
    assert "`section_declarations`" in ship
    assert "`implementable`, `deferred`, or `done`" in ship
    assert "remainder is unknown, never zero" in ship


def test_ship_ticks_a_landed_section_as_done() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())

    assert (
        "After ticking a section, its `section_declarations` entry reads `done`" in ship
    )
    assert "records a landed node, not completion" in ship
    assert "and tick it too" in ship


def test_ship_landing_state_carries_commit_and_gate_measure() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    assert '"path": "impl"' not in ship
    assert '"path": "commits"' in ship
    assert '"target": "comments"' in ship
    assert "gate <gate-name> <verdict>" in ship
    assert "quantitative measure" in reference
    assert "one version-safe state write" in reference


def test_ship_keeps_the_orchestrator_as_the_only_plan_state_writer() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    # The orchestrator reads, merges, and may edit or append to the worker's own
    # record; shared index state remains the orchestrator's alone to write.
    assert "review of an authored record, not a transcription of a manifest" in ship
    assert "may edit or append to it" in ship
    # The worker authors only its own record -- its own section of the plan and
    # its evidence anchor -- and never the shared index, sprint state or another
    # plan.
    assert "Workers author their own landing record in the same beat" in ship
    assert (
        "Write your landing record to your own fragment path and never to the plan: your evidence anchor to your scope's fragment under docs/evidence/fragments/<plan>/<node-id>.html, and exactly one `landing:` line in your manifest in place of a plan edit."
        in reference
    )
    assert "Never mutate the shared project index, sprint state" in ship
    assert "Never mutate the shared project index, sprint state" in reference


def test_ship_turns_same_plan_section_work_into_sections() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    assert "work found beyond a node becomes a plan section" in ship.lower()
    assert "work owned by the plan in hand becomes a new evergreen section" in (
        reference.lower()
    )
    assert (
        "Do not set a terminal status while a same-plan section remains open"
        in reference
    )


def test_ship_retriages_followups_after_every_landing_until_dry() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    for text in (ship, reference):
        assert "re-triage" in text.lower()
        assert "after every landing beat" in text
        assert "complete pass finds nothing foldable" in text
        assert "fixed pass count" in text


def test_ship_enumerates_the_only_open_followup_exemptions() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    for text in (ship, reference):
        for exemption in ("authority-required", "dissent-reopen", "foreign-owner"):
            assert f"`{exemption}`" in text
        assert "spend, an outward-facing effect, or an irreversible" in text
        assert "asks to reopen a locked decision" in text
        assert (
            "different plan or repository" in text
            or "another plan or repository" in text
        )


def test_manifest_outside_scope_entries_enter_the_followup_triage_loop() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    sentence = (
        "`outside_scope` entries enter the same triage loop as open plan followups"
    )
    assert sentence in ship
    assert sentence in reference


def test_worker_protocol_defines_typed_suite_observations() -> None:
    protocol = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "worker-protocol.md"
        ).read_text()
    )

    for observation in ("baseline_suite", "after_suite"):
        assert f"{observation}:" in protocol
    for field in (
        "revision",
        "command",
        "exit_status",
        "log_path",
        "log_digest",
        "completed",
        "failure_count",
        "failure_ids",
    ):
        assert field in protocol
    assert "`completed=false` means the suite result is absent" in protocol
    assert "must never be interpreted as an empty failure set" in protocol


def test_terminal_status_waits_for_the_followup_drain() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    for text in (ship, reference):
        assert "Do not set" in text
        assert "`shipped` or `done` while" in text
        assert "foldable followup is open" in text


def test_exempt_open_followup_records_its_claim() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    for text in (ship, reference):
        assert "exempt open followup" in text.lower()
        assert "record" in text.lower()
        assert "which exemption it claims" in text


def test_edit_skill_uses_version_safe_prose_tool() -> None:
    edit = (ROOT / "skills" / "reckon-edit" / "SKILL.md").read_text()

    assert 'mode="text"' in edit
    assert "old_html must occur exactly once" not in edit
    assert "requires exactly one match" in edit


# The ship skill owns the crew surface, so every verb the CLI registers under
# `crew` is either named in the skill or exempted here with the reason it is not
# an orchestrator's to call. An exemption asserts absence as well as presence, so
# documenting one of these forces the entry to be removed rather than left to rot.
CREW_VERBS_OUTSIDE_ORCHESTRATION = {
    ("crew", "split-runs"): (
        "a one-off migration of aggregate ledger rows into per-run files, not "
        "an orchestration action"
    ),
    ("crew", "dispose"): (
        "writes one review store's disposition entry for a sub-floor dimension "
        "that the obligations read-back resolves, a ledger write reached "
        "through the review workflow"
    ),
    ("crew", "repair-completion"): "ledger maintenance, not orchestration",
    ("crew", "budget-reset"): (
        "sets or clears a budget group's banked-reset flag, which preflight and "
        "the picker read; an orchestrator reads budget state through the "
        "preflight and budget views, never by flagging it itself"
    ),
    ("crew", "host"): (
        "the session-host plugin's entry point, which attaches a session's "
        "follower and supervises it; only the plugin runs it, and an "
        "orchestrator never invokes it"
    ),
    ("crew", "station"): (
        "the node-local ingest service; its batch step starts one station per "
        "node and holds a lease so a second cannot run beside it, and an "
        "orchestrator reads the rows it writes rather than starting it"
    ),
    ("crew", "path"): (
        "prints one state path for a consumer repository to call; an "
        "orchestrator reads state through the crew views, never by path"
    ),
    ("crew", "admit"): (
        "the fleet service that launches queued dispatches when the lane opens "
        "a slot; the supervisor runs it, an orchestrator never calls it"
    ),
    ("crew", "reload"): (
        "requests or inspects one named follower service's image swap; the "
        "service replaces its own image at a stream-record boundary on its "
        "published schedule, and service supervision is the operator's and the "
        "supervisor's, never an orchestration step"
    ),
    ("crew", "persist"): (
        "a person's deliberate decision to keep one report item, taken from the "
        "SPA or a terminal rather than from an orchestration step; an "
        "orchestrator reads what was kept through the records view"
    ),
    ("crew", "retention-sweep"): (
        "an operator-run maintenance surface, for a hand-run sweep or for "
        "installing the hourly timer; the installed timer runs the module "
        "entry point `python -m reckon.crew.gc` rather than the verb, and no "
        "orchestrator invokes the verb"
    ),
}


def _registered_leaf_paths(
    command, path: tuple[str, ...] = ()
) -> list[tuple[str, ...]]:
    commands = getattr(command, "commands", None)
    if not commands:
        return [path]
    return [
        leaf
        for name, sub in sorted(commands.items())
        for leaf in _registered_leaf_paths(sub, (*path, name))
    ]


def _command_at(path: tuple[str, ...]):
    command = main
    for part in path:
        commands = getattr(command, "commands", {})
        assert part in commands, f"missing CLI command: {' '.join(path)}"
        command = commands[part]
    return command


def test_ship_crew_views_match_the_typed_mcp_surface() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    # Anchored on `crew(` so it cannot match the skill's `roadmap(..., view=...)`
    # calls, and allowing a hyphen and further arguments so `plan-review` and
    # `crew(view="obligations", session=...)` are seen rather than skipped.
    documented = set(re.findall(r'\bcrew\((?:project, )?view="([a-z-]+)"', ship))
    annotation = CrewArgs.model_fields["view"].annotation
    assert documented == set(get_args(annotation))


def test_ship_cli_instructions_match_registered_commands_and_flags() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    assert "`scope-conflict` | 7" in ship
    assert "`watcher-required` | 8" in ship
    assert "Peer scopes come from live pointers" in ship
    assert "`--peer <other-node>=<their-paths>` is optional" in ship
    expected = {
        ("crew", "ack"): {"--run", "--notice", "--reason", "--until"},
        ("crew", "attach"): {"--run", "--task"},
        ("crew", "budget"): {
            "--lift",
            "--list",
            "--check",
            "--group",
            "--multiple",
            "--drain-by",
            "--uncapped",
            "--global",
            "--session",
            "--from",
            "--until",
            "--clock",
            "--reason",
            "--clear",
            "--id",
            "--project",
            "--role",
            "--pretty",
        },
        ("crew", "complete"): {
            "--run",
            "--gate",
            "--commit",
            "--outcome",
            "--tests-added",
            "--scope-changed",
        },
        ("crew", "check"): {"--manifest", "--review", "--run", "--record"},
        ("crew", "census"): {"--apply"},
        ("crew", "decision"): set(),
        ("crew", "declare-gate"): {
            "--run",
            "--project",
            "--command",
            "--partition",
        },
        ("crew", "directory"): {"--project", "--run", "--node"},
        ("crew", "dispatch"): {
            "--project",
            "--plan",
            "--section",
            "--role",
            "--node",
            "--goal",
            "--done-when",
            "--write-path",
            "--peer",
            "--time-budget",
            "--session",
            "--set",
            "--dry-run",
            "--member",
            "--manifest",
            "--allow-unreconciled-runs",
            "--no-watch",
        },
        ("crew", "discard"): {"--run"},
        ("crew", "drain"): {"--project", "--leave"},
        ("crew", "follow"): {"--project"},
        ("crew", "gc"): set(),
        ("crew", "gate"): {"--pause", "--open", "--pretty"},
        ("crew", "hold"): {"--run", "--reason"},
        ("crew", "member", "add"): set(),
        ("crew", "member", "list"): {"--project"},
        ("crew", "merge"): {
            "--project",
            "--head",
            "--message",
            "--body",
            "--candidate",
        },
        ("crew", "observe"): {"--run"},
        ("crew", "pick"): {
            "--project",
            "--role",
            "--spec-level",
            "--goal",
            "--done-when",
            "--replay",
            "--outcomes",
            "--since",
            "--all-projects",
            "--checkout-path",
        },
        ("crew", "placement"): {"--ensure", "--session", "--project"},
        ("crew", "promotions"): {"--window", "--pretty"},
        ("crew", "queue"): set(),
        ("crew", "record-merge"): {"--run", "--merge", "--reason"},
        ("crew", "recover"): set(),
        ("crew", "release"): {"--run", "--reason"},
        ("crew", "repair"): {
            "--run",
            "--status",
            "--review",
            "--record",
            "--set",
            "--reason",
        },
        ("crew", "resume"): {
            "--run",
            "--advice",
            "--ready",
            "--project",
            "--backend",
            "--model",
            "--reopen",
            "--write-path",
        },
        ("crew", "review"): {
            "--project",
            "--plan",
            "--rubric",
            "--session",
            "--local",
            "--answer",
            "--acted",
            "--declined",
        },
        ("crew", "shadow"): set(),
        ("crew", "stop"): set(),
        ("crew", "supersede-review"): {"--project", "--run", "--reason"},
        ("crew", "suite"): set(),
        ("crew", "tell"): {"--run"},
        ("crew", "verify-gate"): {"--project", "--run", "--checkout-path"},
        ("crew", "view"): {
            "--project",
            "--since",
            "--until",
            "--fields",
            "--pretty",
        },
        ("crew", "watch"): {"--project", "--stall-window", "--stop"},
        ("crew", "widen"): {"--run", "--write-path"},
        ("flight",): {"--project"},
        ("audit-doc",): set(),
    }
    named = {
        tuple(match.split())
        for match in re.findall(
            r"\breckon ((?:crew (?:member )?[a-z-]+)|flight|audit-doc|sync)\b",
            ship,
        )
    }
    assert named == set(expected)
    for path, required_flags in expected.items():
        command = _command_at(path)
        registered_flags = {
            option
            for parameter in command.params
            for option in getattr(parameter, "opts", ())
        }
        assert required_flags <= registered_flags, " ".join(path)
        for flag in required_flags:
            assert flag in ship


def test_complete_command_registers_reasoned_suite_delta_waiver() -> None:
    command = _command_at(("crew", "complete"))
    options = {
        option
        for parameter in command.params
        for option in getattr(parameter, "opts", ())
    }

    assert "--waive-suite-delta" in options


def test_every_leakage_exemption_still_earns_itself() -> None:
    """A carve-out that covers nothing is a hole, not an exemption.

    The exempt set is a hand-maintained list of paths, so it fails silently in
    both directions: rename an exempt file and the guard quietly starts scanning
    a file nobody decided to scan, while a file that has stopped naming any
    identifier keeps a standing licence to name one. Neither shows up as a
    failure anywhere, because the leak test above passes either way -- so assert
    the boundary itself rather than trusting that someone will notice it move.
    """
    for relative in sorted(LEAKAGE_EXEMPT):
        path = ROOT / relative
        assert path.is_file(), (
            f"{relative} is exempt from the leak scan and does not exist"
        )
        earned = any(
            ROUTING_IDENTIFIERS.search(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        )
        assert earned, (
            f"{relative} names no routing identifier any more, so its exemption "
            "only widens what may leak — drop the entry"
        )


def test_ship_skill_states_one_monitor_per_session() -> None:
    """A session arms and attaches exactly one monitor (follower).

    The rule is asserted verbatim so a later rewrite cannot silently drop it: one
    follower per session, a second on the same session is a defect rather than
    redundancy, and the remedy for wanting more coverage is to name the extra
    sessions on the one follower, never to arm a second follower.
    """
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())

    assert "Exactly one monitor per session" in ship
    assert "A session arms and attaches exactly ONE monitor" in ship
    assert "one per session" in ship
    assert "A second follower on the same session is a defect, not redundancy" in ship
    assert "To watch more than your own runs" in ship
    assert "name them on the one follower with" in ship
    assert "Never arm a second follower" in ship

    # The stream mechanics and the flag variants travel beside the rule, so the
    # reader who armed can still reach them from the pointer the skill leaves.
    orchestration = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )
    assert "## 15. Monitor and follower stream mechanics" in orchestration
    # The counter carries four buckets — a declared external wait has its own,
    # so the reference partitions on four rather than three.
    assert "buckets partition the fleet, not three" in orchestration
    assert "unpromoted" in orchestration and "queued" in orchestration
    assert "no `--session` at all for the whole" in orchestration


def test_ship_dispatch_section_names_the_session_attach() -> None:
    """Dispatch arms a producer; the dispatch section must not let that read as a
    wake-up.

    The seat is project-global and wake delivery is session-local, so a caller
    that reads "a watcher is live" and stops there hears nothing about its own
    fleet. The prohibition on arming a second watch travels in the payload, so
    the affordance replacing it has to travel beside it.
    """
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    attach_line = _watch_attach_line("<project>")

    assert "attach_line" in ship, "the payload field the caller must arm is unnamed"
    assert "That producer is not your wake-up." in ship
    assert "crew follow" in attach_line and "crew follow" in ship
    # A follower never exits on a landing, so wake-on-exit backgrounding is silence.
    assert "produces lines, not an exit" in ship
    # The field that answers "will I be told", as opposed to "does a seat exist".
    assert "session_attached" in ship
    # How to arm a follower is harness-local, and the arming step is where this
    # goes wrong, so the section that arms it has to send the reader there --
    # a pointer in a cross-reference list at the end of the file is not a
    # trigger at the moment of arming.
    watch_section = ship.split("One producer for the project, one follower", 1)[1]
    watch_section = watch_section.split("Concurrency", 1)[0]
    assert "references/orchestrator-harness/" in watch_section
    # And it must not send the reader back to polling a file instead.
    for polling in ("read its output file", "read the output file"):
        assert polling not in ship, f"the skill still recommends polling: {polling}"


# Session-host delivery is stated before the fallback's arming guidance, because
# a coordinator that reads the re-arm rule first arms a `Monitor` over a follower
# the session host already holds and double-delivery follows. The section is
# authored as blank-line-separated paragraphs, so the ordering is asserted over
# them: the paragraph saying dispatch arms the follower (and nothing re-arms it)
# must precede every paragraph carrying re-arm or lifetime guidance, and each of
# those must name the `Monitor` fallback it belongs to. "nothing re-"+arm/lifetime
# cannot match, so the host paragraph's own "nothing re-arms it" is not read as
# fallback guidance.
_FALLBACK_GUIDANCE = re.compile(r"--lifetime|(?<!nothing )re-?arm")


def _producer_follower_paragraphs() -> list[str]:
    raw = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    section = raw.split("One producer for the project, one follower", 1)[1]
    section = section.split("Concurrency", 1)[0]
    return [
        normalized(paragraph)
        for paragraph in section.split("\n\n")
        if paragraph.strip()
    ]


def test_the_session_host_paragraph_precedes_the_fallback_rearm_guidance() -> None:
    paragraphs = _producer_follower_paragraphs()

    host = next(
        (
            index
            for index, text in enumerate(paragraphs)
            if "dispatch arms the follower" in text and "nothing re-arms it" in text
        ),
        None,
    )
    assert host is not None, "the session-host delivery paragraph is missing"

    guidance = [
        index
        for index, text in enumerate(paragraphs)
        if _FALLBACK_GUIDANCE.search(text)
    ]
    assert guidance, "the fallback's re-arm and lifetime guidance is missing"
    for index in guidance:
        assert index > host, (
            "re-arm or lifetime guidance appears at or before the session-host "
            "paragraph; session-host delivery must be stated first"
        )
        assert "Monitor" in paragraphs[index], (
            "a paragraph carrying re-arm or lifetime guidance does not name the "
            "Monitor fallback path it belongs to"
        )


def test_every_registered_crew_verb_is_documented_or_exempt() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    for path in _registered_leaf_paths(main):
        if path[0] != "crew":
            continue
        phrase = "reckon " + " ".join(path)
        if path in CREW_VERBS_OUTSIDE_ORCHESTRATION:
            assert phrase not in ship, f"{phrase} is documented; drop its exemption"
            continue
        assert phrase in ship, f"{phrase} is registered and the skill never names it"


def test_closure_ledger_carries_all_drain_counts() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    for text in (ship, reference):
        assert (
            "foldable-remaining: 0 unreconciled-runs: 0 executable-remaining: 0" in text
        )
        assert "`handed-off`" in text
        assert "`still-working`" in text

    # The remainder is part of the termination condition, not only of the
    # ledger line: the fence that holds a session open names it beside the
    # other two figures, so a revert of the fence alone still reddens.
    assert (
        "does not end while `foldable-remaining`, `unreconciled-runs` or "
        "`executable-remaining` is nonzero" in ship
    )


def _expression_descendants(statement: ast.stmt):
    """Expression nodes of a statement, stopping at any nested statement.

    A statement's own expression content is what belongs to its block; the
    expression content of a nested ``if`` or ``try`` body belongs to that inner
    block, which is walked separately.
    """
    stack: list[ast.AST] = [statement]
    while stack:
        node = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                continue
            yield child
            stack.append(child)


def _statement_blocks(tree: ast.Module) -> list[list[ast.stmt]]:
    """Every statement block in the module, from the top down to the innermost."""
    blocks: list[list[ast.stmt]] = []

    def descend(block: list[ast.stmt]) -> None:
        blocks.append(block)
        for statement in block:
            for nested in _nested_blocks(statement):
                descend(nested)

    descend(tree.body)
    return blocks


def _nested_blocks(statement: ast.stmt):
    """The statement blocks a compound statement carries directly."""
    for _, value in ast.iter_fields(statement):
        if (
            isinstance(value, list)
            and value
            and all(isinstance(item, ast.stmt) for item in value)
        ):
            yield value
        elif isinstance(value, list) and any(
            isinstance(item, ast.ExceptHandler) for item in value
        ):
            for item in value:
                if isinstance(item, ast.ExceptHandler):
                    yield item.body


def _emitted_error_keys(statement: ast.stmt) -> list[str]:
    """The ``"error"`` keys a statement's own expression content emits."""
    keys: list[str] = []
    for node in _expression_descendants(statement):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if (
                isinstance(key, ast.Constant)
                and key.value == "error"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                keys.append(value.value)
    return keys


def _exit_code_after(block: list[ast.stmt], start: int) -> int | None:
    """The first exit code raised in ``block`` at or after index ``start``."""
    for statement in block[start:]:
        for node in _expression_descendants(statement):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "Exit"
            ):
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, int):
                        return arg.value
    return None


def _dispatch_exit_branches(source: str) -> dict[str, set[int]]:
    """Map each emitted dispatch error key to its own branch's exit code.

    An error key belongs to the innermost statement block that emits it, and its
    code is the first ``Exit`` raised in that same block after the key -- not any
    code raised elsewhere in the enclosing handler. A handler emitting two keys
    from two branches therefore keeps each key bound to its own code, so swapping
    the two codes is caught where binding the whole handler would not be. A key
    with no ``Exit`` in its own block maps to the empty set and fails the check.
    """

    branches: dict[str, set[int]] = {}
    for block in _statement_blocks(ast.parse(source)):
        for index, statement in enumerate(block):
            for key in _emitted_error_keys(statement):
                code = _exit_code_after(block, index)
                codes = branches.setdefault(key, set())
                if code is not None:
                    codes.add(code)
    return branches


def _assert_exit_table_matches(
    documented: dict[str, int], branches: dict[str, set[int]]
) -> None:
    """Assert each documented error key is emitted with its documented exit."""
    for error, code in documented.items():
        if error in {"success", "request-error"}:
            continue
        assert error in branches, (
            f"{error} is documented in the skill and no CLI branch emits it"
        )
        assert branches[error], f"{error} is emitted with no Exit in its own branch"
        assert code in branches[error], (
            f"{error} is documented as exit {code} and its branch raises "
            f"{sorted(branches[error])}"
        )


def test_ship_dispatch_exit_table_matches_cli_branches() -> None:
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    documented = {
        name: int(code)
        for name, code in re.findall(r"\| `([a-z-]+)` \| ([0-9]) \|", ship)
    }
    assert documented == {
        "success": 0,
        "request-error": 1,
        "not-dispatchable": 2,
        "budget-hold": 3,
        "plan-unavailable": 4,
        "competence-refusal": 5,
        "unreconciled-runs": 6,
        "scope-conflict": 7,
        "watcher-required": 8,
        "member-in-flight": 9,
    }
    source = (ROOT / "reckon" / "crew_dispatch_commands.py").read_text()
    assert "0 succeeded, 1 the configuration or request is wrong" in source
    branches = _dispatch_exit_branches(source)
    _assert_exit_table_matches(documented, branches)


def test_dispatch_exit_pairing_binds_each_key_to_its_own_branch() -> None:
    """Two keys emitted from one handler stay bound to their own exit code.

    The pairing must read the code raised in the emitting key's own block, not
    every code the enclosing handler raises: binding the handler would let a
    swap of the two branches' codes pass against the documented table.
    """
    source = (
        "def dispatch():\n"
        "    try:\n"
        "        run()\n"
        "    except CrewError as exc:\n"
        "        if not ready:\n"
        "            _emit({'ok': False, 'error': 'alpha'}, pretty)\n"
        "            raise click.exceptions.Exit(4) from exc\n"
        "        _emit({'ok': False, 'error': 'beta'}, pretty)\n"
        "        raise click.exceptions.Exit(5) from exc\n"
    )
    branches = _dispatch_exit_branches(source)
    assert branches == {"alpha": {4}, "beta": {5}}, (
        "each key must map to exactly its own branch's code"
    )

    swapped = source.replace("Exit(4)", "Exit(9)").replace("Exit(5)", "Exit(4)")
    swapped = swapped.replace("Exit(9)", "Exit(5)")
    swapped_branches = _dispatch_exit_branches(swapped)
    documented = {"alpha": 4, "beta": 5}
    with pytest.raises(AssertionError):
        _assert_exit_table_matches(documented, swapped_branches)

    # A key with no Exit in its own block maps to the empty set, so it fails
    # the documented-table check naming the key rather than passing silently.
    unpaired = _dispatch_exit_branches(
        "def dispatch():\n"
        "    try:\n"
        "        run()\n"
        "    except CrewError as exc:\n"
        "        _emit({'ok': False, 'error': 'gamma'}, pretty)\n"
    )
    assert unpaired == {"gamma": set()}


def test_ship_documents_dispatch_prerequisites_and_refusal_remedies() -> None:
    ship = normalized(
        (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    ).lower()
    crew_sources = [
        ROOT / "reckon" / "crew.py",
        *sorted((ROOT / "reckon" / "crew").glob("*.py")),
    ]
    crew_source = "\n".join(path.read_text() for path in crew_sources)
    reference = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "sprint-orchestration.md"
        ).read_text()
    )

    assert "worktree_fleet.py" in ship
    # The prerequisite this used to pin never existed: no command installed a
    # per-repository copy of the script, so the documented remedy could not
    # work and the refusal it named was unreachable by any repair. Pin the
    # arrangement that replaced it instead.
    assert "needs nothing installed in the dispatched repository" in ship
    assert "def _fleet_script" in crew_source
    assert "reckon sync" not in ship
    # A refusal the caller cannot read is indistinguishable from silence.
    assert "answers with a json document on stdout" in ship
    assert (
        '"error": "dispatch-refused"'
        in (ROOT / "reckon" / "crew_dispatch_commands.py").read_text()
    )
    assert "commit the plan before dispatching" in ship
    assert "before creating a worktree" in ship
    assert "`--no-watch`" in ship
    assert "promoted ledger record" in ship
    assert "a goal containing `;` is not one deliverable" in ship
    assert "a node needs no `--write-path` for source or test files" in ship
    assert '" then ", ";"' in crew_source
    assert "the node's done-when names a test file" in crew_source
    assert "commit the plan before dispatching" in crew_source
    assert "<config-home>/crew/runs/<run-id>/manifest.md" in reference
    assert "<scratchpad>/<node-id>-manifest.md" not in reference


def test_ship_run_lifecycle_guidance_matches_launch_ownership() -> None:
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    protocol = normalized(
        (
            ROOT / "skills" / "reckon-build" / "references" / "worker-protocol.md"
        ).read_text()
    )
    assert "non-terminal live pointer" in ship
    assert "in-flight run" in ship
    assert "An in-harness run has no spawned process" in ship
    assert "through the attached harness task/session" in protocol
    assert "Until the classifier reads manifests" not in ship
    assert "The live classifier reads the manifest's recorded status" in ship


def test_the_skill_names_the_right_carrier_for_each_kind_of_work() -> None:
    """A coordinator meeting exit 4 must read it as the design, not an obstacle.

    A session with audit findings to hand a worker asked whether a `--brief` flag
    should exist. The architecture's answer is split: work that changes a plan's
    product still reads the plan's section from the worker's own worktree at the
    base revision, while a probe, a measurement, a review or an investigation may
    instead carry a stored brief through `reckon crew dispatch --brief`. The
    skill has to name the right carrier for each, or a coordinator reads the
    exit-4 refusal as friction in front of work that never needed a plan.
    """
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())

    assert "The plan is the passing surface" in ship
    assert "record, commit, dispatch, in that order" in ship
    # Product work carries its plan; the brief is the carrier for work that
    # changes no plan's product.
    assert "changes a plan's product carries its plan" in ship
    assert "may instead carry a **brief**" in ship
    assert "reckon crew dispatch --brief <file>" in ship
    assert "same eight node properties" in ship
    # Large inputs already have an answer that is not a copy.
    assert "travel by reference" in ship


def test_the_obligations_view_is_the_coordinator_inbox() -> None:
    """§4d and §5 make the obligations view the inbox, and the harness reference
    names how the hook enforces it.

    The inbox is a derived view, so the skill points at what reckon computes
    rather than at remembered state; the enforcement is the harness hook, so the
    reference must name both of its modes and the command that installs them, or
    a coordinator cannot arm the thing the fence leans on.
    """
    ship = (ROOT / "skills" / "reckon-build" / "SKILL.md").read_text()
    closure = ship.split("### 4d.", 1)[1].split("### 4e.", 1)[0]
    verify = ship.split("### 5. Verify every worker", 1)[1].split("### 5b.", 1)[0]

    for section in (closure, verify):
        assert "obligations view" in section
        assert "reckon crew ack" in section

    # The closure fence names the inbox sentence the mutation deletes, and the
    # hook that refuses the Stop while an item is unacknowledged.
    assert "The obligations view is the inbox" in closure
    assert "refuses a Stop" in closure

    reference = (
        ROOT
        / "skills"
        / "reckon-build"
        / "references"
        / "orchestrator-harness"
        / "claude-code.md"
    ).read_text()
    assert "reckon/hooks/coordinator_obligations.py" in reference
    assert "--hook prompt" in reference
    assert "--hook stop" in reference
    for event in ("UserPromptSubmit", "SessionStart", "Stop"):
        assert event in reference, event
    assert "reckon hooks install --scope user" in reference
    assert "install_hook_settings()" in reference
    assert "install_hook_settings(write=True)" in reference


# The landing beat is three edit_plan ops, not a hand edit. A skill that
# describes the beat in prose but names no op sends a coordinator to a text-mode
# edit or a direct file write — the hand edit these ops exist to replace.
LANDING_BEAT_OPS = ("append_evidence", "set", "append")

# Each op's signature as _OP_VOCAB declares it: "{op:'name', field, field, ...}".
# A generic op carries a grammar with bracketed optional groups — `append` with
# `[section][, key]`; the required keys are read up to the first `[`, so the
# optional tail is not pinned as required and a generic op is checked on the
# fields every landing call passes.
_OP_SIGNATURE = re.compile(r"\{op:'(?P<op>[a-z_]+)'(?P<fields>[^}]*)\}")


def _required_fields(op: str) -> tuple[str, ...]:
    """The op's required keys, read from the vocabulary it is dispatched under.

    Fields are named by their leading identifier, so `path:'<dotted>'` reads as
    `path` and the initialiser beside it is not mistaken for part of the name.
    """
    entry = _OP_VOCAB[op]
    match = _OP_SIGNATURE.search(entry)
    assert match is not None, f"_OP_VOCAB entry for {op} names no field signature"
    assert match.group("op") == op, entry
    required = match.group("fields").split("[", 1)[0]
    return tuple(
        re.match(r"[a-z_]+", field.strip()).group(0)
        for field in required.split(",")
        if field.strip()
    )


def test_both_skills_name_the_landing_beat_ops_with_their_fields() -> None:
    """Both skills name every landing-beat op and the fields the code requires.

    The fields are read from _OP_VOCAB, so the check tracks the implementation
    rather than a copy of it: a landing call that omits a required key — the
    declaration's `path` or `value`, the comment's `target` or `item` — is
    returned op_error, and this fails before that reaches a reader.
    """
    ship = normalized((ROOT / "skills" / "reckon-build" / "SKILL.md").read_text())
    edit = normalized((ROOT / "skills" / "reckon-edit" / "SKILL.md").read_text())

    for op in LANDING_BEAT_OPS:
        fields = _required_fields(op)

        signature = "{op:'" + op + "', " + ", ".join(fields) + "}"
        assert signature in ship, (
            f"reckon-build does not show {op}'s fields: {signature}"
        )

        keys = ", ".join(f"`{field}`" for field in fields)
        assert f"| `{op}` | {keys} |" in edit, (
            f"reckon-edit op reference does not list {op} with its required fields"
        )


# Each skill prints one copyable example per op between this marker's fence.
_LANDING_BEAT_EXAMPLES = re.compile(
    r"<!-- landing-beat-examples -->\s*```json\s*(?P<body>.*?)\s*```", re.DOTALL
)


def _documented_examples(skill_text: str) -> list[dict]:
    match = _LANDING_BEAT_EXAMPLES.search(skill_text)
    assert match is not None, "skill documents no landing-beat example block"
    return json.loads(match.group("body"))


def _synthesized_checkout(checkout: Path) -> None:
    """A minimal plan whose slug, sections and docs dir the examples address.

    Synthesised under the caller's temporary directory, never a real docs tree,
    so applying the documented examples touches nothing outside the fixture.
    """
    path = checkout / "docs" / "plans" / "my-plan.html"
    path.parent.mkdir(parents=True)
    authored = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="docs-project" content="my-project">'
        '<meta name="reckon-type" content="plan">'
        '<title>Example plan</title></head><body><main class="plan-doc">'
        '<h2 id="s1">First section</h2><p>First body.</p>'
        '<h2 id="s2">Second section</h2><p>Second body.</p>'
        "</main></body></html>"
    )
    declarations = {"s1": "done", "s2": "implementable"}
    state = {
        "project": "my-project",
        "type": "plan",
        "slug": "my-plan",
        "title": "Example plan",
        "status": "active",
        "modified": "2026-09-30",
        "version": 0,
        "section_declarations": dict(declarations),
        "sections": [
            {
                "id": section_id,
                "effort_hours": 1.0,
                "capability": {
                    "version": "1.0",
                    "class": "general",
                    "requirements": {
                        "reasoning": "standard",
                        "verification": "strict",
                        "risk": "low",
                    },
                },
                "attempts": 0,
                "status": status,
                "links": [],
            }
            for section_id, status in declarations.items()
        ],
    }
    path.write_text(_plan_html.write_state(authored, state), encoding="utf-8")


def _apply_example(
    checkout: Path,
    example: dict,
    *,
    slug: str = "my-plan",
    doc_type: str | None = "plan",
) -> dict:
    """Apply one documented op to a resource of a synthesized checkout.

    The single extract-and-apply path: the landing-beat examples and the widened
    op sweeps all reach the store through this call, so a documented op is
    applied the same way wherever it is read from. The plan fixture's version is
    read from disk; any other resource starts at version 0.
    """
    if slug == "my-plan":
        plan_path = checkout / "docs" / "plans" / "my-plan.html"
        expected_version = _plan_html.read_state(plan_path.read_text(encoding="utf-8"))[
            "version"
        ]
    else:
        expected_version = 0
    return mcp_module._edit_plan_tool(
        "my-project",
        slug,
        expected_version=expected_version,
        checkout_path=str(checkout),
        doc_type=doc_type,
        mode="state",
        ops=[example],
    )


def test_each_skills_documented_examples_apply(tmp_path: Path) -> None:
    """The documented landing examples apply and tick without rewriting the body.

    An example a reader copies and submits has to work, so this takes each
    skill's op objects verbatim, applies each to a plan synthesised under the
    temporary directory, and requires ok. The beat must then tick the section
    rather than collapse it: the authored prose stays, the declaration reads
    done, the closing comment is on the section, and the plan's review
    fingerprint is unchanged.
    """
    for name in ("reckon-build", "reckon-edit"):
        text = (ROOT / "skills" / name / "SKILL.md").read_text()
        examples = _documented_examples(text)
        assert {example["op"] for example in examples} == set(LANDING_BEAT_OPS)

        checkout = tmp_path / name
        _synthesized_checkout(checkout)
        plan_path = checkout / "docs" / "plans" / "my-plan.html"
        before = plan_path.read_text(encoding="utf-8")
        before_fingerprint = plan_fingerprint(before)

        for example in examples:
            result = _apply_example(checkout, example)
            assert result["ok"] is True, f"{name}: {example['op']} -> {result}"

        after = plan_path.read_text(encoding="utf-8")
        assert "Second body." in after, f"{name}: the landing beat rewrote the body"
        state = _plan_html.read_state(after)
        assert state["section_declarations"]["s2"] == "done", name
        closing = [
            comment
            for section_comments in (state.get("comments") or {}).values()
            for comment in section_comments
            if comment.get("id") == "c-close-s2"
        ]
        assert closing, f"{name}: the landing beat wrote no c-close-s2 comment"
        assert plan_fingerprint(after) == before_fingerprint, name


def test_each_skills_documented_landing_links_a_record_section(tmp_path: Path) -> None:
    """The closing comment's link resolves to a section of the landing record.

    Applying an example is not enough: a link that names no file, or a file
    without the anchored section, still applies and leaves a reader a dead
    link. So this follows the c-close comment's evidence href from the project
    root to a file under the synthesised docs tree and requires the fragment's
    id there.
    """
    for name in ("reckon-build", "reckon-edit"):
        text = (ROOT / "skills" / name / "SKILL.md").read_text()
        checkout = tmp_path / name
        _synthesized_checkout(checkout)
        for example in _documented_examples(text):
            assert _apply_example(checkout, example)["ok"] is True

        plan_text = (checkout / "docs" / "plans" / "my-plan.html").read_text()
        comment = re.search(
            r'data-id="c-close-s2".*?<a href="([^"]+)"', plan_text, re.DOTALL
        )
        assert comment is not None, f"{name}: the c-close comment carries no link"
        href = comment.group(1)
        path, _, fragment = href.partition("#")
        assert path.startswith("/my-project/") and fragment, f"{name}: {href}"
        record = checkout / "docs" / path.removeprefix("/my-project/")
        assert record.is_file(), f"{name}: {href} names no file"
        assert f'id="{fragment}"' in record.read_text(), (
            f"{name}: {href} names no section of {record.name}"
        )


# Every op object a skill or AGENTS.md shows in a code span or fenced block is
# one a reader copies and submits, and every path the op-reference `set` row
# lists is offered as settable. A documented op the store refuses as an
# unsupported path — a computed field it refuses outright, or a terminal plan
# `status` it refuses in favour of `close` — sends that reader to a text-mode
# edit or a direct file write, the hand edit these ops exist to replace. So
# each is applied to a synthesized resource and the refusal, if any, must not
# be for its path.
_REFUSAL_FOR_PATH = re.compile(
    r"unsupported (?:plan|index) (?:set path|append target)"
    r"|is (?:computed|counted) from"
    r"|is not authorable"
    r"|terminal status is set with the 'close' op"
)


def _refusal_is_for_path(result: dict) -> bool:
    """True when the store refused an op for its path, not for its target.

    A refusal naming an unsupported path, or a field the store computes rather
    than accepts, is the defect this sweep exists to catch. A refusal for a
    missing target is not: the synthesized fixture carries no followup, sprint
    review or gate the example happens to address.
    """
    return bool(_REFUSAL_FOR_PATH.search(result.get("detail") or ""))


_FENCED_BLOCK = re.compile(r"```[^\n]*\s*\n(?P<body>.*?)\n?```", re.DOTALL)
_CODE_SPAN = re.compile(r"`(?P<body>[^`\n]+)`")
_DOC_TYPE_IN_BODY = re.compile(r'doc_type\s*=\s*"(?P<value>[a-z_]+)"')
_SLUG_IN_BODY = re.compile(r'slug\s*=\s*"(?P<value>[^"]+)"')


def _documented_op_corpus() -> list[Path]:
    """The files the op-object sweep reads: the skills tree and AGENTS.md."""
    corpus = list((ROOT / "skills").rglob("*.md"))
    corpus.append(ROOT / "AGENTS.md")
    return sorted(corpus)


def _code_bodies(text: str) -> list[str]:
    """The fenced-block and inline-code-span bodies a document shows.

    Only code is swept: an op object written in prose is a description, and the
    one a reader pastes from is the one in a block or span.
    """
    return [match.group("body") for match in _FENCED_BLOCK.finditer(text)] + [
        match.group("body") for match in _CODE_SPAN.finditer(text)
    ]


def _json_op_objects(body: str) -> list[dict]:
    """Every balanced ``{...}`` in the body that parses as JSON and names an op.

    Both a ```json block of bare op objects and a ```python block wrapping them
    in an ``edit_plan(ops=[...])`` call yield the same dicts, because each op is
    scanned as a balanced brace group rather than by parsing the whole body.
    """
    found: list[dict] = []
    for opening in (match.start() for match in re.finditer(r"\{", body)):
        depth = 0
        for index in range(opening, len(body)):
            char = body[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    chunk = body[opening : index + 1]
                    try:
                        candidate = json.loads(chunk)
                    except ValueError:
                        break
                    if isinstance(candidate, dict) and isinstance(
                        candidate.get("op"), str
                    ):
                        found.append(candidate)
                    break
    return found


def _documented_op_objects() -> list[tuple[Path, dict, str | None, str | None]]:
    """Each (file, op object, enclosing doc_type, enclosing slug) a doc shows.

    The doc_type and slug come from the ``edit_plan(...)`` call whose body the
    op sits in, so an example written against a sprint or a review resource is
    applied to that resource rather than to a plan. An op in a bare ```json
    block or an inline span carries no call and defaults to the plan.
    """
    pairs: list[tuple[Path, dict, str | None, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for path in _documented_op_corpus():
        for body in _code_bodies(path.read_text(encoding="utf-8")):
            doc_match = _DOC_TYPE_IN_BODY.search(body)
            slug_match = _SLUG_IN_BODY.search(body)
            doc_type = doc_match.group("value") if doc_match else None
            slug = slug_match.group("value") if slug_match else None
            for obj in _json_op_objects(body):
                key = (path.name, json.dumps(obj, sort_keys=True))
                if key in seen:
                    continue
                seen.add(key)
                pairs.append((path, obj, doc_type, slug))
    return pairs


_SECTION_CAPABILITY = {
    "version": "1.0",
    "class": "general",
    "requirements": {
        "reasoning": "standard",
        "verification": "strict",
        "risk": "low",
    },
}

# One value per set-row path, so the path itself — never a refused value — is
# what the sweep tests. A path absent here takes a plain string.
_SET_ROW_VALUES: dict[str, object] = {
    "status": "active",
    "roi": "mid",
    "effort": "M",
    "effort_hours": 4.0,
    "milestone": "M1",
    "sprint": "S5",
    "capability": _SECTION_CAPABILITY,
    "owner": "Simon McIntosh",
    "summary": "One-line synopsis.",
    "title": "A title",
    "type": "plan",
    "archived": False,
    "read": False,
    "depends_on": [],
    "blocks": [],
    "informs": [],
    "prompt": "/reckon-build my-plan",
    "theme": "Foundation hardening",
    "description": "Schema and tooling.",
    "active_sprint_id": "S5",
}

_PLACEHOLDERS = {"<id>": "S5", "<sid>": "S5", "<field>": "theme", "<key>": "base-model"}


def _set_row_value(path: str) -> object:
    """The value the sweep writes to a documented path."""
    return _SET_ROW_VALUES.get(path.rsplit(".", 1)[-1], "sweep")


def _set_row_paths(edit_text: str) -> dict[str, list[str]]:
    """The paths the op-reference `set` row lists, split into plan and index."""
    match = re.search(
        r"^\|\s*`set`\s*\|[^|]*\|(?P<notes>[^|]*)\|", edit_text, re.MULTILINE
    )
    assert match is not None, "reckon-edit op reference carries no `set` row"
    notes = match.group("notes")
    plan_part = notes.partition("Plan:")[2].partition("Index:")[0]
    index_part = notes.partition("Index:")[2]

    def paths(chunk: str) -> list[str]:
        return list(re.findall(r"`([^`]+)`", chunk))

    return {"plan": paths(plan_part), "index": paths(index_part)}


def _resolve_placeholders(path: str) -> str:
    for placeholder, value in _PLACEHOLDERS.items():
        path = path.replace(placeholder, value)
    return path


def _write_index(state_root: Path, project: str, sprints: list[dict]) -> None:
    """A project index envelope at the state root the store reads it from."""
    project_state = state_root / project
    project_state.mkdir(parents=True, exist_ok=True)
    envelope = {
        "project": project,
        "doc": "index",
        "data": {"_version": 0, "sprints": sprints, "milestones": []},
    }
    (project_state / "index.json").write_text(json.dumps(envelope), encoding="utf-8")


def _candidate_resources(
    doc_type: str | None, slug: str | None
) -> list[tuple[str] | tuple[str, str | None, str]]:
    """The resources an op may legitimately address, most specific first."""
    candidates: list[tuple] = []
    if doc_type:
        candidates.append((doc_type, slug or "S5"))
    candidates.append(("plan", "my-plan"))
    return candidates


def test_every_documented_op_object_is_supported_by_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each op object a skill or AGENTS.md shows applies to some resource.

    A documented op the store refuses as an unsupported path, or as a computed
    field it will not accept, is one a reader cannot run — so the sweep applies
    each to the resource its example addresses and to the plan, and passes when
    a single application is refused for any other reason.

    A floor keeps the sweep from passing vacuously: an empty corpus applies
    nothing and reports green, so at least one op object must come from under
    ``skills/`` and the run fails naming the empty source when none does.
    """
    monkeypatch.setenv("RECKON_STATE_ROOT", str(tmp_path / "state"))
    _write_index(tmp_path / "state", "my-project", [{"id": "S5", "theme": "x"}])

    objects = _documented_op_objects()
    skills_root = ROOT / "skills"
    assert any(path.is_relative_to(skills_root) for path, *_rest in objects), (
        "the op-object sweep extracted no op object from under "
        f"{skills_root}, so it would pass vacuously; the extractor or the "
        "skills corpus is empty"
    )

    for ordinal, (path, op, doc_type, slug) in enumerate(objects):
        checkout = tmp_path / f"op-{ordinal}"
        _synthesized_checkout(checkout)
        refusals: list[dict] = []
        for candidate_type, candidate_slug in _candidate_resources(doc_type, slug):
            result = _apply_example(
                checkout, op, slug=candidate_slug, doc_type=candidate_type
            )
            if not _refusal_is_for_path(result):
                break
            refusals.append(result)
        else:
            pytest.fail(
                f"{path} shows {op!r}, which the store refuses for its path: "
                f"{[refusal.get('detail') for refusal in refusals]}",
                pytrace=False,
            )


def test_the_op_reference_set_row_documents_supported_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path the op-reference `set` row lists is one the store accepts.

    The row is the reader's map of what is settable, so a path on it the store
    refuses — an unsupported path, or a field it computes and discards — is a
    documented write that cannot land. Plan paths are tried on a plan and index
    paths on the project index, matching the row's own split.
    """
    monkeypatch.setenv("RECKON_STATE_ROOT", str(tmp_path / "state"))
    checkout = tmp_path / "set-row"
    _synthesized_checkout(checkout)
    _write_index(tmp_path / "state", "my-project", [{"id": "S5", "theme": "x"}])

    edit_path = "skills/reckon-edit/SKILL.md"
    rows = _set_row_paths((ROOT / edit_path).read_text(encoding="utf-8"))
    assert rows["plan"], "the op-reference `set` row lists no plan path"
    assert rows["index"], "the op-reference `set` row lists no index path"

    for path in rows["plan"]:
        resolved = _resolve_placeholders(path)
        result = _apply_example(
            checkout,
            {"op": "set", "path": resolved, "value": _set_row_value(path)},
            slug="my-plan",
        )
        assert not _refusal_is_for_path(result), (
            f"{edit_path} op-reference `set` row documents {path!r}, which the "
            f"store refuses: {result.get('detail')}"
        )

    for path in rows["index"]:
        resolved = _resolve_placeholders(path)
        result = _apply_example(
            checkout,
            {"op": "set", "path": resolved, "value": _set_row_value(path)},
            slug="index",
            doc_type=None,
        )
        assert not _refusal_is_for_path(result), (
            f"{edit_path} op-reference `set` row documents {path!r}, which the "
            f"store refuses: {result.get('detail')}"
        )
