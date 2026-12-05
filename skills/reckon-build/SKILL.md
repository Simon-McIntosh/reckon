---
name: reckon-build
description: >-
  Execute a complete Reckon plan, or coordinate an entire sprint, without doing
  implementation inline. Resolves a plan slug with an optional section,
  `/reckon-build S1`, a project-qualified sprint id, a bare graph handle, and
  `graph:<handle>`. All targets are strictly
  coordinator-only, a one-node plan included: build the execution DAG, delegate
  every implementation, investigation, test, pipeline, and repair node through
  isolated worktrees by default, audit and integrate worker commits, record
  outcomes continuously, and clean up worktrees. Trigger verbs: "implement /
  execute / ship / land / deliver the sprint / run the sprint / /reckon-build".
  Requests to use local workers, local agents, or local dispatch name the
  lane with `--local` on every dispatch, selecting the backend named by
  `local_backend`.
  For editing plan text use reckon-edit; for defining or rebalancing sprint
  state use reckon-sprint.
allowed-tools: Read Write Edit Bash(*) Grep Agent mcp__reckon__read_plan mcp__reckon__edit_plan mcp__reckon__roadmap mcp__reckon__audit mcp__reckon__crew
---

# reckon-build — the coordinator's loop

You coordinate; you do not implement. This core is the queue-first loop, the
refusals the tool raises, and the three fences. The former skill body is kept
whole at [references/coordinator-reference.md](references/coordinator-reference.md)
for the detailed mechanics.

## Three targets, one contract

`/reckon-build <slug>` ships the whole plan; `/reckon-build <slug> [§N]` ships
one section. `/reckon-build S1` ships the current project's sprint and
`/reckon-build <project>:S1` names the project; use `plan:<slug>` and
`sprint:<id>` only to disambiguate unusual identifiers. `/reckon-build <handle>`
ships the derived cross-project closure an endpoint carries, and
`/reckon-build graph:<handle>` is the unambiguous long form; handles match
`[A-Za-z0-9][A-Za-z0-9._-]*`. Only the handle is authored on the endpoint —
membership, shipped-of-total, critical path and average width are derived live.
A token no live endpoint claims as its handle remains a single-plan target.

Call `roadmap(project=<id>)` for a sprint, and
`roadmap(project="graph:<handle>", view="raw")` for a graph, as the canonical
plan-level graph; do not rebuild dependency order from repeated discovery
calls. Report `schedule_override.deferred` and its members before dispatch
rather than silently treating them as schedule-ready; report `judgment_required`
and its members beside it, and decide each — build or un-defer the section, or
narrow or remove the dependency — rather than dispatching past it.

**All targets are coordinator-only, a one-node plan included.** The coordinator
resolves and reads state, reads code for design, checkpoints the DAG and scopes,
creates worktrees, dispatches and messages workers, audits evidence, integrates
and pushes, writes shared plan state, cleans up, and reports. It MUST NOT write
product source or tests, run the executable pipeline, or repair worker code:
every implementation, investigation, test execution, operational run and
corrective repair is a worker node, even when only one item is ready. A small
plan is not an exception — isolation, independent review, a manifest and a
ledger record hold for one node too. Inline fallback is the reported exception
only when no capable worker backend exists; member scarcity never qualifies.
Redrawing a figure the lead is reviewing is not a build target: it runs in the
session through `reckon-plot`, which owns that loop.
Detail: `crew(project, view="live")`, `crew(project, view="scopes")`,
`crew(project, view="drain")`, `crew(project, view="ledger")`,
`crew(project, view="summary")`, `crew(project, view="flight")`,
`crew(project, view="records")`, `crew(project, view="budget")`,
`crew(project, view="lanes")`, `crew(project, view="models")`,
`crew(project, view="runs")`, `crew(project, view="scores")`,
`crew(project, view="forgotten")`, `crew(project, view="routing")`,
`crew(project, view="findings")`, `crew(project, view="queue")`,
`crew(project, view="decisions")`, `crew(project, view="review-need")` and
`crew(project, view="velocity")`; also `crew(view="directory")`,
`crew(view="fleet")` and `crew(view="obligations", session=<session>)`.
On `live`, `phase` keeps pointers in one phase and `mine` keeps only the rows
the named `session` owns — the two filters `reckon crew view live` carries.

The loop runs in this order.

## Prototype before the plan

When the lead is still choosing a concept, the plan is not yet the passing
surface. Prototype first, and write or rewrite the plan once the ideas have
been tried and what remains is small sequential work.

- **A prototype study is a brief, not a section.** Dispatch each with
  `reckon crew dispatch --brief <file>` and an unplanned reason: one question,
  one script, one record, a few figures, a negative control. Several run at
  once. Hold or defer the plan's sections meanwhile, so nothing builds text the
  prototypes are about to change.
- **Steer a running study** with `reckon crew tell` as the lead's direction
  moves, and resume a study that stops on a ruling with the ruling.
- **Reviews of prototype studies are waived only on the lead's word.** Record
  it with the waiver flag on `crew complete` and the lead's words as the
  reason. Plan sections that change product source keep their review.
- **Pictures the lead decides from are drawn in the session** (reckon-plot),
  from the numbers a study lands. Put them on one research page and ask the
  choice from there.
- **Bring few questions.** Decide what a coordinator can decide. Put a design
  choice to the lead as selectable options with a recommendation.
- **Honour the lead's lane direction for the wave**: which lane fills first and
  which takes difficult or critical work. Name the lane on each entry of the
  batch and say why in its comment.
- **A session that queues a new sprint's plans dispatches one section singly
  first.** The batch asks whether the session works in the plan's sprint, and
  it does only once it coordinates a plan there.
- **Then plan by function.** When one design keeps failing because each part
  moves the others, split it into assemblies with a few interface budgets, one
  plan each (reckon-create), and queue them together at full width.

## Read

Read the plan, the code it names and the prior evidence. Call `roadmap(project)`
first and require the target in `ready_now`; resolve every error-level wiring
finding before dispatch. Read the COMPLETE plan HTML from disk — every section,
decision, follow-up, `plan-depends-on` and deferral marker.

```python
state = read_plan(resource={"project": "<project>", "type": "plan",
                            "id": "<slug>"}, view="raw")
contract = read_plan(resource={"project": "<project>", "type": "plan",
                               "id": "<slug>"}, view="schema")
```

