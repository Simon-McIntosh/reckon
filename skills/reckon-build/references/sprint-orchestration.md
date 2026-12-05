# Sprint orchestration reference

Read this file only when hand-composing a delegation Reckon did not prepare. The
engine-generated dispatch already carries the binding worker contract. Both
targets delegate every node, so everything here binds a single-plan coordinator
exactly as it binds a sprint one; only target resolution and sprint writeback are
sprint-specific. Where the text says "sprint coordinator", read "coordinator".

`worker-protocol.md` is its companion and is not repeated here: it owns the
eight-property task contract, the four fences, the manifest shape, the recovery
ladder and the escape hatch — everything true of a worker regardless of which
backend runs it. This file owns what the *orchestrator* does around that.

## Contents

1. Target resolution
2. Execution graph and knowledge inputs
3. Coordinator-only contract and context budget
4. Worker requirements and runtime routing
5. Worktree-first delegation
6. Worker dispatch contract
7. Orchestrator integration
8. Plan, evidence, and sprint writeback
9. Cleanup and recovery

## 1. Target resolution

Resolve the invocation before reading implementation files:

| Invocation | Meaning |
|---|---|
| `/reckon-build S1` | Sprint `S1` in the current repository project |
| `/reckon-build nova:S1` | Sprint `S1` in project `nova` |
| `/reckon-build sprint:S1` | Explicit sprint in the current project |
| `/reckon-build plan:solver-hardening` | Explicit plan |
| `/reckon-build solver-hardening` | Plan slug |

Derive the current project from the repository and `docs-project` metadata.
Read `read_plan(project, view="summary")`; match sprint ids exactly. Then read
the selected sprint with
`read_plan(resource={project,type:"sprint",id:sprint_id}, view="raw")`.
If the summary reports `state.source_format="legacy-index"`, that raw sprint is
a compatibility projection: the orchestrator must version-pair sprint
writeback through `slug="index"` until the explicit distributed-state
migration activates named resource writes.
If an unqualified
identifier matches both a plan and a sprint, require the explicit prefix.

The orchestrator runs from the canonical primary checkout. It owns `index`,
plan followups, evidence links, merges, pushes, and sprint closure.

## 2. Execution graph and knowledge inputs

Before dispatch:

1. Call `roadmap(project, sprint=sprint_id)`. Treat its pending set,
   prerequisite-first paths, sprint sequence, and wiring findings as the
   canonical plan-level graph.
2. Stop graph construction for error-level wiring findings. Repair invalid,
   dangling, non-executable, inactive, contradictory, cyclic, sprint-order, or
   membership faults through the owning plan/sprint skill; then rescan.
3. Read the full sprint object and preserve item order as a priority hint after
   the dependency order returned by `roadmap`.
4. Read every member plan with `with_schema=True` and its complete HTML.
5. Expand only hard `depends_on` edges already validated by the analyzer.
   - Shipped/done prerequisites are evidence inputs.
   - Actionable same-project prerequisites become execution nodes.
   - Cross-project, missing, abandoned, or authority-expanding prerequisites
     are blockers unless already satisfied.
   - Research, specifications, and evidence are `informs` inputs, never
     executable prerequisites.
6. Build section-level nodes where plan prose or followups expose independent
   deliverables. Otherwise use one node per plan.
7. Add dependency edges from section sequencing, shared files,
   decisions, and explicit triggers.
8. Topologically sort the enriched section/file graph into a ready queue. A new
   cycle is a blocker; report the exact cycle instead of breaking it
   heuristically.

Read the knowledge envelope for every node:

- standalone research docs whose `plan-informs` includes the plan;
- research items embedded in the plan;
- URLs/files named in the plan's research section;
- prior landed records under the owning typed root, normally
  `docs/evidence/archive/` for execution outcomes;
- evidence artifacts linked from the plan or sprint;
- resolved followup outcomes and locked decisions;
- applicable user, repository, and target-path `AGENTS.md` plus triggered skills.

Research feeds implementation. Prior evidence establishes the baseline and
prevents duplicate or regressive work. If a material decision lacks research,
schedule a research-only node before implementation. After integration, author
or update evidence that links to the source plan and records commits, tests,
environment, artifacts, quantitative results, and negative findings.

## 3. Coordinator-only contract and context budget

A sprint target is strict coordination, not an implementation role.

The coordinator may only:

- resolve and read plan, sprint, research, evidence, repository, and worker
  state needed to scope or review the work;
- build, update, and checkpoint the execution DAG and exclusive file scopes;
- create worktrees and dispatch, wait for, or message workers;
- audit worker manifests, commits, scoped diffs, test evidence, and artifacts;
- integrate or merge verified commits, push the primary branch, and resolve
  mechanical merge conflicts that require no product-code invention;
- write Reckon plan, evidence, followup, and sprint state;
- clean worktrees and report outcomes or blockers.

The coordinator must not inspect implementation details beyond what scoping or
review requires, edit product/source/test files, run tests, run paid domain
pipelines, run any operational pipeline, or repair worker code. Represent
every implementation, investigation, test execution, operational pipeline run,
and corrective repair as a worker node. Delegate every ready node; there is
no slot pool — concurrency comes from the free members a project already has,
so a busy roster means ready work waits for a member rather than moving inline. Cross-cutting work changes the task requirements
and scope; it never makes the sprint coordinator the implementation owner.

On worker failure, add and dispatch a corrective node with the failed
manifest, scoped diff, and missing done-when evidence. Do not reconstruct the
implementation in coordinator context. If no capable worker backend exists,
prefer pausing the node and continuing independent ready work. Inline fallback
is allowed only after reporting all of the following before implementation:

- why no worker backend is capable (member scarcity never qualifies — a busy
  roster means the node waits for a free member);
- why pausing would prevent useful progress;
- the exact node and write scope;
- the estimated context cost and the coordinator context remaining after it;
- the checkpoint from which a fresh coordinator can resume.

Maintain a compact coordinator checkpoint after DAG creation and after every
landing beat: node statuses and edges, scope ownership, worker/worktree ids, commit
SHAs, integration state, plan versions, and next ready nodes. Reserve
coordinator context for integration, state writeback, cleanup, and reporting;
when that reserve is threatened, delegate missing analysis or pause instead of
reading deeper implementation detail.

Workers return a compact manifest:

```text
node: <stable node id>
status: complete | blocked | failed
commits: <sha list>
changed_paths: <explicit list>
tests: <concise command/result summary>
test_logs: <paths on disk>
artifacts: <paths/urls plus headline metrics>
evidence_inputs: <facts needed for Reckon writeback>
blockers: <none or exact unmet condition>
```

Keep large logs and artifacts on disk. Read manifests, `git show --stat`, and
summary diffs first; request only missing evidence from the worker. Never pull
a full log or artifact into coordinator context when a bounded excerpt or
on-disk path is enough.

### Durable delivery — the manifest goes to a file, not only to a message

**A worker's return message is not a reliable channel.** A background worker can
finish its work and then end its turn without delivering a final report: the
runtime signals the agent idle, the orchestrator sees no manifest, and the node
looks failed when it is not. Re-asking often produces another bare idle signal,
and redispatching repeats work that already succeeded.

