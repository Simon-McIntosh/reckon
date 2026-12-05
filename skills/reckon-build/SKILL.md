---
name: reckon-build
description: >-
  Execute a complete Reckon plan, without doing implementation inline. Resolves a project-qualified sprint id, a bare graph
  handle, and `graph:<handle>`. All targets are coordinator-only, a one-node
  plan included: build the execution DAG, delegate every implementation,
  investigation, test, pipeline, and repair node through isolated worktrees by default, audit and integrate worker commits, record outcomes continuously, and
  clean up worktrees. Requests to use local workers, local agents, or local
  dispatch name the lane with `--local` on every dispatch, selecting the backend
  named by `local_backend`. For editing plan text use reckon-edit; for sprint
  state use reckon-sprint.
allowed-tools: Read Write Edit Bash(*) Grep Agent mcp__reckon__read_plan mcp__reckon__edit_plan mcp__reckon__roadmap mcp__reckon__audit mcp__reckon__crew
---

# reckon-build, the coordinator's loop

You coordinate; you do not implement. This core is the queue-first loop, the
refusals the tool raises, and the fences.

## Three targets, one contract
`/reckon-build <slug>` ships the whole plan; `/reckon-build <slug> [§N]` ships one section. `/reckon-build S1` ships the current project's sprint, `/reckon-build <project>:S1` names the project, and `plan:<slug>` or `sprint:<id>` disambiguates unusual identifiers. `/reckon-build <handle>` ships the derived cross-project closure an endpoint carries, and `/reckon-build graph:<handle>` is the unambiguous long form; handles match `[A-Za-z0-9][A-Za-z0-9._-]*'. Only the handle is authored on the endpoint, membership, shipped-of-total, critical path and average width are derived live. A token no live endpoint claims as its handle remains a single-plan target.

`roadmap(project="graph:<handle>", view="raw")` gives the canonical plan-level graph. Report `schedule_override.deferred`.

**All targets are coordinator-only, a one-node plan included.** Every task is a worker node, a one-item wave included. It MUST NOT write product source or tests, run the pipeline, or repair worker code; inline fallback is the reported exception only when no capable worker backend exists. The coordinator checkpoints the DAG, creates worktrees, dispatches, audits, integrates, cleans up and reports. Redrawing a figure the lead is reviewing runs through `reckon-plot`, which owns that loop.

Crew views: `crew(project, view="live")`, `crew(project, view="scopes")`, `crew(project, view="drain")`, `crew(project, view="ledger")`, `crew(project, view="summary")`, `crew(project, view="flight")`, `crew(project, view="records")`, `crew(project, view="budget")`, `crew(project, view="lanes")`, `crew(project, view="models")`, `crew(project, view="runs")`, `crew(project, view="scores")`, `crew(project, view="forgotten")`, `crew(project, view="routing")`, `crew(project, view="findings")`, `crew(project, view="directory)` `crew(view="directory")`, `crew(project, view="queue")`, `crew(project, view="decisions")`, `crew(project, view="review-need")`, `crew(project, view="velocity")`, `crew(view="fleet")` and `crew(view="obligations", session=<session>)`. On `live`, `phase` keeps pointers in one phase and `mine` keeps only the named session's rows.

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
Read the plan, code and prior evidence: every section, decision, follow-up, `plan-depends-on` and deferral of the COMPLETE plan HTML on disk. Call `roadmap(project)` first and require the target in `ready_now`; resolve every error-level wiring finding.

```python
state = read_plan(resource={"project": "<project>", "type": "plan",
                            "id": "<slug>"}, view="raw")
contract = read_plan(resource={"project": "<project>", "type": "plan",
                               "id": "<slug>"}, view="schema")
```

Classify every section against the code as `implementable`, `deferred`, or `done`, then **Persist that DAG-build classification before dispatch** with one version-safe `edit_plan` write to `section_declarations`, mapping every authored section id to `implementable`, `deferred`, or `done`; the store refuses when it is unset. Re-read and require it to match the plan, since omitting it means the remainder is unknown, never zero. Read `view="summary"` before `view="raw"`.

## Queue the whole plan
Queue the whole plan first, before any review is composed or answered; then answer and steer.

Queue every reviewed plan you are orchestrating at its full width: queue all of them in one beat, naming no lane so the picker routes each request, and queue only what you own. Never queue another session's plan, an unowned or superseded plan, or a superseded sprint; name it to the lead instead.