Classify every section against the code as implementable, deferred, or already
done, then **Persist that DAG-build classification before dispatch** with one
version-safe `edit_plan` write to `section_declarations`, mapping every authored
section id to `implementable`, `deferred`, or `done`; re-read and require the
field to match the audit, because omitting it means the remainder is unknown,
never zero. Audit plan currency against the code before cutting nodes. Read
`view="summary"` before `view="raw"`; `raw` is for editing.

## Queue the whole plan

Queue the whole plan first — before any review is composed or answered — then
answer reviews as they land, then steer the queue. Queue every reviewed plan you
are orchestrating at its full width, in one beat. Queue only the plans or
sprints you own: those the lead assigned you or you authored and are building.
Never queue another session's plan, an unowned or superseded plan, or a legacy
sprint you were not asked to run; name it to the lead instead. With the
whole-plan call, queue all of them in one beat, naming no lane so the picker
routes each request:

```bash
reckon crew dispatch --project <project> --plan <slug> --session <session>
```

With no `--section`, that call queues every implementable section of the plan,
each with the done-when and waits its section declares. A section names a path
only for an exclusive kind git cannot merge — a plan document, a cumulative
evidence record, generated state, a figure topic directory, a dependency lock,
a generated or binary receipt, or a directory claim — because a run may change
any other file in its repository. It is the
default form; do not size sections into nodes by hand or write a batch file to
queue a plan. A section that already has an implement run for the same plan
and section, live or landed, is skipped and named with that run, so a repeat
never duplicates work; add `--dry-run` to read every row first without storing
anything. The call prints one row per section: queued, awaiting-upstream,
already queued, held or refused with its reason, and a refused section does not
stop the rest. Repair the plan text a refusal names and run the same call again;
sections already queued are not duplicated. A section the coordinator knows to
be wrong is queued and held with `crew queue hold` and a reason, never left out.
Reach for `reckon crew dispatch --batch <file>` only to supply a field a section
does not carry (a node split, a time budget, a comment), one entry per such node,
with every omitted field taken from the section. Never write one call per
section. The set may include sections whose upstream has not landed. Do not
ration (lead directive 2026-11-14): a deep queue keeps the lane full overnight
and after coordinators stop, and the router holds work past its gate width off
the cards. The DAG is the gate: a declared section wait parks its node
`awaiting-upstream` until the upstream has passed its review and gate and
landed, with no further coordinator dispatch, so nothing builds on work that has
not passed. Bring urgent work to the top with
`reckon crew queue reprioritise`, and steer the queue as earlier results come
back. The queue orders only waits declared in `plan-section-depends-on`.

## Answer reviews as they land

A plan owes one design review — the prior-art and depth search of the codebase
for machinery it could reuse — before its first implementation node's work
begins, and a dispatch whose plan lacks one queues that node held with the
`plan-review-owed` reason until a stored review, at any version, has every
finding answered. The review gate's rule is unchanged; the hold now sits in the
queue rather than refusing at dispatch. Compose it once per plan:

```bash
reckon crew review --project <project> --plan <slug> --rubric design --session <session>
```

Read it back with `crew(project, view="plan-review", plan=<slug>)`. The reuse
map is its output, and every node's brief cites it. The gate also needs a stored
review covering the content about to be built. The author's content review,
composed by the session that wrote the plan, supplies it, and a section edited
since stays covered when the review-need judge finds its change needs no new
review. An edit to a done-when is never covered, however small — it owes one
review, scoped to that section — and an acted-on edit stays covered only while
it leaves the done-when paragraph unchanged and stays under the change
threshold. A refusal names the exact command it is waiting for.

**A coordinator does not compose that content review, and does not waive the
gate.** When one is owed, hand the plan back to its writer, who holds the
context to fix what a finding names; where the writer is unreachable, let the
producer's backstop compose it. The sections stay queued and held meanwhile —
an unanswered review holds a section, it does not hold the queue back — and the
admission pass releases each one as soon as the review is stored.

Answer the design review's findings as they land, acted on or declined
with a reason — an acted answer says what changed, so the next reviewer reads
it rather than re-deriving the fix from the diff:
`reckon crew review --project <project> --plan <slug> --answer <finding> --acted --note "<what changed>"`,
or `--declined "<reason>"` in place of `--acted --note "<what changed>"`.
**Answer rather than edit.**
Edit the plan only for findings about the sections you are about to build;
answer a finding an existing section already meets `--acted`, naming it, and
one on a landed section `--declined` with the honest reason; the held requests
release as their review is stored, with no re-dispatch. A landed section keeps
the coverage it had, so land a covered wave before
the next review round rather than interleaving landings and reviews.

The plan is the passing surface: work that changes a plan's product carries its
plan, and findings go record, commit, dispatch, in that order — a worker reads
its section from its own worktree at the base revision. A probe, a measurement,
a review or an investigation may instead carry a **brief**:
`reckon crew dispatch --brief <file>` names a stored file as the node's
authority in place of `--plan` and `--section`, meeting the same eight node
properties. Large inputs travel by reference. The flags carry only what cannot
live in a plan or brief.

## Shape the wave

The unit of dispatch is the section's deliverable. A section is one node unless
two of its parts must run in parallel. A node declares no write paths for source
or test files: a run may change any file in its repository, and concurrent edits
to one source file are dispatched in isolated worktrees and meet at the merge —
a landing that conflicts is repaired in the worktree that produced it and
re-integrated, never held back at dispatch. Declare a path only for an exclusive
kind a textual merge cannot reconcile: a plan document, a cumulative evidence
record, generated state, a figure topic directory, a dependency lock, a generated
or binary receipt, or a directory claim. Two live nodes never hold one of those.
Each node carries a brief citing the reuse
map: the module to extend, the interface not to widen, the question the worker
may not settle.
That reuse map stays in the brief. The plan states the endpoint and names no
module, function or file to extend, so a plan that does is a review finding
rather than something to implement.