So do not depend on the message channel. **Every dispatched worker writes its
manifest to the absolute path in the dispatch prompt, then replies with that
path plus a short summary.** Normal `reckon crew dispatch` calls omit
`--manifest`: the engine assigns the durable default below and returns it in the
run contract:

```text
<config-home>/crew/runs/<run-id>/manifest.md
```

Use `--manifest <absolute-durable-path>` only for an intentional override. Do
not place it under `/run/user`, another tmpfs scratchpad, or the worker's own
worktree. The orchestrator reads the file; the reply is a convenience, not the delivery.
This costs the worker one write and removes the failure mode entirely.

Detect and recover in this order, and do not redispatch first:

1. **Worker signals idle with no manifest** — check whether the manifest file
   exists. It very often does.
2. **No manifest file** — check for the other on-disk evidence the prompt
   required (test logs, artifacts, benchmark output). Their presence proves the
   work ran and shows how far it got.
3. **Evidence exists but no report** — the run's turn has ended, so resume the
   session and have it write the deliverable:
   `reckon crew resume --run <run-id> --advice "write the deliverable to the
   named path and reply with the path only"`. Resume continues the same session
   with its prior context intact, and recovers reports the return channel will
   not carry, including long ones. The obvious-looking alternative, telling the
   worker over its peer channel, is not a mechanism: that channel has delivered
   nothing in 3,949 worker streams against 11,939 in 244 interactive
   transcripts. A run still mid-turn has no channel today, so read the on-disk
   evidence and wait rather than expecting an answer from a live process.
4. **No evidence at all after a bounded wait** — only now treat the node as
   failed and dispatch a corrective worker.

Never redispatch on an idle signal alone. Confirm from disk first: a duplicate
run of a node that already succeeded wastes a member and its budget, and for a node with
write scope it risks a conflicting second commit.

Prompt-side rules that make this work:

- Preserve the engine-returned manifest path explicitly in the prompt. For a
  read-only node, state that it is the **only** file the worker may write.
- Tell the worker its final message is the return value, and that a long
  deliverable belongs in the file with the reply reduced to the path.
- Require every long-running command to redirect to a named on-disk log, so
  step 2 always has something to find.

## 4. Worker requirements and runtime routing

Read the versioned capability request from plan/followup/sprint state as task
requirements only. Its neutral `class` and optional floors for reasoning,
context, tool autonomy, verification, and risk describe what the node needs;
they do not select a model.

Set an explicit concurrency target in the current prompt or coordinator
checkpoint before dispatch. Derive it from dependency independence, file-scope
conflicts, and operational limits; Reckon defines no fixed default and no slot
pool — the only binding rule is one live run per roster member, so concurrency
comes from the free members a project already has and a busy roster means the
wave waits. Use the single advisory fleet-size table in `../SKILL.md`; do not
restate it in this reference.

Runtime routing is prompt-owned:

1. Honour any model, reasoning-effort, or concurrency choice in the current
   user prompt.
2. Otherwise, the coordinator inspects the advertised workers and chooses a
   concrete model and effort for each node from its requirements, ambiguity,
   coupling, risk, and verification needs.
3. State the concrete model and effort in every worker dispatch. Do not infer
   them from the coordinator model or a relative hierarchy.
4. Keep provider names and concrete model identifiers out of plans, schemas,
   skills, source code, and persisted capability requests.
5. Re-evaluate routing when a task's scope changes; do not reuse a stale model
   choice merely because an earlier node used it.

Legacy plan `tier` values map on read for compatibility and emit an audit
diagnostic. They provide no runtime routing authority. Never copy them into a
new dispatch record; persist neutral task requirements when the plan is next
edited.

Score every task on:

- ambiguity and missing decisions;
- domain/safety risk;
- coupling and shared-file pressure;
- blast radius and reversibility;
- quality of objective tests and done-when criteria.

Select the worker's skill from task semantics and `recommends_skill`. Require
the worker to read the skill plus all applicable target-path instructions
before editing. Include task-requirement rationale, the explicit runtime model
and effort, their prompt/coordinator source, and selected skills in the
execution manifest.

If no worker is advertised, pause the node and record
`no-advertised-worker`; use the coordinator inline exception only under the
reported, pre-budgeted protocol in section 3. If the explicitly selected
worker cannot satisfy the task requirements, pause and surface the routing
mismatch rather than silently weakening the contract. Elevated or critical
risk raises the task's verification requirements; it does not turn the sprint
coordinator into the implementation owner.

## 5. Worktree-first delegation

Create one detached worktree per delegated node:

```bash
python skills/reckon-build/scripts/worktree_fleet.py create \
  --repo <repo-root> --session <opaque-session-id> \
  --worker <opaque-worker-id> --base <primary-branch>
```

Detached worktrees avoid shared working-tree contamination and do not require
workers to create or switch branches. Create every worktree from the same
verified primary-branch base. A dependent node starts only from a revision that
contains its verified, integrated predecessors. An independent refill may start
from the current verified primary HEAD without waiting for unrelated active work.

Workers:

- stay inside their assigned worktree;
- edit only exclusive paths;
- never alter shared plan/index HTML;
- never merge, rebase, stash, or push the primary branch;
- stage explicit paths and make one or more coherent local commits, each
  carrying a subject and a body (see contract rule 6);
- return final commit SHA, `git show --stat`, tests, artifacts, and evidence
  inputs.

The sprint coordinator does not execute a node inline merely because it is
single-item, cross-cutting, or has no immediately advertised worker. Follow
the pause-first, reported, context-budgeted exception in section 3.

### Where worktrees live, and why it is not a per-node decision

`worktree_fleet.py` places a session's worktrees beside the repository — under
`<repo-parent>/.reckon-worktrees/<repo>-<digest>/<session>` — so a checkout
inherits exactly the repository's own visibility. Override the location with
`RECKON_WORKTREE_ROOT`; the runtime temporary directory is still recognised as a
legacy root, so sessions created before this default stay inspectable and
removable.

**The default matters because a worktree is only useful where the work runs.** A
runtime temporary directory is usually node-local memory: a batch scheduler, a
remote executor, or a second machine mounts the repository's filesystem but not
that, so a node submitting a job cannot reach its own checkout and nothing it does
inside the worktree fixes it. Memory-backed checkouts also draw on the same pool as
the processes reading them, so a wide fleet competes with its own test runs.

Two things the placement does not solve, and which stay per-node decisions:

- **Caches and scratch belong on node-local storage**, not beside the repository.
  Shared filesystems are slow for small-file churn and some do not implement the
  atomic no-clobber rename that content-addressed caches rely on. Point `TMPDIR`
  and any artifact cache at local disk while the checkout stays shared.
- **A measurement that must name its tree needs a checkout frozen at one revision**
  for the whole run. Session worktrees are already detached at a fixed base; the
  hazard is a node measuring the *primary* checkout, which advances whenever the
  coordinator pushes. A long run against a moving checkout cannot attribute its
  result however cleanly it finishes.

### Infrastructure a worker cannot provide itself

**A worker blocked on the shape of its own workspace is a coordinator failure, not
a node failure.** Provisioning worktrees, checkouts and execution locations is
coordinator work (section 3), so when a node needs something the default worktree
does not supply, the worker asks and the coordinator provides it — the same turn,
not as a followup, and never as a reason to abandon the node.