```bash
reckon crew dispatch --project <project> --plan <slug> --session <session>
```

With no `--section` that call queues every implementable section with its done-when, write paths and waits; do not size sections into nodes by hand or write a batch file to queue a plan. A section with a live or landed implement run is skipped and named with it, and `--dry-run` reads the rows. `crew dispatch --batch <file>` only supplies a field a section lacks. The set may include sections whose upstream has not landed. The DAG is the gate: a declared section wait parks its node `awaiting-upstream` until its upstream has passed review and landed, with no further coordinator dispatch, and the queue orders only waits declared in `plan-section-depends-on`.

## Answer reviews as they land
A plan owes one design review, the prior-art and depth search for machinery it could reuse, before its first implementation node begins; a dispatch whose plan lacks one queues that node held with `plan-review-owed` until a stored review has every finding answered. Compose it once:

```bash
reckon crew review --project <project> --plan <slug> --rubric design --session <session>
```

Read it back with `crew(project, view="plan-review", plan=<slug>)`; the reuse map stays in the brief. A stored review must cover the content about to be built, and an edit to a done-when owes one scoped review.

**A coordinator does not compose that content review, and does not waive the gate.** Hand the plan back to its writer; where the writer is unreachable, the producer's backstop composes it. An unanswered review holds a section, not the queue.

Answer findings as they land, acted on or declined with a reason: `reckon crew review --project <project> --plan <slug> --answer <finding> --acted --note "<what changed>"`, or `--declined "<reason>"`. **Answer rather than edit**: held requests release as their review is stored, with no re-dispatch.

The plan is the passing surface: work that changes a plan's product carries its plan; findings go record, commit, dispatch, in that order. A probe, a measurement, a review or an investigation may instead carry a **brief**, `reckon crew dispatch --brief <file>`, meeting the same eight node properties; large inputs travel by reference.

## Shape the wave
The unit of dispatch is the section's deliverable: one node unless two of its parts must run in parallel. Dispatch a node even when a peer names one of its write paths, concurrent edits to one source file are dispatched in isolated worktrees and meet at the merge. Exclusive scope remains only for a path a textual merge cannot reconcile: a plan document, a cumulative evidence record, generated state, a figure topic directory, a dependency lock, or a directory claim.

Read `crew view live` and steer the queue rather than feeding it: `reckon crew view queue --project <project>`, then `reckon crew queue edit --run <id>`, `reckon crew queue hold --run <id> --reason <why>`, `reckon crew queue release --run <id> --reason <why>`, `reckon crew queue reprioritise --run <id> --priority <integer>`, or `reckon crew queue drop --run <id> --reason <why>`.

A node is well-formed BEFORE it is sent: Single goal, Fully specified, Demonstrable, Closed, Scoped, Bounded and Independently verifiable all hold; `reckon crew dispatch --dry-run` enforces the same checks and exits 2 naming every failing property. Dispatch needs nothing installed in the dispatched repository; commit the plan before dispatching it; a goal containing `;` is not one deliverable, and every node needs at least one `--write-path`. Every refusal answers with a JSON document on stdout carrying `error` and `detail`.

Dispatch ensures one live producer before a worktree exists. Peer scopes come from live pointers in the same project and repository, compared only for an unreconcilable path; such a claim is refused before creating a worktree, naming the owning run. `--peer <other-node>=<their-paths>` is optional. `--no-watch` is the explicit exception for a synchronous one-off, recording the arming command, the watcher liveness and the unattached session on the live run and its promoted ledger record. Use `scripts/worktree_fleet.py`; remove a worktree only when clean and committed.

#### Locally served worker routing
Do not dispatch background work to an orchestrator lane: it runs the orchestrators; background work there costs orchestrator capacity, and saturating it stops every session rather than one node. Read [references/lane-routing.md](references/lane-routing.md) first.

The lane is the picker's to choose: a dispatch that names no lane is routed by the picker, and a lane a coordinator names is never overridden. Naming a lane is the exception, not the default, local workers may name `--local`, which selects the backend named by `local_backend` and refuses when it is unset. Reviews stay off metered lanes through `review_excluded_backends`, so an unnamed review runs locally or holds. The context-fit refusal rejects a node exceeding the lane's window before a worktree exists rather than the node dying mid-run.