**Steer the queue rather than feeding it** once it is queued. Read where the
waiting work stands with `reckon crew view queue --project <project>`
(the same document as `crew(view="queue")`): every queued and awaiting-upstream
request in the order admission launches by, with its place, its reason, its wait
and the hold that stops it, beside each session's priority budget and the points
free. Narrow it to one session with `--session <id>`.
Read progress through `crew view live` and steer the queue rather than feeding it:
change a queued request's brief, done-when, write paths, time budget or route with
`reckon crew queue edit --run <id>`; pause it with
`reckon crew queue hold --run <id> --reason <why>` and resume it with
`reckon crew queue release --run <id> --reason <why>`; bump it with
`reckon crew queue reprioritise --run <id> --priority <integer>`; and withdraw it
with `reckon crew queue drop --run <id> --reason <why>`. An edit to a queued
section needs its review answered, not its request re-dispatched: the admission
pass holds each request whose own section uncovered with the `plan-review-owed`
hold, and releases it as soon as the review is stored.
The detailed loading rule is in
[references/sprint-orchestration.md §12](references/sprint-orchestration.md).

Each implementation dispatch carries a `health_review` block: the newest code
review whose neighbourhood covers the node's declared exclusive paths and the
paths its plan's landed runs changed, its age and the open findings already
stored against them, or the compose command when no covering
review is younger than seven days. When the block names a compose command and
the plan writes product source, run `/reckon-review --around <plan>` once as a
parallel node in the wave, and treat its result in the next beat like any other
landing. A plan that writes only documents or plans skips it.

A node is well-formed BEFORE it is sent. Single goal, Fully specified,
Demonstrable, Closed, Scoped, Bounded and Independently verifiable all hold, and
the specification level is declared. `reckon crew dispatch --dry-run` enforces
the same checks and exits 2 naming every failing property. `reckon crew
dispatch` needs nothing installed in the dispatched repository; commit the plan
before dispatching. A goal containing `;` is not one deliverable. A node needs
no `--write-path` for source or test files, because a run may change any file in
its repository; declare one only for an exclusive kind — a plan document, a
cumulative evidence record, generated state, a figure topic directory, a
dependency lock, a generated or binary receipt, or a directory claim. Every
refusal answers with a JSON document on stdout carrying `error` and `detail`.

`--input <path>` names a file the node reads to do its work, resolved against
the dispatched repository, and dispatch is refused with the path when the
repository does not hold it — a fit is not started on constants nobody has.
A node whose declared write paths match a `model_paths` glob the project
declares is
building a model, and states in `--compares-with` the measurement or reference
its result is checked against, or `none-exists: <the search that established
it>`. Stating neither is reported with the admission findings beside the
contract properties.

Dispatch ensures one live producer before creating a worktree. Peer scopes come
from live pointers in the same project and repository, and a claim is compared
only for the paths a textual merge cannot reconcile: a source or test file in
common is dispatched, while a claim on an exclusive path — a plan document, a
cumulative evidence record, generated state, a figure topic directory or a
dependency lock — is refused before creating a worktree, naming the owning run.
`--peer <other-node>=<their-paths>` is optional, to supplement peers
with no live pointer yet. `--no-watch` is the explicit exception for a
synchronous one-off; it records the arming command, the watcher liveness and the
unattached session on the live run and its promoted ledger record. Use
`scripts/worktree_fleet.py` for deterministic worktree creation and cleanup.

Cleanup is conservative: remove a worktree only after it is clean and its commit
is reachable from the integrated primary branch.

#### Locally served worker routing

Do not dispatch background work to an orchestrator lane: it runs the
orchestrators; background work there costs orchestrator capacity, and
saturating it stops every session rather than one node. Use the
[lane-routing reference](references/lane-routing.md) before selecting a lane.

The lane is the picker's to choose: a dispatch that names no lane is routed by the picker, which picks the family and model or holds the node, and a lane a coordinator names is never overridden. Naming a lane is the exception, not the default — a request to use local workers, an exact declared level, a constrained metered lane, or a node that needs no decision may name `--local`, which selects the backend named by `local_backend` and refuses when it is unset; it costs no metered quota. Reviews stay off metered lanes through `review_excluded_backends`, so an unnamed review runs locally or holds. The context-fit refusal rejects a node exceeding the lane's window before
a worktree exists, rather than the node dying mid-run. The node still gets a
worktree, a manifest, a gate and a ledger record.

#### Refusals the tool raises

| Failure | Exit | Remedy |
|---|---:|---|
| `success` | 0 | Continue with the returned launch contract. |
| `success`, `queued: true` | 0 | Leave it; the admit service launches it when a slot frees. |
| `request-error` | 1 | Correct malformed options and retry. |
| `not-dispatchable` | 2 | Repair the node contract named in `validation`. |
| `budget-hold` | 3 | Keep the node ready; retry after the reported reset. |
| `plan-unavailable` | 4 | Commit the plan before dispatching. |
| `competence-refusal` | 5 | Route the node to a backend meeting the capability. |
| `unreconciled-runs` | 6 | Reconcile each reported run, or set the waiver. |
| `scope-conflict` | 7 | Only an exclusive path conflicts: a plan document, a cumulative evidence record, generated state, a figure topic directory, a dependency lock, or a directory claim. Wait for that path's owning run, or re-dispatch on another path; a source or test file never raises it, because concurrent edits meet at the merge. |
| `watcher-required` | 8 | Arm the `attach_line`; use `--no-watch` only deliberately. |
| `member-in-flight` | 9 | Wait for the named run to reach a terminal phase. |
| `queue-full` | 75 | The project holds `queue.max_requests` queued requests across its sessions; a dispatch past the bound is refused naming that bound. |
| `lane-paused` | 75 | The lane's gate is paused; nothing was queued. |

Read the JSON document rather than inferring a refusal from an empty stream.
Remedies, the carrier rules and the `--brief` contract are in
[references/worker-protocol.md](references/worker-protocol.md).

#### The crew surface — MCP owns reads, the CLI owns actions