Requests in this class: a checkout on storage a particular executor can reach, a
longer budget for work that genuinely cannot be split, a reservation, a dataset
staged where the job can read it. Grant them as a scope extension — the worker
still commits in its own detached worktree, and an execution location is not a
second write scope. Clean up anything provisioned with the session, on the same
reachability terms as any other worktree.

**The test is whether the obstacle is inside the node's control.** If it is not,
supply the resource; never ask the worker to shrink the work until it fits,
because a measurement resized to fit a budget measures the budget. A node that
quietly reduces its own grid, sample or cohort to finish inside a fence has
changed what it was asked to demonstrate, and its manifest will report success
against work nobody commissioned.

## 6. Worker dispatch contract

`reckon crew dispatch` composes this contract, the four fences and the escape
hatch into the worker's prompt and writes it beside the run record, so a
configured backend needs none of it typed out. Compose it by hand only for a
delegation reckon did not prepare; when both exist, they must say the same thing,
and the composed prompt is the copy to change.

**A hand-composed delegation is strictly weaker, and not merely more typing.**
It has no live pointer, so nothing classifies it: `crew(view="live")` and `crew
recover` cannot see it, it never enters a drain count, it produces no ledger
record and no line on any follower's stream, and its worker's final message is
the only account of it there is. Every safety property in this file that reads
from a pointer is absent. So prefer registering the repository wherever Reckon's
scaffolding is acceptable there — and note that registering *write authority* is
a `mounts.json` entry in the config home, which touches nothing in the target
repository at all; only the UI scaffolding `reckon sync` also copies does. When a
repository must stay untouched, that entry alone admits the dispatch, and the
docs directory it names need not exist.

Hand-compose only when even that is inappropriate, and then read the worker's
success claim with the scepticism it has earned: measured, one such worker
completed a node, could not write the contracted manifest, wrote it elsewhere
and reported success — and with no pointer, nothing contradicted it.

**A hand-composed sandbox must make three things writable, and two of them are
outside the worktree.** A detached worktree's git index is not in the worktree:
it lives at `<main-repo>/.git/worktrees/<node>/index`, so a tier that permits
only the workspace cannot create `index.lock`, and the worker dies at `git
commit` having already done the work. The manifest path is outside it too. Grant
all three explicitly:

1. the assigned worktree;
2. the **main repository root**, which is what covers the worktree's git
   directory;
3. the directory holding the manifest path.

**Grant those roots rather than escalating the tier.** A workspace-only tier is
sufficient *once the two outside roots are added* — that addition is exactly
what `reckon crew dispatch` does when it resolves a restricted sandbox, and it
is why dispatch commits fine at that tier. So "dispatch manages at this tier" is
true and, on its own, misleading: reproduce the added roots, not just the tier
name. Reaching instead for a full-access tier buys the commit by giving the
worker more privilege than dispatch would, which is a different decision and
should be a deliberate one. The concrete per-backend flag is
`worker-backends.md`'s subject, not this file's.

Measured: a hand-composed dispatch at a workspace-only tier completed a node,
self-verified it, then failed with `fatal: Unable to create '…/index.lock':
Read-only file system` and delivered no commit — and because the mandated
manifest path was unreachable for the same reason, the worker wrote a fallback
elsewhere and reported success, so the orchestrator saw a completed node whose
delivery was not where the contract named. Rule 8 above now makes that a
blocker, because a delivery contract that degrades quietly is worse than one
that refuses.

Embed this contract in every delegated prompt:

```text
WORKTREE AND PARALLEL-SAFETY RULES (binding):
1. Work only in the assigned detached worktree. Do not create, checkout, or
   switch branches.
2. Never use git stash, git rebase, git clean, git reset --hard, or destructive
   path restoration.
3. Stage only explicit assigned paths. Never use git add -A, git add .,
   wildcards, git commit -a, or git commit -am.
4. A per-node evidence fragment is optional: write one only when you have a
   negative result or a mechanism that does not fit a landing line, and a
   routine landing writes none, so the landing line is the whole prose account
   of the node. When you write one, place it as follows. Write your landing
   record to your own fragment path and never to the plan:
   your evidence anchor to your scope's fragment under
   docs/evidence/fragments/<plan>/<node-id>.html, and exactly one `landing:`
   line in your manifest in place of a plan edit. The fragment
   goes into your final commit; promotion lands the `landing:` line on your
   plan section. Nothing splices a fragment into the plan's landed record: that
   record is synthesized once at closure and links the fragment from your
   node's row without reproducing its text.
   Never mutate the shared project index, sprint
   state, or a plan other than the one you are landing against. Do not edit the
   plan-version or plan-modified meta lines: every worker touching them makes
   every merge conflict there. Return outcome data to the orchestrator.
5. Do not touch concurrent workers' paths. Request scope changes.
6. Commit locally with a conventional subject AND a body stating what
   changed and why — a bodiless commit fails the orchestrator's audit. Do
   not merge or push the primary branch.
7. Return the compact manifest from section 3 with commit SHA, git show --stat,
   concise test results and on-disk log paths, artifacts, and evidence inputs.
8. WRITE that manifest to the MANIFEST PATH below, then reply with the path and
   a short summary. Your final message is the return value, but the file is the
   delivery: do not end your turn with the manifest only in a message. If the
   deliverable is long, it belongs in the file and the reply is just the path.
   Redirect every long-running command to a named on-disk log so progress is
   recoverable even if your report is not. If that exact path is not writable,
   STOP and report it as a blocker — never write the manifest somewhere else.
9. Do not add AI attribution or plan/sprint identifiers to commit messages.
10. Stop and report unexpected dirty files, missing authority, or unsafe scope.

MANIFEST PATH (write this file before finishing):
  <config-home>/crew/runs/<run-id>/manifest.md

ASSIGNED WORKTREE:
  <absolute path>

EXCLUSIVE WRITE SCOPE:
  <paths>

CONCURRENT WORKERS:
  <worker → paths>
```

Also include:

- the live plan and section to read as semantic authority;
- selected skill(s);
- explicit runtime model/effort routing;
- only operational constraints that cannot live in the plan.

Do not restate plan context, decisions, research, or done-when criteria in the
worker prompt. Keeping those in the live plan prevents copied guidance from
drifting between workers and sessions.

## 7. Orchestrator integration

Integrate each verified completion as it becomes available:

1. Verify the worker worktree is clean.
2. Inspect the commit and exact changed paths.
3. Dispatch a verification worker to run targeted tests in the worktree, then
   audit its compact manifest and on-disk logs.
4. Commit any orchestrator-owned plan state before starting merges.
5. Merge worker commits sequentially into the primary branch with normal merge
   commits when they do not fast-forward.
6. Resolve only mechanical merge conflicts in the primary checkout. If
   resolution requires product/source/test edits or implementation judgment,
   dispatch a corrective integration worker. Preserve both independent intents;
   never discard one worker wholesale to make a conflict disappear.
7. Dispatch test workers for integration tests after each merge and broader
   tests at their dependency gates; audit their manifests.
8. Push the primary branch after each coherent integration.

