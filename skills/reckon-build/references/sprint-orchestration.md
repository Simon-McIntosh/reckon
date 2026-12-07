# Sprint orchestration

Read this only when hand-composing a delegation `reckon crew dispatch` was not
used for; the generated dispatch already carries the binding worker contract.
These bind a single-plan coordinator as they bind a sprint one; only target
resolution and sprint writeback are sprint-specific.

## 1. Target resolution

Resolve the invocation before reading implementation files:

| Invocation | Meaning |
|---|---|
| `/reckon-build S1` | Sprint `S1` in the current project |
| `/reckon-build nova:S1` | Sprint `S1` in project `nova` |
| `/reckon-build sprint:S1` | Explicit sprint |
| `/reckon-build <slug>` or `plan:<slug>` | Plan |

Derive the current project from the repository and `docs-project` metadata.
Read `read_plan(project, view="summary")`; match sprint ids exactly, then read
the sprint as a `type:"sprint"` resource with `view="raw"`. Where the summary
reports `state.source_format="legacy-index"`, that raw sprint is a compatibility
projection and sprint writeback is version-paired through `slug="index"` until
the distributed-state migration activates named resource writes. An identifier
matching both a plan and a sprint requires the explicit prefix.

The orchestrator runs from the canonical primary checkout and owns `index`,
plan followups, evidence links, merges, pushes and sprint closure.

## 2. Execution graph and knowledge inputs

Before dispatch:

1. Call `roadmap(project, sprint=<id>)`. Its pending set, prerequisite-first
   paths, sprint sequence and wiring findings are the canonical plan-level
   graph.
2. Stop graph construction for error-level wiring findings — invalid, dangling,
   non-executable, inactive, contradictory, cyclic, sprint-order or
   dependency-order problems — and repair the plan first.
## 3. Coordinator-only contract and context budget

A node brief never restates plan guidance — the plan is the semantic
authority — and carries only runtime data that cannot live there: worktree,
exclusive scope, manifest path dispatch never assigned, model and effort, and
concurrency peers.

## 4. Worker requirements and runtime routing

A node is dispatched at its resolved spec level (`exact`, `guided`, `open`) and
role (`implement`, `investigate`, `test`, `pipeline`, `review`, `repair`). The
picker chooses the lane: name one only when the work must run there, with the
reason. Do not dispatch background work to an orchestrator lane. Reviews stay
off metered lanes through `review_excluded_backends`.

A stalled run is resumed or redispatched on its own lane; admission, not a lane
change, protects a full lane. Inspect the worktree before redispatching, and
prefer resume while the live pointer and a captured session survive.

## 5. Worktree-first delegation

Each dispatch creates an isolated worktree, writes a live pointer, and starts the
run's supervisor. Concurrent edits to one file from separate worktrees are
allowed: git reconciles them, and the coordinator merges sequentially, resolving
any conflict itself. Provision the worktree at creation — a `.venv` symlink to
the main checkout, a `.env` if the repository has one, and nothing that only a
build produces.

One worker, one worktree. A member that already owns a live pointer is never
dispatched again. Every dispatch gets a disposable worker; reuse the members a
project already has and register none.

## 7. Orchestrator integration

A wave's nodes are integrated one at a time, in the order the DAG permits.
Before merging: resolve the worktree head, compare `git show --stat` against the
declared scope, read the gate log, and read the diff by anomaly. Merge with
`reckon crew merge`, which fast-forwards from objects. Merge conflicts are the
coordinator's to resolve, never a worker's to rebase away.

A dependent node is released only after its upstream has passed review and
landed. Do not merge a node whose gate is unreadable or whose manifest is
stale against dispatch time.

## 8. Plan, evidence and sprint writeback

A worker authors its own landing record. A coordinator integrates it: the
landing is a review of an authored record, not a transcription of a manifest.
Write your landing record to your own fragment path and never to the plan: your
evidence anchor to your scope's fragment under
docs/evidence/fragments/<plan>/<node-id>.html, and exactly one `landing:` line in
your manifest in place of a plan edit. The fragment goes into your final commit;
promotion lands the `landing:` line on your plan section.
Never mutate the shared project index, sprint state, or a plan other than the
one you are landing against. Do not edit the plan-version or plan-modified meta
lines: every worker touching them makes every merge conflict there.

Sprint writeback pairs the version, records the section result and closes the
sprint only when every section is done and every followup is resolved or
exempt. Re-triage `outside_scope` after every landing.

A worker does not close its node: it must not resolve its own driving followup,
must not set the plan's terminal status, and must not move its section's
declaration, because only the coordinator observes the other nodes — a worker
knows its node landed, not whether the section closed.

## 9. Cleanup and recovery

Remove a worktree only when it is clean and committed; a refused removal is a
visible blocker with a recoverable path, never forced. A dead run with work in
its worktree is recovered from the manifest, or via on-disk logs, or by resume —
in that order — before redispatch. Record a pointer remainder with
`reckon crew drain --leave <run-id>=<handed-off|still-working>`.

## 17. Monitor and follower

A producer turns pointer changes into transitions; a follower delivers this
session's. The producer is not the wake-up. Where a session host runs, dispatch
arms the follower and nothing re-arms it. Where none does — a Codex session, a
Claude session without the right plugin, or a `-p` session — arm the recorded
`attach_line` through the host's primitive and re-arm when it ends. Exactly one
monitor per session; name extra runs on it with `--observe-session`. Watch the
pane: each row is a transition, `0w 0q` with no state change means nothing
moves, and a shell is never a wake-up. Never treat a baseline row emitted when a
follower attaches as an event.