```text
reckon crew attach --run <id> --task <task-id>
reckon crew budget --lift --group <group> (--multiple <m> | --drain-by <time> | --uncapped) [--global | --session <id> | --for-project <name>] [--from <time>] [--until reset|<iso>|<duration>] [--clock seven_day|five_hour] --reason <why> [--pretty]
reckon crew budget --lift --clear --group <group> [--session <id> | --for-project <name>] [--id <lift>]
reckon crew budget --list [--group <group>] [--pretty]
reckon crew check --manifest --run <id>    reckon crew check --review (--run <id> | --record <path>)
reckon crew census [--apply]    # Lists reckon processes whose recorded owner is dead; with --apply, stops exactly those, printing each.
reckon crew complete --run <id> --gate <verdict> --commit <sha> --outcome <text> --tests-added <n> --scope-changed
reckon crew decision record --record <file>    # records one question for the lead with its owning session, recommendation and the work it holds; read them back through `crew(view="decisions")`
reckon crew decision answer --id <decision> --answers <json-or-file> [--by <who>]    # answers one raised decision per run record — adopt the work into a named live session or retire it — so the work it held is released rather than left orphaned
reckon crew decision present --session <session> [--project <project>]    # holds every open decision for one presenting session and returns them as choices, largest held work first, each with its repository, session, plan and section, its context, its options recommendation-first and what the answer releases; a decision another session is presenting is named with its holder
reckon crew decision choose --id <decision> --option <value> --session <session> [--note <note>]    # records the lead's answer to one presented choice; the presenting session claims a choice before it is shown, so a second session is handed only what the first did not take
reckon crew decision release --session <session> [--id <decision>]    # gives up presentation claims the session did not answer, so another session can present them
reckon crew declare-gate --run <id> [--project <project>] [--command "<suite command>"] [--partition <partition>]    # names the suite command and partition a run's own gate arms ran with, when they differ from the project's armed command
reckon crew directory --project <project> --run <id> --node <node>
reckon crew dispatch --project <project> --plan <slug> --section <section> --role <role> --node <node> --goal <goal> --done-when <measure> --write-path <path> --regenerate-path <path> --input <path> --compares-with <measurement> --peer <other-node>=<their-paths> --time-budget <duration> --session <session> --set <override> --dry-run --member <member> --manifest <path> --allow-unreconciled-runs --no-watch
reckon crew discard --run <id>    reckon crew drain --project <project> --leave <id>=<disposition>
reckon crew follow --project <project>    reckon crew gc
reckon crew gate (--pause <reason> | --open) [--pretty]    # prints the shared gate document before and after the change
reckon crew hold --run <id> --reason <why>    # holds a delivered run out of automatic promotion and landing; `reckon crew release --run <id> --reason <why>` hands it back to the lander
reckon crew member add    reckon crew member list --project <project>
reckon crew observe --run <id>    reckon crew budget --check --project <project> --role <role>
reckon crew pick --project <project> --role <role> --spec-level <level> --goal <goal> --done-when <measure> --replay <n> --outcomes --since <ISO> --all-projects --checkout-path <path>    # reads routing state or outcome history, dispatches nothing
reckon crew placement --ensure --session <session> --project <project>
reckon crew promotions [--window <seconds>] [--pretty]    # reports the promotion queue's waiting count, oldest wait and drain rate, so a coordinator can tell whether it is draining
reckon crew queue edit --run <id> [--brief <file>] [--done-when <measure>] [--write-path <path>] [--time-budget <duration>] [--backend <backend>] [--model <model>] [--project <project>] [--pretty]
reckon crew queue reprioritise --run <id> --priority <integer> [--reason <why>] [--project <project>] [--pretty]
reckon crew queue drop --run <id> [--reason <why>] [--project <project>] [--pretty]
reckon crew record-merge --run <id> --merge <sha> --reason <why>    # records the primary-branch commit that carries a run's reviewed head because a hand merged it rather than the landing pass
reckon crew recover    reckon crew resume --run <id> --backend <backend> --model <model> --reason <text>
reckon crew repair --run <id> --status <verdict> --reason <text>    # replaces a manifest's status word, keeping the file as delivered
reckon crew repair --review --run <id> --record <path> --set <field=value> --reason <text>
reckon crew resume --run <id> --advice <text>    reckon crew resume --ready --project <project>    reckon crew resume --run <id> --reopen --write-path <path>
reckon crew review --project <project> --plan <slug> --rubric <rubric> --session <session> --local --answer <finding> --acted --note <what-changed> --declined <reason>
reckon crew shadow    reckon crew stop    reckon crew watch --stop --project <project>
reckon crew supersede-review --project <project> --run <id> --reason <text>    # call it when a promoted row's review block names another round: it appends a correction the readers honour and leaves the recorded fields in place
reckon crew verify-gate --project <project> --run <id> --checkout-path <path>
reckon crew watch --project <project> --stall-window <duration>
reckon crew view <name> [--project <project>] [--since <iso>] [--until <iso>] [--fields <block>] [--pretty]    # the one transport for every crew read view the crew MCP tool serves: summary, flight, live, scopes, drain, queue, records, ledger, budget, lanes, routing, directory, fleet, runs, obligations, velocity, scores, plan-review, findings
reckon crew widen --run <id> --write-path <path>
reckon flight --project <project>    reckon audit-doc    reckon crew suite
```

#### Dispatch, then branch once

`reckon crew dispatch` is one call for every backend: state what the node is;
reckon resolves how it runs. Branch once, on the returned `launch` kind:

| `launch` | What you do |
|---|---|
| `cli` | run it in the foreground, then `reckon crew observe` |
| `in-harness` | dispatch your own delegation primitive, then `reckon crew attach --run <id> --task <task-id>` |

An in-harness run has no spawned process; continue, answer or cancel it through
the attached harness task/session. Never dispatch a member that already owns a
non-terminal live pointer, and never treat an absent budget signal as
exhaustion.

## Decide between nodes

At each landing read the diff for design, not only for scope: a new helper
beside an owner, a wrapper over a mechanism that should have been extended, a
widened surface. Then choose exactly one of three: accept and record; re-brief
the next node; or re-plan the section and say so in the plan. Nothing is
dispatched on an unverified or undecided landing. Treat a provider refusal or an
idle worker without a report as a resume, not a failure: inspect its recorded
deliverables first.

## Integrate

Immediately after EACH `reckon crew complete`, review the worker's authored
record and merge it: the landing is a review of an authored record, not a
transcription of a manifest — read it, and may edit or append to it. Workers
author their own landing record in the same beat. A per-node evidence fragment
is optional: write one only when you have a negative result or a mechanism that
does not fit a landing line, and a routine landing writes none, so the landing
line is the whole prose account of the node. When you write one, place it as
follows. Write your landing record to your own fragment path and never to the
plan: your evidence anchor to your scope's fragment under
docs/evidence/fragments/<plan>/<node-id>.html, and
exactly one `landing:` line in your manifest in place of a plan edit. The
fragment goes into your final commit; promotion lands the `landing:` line on
your plan section. Nothing splices a fragment into the plan's landed record:
that record is synthesized once at closure and links the fragment from your
node's row without reproducing its text. Never mutate the shared project
index, sprint state, or a
plan other than the one you are landing against. Do not edit the plan-version or
plan-modified meta lines: every worker touching them makes every merge conflict
there. Dispatching an unrelated ready node is outside this freeze.