If a worker edited out-of-scope paths, do not merge it blindly, and do not ask
the worker to split or rework the commit: a run still mid-turn has no channel,
so the request would go unread. The mechanism instead is to dispatch a
corrective worker in a new worktree — `reckon crew dispatch …` under a new node
id, with the out-of-scope diff as the brief — which returns a clean commit the
coordinator integrates like any other. An ended run with no other open issue
can rework its own commit through `reckon crew resume --run <run-id> --advice
"…"` when the correction stays within the declared scope; rework that is new
direction is a corrective dispatch regardless. If conflict resolution requires
a new material decision, pause that dependency branch and continue only
independent ready nodes.

## 8. Plan, evidence, and sprint writeback

Each verified node has one landing beat: the orchestrator runs `reckon crew
complete`, then reads the worker's committed record — its plan section comment
and its evidence anchor — merges it, and may edit or append to it. The landing
beat is a review of an authored record, not a transcription of a manifest. Do
not promote another run or merge another commit between those operations. The
plan write is mandatory, but dispatching an unrelated ready node is outside this
freeze and may refill a free slot. Workers author their own landing record in
the same beat, per the contract the prompt carries: exactly one `landing:` line
in the manifest is the node's record, and a per-node evidence fragment is
optional, written only for a negative result or a mechanism that does not fit a
landing line. Where a fragment is written it goes where the contract places it.
Write your landing record to your own fragment path and never to the plan: your
evidence anchor to your scope's fragment under
docs/evidence/fragments/<plan>/<node-id>.html, and exactly one `landing:` line
in your manifest in place of a plan edit. The fragment goes into your final
commit; promotion lands the `landing:` line on your plan section. Nothing
splices a fragment into the plan's landed record: that record is synthesized
once at closure and links the fragment from your node's row without reproducing
its text. The shared-state ban narrows with it: never mutate the shared project
index, sprint state, or a plan other than the one you are landing against, and
do not edit the plan-version or plan-modified meta lines, because every worker
touching them makes every merge conflict there. Two limits hold even though the
worker authors its own record, and both are about what it can see rather than
about merge mechanics: it must not resolve its own driving followup, must not
set the plan's terminal status, and must not move its section's declaration,
because only the coordinator observes the other nodes — a worker knows its node
landed, not whether the section closed. The manifest's `status:` line is the
worker's own verdict: write it `complete`, `blocked` or `failed` and return
outcome data there.

Immediately after each `reckon crew complete`, the orchestrator:

1. Reads the worker's committed evidence anchor at
   `docs/evidence/archive/<slug>-landed.html` after the merge and links the
   landed section to a stable anchor, editing or appending only what the worker
   could not state — the gate verdict and negative findings. Do not create
   per-node or per-section fragments; split a new evidence resource only for a
   materially independent artifact that stands on its own.
2. Calls `edit_plan` once with the node's landing state — the commit added
   to `commits`, artifacts added to `artifacts`, and a section comment appended
   only where the worker did not author one — even then, only the gate verdict
   and quantitative measure rather than a transcription of its record. The
   number and its evidence travel in one version-safe state write. The write
   never sets `impl`: it derives from the section records and moves when a
   section's declaration moves to `done`.
3. Resolves the driving followup only when the node closes its section. A
   partially landed section remains open even though its plan ledger advanced.
4. Collapses a section in the evergreen only when its final node has landed.
5. Adds every manifest `outside_scope` entry to the same triage queue as the
   plan's open followups. Work found beyond a node becomes a plan section, or an
   instruction in the next dispatch's prompt, and never a followup: work owned by
   the plan in hand becomes a new evergreen section and executable DAG node; only
   work owned by another plan may remain a followup that identifies that owning
   plan. A review reports such work as a `non-blocking` finding. Do not set a
   terminal status while a same-plan section remains open.
6. Re-reads the sprint resource and verifies its composed item status reflects
   the plan writeback. Item lifecycle status and implementation fraction are
   derived from plan HTML and must never be persisted in the sprint.
7. Appends a cross-plan followup when needed, or closes the plan with the `close` op once the chain ends.

A section typed through `insert_section` carries `effort_hours` as a positive
number of quarter hours (`0.25` steps, for example `1.25`), and its
`capability.requirements.risk` is one of `low`, `moderate`, `elevated`,
`critical`.

### Followup drain at every landing beat

The coordinator re-triages open followups after every landing beat, together
with the landed manifest's `outside_scope` entries. Manifest `outside_scope`
entries enter the same triage loop as open plan followups. Work found beyond a
node becomes a plan section, or an instruction in the next dispatch's prompt;
a review reports it as a `non-blocking` finding. Folding into the current
orchestration is the default; an entry may stay open only under one of these
exemptions:

- **`authority-required`** — spend, an outward-facing effect, or an irreversible
  action needs authority the coordinator does not hold;
- **`dissent-reopen`** — the entry asks to reopen a locked decision and remains
  in the dissent flow;
- **`foreign-owner`** — another plan or repository owns the work and its
  lifecycle must surface it.

Every exempt open followup records which exemption it claims and the concrete
authority, decision, plan, or repository behind that claim. Capacity,
inconvenience, and ordinary unfinished work are not exemptions.

Session closure also drains current run pointers and the executable remainder.
Read `crew(project, view="drain")`; its `unreconciled_runs` count is derived from
the live pointer directory, not reconstructed from dispatch memory, and its
`executable_remainder` is the count of declared sections no `done`
reclassification has closed. A pointer may
remain only after `reckon crew drain --project <project> --leave
<run-id>=<disposition>` records one of the closed-set dispositions:

- `handed-off` — another session owns reconciliation;
- `still-working` — the current live classification is `running`. This
  disposition stops excusing the pointer as soon as the run turns terminal.

Every other pointer counts. Promotion removes a run from the drain by deleting
its pointer. The committed closure ledger records all three termination figures
on one line:

```text
  rows: N   foldable-remaining: 0   unreconciled-runs: 0   executable-remaining: 0
```

A session does not end while any of the three is nonzero. The remainder is a
lower bound over the plans that carry a declaration, so a nonzero figure refutes
a stop, while the view reports the plans it could not count beside it. An empty
ledger beside a nonzero remainder is an unfinished drain, not a tidy stop.

Fold eligible entries into sections and DAG nodes, execute the newly ready
nodes, then re-read the plan because their landings may have created more
followups. The loop runs after every landing beat and terminates only when a complete
pass finds nothing foldable; never use a fixed pass count or the original DAG's
end as the stopping condition. Do not set a plan to `shipped` or `done` while a
foldable followup is open. An exempt followup may remain open only when its
recorded claim satisfies one of the three categories above.

After all executable nodes:

- re-run `roadmap(project, sprint=sprint_id)` and record lifecycle plus stored
  implementation completion;
- re-read every member plan and the composed index view;
- ensure no ready or in-progress node is omitted;
- require no error-level wiring findings;
- record blocked/deferred nodes explicitly;
- write a sprint summary with plan and evidence links by editing the named
  sprint with its current resource version;
- **report the sprints this one feeds**, taken from the closing sprint's
  `feeds_sprints` and `unblocks` in the `roadmap` response. Both are derived from
  the dependency graph, so they cannot go stale the way a written list would, and
  a sprint that feeds nothing says so rather than staying silent. This is the
  sprint end of the three-altitude continuation rule; the worker and plan ends are
  the manifest's `outside_scope` field and the refused-without-continuation writeback;
- set that sprint resource to done only when all non-deferred nodes are complete.

## 9. Cleanup and recovery

