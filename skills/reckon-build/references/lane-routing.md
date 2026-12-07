# Lane routing — operator reference

A lane is a backend name in flight configuration. The coordinator names it; no
worker component chooses or recommends one. Do not dispatch background work to
an orchestrator lane: the resolved backend's `serves_orchestrators` declaration
identifies it, not its name, and saturating it stops every session rather than
one node.

Declare urgency on a picker-routed dispatch when a real deadline could be missed
while the local lane waits: `--due` as a UTC ISO instant or a duration, and
`--urgency` as the short reason. Give the actual deadline, not an inflated
priority; review exclusions, context fit and worker slots still govern.

## Name the lane, then trust no fallback

Add `--backend <lane>` to a live dispatch; the same option exists on shadow and
resume. A named lane is a requirement: if the merged configuration does not
declare it, dispatch refuses; if it cannot serve the work, dispatch refuses; the
default is never substituted silently. Availability, budget, competence and
execution-fit refusals remain refusals. An explicitly declared fallback is
different, and the run records it: read `requested_backend` beside the resolved
`backend` — a difference is the one-read signal that a handover occurred.

## Re-read the roster before every wave

List members and compare each member's declared `harness` with the lane intended
for it. With `--member`, dispatch follows the declared harness when no backend
is named; if `--backend` and the declaration disagree, dispatch refuses and
names both. A roster declaring an unmetered local lane routes reused members
there, metered work included.

## Selection evidence

Read `crew(project, view="lanes")` before choosing, beside `flight` for resolved
configuration and provenance, `budget` for headroom and resets, and `routing`
for the committed ledgers and durable evidence. A shallow population emits
`state: insufficient_evidence` rather than a figure. Generate an observation
rather than guessing: dispatch the same node to two lanes with `crew shadow`,
which keeps the primary's base and check and never merges.

## Escalate without losing the worktree

1. Route to the cheaper lane first, once the evidence is readable and it passes
   its dispatch gates.
2. When it stops, move the run to a stronger lane with `crew resume --backend
   <stronger-lane> --reason <why> --advice <checkpoint instruction>`, keeping the
   worktree and run identity.
3. Tell the successor to commit the inherited diff as a checkpoint before
   continuing, then compare the requested and resolved lane fields again.

A lane that can report false completion is never a first rung; the live plan
owns the independent measure that establishes that prerequisite.

For specification-level ownership see [effort-routing.md](effort-routing.md).