#### Refusals the tool raises

| Failure | Exit | Remedy |
|---|---:|---|
| `success` | 0 | Continue. |
| `success`, `queued: true` | 0 | Leave it; admit launches it. |
| `request-error` | 1 | Fix options. |
| `not-dispatchable` | 2 | Repair `validation`. |
| `budget-hold` | 3 | Retry after the reset. |
| `plan-unavailable` | 4 | Commit the plan before dispatching. |
| `competence-refusal` | 5 | Route to capability. |
| `unreconciled-runs` | 6 | Reconcile it, or waive. |
| `scope-conflict` | 7 | Only an exclusive path conflicts: a plan document, a cumulative evidence record, generated state, a figure topic directory, a dependency lock, or a directory claim.  |
| `watcher-required` | 8 | Arm the `attach_line`; avoid `--no-watch`. |
| `member-in-flight` | 9 | Wait. |
| `queue-full` | 75 | `queue.max_requests` is the project's bound. |
| `lane-paused` | 75 | Paused; nothing queued. |

Carrier rules are in [references/worker-protocol.md](references/worker-protocol.md).

#### The crew surface, MCP owns reads, the CLI owns actions

```text
reckon crew ack --run <id> --notice <notice-id> --reason <why> --until <iso-time>
reckon crew attach --run <id> --task <task-id>
reckon crew budget --lift --group <group> (--multiple <m> | --drain-by <time> | --uncapped) [--global | --session <id>; also --project <name>] [--from <time>] [--until reset|<iso>|<duration>] [--clock seven_day|five_hour] --reason <why> [--pretty]
reckon crew budget --lift --clear --group <group> [--session <id> | --project <name>] [--id <lift>]
reckon crew budget --list [--group <group>] [--pretty]
reckon crew check --manifest --run <id>
reckon crew census [--apply]
reckon crew complete --run <id> --gate <verdict> --commit <sha> --outcome <text> --tests-added <n> --scope-changed
reckon crew decision record --record <file>
reckon crew decision answer --id <decision> --answers <json-or-file> [--by <who>]
reckon crew decision present --session <session> [--project <project>]
reckon crew decision choose --id <decision> --option <value> --session <session> [--note <note>]
reckon crew decision release --session <session> [--id <decision>]
reckon crew declare-gate --run <id> [--project <project>] [--command "<suite command>"] [--partition <partition>]
reckon crew directory --project <project> --run <id> --node <node>
reckon crew dispatch --project <project> --plan <slug> --section <section> --role <role> --node <node> --goal <goal> --done-when <measure> --write-path <path> --regenerate-path <path> --input <path> --compares-with <measurement> --peer <other-node>=<their-paths> --time-budget <duration> --session <session> --set <override> --dry-run --member <member> --manifest <path> --allow-unreconciled-runs --no-watch
reckon crew discard --run <id>
reckon crew drain --project <project> --leave <id>=<disposition>
reckon crew follow --project <project>
reckon crew gc
reckon crew gate (--pause <reason> | --open) [--pretty]
reckon crew hold --run <id> --reason <why>
reckon crew release --run <id> --reason <why>
reckon crew member add
reckon crew member list --project <project>
reckon crew merge --project <project> --head <sha> --message <subject> --body <text> --candidate <sha>
reckon crew observe --run <id>
reckon crew budget --check --project <project> --role <role>
reckon crew pick --project <project> --role <role> --spec-level <level> --goal <goal> --done-when <measure> --replay <n> --outcomes --since <ISO> --all-projects --checkout-path <path>
reckon crew placement --ensure --session <session> --project <project>
reckon crew promotions [--window <seconds>] [--pretty]
reckon crew queue edit --run <id> [--brief <file>] [--done-when <measure>] [--write-path <path>] [--time-budget <duration>] [--backend <backend>] [--model <model>] [--project <project>] [--pretty]
reckon crew queue reprioritise --run <id> --priority <integer> [--reason <why>] [--project <project>] [--pretty]
reckon crew queue drop --run <id> [--reason <why>] [--project <project>] [--pretty]
reckon crew record-merge --run <id> --merge <sha> --reason <why>
reckon crew recover
reckon crew resume --run <id> --backend <backend> --model <model> --reason <text>
reckon crew repair --run <id> --status <verdict> --reason <text>
reckon crew repair --review --run <id> --record <path> --set <field=value> --reason <text>
reckon crew resume --run <id> --advice <text>
reckon crew resume --ready --project <project>
reckon crew resume --run <id> --reopen --write-path <path>
reckon crew review --project <project> --plan <slug> --rubric <rubric> --session <session> --local --answer <finding> --acted --note <what-changed> --declined <reason>
reckon crew shadow
reckon crew stop
reckon crew watch --stop --project <project>
reckon crew supersede-review --project <project> --run <id> --reason <text>
reckon crew tell --run <id> <message>
reckon crew verify-gate --project <project> --run <id> --checkout-path <path>
reckon crew watch --project <project> --stall-window <duration>
reckon crew view <name> [--project <project>] [--since <iso>] [--until <iso>] [--fields <block>] [--pretty]
reckon crew widen --run <id> --write-path <path>
reckon flight --project <project>
reckon audit-doc
reckon crew suite
```