After each worker commit is integrated, and always before ending the session:

```bash
python skills/reckon-build/scripts/worktree_fleet.py cleanup-session \
  --repo <repo-root> --session <opaque-session-id> \
  --integrated-into <primary-branch>
```

Cleanup preflights every session worktree. It refuses to remove a worktree when:

- tracked or untracked changes remain;
- its HEAD is not reachable from the integrated primary ref;
- the path is not registered to the repository.

Never force cleanup. A refused cleanup is a visible blocker with a recoverable
path and commit. After successful cleanup, run `git worktree list` and confirm
no session path remains.

If the orchestrator is interrupted, a new session can inspect the execution
checkpoint, `git worktree list`, worker HEADs, plan versions, and sprint state;
integrate or recover each worktree before resuming the DAG.

## 10. Wave reports and fold depth — worked examples

Read this only when hand-composing reports or judging a deep fold chain; the
binding rules live in the skill (§4e summary reflex, §7d fold depth).

### Wave reports on the four axes

```text
Dispatching wave 2 — 3 workers
WHAT   §3 dispatch primitive (impl-a) · §4 observation (impl-b) · §5 docs (impl-c)
WHY    §3 unblocks §4 and §5; all three read the §2 contract; no shared files
HOW    detached worktrees, scopes below, manifests on disk
WHEN   ~20 min each; gate g-end-to-end closes the wave — §6 stays shut until it passes

Wave 2 complete — 3/3 landed, gate g-end-to-end PASSED
WHAT   dispatch primitive + observation + docs (1a2b3c4, 5d6e7f8, 9a0b1c2)
WHY    gate evidence: node landed in its worktree, manifest on disk, 28 tests green
HOW    all scoped clean on git show --stat; no out-of-scope paths
WHEN   next §6 — ready, nothing blocks it

Wave 3 held — 1 backend held, 1 clear
WHAT   §6 integration (impl-d) held; §7 docs (impl-e) dispatching on the clear backend
WHY    held backend at 97.2% utilisation against a 95% effective ceiling
HOW    no worktree created and no node failed; both nodes stay ready
WHEN   resets 2026-08-12T18:04:00Z, in 2280s — the wave reopens then
```

### Fold depth — a real converging chain

Attach refuses on lifecycle → review the targets → review refuses on admission →
adjudicate the defects → the defects are validator bugs → fix the validators →
re-stage → persist. Eight layers, every one legitimate, every one narrowing the
blocker; measured on a real sprint it went ten. Each refusal hands over a
smaller and better-specified problem, which is why depth feels like scope drift
while actually converging. The corollary: the deepest layers are usually the
cheapest and highest-leverage — by layer six the problem has been narrowed by
five successive refusals, so the fix is often small and general (a
false-positive validator, a wrong call signature, a too-narrow guard) and
unblocks everything stacked above it. Abandoning a chain near its bottom
discards the most specific diagnosis anyone has ever had of that problem.

## 11. Prior-art reconnaissance

Plans go stale, and agents are quick to rebuild what already exists. Between
reading the plan and authoring any implementation node: audit plan currency
### 1b. Currency audit and prior-art reconnaissance — MANDATORY

Plans go stale, and agents are quick to rebuild what already exists. Between
reading the plan and authoring any implementation node:

**Audit plan currency against the code.** Check every asserted API, file,
limitation, and technical property against the named tree before cutting nodes.
A node authored from stale text executes its defects faithfully.