Land the reviewed head with `reckon crew merge --project <project> --head <sha>
--message <subject> --body <text>`. It builds the merge out of objects with
`merge-tree` and `commit-tree` and moves the branch with a fast-forward: it
touches neither the index nor the working tree, so a concurrent promotion that
wins the `index.lock` race cannot leave the merged files staged for a hand
repair. A held lock or a moved HEAD is retried, and a conflicting head is
refused with nothing written. Pass `--candidate <sha>` to land a merge commit
already built, whose parents must be the pinned HEAD and the head, so the tree a
measured population reviewed is the tree that lands.

The push is the one step that can fail after the branch has moved. When it
does, the verb reports the landed merge commit and the base and exits with a
status distinct from a refusal: the merge is in place and only the push is
outstanding, so rerun the same head to push — it finds the merge already in
HEAD and does not build a second merge. A compute node refuses GitHub SSH on
port 22, so the push retries over the port-443 route, the caller's
`GIT_SSH_COMMAND` or the stated fallback `ssh -o Hostname=ssh.github.com -o
Port=443`.

The landing beat ticks a section rather than collapsing it, and leaves the
section body as authored: the tick records completion without moving the design
out of the page. It is three `edit_plan` ops, not a hand edit:
`{op:'append_evidence', plan, anchor, title, body}` writes the node's anchored
record into the cumulative landing record; `{op:'set', path, value}` sets the
section's declaration to `done`; and `{op:'append', target, item}` writes a
`c-close-<section>` comment on that section carrying the result and a link to the
evidence, all in one call. Nothing resolves a link inside a comment body, so
write the project-absolute href
`/<project>/evidence/archive/<plan>-landed.html#<anchor>` into the comment, with
the `anchor` that `append_evidence` writes.

```python
edit_plan(project="<project>", slug="<slug>", ops=[
  {"op": "set", "path": "commits", "value": <...sha appended once>},
  {"op": "append", "target": "comments", "section": "<section-id>",
   "item": {"id": "c-<ts>", "who": "reckon-build", "when": "<iso-now>",
            "body": "gate <gate-name> <verdict>; section <closure-state>"}}],
  expected_version=state["version"])
```

Do not set `impl`: on a plan with section declarations it is derived on every
read, effort-weighted over the section records when they cover every
declaration, otherwise sections declared `done` over those declared `done` or
`implementable`. The store refuses a `set` in both cases. It moves only when a
section is ticked, so a node that
lands without closing its section leaves it unchanged. After ticking a section, its `section_declarations` entry reads `done`; a
section comment records a landed node, not completion, so a node that
does not close its section leaves that followup open — never wait for section
closure to record earlier nodes. A project's declared suite holds a lighter
promotion: `reckon crew suite run --project <project>` runs it under its budget
and records the result, and `reckon crew suite waive --project <project>
--reason "<why>"` records the waiver that lifts the hold.

<!-- landing-beat-examples -->
```json
[
  {"op": "append_evidence", "plan": "my-plan", "anchor": "s2-data-prep",
   "title": "§2 — data prep pipeline landed",
   "body": "<p>Built <code>src/data_prep.py</code>; 11,237 shots in 3h12m; eval MAE 0.04.</p>"},
  {"op": "set", "path": "section_declarations.s2", "value": "done"},
  {"op": "append", "target": "comments", "section": "s2",
   "item": {"id": "c-close-s2", "who": "reckon-build", "when": "2026-06-24T00:00:00Z",
     "body": "<p>§2 landed: built <code>src/data_prep.py</code> (commit <code>abc1234</code>); 11,237 shots encoded in 3h12m; eval MAE 0.04. <a href=\"/my-project/evidence/archive/my-plan-landed.html#s2-data-prep\">evidence</a></p>"}}
]
```

If the node also closes its section, include the driving-followup resolution in
the same `edit_plan` call and tick it too: append the evidence, set the
declaration to `done`, and append the `c-close-<section>` comment.

### 5. Verify every worker

Verify each finished worker before integration or releasing a dependent node:
read its manifest, confirm its commit and a clean worktree, compare `git show
--stat` with declared scope, open the named gate log, then read the diff by
anomaly. Fold final stream state with `reckon crew observe --run <id>` and
promote only with `reckon crew complete --run <id> --gate <verdict> --commit
<sha>` after the evidence is coherent. The live classifier reads the manifest's
recorded status. Dispatch a test worker and audit its compact result manifest
before releasing a dependent node — the implementing worker's own gate is not
independent evidence. Read the obligations view,
`crew(view="obligations", session=<session>)`, as part of this and work it to
empty, or acknowledge each item with `reckon crew ack`, before the turn ends; a
non-terminal in-flight run with no process is not a completed fleet.

A live worker that needs one more instruction before it ends takes it through
`reckon crew tell --run <id> "<message>"`, which writes the message into the
run's inbox for delivery at its next tool call; the reply reports
`queued_for_next_tool_call`, and only the run's own receipt shows it arrived.
A message to a run that has ended is refused, naming the channel that reaches
a stopped worker instead.

### 5b. Read what the worker produced

A passing gate the implementing worker wrote and ran against its own diff
measures internal consistency, not correctness, so every landing is read before
integration and release. Run the cheap checks in yield-per-second order, then
read the diff by anomaly at a depth set by blast radius × mechanicalness. The
practice lives in [references/worker-verification.md](references/worker-verification.md).

### 5c. A long coordinator gate runs through `verify-gate --command`

When you re-run a gate yourself at the integrated head — a whole-suite
re-measure, or a focused gate that takes most of an hour — run it as
`reckon crew verify-gate --command "<the command>"` rather than typing the
command into a shell. That verb and `reckon crew suite run` both write a
durable gate record when the gate starts and complete it with the exit status
when it ends, so your own pane shows the gate running and since when. A gate
started by hand writes nothing, and a pane with no worker row and no gate row
reads as an idle session rather than as one blocked on its own check.