#### Dispatch
Branch once, on the returned `launch` kind: `launch` cli runs in the foreground and then `reckon crew observe`; `launch` in-harness dispatches your own delegation primitive, then `reckon crew attach --run <id> --task <task-id>`.

An in-harness run has no spawned process; continue, answer or cancel it through the attached task/session. A non-terminal live pointer marks an in-flight run: never dispatch a member that already owns one, and never treat an absent budget signal as exhaustion.

## Integrate
Immediately after EACH `reckon crew complete`, review the worker's authored record and merge it: the landing is a review of an authored record, not a transcription of a manifest, read it, and may edit or append to it. Workers author their own landing record in the same beat. Write your landing record to your own fragment path and never to the plan: your evidence anchor to your scope's fragment under docs/evidence/fragments/<plan>/<node-id>.html, and exactly one `landing:` line in your manifest in place of a plan edit. The fragment goes into your final commit; promotion lands the `landing:` line on your plan section. Never mutate the shared project index, sprint state, or a plan other than the one you are landing against. Dispatching an unrelated ready node is outside this freeze. Do not edit the plan-version or plan-modified meta lines: every worker touching them makes every merge conflict there.

Land the reviewed head with `reckon crew merge --project <project> --head <sha> --message <subject> --body <text>`, which fast-forwards the branch out of objects. A failed push reports the landed merge; rerun the same head, the merge is already in HEAD and is not rebuilt. The push retries over the port-443 route, the caller's `GIT_SSH_COMMAND` or the fallback `ssh -o Hostname=ssh.github.com -o Port=443`.

The landing beat ticks a section: three `edit_plan` ops, not a hand edit. After ticking a section, its `section_declarations` entry reads `done`. `{op:'append_evidence', plan, anchor, title, body}` writes the anchored record, `{op:'set', path, value}` ticks the declaration, and `{op:'append', target, item}` writes a `c-close-<section>` comment carrying the result and the project-absolute href `/<project>/evidence/archive/<plan>-landed.html#<anchor>`. Write the ops with `"path": "commits"` and `"target": "comments"`, body `gate <gate-name> <verdict>; section <closure-state>`.

<!-- landing-beat-examples -->
```json
[
  {"op": "append_evidence", "plan": "my-plan", "anchor": "s2-data-prep",
   "title": "§2, data prep pipeline landed",
   "body": "<p>Built <code>src/data_prep.py</code>; 11,237 shots in 3h12m; eval MAE 0.04.</p>"},
  {"op": "set", "path": "section_declarations.s2", "value": "done"},
  {"op": "append", "target": "comments", "section": "s2",
   "item": {"id": "c-close-s2", "who": "reckon-build", "when": "2026-06-24T00:00:00Z",
     "body": "<p>§2 landed: built <code>src/data_prep.py</code> (commit <code>abc1234</code>); 11,237 shots encoded in 3h12m; eval MAE 0.04. <a href=\"/my-project/evidence/archive/my-plan-landed.html#s2-data-prep\">evidence</a></p>"}}
]
```
If the node also closes its section, resolve the driving followup in the same call and tick it too.

Do not set `impl`: it is derived on every read, effort-weighted over the section records, and the store refuses a `set`. A section comment records a landed node, not completion, so never wait for section closure to record earlier nodes. `reckon crew suite run --project <project>` runs a project's declared suite; `reckon crew suite waive --project <project> --reason "<why>"` records the waiver that lifts the hold.

