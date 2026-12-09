# Coordinator reference

Read this only when hand-composing a delegation `reckon crew dispatch` was not
used. The command surface is the single list under "The crew surface" in
`SKILL.md`; this file names no command list of its own.

## Hard rules

1. **Read the full pending scope before any dispatch**: the sections you are
   about to queue, with their decisions, followups and deferrals.
2. **Full plan by default.** A slug with no section means every implementable
   section, not one.
3. **Whole sprint by default**, including actionable same-project prerequisites.
4. **Whole graph by default**: a handle means its complete transitive dependency
   closure across mounted projects.
5. **Delegate every executable node on every target**, including a one-node
   plan, investigation, test execution, pipelines and repair. Inline is the
   reported exception, never the default for small work.
6. **Verify every worker by reading what it produced, not by trusting its
   gate.** Run the cheap checks first, then read the diff by anomaly.
7. **Scope allocation precedes dispatch.** Isolated worktrees by default; no
   declared path for source or test files; an exclusive path only for what a
   textual merge cannot reconcile, and no two live workers hold one of those.
8. **The dispatch contract is mandatory** when composing by hand: goal,
   measure, role, worktree, manifest path, fences, budgets.
9. **Update the plan at every node landing**, in the same beat.
10. **One cumulative evidence record and a followup are required.** Per-section
    evidence files are the exception, not the default.
11. **Collapse the evergreen when a section ships** — replace the plan text with
    what landed.
12. **No plan-state drift.** Plan and sprint state reflect reality at the end of
    every turn.
13. **The coordinator owns coordination, integration and shared state only.**
    Workers commit in detached worktrees; they do not merge, push the primary
    branch, or mutate shared state.
14. **Cleanup is mandatory and conservative.** Remove a worktree only when it is
    clean and its commit is reachable. Never force.
15. **Do not execute a malformed graph.** Repair invalid, dangling,
    non-executable, contradictory or cyclic wiring first.
16. **Drain followups and live run pointers before closure, and sign both.**
17. **No implementation node before the reuse map exists.**
18. **The follower is the wake-up; a shell is not.** Exactly one per session.

The plan HTML is document and store: `<meta name="plan-*">` scalars plus
`data-reckon` sections. MCP owns reads, the CLI actions. Read a computed fact
from a view, and `summary` before `raw`.

## Pre-flight

1. Resolve the target: plan slug, `plan:<slug>`, sprint id, `sprint:<id>`,
   `<project>:S1`, a handle or `graph:<handle>`.
2. Call `roadmap`; its pending set, prerequisite-first paths and wiring findings
   are the canonical graph. Stop for error-level findings.
3. Read the full plan: sections, decisions, followups, depends-on, deferrals.
4. Run a currency audit: is the plan still true against the code, and has prior
   art already solved this?
5. Classify every section `implementable`, `deferred` or `done`, and persist the
   classification before dispatch.
6. Confirm every decision the first node needs is locked; an open required
   decision gets a decision node ahead of it.

## Workflow

**Scope.** Width comes from independence, not ambition: dependent sections run in
sequence, independent ones in parallel. A node goal names one deliverable and a
measure that can fail.

**Dispatch.** Queue the whole plan first, then read the live view and steer: hold
what should not run yet, reprioritise what the next wave waits on, drop what is no
longer wanted. A queued dispatch is complete, not pending.

**Producer and follower.** The producer turns pointer changes into transitions
for the project; the follower delivers them to this session. Where a session host
runs it holds the follower, and nothing re-arms it. Where none does, arm the
recorded `attach_line` and re-arm when it ends. Exactly one monitor per session.

**Concurrency.** The roster is the whole authority for member identity. Every
dispatch gets a disposable worker; reuse existing members and register none.
Never read the lane document to decide whether to dispatch, or poll it to time a
retry.

**Fences.** Gate: read computed gate state and refuse work behind a closed strict
gate until its measure has evidence; name the gate in the `WHEN` axis. Budget:
check before a wave; a hold is not a failure, stays per-backend, and is never
silent. Closure: work the obligations view to empty before the turn ends.

**Verify.** Manifest mtime against dispatch time; `commits:` against the worktree
head; clean `status --porcelain`; `show --stat` against declared scope; the gate
log existing and agreeing with `tests:`; then the diff by anomaly at a depth of
blast radius × mechanicalness.

**Record** after each node: merge the worker's authored record, tick the section
with the three `edit_plan` ops, and resolve the driving followup when the section
closes. Never set `impl`.

## Records and closure

A completed node is a record, not a container for later work: work found beyond
it folds into a plan section or the next brief.

Continuation closes at three altitudes: classify every `outside_scope` entry,
keep same-plan sections active, and report the sprint altitude. Re-triage open
followups after every landing beat until a complete pass finds nothing foldable;
a fixed pass count is not the end.

A worker does not close its node: it must not resolve its own driving followup,
must not set the plan's terminal status, and must not move its section's
declaration, because only the coordinator observes the other nodes — a worker
knows its node landed, not whether the section closed. The coordinator's
corresponding duty is to resolve the driving followup in the call that ticks the
section, then write the next one-line followup or close the plan. An exempt open
followup records its exemption: `authority-required`, `dissent-reopen` or
`foreign-owner`.

Before marking the work done, confirm from the store: every shipped section is
ticked with its `c-close` comment; the driving followup is resolved; a next
followup is present or the plan is closed; no foldable followup remains; drain
reports no unreconciled run; the version has incremented. A failure here is a
bypassed workflow, not a discrepancy to explain away.

The chain closes visibly: an open followup carrying the next one-line
invocation, or the plan's `close` resolving the open followups. Every stored
followup prompt and handoff is one line: `/reckon-build <slug> [§n]`.

## What a coordinator commits directly

The coordinator's own edits to a shared file are a closed list; every other
change reaches the primary branch as a reviewed worker commit.

| Edit the coordinator commits itself | Condition |
|---|---|
| correcting a recorded sha, heading or path string | |
| the union of a conflict in plan, evidence or sprint HTML | both sides' additions kept |
| the union of a JSON conflict confined to append-only arrays or disjoint keys | the result passing `reckon audit-doc` or a JSON parse before commit |
| correcting a path field inside a manifest | |
| plan and sprint state | |

Product source and tests, including test fixtures, are never edited inline, and
a `.py` conflict is resolved only in a scratch worktree.

Besides those edits it commits the merged branch, a figure the lead is reviewing
(through `reckon-plot`), and its own handoff record.