## Close

Close the section when its deliverable is in the tree, not when its last sliver
promoted. A worker does not close its own node: it must not resolve its own
driving followup, must not set the plan's terminal status, and must not move
its section's declaration, because only the coordinator observes the other
nodes — a worker knows its node landed, not whether the section closed. The
manifest's `status:` line is the worker's own verdict: write it `complete`,
`blocked` or `failed` when you finish, which reports your node and never
closes the plan. Re-triage open followups after every landing beat;
manifest `outside_scope` entries enter the same triage loop as open plan
followups. Folding is the default: work found beyond a node becomes a plan
section, or an instruction in the next dispatch's prompt, and never a followup.
A review reports such work as a `non-blocking` finding, disposed `folded` into
the node that carries it or `exempted` with its reason; a worker records it in
the manifest's `outside_scope` field. Re-triage until a complete pass finds
nothing foldable — a fixed pass count is not the termination condition.
Continuation closes at THREE altitudes: classify every `outside_scope` entry,
keep same-plan sections active on the plan, and report the sprint altitude from
`feeds_sprints` rather than from memory.

An exempt open followup records which exemption it claims: `authority-required`
(spend, an outward-facing effect, or an irreversible action), `dissent-reopen`
(asks to reopen a locked decision), or `foreign-owner` (work belonging to a
different plan or repository). Do not set `shipped` or `done` while a foldable
followup is open. Every stored followup prompt and user-facing handoff is one line:
`/reckon-build <slug> [§n]`. The live plan owns all semantic guidance. Report
what changed, what remains and why.

## One producer for the project, one follower for your session

A producer turns project pointer changes into transitions; a follower delivers
this session's transitions. That producer is not your wake-up.

**Session-host delivery comes first; arming the follower by hand is the
fallback.** Where a session host runs — on Claude Code, with the
`reckon-crew-host` plugin linked — dispatch arms the follower for you: the
payload's `watch.delivery` reads `host`, and **nothing re-arms it**, because the host
holds the follower for the life of the session. A second arming there would
double-deliver, so do not open one: confirm `session_attached`, not merely
producer liveness, and let the host's delivery stand.

**Where no session host delivers the follower, arm it yourself** — a Codex
session, a Claude session without the plugin, and a `-p` session, in which
Claude Code starts no plugin monitors. Arm the payload's `attach_line` —
`reckon crew follow --project P --session S` through the host's per-line
primitive named in `references/orchestrator-harness/<harness>.md` — and re-arm
when that primitive ends. The follower produces lines, not an exit; a shell must
never be used as a wake-up. The Monitor fallback's lifetime is `--lifetime 29m`, except in
a `-p` session, where the primitive is ended at ten minutes and it is
`--lifetime 9m`.

`delivery` reading `monitor` is what tells you the host did not deliver the
follower and the fallback is yours. Exactly one monitor per session. A session
arms and attaches exactly ONE monitor, one per session. A second follower on the
same session is a defect, not redundancy. To watch more than your own runs, name
them on the one follower with `--observe-session`. Never arm a second follower.

**The monitor is how you track work; a shell is the exception.** Your pane
draws every transition of every run your session owns, and the station keeps it
current, so watch the pane rather than polling. Reach for a shell to track work
only where the pane cannot answer: a gate or job you started by hand, a log the
pane does not carry, or a run the pane reports wrongly (and then report that as
a monitor defect). A loop that re-reads pointers, `squeue` or a run directory on
a timer is the pattern this replaces.

**Reading a row.** Each row is one transition:

```text
14:01:20  implement  follower-outl…ing-shell-s134  in review → delivered  1h57m   1w  0n  3d  0q   72.3 tok/s  <model>  high
```