### 5. Verify every worker
Verify each finished worker before integration or releasing a dependent node: read its manifest, confirm its commit and clean worktree, compare `git show --stat` with declared scope, open the named gate log, and read the diff by anomaly. Promote only with `reckon crew complete --run <id> --gate <verdict> --commit <sha>` once the evidence is coherent. The live classifier reads the manifest's recorded status; a test worker's own gate is not independent evidence. Work the obligations view to empty, acknowledging each item with `reckon crew ack`.

A live worker takes one instruction through `reckon crew tell --run <id> "<text>"`.

### 5b. Read what the worker produced
A worker gate against its own diff measures internal consistency, not correctness: read every landing as [references/worker-verification.md](references/worker-verification.md). Re-run a long coordinator gate as `reckon crew verify-gate --command "<the command>"`, which writes a durable gate record and completes it with the exit status.

## Close
Close the section when its deliverable is in the tree, not when its last sliver promoted. A worker does not close its own node: it must not resolve its own driving followup, must not set the plan's terminal status, and must not move its section's declaration, because only the coordinator observes the other nodes — a worker knows its node landed, not whether the section closed. The manifest's `status:` line is the worker's own verdict: `complete`, `blocked` or `failed`. Re-triage open followups after every landing beat; `outside_scope` entries enter the same triage loop as open plan followups. Folding is the default: work found beyond a node becomes a plan section, or an instruction in the next dispatch's prompt, never a followup; a non-blocking finding folds the same way. Re-triage until a complete pass finds nothing foldable, a fixed pass count is not the termination condition. Continuation closes at THREE altitudes: classify every `outside_scope` entry, keep same-plan sections active, and report the sprint altitude from `feeds_sprints`.

An exempt open followup records which exemption it claims: `authority-required` (spend, an outward-facing effect, or an irreversible action), `dissent-reopen` (asks to reopen a locked decision), or `foreign-owner` (a different plan or repository). Do not set `shipped` or `done` while a foldable followup is open. Every stored followup prompt and user-facing handoff is one line: `/reckon-build <slug> [§n]`. The live plan owns all semantic guidance.


## One producer for the project, one follower for your session
A producer turns pointer changes into transitions; a follower delivers yours. That producer is not your wake-up.

**Session-host delivery comes first; arming the follower by hand is the fallback.** Where a session host runs, on Claude Code, with the `reckon-crew-host` plugin linked, dispatch arms the follower for you and **nothing re-arms it**, because the host holds it. Confirm `session_attached`, not merely producer liveness.

**Where no session host delivers the follower, arm it yourself, a Codex session, a Claude session without the plugin, and a `-p` session. Arm the `attach_line`, `reckon crew follow --project <project> --session S`, through the host's primitive named in `references/orchestrator-harness/<harness>.md`, and re-arm when it ends. The follower produces lines, not an exit; a shell must never be used as a wake-up. The Monitor fallback's lifetime is `--lifetime 29m`, except in a `-p` session, where it is `--lifetime 9m`.

Exactly one monitor per session. A session arms and attaches exactly ONE monitor, one per session. A second follower on the same session is a defect, not redundancy. To watch more than your own runs, name them on the one follower with `--observe-session`. Never arm a second follower.

**The monitor is how you track work; a shell is the exception.** Watch the pane rather than polling: each row is a transition; `0w 0q` with `h` or `d` means nothing moves until you act. Take run names from `crew view obligations`. See `references/sprint-orchestration.md` §17.

## Concurrency — the router gate is the bound; the queue holds the rest
The local lane's one concurrency bound is the serve's router gate: requests past it wait in the router's queue and hold no card, and the admit service launches a queued worker as a slot frees. Do not ration dispatch to the running count, and do not hold work back because the lane looks full.

- **Queue, then steer.** Queue every implementable section in one whole-plan dispatch and steer it with `crew queue edit`, `hold`, `release`, `reprioritise` and `drop`; a dispatch answering `"queued": true` is done.
- **Priority moves a request forward, not past the gate.**
- **The fleet node's cores are reported, not enforced.**
- **Codex launches at once when its lane is open.**
- **"Needs you" on a queued row is not a launch.**

Every dispatch still gets a disposable worker; reuse the members a project already has and register none.

