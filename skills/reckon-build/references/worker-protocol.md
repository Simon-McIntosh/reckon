# Worker protocol

Read this only when hand-composing a delegation because `reckon crew dispatch`
was not used; dispatch already enforces every rule here.

## The node contract

A node is dispatchable only when all eight hold:

| Property | Test |
|---|---|
| Single goal | One deliverable; joining two with "and" is two nodes. |
| Fully specified | Every input is in the live plan or the node's fences. |
| Demonstrable | Done-when emits evidence: a named test, recorded output, or a numeric result against a bound. An adjective fails. |
| Closed | No decision from outside the node is needed. |
| Scoped | No source or test file is declared; an exclusive path is shared with no concurrent node. This checks exclusivity, not sufficiency. |
| Bounded | The work fits the resolved time budget; if not, split it. |
| Independently verifiable | The coordinator can audit completion from the manifest, `git show --stat` and gate evidence. |
| Spec level | `exact`, `guided` or `open`; an undeclared or unknown level is refused. |

A probe, review or investigation may carry a brief instead of a plan section,
meeting the same properties. Large inputs travel by reference.

## The four fences

1. **Write.** The worktree is writable for mergeable files; a write outside the
   granted paths is refused as a read-only filesystem.
2. **Scope.** A run may change any file in its repository and declares a path
   only for an exclusive kind: a plan document, a cumulative evidence record,
   generated state, a figure topic directory, a dependency lock, a generated or
   binary receipt, or a directory claim. Never write the operator's memory
   directory. Never mutate the shared project index, sprint state, or a plan other
   than the one you are landing against.
3. **Time.** The launch records a deadline and a hard stop. Judge both with
   `date`, write the checkpoint at the deadline before anything else, and
   continue only through a step the manifest named.
4. **Suite.** When armed, the manifest carries `baseline_suite` and `after_suite`
   JSON; promotion measures the pair.

## The record

Exactly one `landing:` line in your manifest is the record of this node, stating
what changed and its measure's figure, and promotion lands it on your plan
section. A per-node evidence fragment is optional: it is not the record and a
routine landing writes none. Write a fragment only for a negative result or a
mechanism that does not fit a comment-based account. Write your landing record
to your own fragment path and never to the plan: your evidence anchor to your
scope's fragment under docs/evidence/fragments/<plan>/<node-id>.html, and exactly
one `landing:` line in your manifest in place of a plan edit. The fragment goes
into your final commit; promotion lands the `landing:` line on your plan
section. Do not edit the plan-version or plan-modified meta lines: every worker
touching them makes every merge conflict there. Every element id in a fragment
begins with the node id.

The manifest's `status:` is your own verdict: `complete`, `blocked` or `failed`.
Anything else leaves the record unreadable and every other field unread with it.
`negative_control_log` is a bare path and nothing else on that line. Before a
terminal status run `reckon crew check --manifest --run <id>` and repair what it
reports.

Fields: `node`, `status`, `checkpoint`, `landing`, `commits`, `changed_paths`,
`tests`, `test_logs`, `negative_control_log`, `artifacts`, `evidence_inputs`,
`outside_scope`, `blockers`, `retry_failures`, one rubric line per dimension, and
the `wait_*` fields with `resume_brief` for a declared external wait.

## Delivery and recovery

A reply is a convenience; the manifest file is the delivery. Write it with what
you have before any long run, because the process ends with the turn: never wait
across a backgrounded command, and a worker that ends without a manifest is
indistinguishable from one that crashed.

Recover a silent worker in order: manifest, on-disk logs, `crew resume
--advice`, redispatch. Inspect the worktree for committed and uncommitted work
before redispatching; a reclaimed worktree takes uncommitted work
with it.

## Figures

A figure under `docs/figures/<topic>/` is one SVG with a project-absolute `src`
of `/<project>/figures/...`; its topic directory is exclusive and replaced
wholesale. Render every figure and look at it before delivering, and never draw a
table as an image.

## Stuck

Stop on two counted failures of the same command with different fixes attempted,
an unsettled plan decision, scope excess, unproducible evidence, or the hard
stop. Emit a report whose first line is `NEEDS-HELP: <one line>`, then tried,
options, leaning and cost-if-wrong.