- **time**: when the transition was observed, in local time.
- **role**: `implement`, `review`, `investigate`, or the kind of a fleet event
  (`limit` for a budget reset or lift, a gate row for a coordinator's gate).
- **job**: the node id, elided in the middle to fit.
- **from → to**: the pane's words. `new` on the left means this pane had not
  drawn the run before. A leading `[replay]` marks a row written before the
  pane attached: history, not news.
- **age**: how long the run has existed.
- **counters**: your session's totals across every project at that moment.
- **rate, model, effort**: the worker's generation rate and its routing, added
  only where the pane has room.

**The pane words**: `queued` (waiting for a lane slot), `waiting` (held on an
upstream section, a pause, a declared condition, a held refusal, an
interruption or a readiness: work that lifts on other work rather than on
you), `working` (dispatched, starting or running, and a coordinator's own gate
or a lift or reset row), `in review` (delivered, and its review is running),
`delivered` (finished and waiting to be promoted and landed), `help` (stopped
until you act: blocked, failed, stalled, stopped, unreadable, or refused at
admission), `landed` (promoted, recorded, or a lift ended), `dropped`
(withdrawn, discarded or departed), and `seat moved` (the producer moved to
another node). `waiting` therefore holds four states besides the declared
waits: `blocked-upstream`, `held`, `interrupted` and `ready`.

**The counters**:

- `w`: live implementation work: runs dispatched, starting or running, apart
  from review runs, and including a delivered run whose review sent it back to
  a repair round that is running now. Your session is doing work while this is
  above zero.
- `r`: live review work: review runs dispatched, starting or running. Read it
  beside `w`, so a session whose only live run is a review reads as reviewing
  rather than as idle.
- `h`: help: runs stopped on your move, and nothing else. Read `crew view
  obligations` for the command each one needs.
- `d`: delivered and not yet landed. A delivered run must not sit: promote and
  land it, or answer the review that holds it. A `d` that stays above zero with
  `0w` is a stalled session, whatever else is quiet.
- `q`: queued or waiting, including held requests, an interruption and a
  readiness: work that will start without you once its slot, its upstream or
  whatever interrupted it frees.

What the counts mean together: `0w 0q` with `h` or `d` above zero means
nothing moves until you act. A count that stays put while `w` is above zero is
a worker to observe with `crew observe`, not a pane to restart. The rows do not name the runs behind
a count. Take names from `reckon crew view obligations --project P --session S`,
where each row carries the run and the command that answers it.
See `references/sprint-orchestration.md` §17.

## Concurrency — the router gate is the bound; the queue holds the rest

The local lane's one concurrency bound is the serve's router gate (its width,
12 on 14 November): requests past it wait in the router's queue and hold no
card. Reckon launches a queued request's worker as soon as the admit service
reaches it, and the launched worker waits on the router, so a deep queue is
how the cards stay full overnight and after coordinators stop. Do not ration
dispatch to the running count, and do not hold work back because the lane
looks full.

- **Queue, then steer.** Queue every implementable section of a plan you own
  in one whole-plan `crew dispatch --plan <slug>` (a `crew dispatch --batch`
  only for fields a section lacks), waits declared, and steer it with
  `crew queue edit`, `hold`, `release`, `reprioritise` and `drop`. A dispatch
  that answers `"queued": true` is done; leave it.
- **Priority moves a request forward, not past the gate.** Use
  `crew queue reprioritise --priority <n>` for work others wait on (a plan
  review that gates a whole plan, a fix the lead marked priority).
- **The fleet node's cores are reported, not enforced.** A worker waiting on
  the router holds no core. The reservation roster (80) guards memory against
  a runaway launch only.
- **Codex launches at once when its lane is open.** A dispatch the picker
  routes to codex, or one naming it, starts immediately rather than queueing,
  so it is the escape hatch for urgent work. A codex request that was queued
  does not yet launch by itself; launch it by hand through the admit verb's
  single-run form.
- **"Needs you" on a queued row is not a launch.** Trust the pointer: a
  `phase: queued` pointer with no pid has not started, whatever the monitor
  draws.

Every dispatch still gets a disposable worker; reuse the members a project
already has and register none.

### Priority: set it on what others wait for, change it while it waits

Admission is fair across sessions: each launch goes to the session using the
least of the lane. Within your own session the queue launches, in order:

1. the review of a delivered run, because it lets that run land, and two
   reviews are ordered by the points their runs carried, highest first;
2. any request that has waited 30 minutes, so nothing starves;
3. requests carrying a priority, highest first;
4. the rest in roadmap order (critical path, then sprint order), then oldest.

Give a priority to every request whose launch others wait on, with a reason:

| Priority | Use it for |
|---|---|
| 90–100 | work the lead marked priority; a fix that unblocks other sessions; a plan review that gates every queued section of a plan |
| 60–80 | the critical-path section the next wave waits on; a repair round; a review your landing waits on |
| 30–50 | an ordinary section you want ahead of plain roadmap order |
| unset | everything else: the roadmap orders it |

```text
reckon crew queue reprioritise --run <id> --priority 90 --reason "gates every queued section of the plan"
```

Any priority sorts ahead of every request without one, so a low number does
not push work back. To defer work, hold it.

**Change it in flight.** A priority is stored on the request and read on every
admission pass, so raise or lower it whenever needs change while the request
waits, queued or awaiting its upstream. The points a run launched with carry to
the review composed for it and to its promotion request, so both queues order by
them — and a delivered run can be raised with the same verb while it waits to
land, so its review and its promotion move ahead. A raise on a delivered run
costs the session its points once, whichever record carries them: while the
review is still queued it is the review that is charged, and the charge returns
when the run lands or is discarded.

```text
reckon crew queue reprioritise --run <delivered-run-id> --priority 90 --reason "this run's landing gates the next wave"
```

**Take work out of the queue when it is no longer wanted.**

- `reckon crew queue hold --run <id> --reason <why>` pauses one request, or
  every request of a plan, and `reckon crew queue release` restores it with
  its place kept.
- `reckon crew queue drop --run <id> --reason <why>` removes a request for
  good: wrong, superseded, or descoped by the lead. Record the descope on the
  plan in the same beat.
- Never `crew discard` a queued request to re-dispatch it. That only loses its
  place. Change it in place with `reckon crew queue edit`.

## Advisory fleet-size guide

This table is advisory: it shapes the active fleet, never whether to delegate;
none of them is a slot pool.

| Items | Strategy |
|---|---|
| 1 | One worktree worker |
| 2–8 independent | Parallel worktree fleet when workers are available |
| > 8 | Reader fan-out followed by one synthesis/integration owner |
| Cross-cutting / strategic | One highest-capability worker |

## The fences and the summary reflex

### 4e. The summary reflex — what, why, how, when

Report at dispatch, at completion, when a wave is held, and when micro-planning
the next step: four lines, one per axis, at most two lines each.

```text
Dispatching wave 2 — 3 workers
WHAT   §3 dispatch primitive (impl-a) · §4 observation (impl-b) · §5 docs (impl-c)
WHY    §3 unblocks §4 and §5; all three read the §2 contract; edits meet at the merge
HOW    detached worktrees, scopes below, manifests on disk
WHEN   ~20 min each; gate g-end-to-end closes the wave — §6 stays shut until it passes
```

`WHAT` names nodes and artifacts; the `WHY` axis carries that gate's evidence —
at completion or a hold it carries the figure; `HOW` carries runtime and
isolation facts only; `WHEN` gives a duration and names the gate that closes the
wave, or the reset that lifts the hold.

### 4b. The gate fence — work does not cross a closed gate

Authored here and nowhere else. Read computed gate state for the plan through
`read_plan` and `roadmap`: use the returned `blocking` and `gate_blockers`
rather than reconstructing verdicts from prose. Read the resolved `gates.enforce`
through `crew(project, view="flight")`: strict enforcement refuses a closed gate,
while advisory enforcement records a warning. Under strict enforcement, refuse
to dispatch work behind the gate until its measure has produced evidence. Name
the gate in the `WHEN` axis before the work starts.

### 4c. The budget fence — a ready slot does not open into a spent quota

Authored here and nowhere else. Run `reckon crew budget --check --project P
--role implement --role review` before opening a wave and refuse to open one on a
backend whose headroom is spent. It reads the budget signal earlier runs already
recorded, so it spends nothing. Four properties hold: a hold is not a failure
(nodes stay ready); a hold is per-backend; Unknown never holds, because absence
of a signal is not exhaustion; a hold is never silent. Resuming a held wave
without a human is a host capability documented in
`references/orchestrator-harness/<harness>.md`.

A full local lane is not a budget hold, and you do not wait it out. Dispatch
every ready node through the picker. A dispatch the lane holds is stored as
queued, and the `reckon-admit-local` fleet service launches it when a slot
frees.

- **Recognising queued work.** A queued dispatch exits 0 with `"ok": true,
  "queued": true`, a `run_id` and a `position`. A `lane-paused` result at exit
  75 is a paused gate and queues nothing.
- **Leaving it alone.** Never discard a queued run to re-dispatch it.
- **The limit.** A project holds up to `queue.max_requests` queued requests
  across all its sessions (500 by default, a flight setting). A dispatch past
  the bound is refused with `queue-full` at exit 75 and names that bound.
  Dispatching the same project, plan, section and node again returns the
  existing request.
- **Timing.** Never poll `lane.json` to decide when to dispatch.
- **Picker holds.** When Jev holds a node and the local lane was among its
  offered candidates, the node continues on local and launches or queues. A
  composed review also queues, with its brief kept. Only a hold that offered no
  local candidate still exits 3 (`budget-hold`). Re-dispatch it when one of
  your own runs completes.

#### The pace hold, its reserves and `releases_at`

The hold is a burn test on a declared budget group, an account-wide wallet
shared by every session. A group is held while its burn — utilisation over
elapsed fraction of the window — stands above its configured `pace_multiple`.
The hold names *when it releases* rather than the window's reset: for the
seven-day clock, `pace_hold` returns `releases_at` = the week start plus
`utilisation / pace_multiple` of the week, assuming no further spend, and the
hold's reason prints that instant in place of the reset. So a group reading
0.21 / 1.1 of its week releases in about ten hours, not in six days. Three
reserves withhold the rest of the window from a fresh dispatch: the resume
reserve (5%), the coordinator reserve (3%) and the bookend reserve
(`bookend_reserve_pct`, default 20%), which stops every role except review and
verify, and is not withheld on a group whose every member
`review_excluded_backends` lists, because the review role it is sized for can
never run there. Read the group's position through `crew(project,
view="budget")`.

#### A lift raises one group's pace and ends by itself

When the lead has decided to spend a window ahead of pace, grant a lift rather
than bypassing the picker. A lift raises one declared group's pace multiple or
removes the hold, is visible to every coordinator, and lowers itself with no
process to remember it. `reckon crew budget --lift --group <group> --multiple
<m> --reason "<why>"` raises the multiple; the `--drain-by <time>` form takes a
target time instead and spreads the remaining budget evenly from the utilisation
recorded at grant to 100% at the target, clamped to the window's reset;
`--uncapped` removes the pace hold for the scope. All three release the three
reserves for the group, so it may spend its whole window, and all three end by
themselves. Scope is `--global` (the default), `--for-project <name>` (repeatable), or
`--session <id>`. A project lift covers every dispatch of that project,
including future sessions; a session lift covers only that session. The most
specific scope governs: session over project over global, regardless of grant
order. Naming several projects writes one independent `project:<name>` record
per project with the same reason. For example, a request to lift 10,000 credits
for one project becomes `reckon crew budget --lift --group <group>
--for-project <name> --credits 10000 --reason "<why>"`. The credit cap measures
account balance drawn since grant across all sessions, and each lift row reaches
only its project's panes. A lift may start later with `--from <time>`, inert
until then. The
grant is refused inside a fenced worker, whose environment names its run, so a
worker cannot lift its own budget; the `--reason` is recorded verbatim; and a
multiple must exceed the configured one and not exceed `budget.lift.max_multiple`.
`--until` (default `reset`) names the lift's end, `--clock seven_day|five_hour`
the window it is anchored to, and `--from` uses an ISO time or a duration.

A lift ends on any of four conditions, each read at the moment of use rather than
run by a process: the clock's reset is observed (the reading's `resets_at` moves,
or utilisation falls below the figure recorded at grant); the stated end time is
reached; the hard ceiling `granted_at + budget.lift.max_hours` is passed; or it is
cleared. `reckon crew budget --lift --clear --group <group>` revokes the group's
governing lift, `--for-project <name>` clears that project's lift without
affecting other projects, `--session <id>` names a session's lift to clear, and `--id
<lift>` revokes one exact record, refusing an id whose lift belongs to another
group. `reckon crew budget --list [--group <group>]` lists active and recent
lifts as JSON, newest first; ended lifts are kept as history.

### 4d. The closure fence — a session does not end into available work

Authored here and nowhere else. The obligations view is the inbox:
`crew(view="obligations", session=<session>)` lists every duty this session still
owes; work it to empty, or acknowledge each item with `reckon crew ack --run
<run-id> --reason "<why>" --until <iso-time>`, before the turn ends. The
installed hook refuses a Stop while an item is unacknowledged. The models view
accepts `refresh=True`; acknowledge one model notice with
`reckon crew ack --notice <notice-id> --reason "<why>"` or
`crew(action="ack", notice_id=<notice-id>, reason="<why>")`, without `--until`.
Before the closing
summary, run the followup drain, call `crew(project, view="drain")`, write all
three figures into the ledger, and read them back:

```text
rows: N   foldable-remaining: 0 unreconciled-runs: 0 executable-remaining: 0
```

A row with no disposition is an unfinished drain; a row marked `folded` with no
node id is a stop with paperwork; a session does not end while
`foldable-remaining`, `unreconciled-runs` or `executable-remaining` is nonzero.
Record a deliberate pointer remainder with `reckon crew drain --project
<project> --leave <run-id>=<disposition>` using `handed-off` or `still-working`.

## Cross-references

- [references/coordinator-reference.md](references/coordinator-reference.md) —
  the former skill body, whole, for detailed mechanics.
- [references/worker-protocol.md](references/worker-protocol.md) — the task
  contract, fences, manifest and escape hatch; read only when hand-composing.
- [references/worker-verification.md](references/worker-verification.md) — the
  untrust checks and the anomaly read.
- [references/sprint-orchestration.md](references/sprint-orchestration.md) — the
  full orchestration reference for a session composing a delegation by hand.
- [references/conditional-guidance.md](references/conditional-guidance.md) —
  dispatch lifecycle, follower mechanics, and prerequisite diagnosis.
- `references/orchestrator-harness/<harness>.md` — what the host lets the
  coordinator do: watch the fleet, wake on completion, self-schedule, and budget
  visibility. Read the one you run inside.
- `reckon-edit/SKILL.md`, `reckon-create/SKILL.md`, `reckon-status/SKILL.md`,
  `reckon-roadmap/SKILL.md` — sibling skills.