**Dispatch a prior-art scout first, and never wait on it.** One read-only
investigate-role node, dispatched through `reckon crew dispatch` exactly like
every other node — never a harness-native background agent (that bypasses the
run ledger, manifest contract, and calibration) and never inline; dispatch it
on a free member, and let a busy roster hold it until one frees up. The dispatch
call itself runs in the foreground and returns once the run's supervisor is
running; what the coordinator does not do is wait on the scout's work. Launch it
at pre-flight so
it runs while the coordinator finishes reading state. Its single deliverable is
a REUSE MAP: the modules, symbols, tests and data already in reach that solve
the problem in whole or part, each with a one-line fitness verdict. It searches
capability-shaped, not filename-shaped ("2-D interpolation", not "does
fsa_kernel.py exist"), across this repository, every repository named by the
plan's external `depends_on` / `blocks` refs, and every repository this repo's
AGENTS.md declares as coupled — coupling runs both ways.

**Nodes cite the reuse map.** Each implementation node names the machinery it
extends or consumes. New machinery requires a fitness verdict explaining why
each named reuse candidate fails; otherwise it creates a competing authority.

## 12. Stop discipline — these are not valid reasons to stop

### These are not valid reasons to stop

Continue through ordinary complexity, validation, and recoverable integration:

| Rationalization | Reality |
|---|---|
| "This is risky or touches core code" | Route to a capable worker; test and validate integration. |
| "Better to confirm the approach" | The plan and locked decisions are the approval. |
| "This is long or needs full validation" | Continue; validation is a worker node. |
| "I'll offer options" | Follow the locked choice unless a genuinely new decision surfaced. |
| "A worker stopped at its fence" | Answer `NEEDS-HELP:` and resume that session, or reshape and redispatch the node. |
| "Infrastructure timed out" | Verify outage versus latency, then repoint with the corrected runtime brief. |
| "Two attempts failed" | Reshape or split the node; repeated worker failure is not plan abandonment. |
| "This next step is a *different kind* of work" | Not an exemption. §7c's list is closed; a new category is the stop wearing a costume. |
| "Each fold surfaced another fold" | That is convergence, not creep. See §7d — fold depth carries no stopping authority. |
| "The handoff is written, the next link is named" | A named next link you could dispatch is a defect, not a deliverable. See §9. |
| "I am waiting on the node in flight" | One node in flight does not license an unloaded plan section. Load the remaining implementable width as described below. |
| "This needs the lead's decision" | First check whether the plan's own rules already decide it. A question the plan answers is not a decision, and holding a node for it is an idle lane. |

Plans do not override global safety or expand user authority. A locked decision
settles implementation choices only inside the already-authorised scope.

**Hiccup or blocker — the one test.** If existing authority can move the work
forward by changing runtime, member, scope, node shape, advice, or experiment,
repoint and continue. Stop only when progress needs new authority: an external
prerequisite, user-owned decision, excess spend, or consent for an outward effect.

### Queue the whole plan first, then answer its reviews

**Queue every implementable section of each plan you own at full width as the
first act, and queue all of them in one beat, naming no lane** — before any
review is composed or answered. A plan whose review is owed is not held back
from the queue: its sections queue held with the `plan-review-owed` reason and
are released by the admission pass once their review is stored, exactly as the
dispatch gate would have refused them. Queueing is therefore never deferred to
after a review round; the reviews are answered as they land, while the work
waits. The whole-plan call
`reckon crew dispatch --project <project> --plan <slug> --session <session>`
with no `--section` queues them all, each section's done-when and waits taken
from the plan, and reports one row per section (queued,
awaiting-upstream, already queued, held or refused) without a refused section
stopping the rest. The picker routes each request. Use
`reckon crew dispatch --batch <file>` only to add what a section does not carry,
such as a node split or a time budget. The set may include sections whose
upstream has not landed. A section the coordinator knows to be wrong is queued
and held with `crew queue hold` and a reason, never left out; the coordinator
steers the queue as earlier results come back. Consult the plan's declared
`plan-section-depends-on` waits. A node declares no write paths for source or
test files, because it may change any file in its repository; two nodes may
name one source file, are dispatched together and their edits meet at the
merge. Only an exclusive path — a plan document, a cumulative evidence record,
generated state, a figure topic directory, a dependency lock, a generated or
binary receipt, or a directory claim — is declared, and given to one node at a
time. A node waiting on an unlanded section
parks `awaiting-upstream`; admission releases it when that section lands, with
no new coordinator dispatch. The queue orders only declared waits.

**Read the set from the views, never from a report you join by hand.** Three
views answer the whole beat, each in one bounded read:

- **The ready-idle set is a filter on the ready-set projection, and
  `crew(view="directory", project=<project>)` is the call that serves it.** The
  projection computes the ready rows with their `live_run`, `coordinator`,
  `plan_owner` and `critical_path` fields, its `ready_idle` filter drops the
  rows with a live run, and it names the `closable` plans with their
  `closure_blockers`. It has no view name of its own — no crew or roadmap view
  serves it, and the HTTP discovery payload carries it whole as `ready_set` —
  so a coordinator reads the filtered set per owner from the directory view,
  whose coordinator rows carry `ready_idle_sections` beside `held_paths` and
  `queued_runs`. That is the one call that says which sections are idle, who
  owns each, and which paths that coordinator already holds.
- **The critical path is `roadmap(view="summary").critical_path`.** Its `links`
  rows are in path order with the head first; each reads a `primary_state` — in
  flight with its `run_id`, ready-idle with its `coordinator`, gated with its
  `gate`, or waiting with its `wait` — and carries `holds` for every open gate,
  unmet wait and open decision on that section. `head` and `head_note` name and
  explain the first link, so an idle head is visible without opening the rows.
- **The lane's slots are the lanes view.**
  `crew(view="lanes", session=<session>)` carries `session_share` with
  `worker_slots`, `live_runs` and the document's `observed_at`, `age_seconds`
  and `stale`. A full lane is read here, not inferred from your own run count,
  and a stale document is not sized from.

Read `crew view live` for progress and steer the queue rather than feeding it.
Change a queued request's brief, done-when, write paths, time budget or route
with `reckon crew queue edit --run <id>`; pause it with
`reckon crew queue hold --run <id> --reason <why>` and resume it with
`reckon crew queue release --run <id> --reason <why>`; bump it with
`reckon crew queue reprioritise --run <id> --priority <integer>`; and withdraw it
with `reckon crew queue drop --run <id> --reason <why>`. An edit to a queued
section is read when that request launches, so answering the edit's review is
what releases it: the admission pass holds each request whose own section the
edit uncovered with the `plan-review-owed` hold, and releases it as soon as the
review is stored. A plan whose
`dependency_readiness` reads `closable` still needs its owner to close it or
make a descope decision. Name an unloaded critical-path link owned by a peer to
that owner. A full lane holds requests in the central queue; it does not narrow
the plan's dispatch set. Report each excluded section and the reason it is
deferred, done, or already live.

### Coordinators waiting on each other is a deadlock, not a schedule

Measured on 23 October 2026 on power_convertor. Five coordinators had run for
two days. They held two live runs between them while the lane offered 30 slots.
Each was waiting for a peer to land something, then dispatching its own next
section, and their last turns were messages about who frees which file first.
Four rules follow.

1. **One coordinator owns a dependency chain end to end.** When your next
   section waits only on a peer's landing, hand the section to that peer. Do
   not stay open to dispatch it on a trigger. If you hold nothing in flight and
   your pending work is peer-triggered, record that work as followups and end
   the session. A session past about 85 % of its context hands its chain to a
   fresh session in the same way. It does not run on into compaction.
2. **Before you wait on a review, check it is still running.** If the live
   view says `working` but `process_alive` is false, read the run directory.
   An `attempt-N-exit.json` with exit 0, beside an `attempt-N-review-filed.json`
   naming a parsed record, means the review is done. Only its manifest word is
   wrong. Repair it with
   `reckon crew repair --run <id> --status complete --reason "…"` and proceed.
   That day, a review sat like this for two hours, holding three sessions.
3. **A lift does not route.** A budget lift removes a lane's pace hold. The
   picker still keeps ordinary work local while the local lane has room. To
   spend a lifted lane, name it with `--backend` and give the reason in
   `--comment`. Every power_convertor session held a codex lift from 22 October
   19:11Z, yet from 21 October the project ran one codex run against 282 local.
4. **Review once per delivered head.** A second code review of an unchanged
   head buys no decision. A new head, after a repair round, does need one, and
   promotion refuses without it. From 19 to 23 October the project ran 345
   reviews against 143 implementation runs. The `review_owed` list a plan write
   returns is the plan's whole review debt, not what that write caused. Sprint,
   status, owner, ROI, effort, tags, comments and followups are kept out of
   the reviewed digest, so a metadata-only write never adds a review. Clear
   existing debt when the plan's text changed or a dispatch needs it, not
   because a metadata write reported it.

Rules 1 and 3 stand until reckon's `a-queue-holds-the-whole-plan` lands. That
plan lets a request wait on its dependencies in the queue, lands passing runs
without a coordinator turn, and prefers a lifted lane with room.

## 13. Continuity — who receives the next piece of work

A node's worker holds context no fresh worker can rebuild cheaply. **A session
continues the task it began and nothing else.** Route by what the next piece of
work *is*, not by whichever worker is convenient:

| Next work | Goes to | How |
|---|---|---|
| A `NEEDS-HELP:` brief from a CLI-launched live run | that same run's session | `reckon crew resume --run <id> --advice "…"` |
| A `NEEDS-HELP:` brief from an in-harness run | that attached harness task/session | answer it through the host harness; CLI resume cannot launch it |
| The same run on another lane — an outage, a lane fault, a redispatch | that same run, a new lane | `reckon crew resume --run <id> --backend …` |
| A repair of the same node — a review comment, gate evidence, a fix inside the node's own scope | a **new run on that node** | `reckon crew dispatch …` with the same node id |
| A re-review of an already-reviewed run | a **new review run of that reviewed run** | the review reflex for that run |
| New scope, a different file set, or a new node | a **fresh dispatch**, its own worktree and node | `reckon crew dispatch …` with a new node id |

**The reuse decision compares task identity, not member identity.** Task
identity is `(project, plan, node id)` for implement, test and investigate runs,
and the reviewed run id for a review; a prior session is resumed only when its
run carried the same task identity. A session whose run ended too large to
continue (`Prompt is too long` / `blocking_limit`, or compaction that never
completed) is never resumed. **Why the rule:** a member's session used to be
keyed by agent configuration, so a new node sent to that member inherited
whatever the member did last and paid for it — measured 2026-09-23, 312 of 2,089
local runs resumed another task's session and inherited a median 81,957 tokens
on their first turn (max 494,189), and 1,315 of 3,105 codex runs (42%) resumed
one. The benefit the pattern was meant to buy, a worker carrying its own node's
context forward, was never measured. **A member is a serial worker** — dispatch refuses one with
a non-terminal in-flight run, so independent concurrent work uses distinct
members, and a member named explicitly still serialises on it.

**Do NOT stop at routine checkpoints.** Keep going and update state as work
lands. Valid early stops are:
- A prerequisite plan is unshipped (hard stop — see §Prerequisite blocking)
- A NEW decision surfaced that is not already locked in the plan, is material to the work, and cannot be deduced from the plan/code/sensible defaults (an already-locked decision is NOT a reason to stop — honour it and proceed). When stopping for one, present it — and any other open decision the lead could settle in the same breath — as a structured multiple-choice question with a marked recommendation and per-option reasoning, per `reckon-edit` SKILL.md (*Interactive walkthrough*). Never hand back a bare list of open decision keys.
- The next section's scope would require writing files outside your allocated write scope
- Applicable safety policy or user authority requires confirmation
- A worker commit cannot be integrated safely without overwriting unrelated work

## 14. Target resolution mechanics

### 0. Resolve plan, sprint, or graph

1. Derive the current project from the repository/mount context.
2. Treat `graph:<handle>` as a graph target. Call
   `roadmap(project="graph:<handle>", view="raw")`; never reproduce its
   traversal or persist its returned `members`. Refuse an error response or any
   returned `decision_blockers`. Read every returned member plan, report the
   `schedule_override.deferred` count and member refs, then use the coordinator
   workflow over the returned ready queue across its mounted repositories.
3. Otherwise call `roadmap(project)` and match the argument against exact sprint ids.
4. Treat an exact sprint match, `sprint:<id>`, or `<project>:<id>` as
   a sprint target, and `plan:<slug>` as an explicitly selected plan target.
5. For every remaining bare token matching
   `[A-Za-z0-9][A-Za-z0-9._-]*`, try the canonical
   `roadmap(project="graph:<token>", view="raw")` read. A unique live claim makes
   it a graph target. A response that the handle names no live plan means the
   token remains a single-plan target; duplicate claims and every other graph
   error are refusals, never plan fallbacks. A token outside the handle grammar
   is also a plan target; authoring it as `plan-graph-handle` is refused with
   the grammar stated.
6. If a sprint target, resolve the sprint and use the same coordinator workflow
   over its complete graph. Do not continue with the plan-only preflight below.

## 15. Monitor and follower stream mechanics

The follower a session attaches is that session's one monitor: exactly one, one
per session, delivering that session's runs as lines. Its stream vocabulary and
its flag variants are the part a coordinator consults when arming, so they live
here rather than in the fixed read set.

**Who arms the follower depends on the session's host, and the host's own
delivery comes first.** Where a session host runs — on Claude Code, with the
`reckon-crew-host` plugin linked — dispatch arms the follower through that host
and the dispatch payload's `watch.delivery` reads `host`: the follower is held
for the life of the session and **nothing re-arms it**. Do not open a monitor
beside a host-delivered follower; a second arming double-delivers. The Monitor
primitive is the fallback for the sessions a host does not deliver — a Codex
session, a session without the plugin, and a `-p` session, in which Claude Code
starts no plugin monitors — and only there does the arm-and-re-arm discipline
below apply. The host-specific lifetimes (`--lifetime 29m`, and `--lifetime 9m`
in a `-p` session) are named in `references/orchestrator-harness/<harness>.md`.

### The stream format and its three buckets

**It carries no state filter, deliberately.** A filter that legitimately matches
nothing produces an empty pane, and an empty pane reads exactly like a follower
that never started — the failure this whole surface exists to remove. So the
follower reports every transition, starts included, and opens with one line per
live run. The stream carries worker transitions and fleet posture and nothing
else: follower status is not fleet state, and the session that needs telling
about its registration is one trying to dispatch, which the guard tells there.
Each line's
`N working · N blocked · N unpromoted · N queued` is the fleet **after** that
transition, so two landings in one cycle read as two, and a promotion reports
the fleet it leaves behind. **Four** buckets partition the fleet, not three:
`working` is work in progress, `blocked` is everything that has stopped and
needs you (a stall or a failure included), `unpromoted` is delivered work
waiting on a gate, and `queued` is a run whose declared external condition is
still outstanding. They sum to the runs in flight, which is why none of them is
called `live` — a pointer count in that position reads as work in progress and
is not.

Two spellings meet here and both are correct in their own place: the event
field is `waiting`, the counter's bucket is named `queued`, and the row renders
its initial `q`. The bucket carries the second name so that its letter is the
initial of a word, as `w`, `b` and `u` are; the field keeps the scheduler's own
word. Read `1q` as one run waiting on a condition it declared.

**The figures are the project's fleet, and `--session` does not narrow them.**
The rows a scoped follower prints are yours; the counts trailing them are
everyone's. Measured 2026-09-18 on two projects: a coordinator read `14w` beside
its own session's rows and told its user sixteen workers were live in a sprint
that had eight. Never take the posture line as your own inventory — ask
`crew(project, view="live")` and count the runs whose session is yours.

### Follow flags

`reckon crew follow` takes `--run <id>` (repeatable) to babysit named runs,
`--json` for transition objects, and no `--session` at all for the whole
project's fleet, which labels every line with the session that owns it. Status
and refusals go to stderr so stdout stays one notification per transition.

## 16. The coordinator's own bound checks — measures, briefs, caps, and runs

The worker contract governs the worker; these govern what the coordinator
writes around it. Each is a reflex on the coordinator's own output — a
done-when, a brief, a cap, a run plan — so the measure carries its own bound
check rather than relying on the worker to be the one that notices.

### A prove-by-test done-when makes the test a deliverable path

**"Prove it by test" hands the worker an undeclared deliverable.** The measure
names a file the worker must produce, so extract every path the measure names
or implies and fence it before dispatch: a worker fenced to application source
alone can write the test, and then the gate that was meant to verify a scoped
change sits outside the scope that change may touch. Find the right file by
searching for what *drives* the changed symbol — the callers and inputs that
reach it — never by what merely contains it, because the file that happens to
mention a symbol is often not the one that exercises its behaviour.

### A two-population measure names which direction is the defect

**An undirected comparison reads as equality, and equality is rarely the
meaning.** One side usually has a legitimate reason to differ — the whole point
of the change may be that the two populations are *supposed* to diverge. So the
measure must name the defect direction: a difference that way is a defect, or
the defect is a difference either way. A measure that does not say leaves a
middle the worker cannot pass honestly: an unsatisfiable measure forces a
choice between a failing gate and a forbidden workaround, and a worker barred
from the word that would make the measure pass will take the workaround.

### A comparison measure is tested against its worst input, not its expected one

**Ask what a check does on the worst input it could receive. If the answer is
that it passes, and passes more emphatically, the check is measuring its own
form rather than its subject.** This failure outranks the two familiar ones — a
check that cannot fire, and a check that fires wrongly — because its pass
probability *rises with the severity of the condition it exists to detect*. It
grows more convincing as it grows more vacuous, so the evidence feels strongest
exactly where it is worth least.

Measured 2026-09-15 on a peer's kernel-patch verification. The measure compiled
a source, bound a patch over the same persistent compiler cache, recompiled, and
required the artifact to **differ** — reading a difference as proof the patch
reached the compiled output. But a compiler that embeds a timestamp, an absolute
path or a build id differs on *every* compile. So on precisely the toolchains
whose output cannot be trusted, the assertion was guaranteed rather than merely
likely.

**The remedy is one extra run of the unchanged case, asserting agreement, before
asserting the changed case differs:**

```
unchanged -> A ;  unchanged -> A'    REQUIRE A == A'    # the instrument is stable
changed   -> B                       REQUIRE B != A     # the change reached the artifact
```

Without the middle line, `B != A` is consistent with both "the change landed"
and "this toolchain never emits the same bytes twice".

**And write the control's failure as a finding, not a retry condition.**
`A != A'` means artifact identity cannot prove anything here, and the
verification must move to something derived from the source — a symbol, a
constant, an instruction sequence. Written as a retry, a worker chases a pass it
cannot honestly reach; written as a result, it redirects the measure.

### A repair brief confirms the defect still reproduces

**A repair brief for a previously recorded finding opens by confirming the
defect still reproduces.** A plan that accumulates findings faster than it
closes them carries items that adjacent work has since repaired, so a brief
that assumes the defect is live sends a worker to re-found a repair that
already landed — or to re-break what a neighbouring landing fixed. State in the
brief that reproducing the defect is the first instruction, and that finding it
already fixed is a success to report, not a node wasted.

### Size an operational cap so the cohort completes — and name the scarce resource

**A cap trimmed for safety buys a half-finished cohort.** Size an operational
cap from the population and the measured unit rate so that a cohort completes:
a cohort that cannot finish inside the cap costs another dispatch, another
audit, and another decision round, which together outweigh the headroom the
trimmed cap was meant to buy. And name which resource is actually scarce before
defending the cap — coordinator attention and metered worker capacity are the
ones that run out while operational spend renews, and defending the wrong one
trades the real constraint for an imagined one.

### An operational run outliving a turn runs in bounded slices

**Give an operational run whose work outlives a single turn bounded slices,
with the record updated between them.** A lost turn then costs one slice rather
than the run. Divide the work so each slice is observable on its own and every
slice boundary writes the record, and leave the record naming the next slice
when the turn ends — a run that dies between slices is resumable only if
something on disk says where it stopped.

## 17. What a session owns, and when it ends

Three failures recur because each ends without an error: a follower re-armed over
its predecessor, a dispatch loop or wave script started in the background, and a
search bounded on the consumer side. Each leaves a process running after the turn
that started it, and the session that would have noticed has already ended.

### One follower per session, stopped before it is re-armed

**A host-delivered follower is never re-armed; the stop-and-arm discipline
below is the fallback's.** Where a session host delivered the follower — the
dispatch payload's `watch.delivery` reads `host` — the host holds it for the
life of the session, so there is no monitor to expire and nothing to re-arm.
Where no host delivered it — a Codex session, a session without the plugin, and
a `-p` session — the follower is armed by hand, and this subsection governs it:

**Re-arm is a stop and an arm, in that order.** A session has exactly one
follower, and the cost of a second one is not double delivery but an orphan: the
monitor wrapper expires, the follower process inside it does not, so every re-arm
that does not first stop the old follower leaves one more `follow` running with no
session watching it. Nothing reports it — the orphan holds no registration whose
later loss is visible, and the next arming succeeds — so the count is only ever
found by looking for it.

Where the follower's own end line is what prompts the re-arm, that line has
already released the registration on its way out: it *is* the stop, and arming the
successor on it is correct. Every other re-arm stops first.

**A session's last step is to list the processes it still owns, and stop them.**
Run it with the closing summary, beside the closure fence in `SKILL.md` (§4d), so the follower
and anything else started for this session end with it:

```bash
ME=$$; ANC=" $ME "; p=$ME
while p=$(ps -o ppid= -p $p | tr -d ' '); [ -n "$p" ] && [ "$p" != 1 ]; do ANC="$ANC$p "; done
ps -eo pid=,etime=,args= -u "$USER" | grep -- '<session-i[d]>' |
  while read -r pid rest; do case "$ANC" in *" $pid "*) ;; *) echo "$pid $rest";; esac; done
```

Three clauses in that recipe are each load-bearing, and each catches what the
others miss. **Bracket the pattern** — `<session-i[d]>` cannot match itself,
whereas a pattern passed through `ssh`, `bash -c` (a `bash -c` argv holds the whole
script, so any echo or comment carrying the session id matches too) or a tool call
is by construction present in the target's own argv; an unbracketed `pkill -f` was
measured matching and killing the shell that ran it, returning mid-script and
leaving the rest of its cleanup unrun. **Exclude your own ancestry by pid**, which
is the half that saves the shell reading the list. And **discard near-zero ages**,
which are the query's own siblings; a process showing `00:00` has just started and
is not an orphan. Then confirm with `/proc/<pid>/cwd` before signalling anything,
and signal only the pids that survived the listing — never a pattern, never pid 1.

`reckon crew census` (planned in `a-crew-process-ends-with-its-owner`) replaces
that recipe when it lands: it reads the owning
session from the environment each process recorded, rather than inferring one from
a command line. Until then the recipe is the step, and a step rather than a
reminder — a session that ends without it has left its processes on a shared login
node, where they are nobody's and are attributed to whoever next reads the load.

**Measured 2026-09-23/24 on one login node:** ten `crew follow` processes for a
week-old session, per-project producers up to 3.5 days old, a wave script still
dispatching seven hours after its session stopped, a 13 h 50 min `bfs` over a
project tree, and a 10 h 49 min `find /`. Load average read 143 while the CPU sat
95–98% idle: the load was storage, and a single `stat` in home took 8.5 s.

### No backgrounded dispatch loop or wave script

**A wave is a sequence of dispatch calls in the coordinator's own turns, so it
ends when the session does.** Dispatch runs in the foreground and returns once the
run's supervisor is running, so there is nothing about a wave worth waiting on in
a background process — and a loop or script left in the background has no owner
once the session closes. It holds worker slots for a session nobody is reading,
spends a quota no one is accounting for, and is invisible to every later "what is
running" question. A wave script was measured still dispatching seven hours after
its session stopped.

The general case is wider than dispatch. A backgrounded tool call is silent from
its two-minute boundary until it dies, so its owner has usually moved on by the
time it reports, and the host offers no heartbeat in between. Anything that must
run past the turn is the follower's job or the host's own scheduling form, named
in the harness reference for the session's own host
(`references/orchestrator-harness/<harness>.md`) — never a loop left running.

### A search names its subtree and is bounded at the producer

**`| head` is not a bound.** It limits what the search *reports*, never what it
walks: a search that finds nothing — exactly the one whose author has moved on —
walks the whole tree to find it, and the shell above it dies at its two-minute
boundary long before the walk does. So the bound goes on the producer, as
`timeout <seconds>` around the walk or `-maxdepth` on it, and the target is an
absolute path or a named subtree rather than a description of the file wanted.

That last part reaches the brief, not only the command: a described file sends the
worker searching for it, and the search is the cost. *"The checkpoint under the
run's scratch"* is a search waiting to happen; the checkpoint's own path is a read.

**Measured 2026-09-23/24:** `find / -name wall.h5 | head` ran for 10 h 49 min
against a name that did not exist. The `| head` was on the command the entire
time and bounded nothing. Naming the subtrees also skips `.venv`, so the form is
faster as well as bounded — the same rule `SKILL.md` states under *Reading state*
for the classifier's benefit, with the walk's cost as the second reason.