### Priority: set it on what others wait for, change it while it waits
Any priority sorts ahead of every request without one; to defer work, hold it. **Change it in flight.** Use 90–100 for lead-priority work, 60–80 for the critical-path section the next wave waits on, 30–50 for an ordinary section you want early.

**Take work out of the queue when it is no longer wanted.** `crew queue hold` pauses a request, `crew queue release` restores its place, and `crew queue drop` removes it for good, with the descope recorded on the plan.

## Advisory fleet-size guide
This table is advisory; none of them is a slot pool.

| Items | Strategy |
|---|---|
| 1 | One worktree worker |
| 2–8 | Parallel worktree fleet |
| > 8 | Reader fan-out, then one synthesis owner |

### 4e. The summary reflex, what, why, how, when
Report at dispatch, at completion and when a wave is held: four lines, one per axis, at most two lines each.

```text
Dispatching wave 2, 3 workers
WHAT   §3 dispatch primitive (impl-a) · §4 observation (impl-b) · §5 docs (impl-c)
WHY    §3 unblocks §4 and §5; all three read the gate's evidence
HOW   
WHEN   
```

`WHAT` names nodes; the `WHY` axis carries that gate's evidence; at completion or a hold it carries the figure; `HOW` states runtime and isolation; `WHEN` gives a duration and the closing gate.

### 4b. The gate fence, work does not cross a closed gate
Authored here and nowhere else. Read computed gate state through `read_plan` and `roadmap`: use the returned `blocking` and `gate_blockers`. Read the resolved `gates.enforce` through `crew(project, view="flight")`: strict enforcement refuses a closed gate, while advisory enforcement records a warning. Under strict enforcement, refuse to dispatch work behind the gate until its measure has produced evidence; name the gate in the `WHEN` axis.

### 4c. The budget fence, a ready slot does not open into a spent quota
Authored here and nowhere else. Run `reckon crew budget --check --project P --role implement --role review` before opening a wave. A hold is not a failure: nodes stay ready, it is per-backend, Unknown never holds, and a hold is never silent.

A full local lane is not a budget hold. Dispatch every ready node through the picker; a held dispatch is stored as queued and launched when a slot frees. A queued dispatch exits 0 with `"ok": true, "queued": true`; a `lane-paused` result at exit 75 queues nothing. A project holds up to `queue.max_requests` queued requests within its sessions; never poll `lane.json` to decide when to dispatch.

A group is held while its burn, utilisation over the elapsed window fraction, exceeds its `pace_multiple`. A reserve withholds the rest of the window, the bookend reserve (`bookend_reserve_pct`, default 20%); it stops every role except review and verify, and is not withheld on a group whose every member `review_excluded_backends` lists. 

A lift raises one group's pace multiple or removes the hold: `reckon crew budget --lift --group <group> --multiple <m>`, `--drain-by <time>` or `--uncapped`, scoped `--global`, `--project <name>` or `--session <id>. It ends at the clock's reset or the stated end, or on `reckon crew budget --lift --clear --group <group>`.

### 4d. The closure fence, a session does not end into available work
Authored here and nowhere else. The obligations view is the inbox: `crew(view="obligations", session=<session>)` lists every duty this session still owes; work it to empty, or acknowledge each item with `reckon crew ack --run <run-id> --reason "<why>" --until <iso-time>`, before the turn ends. The installed hook refuses a Stop while an item is unacknowledged. Before the closing summary run `crew(project, view="drain")`, write all three figures, and read them back:

```text
rows: N   foldable-remaining: 0 unreconciled-runs: 0 executable-remaining: 0
```

An undisposed row is an unfinished drain; a session does not end while `foldable-remaining`, `unreconciled-runs` or `executable-remaining` is nonzero. Record a pointer remainder with `reckon crew drain --leave <run-id>=<what>` using `handed-off` or `still-working`.

## Cross-references
[coordinator-reference.md](references/coordinator-reference.md),
[worker-protocol.md](references/worker-protocol.md) (read only when hand-composing),
[worker-verification.md](references/worker-verification.md),
[sprint-orchestration.md](references/sprint-orchestration.md),
[conditional-guidance.md](references/conditional-guidance.md),
`references/orchestrator-harness/<harness>.md`, and `reckon-edit/SKILL.md`,
`reckon-create/SKILL.md`, `reckon-status/SKILL.md` and `reckon-roadmap/SKILL.md`.
