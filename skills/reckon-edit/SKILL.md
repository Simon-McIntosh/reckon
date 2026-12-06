---
name: reckon-edit
description: >-
  Edit an existing plan — prose edits, cumulative evidence updates, decision
  locking, followup creation (§05 invocation), and plan archiving. Decides between evergreen
  edit, cumulative execution evidence, and frozen snapshots. Trigger verbs: "update / amend /
  record / add to / revise / lock decision / resolve decisions / queue followup /
  archive / retire the plan / invoke reckon-edit with a slug". For new plans use
  reckon-create; for sprint / milestone / roadmap state use reckon-sprint; for
  executing work use reckon-build; for read-only inspection use reckon-status.
allowed-tools: Read Write Edit Bash(*) Grep mcp__reckon___read_plan mcp__reckon___edit_plan mcp__reckon___roadmap mcp__reckon___audit
---

# reckon-edit — mutations to an existing plan

## Fast path
- Lock a decision → typed `read_plan(..., view="raw")` then `edit_plan` `lock` op.
- Add / resolve a followup → `edit_plan` `append` / `resolve` op (prompt mandatory).
- Fix prose / add a section → raw read then `edit_plan` in text mode with one exact old/new fragment.
- Repair dependencies → classify hard prerequisites vs `informs`/`blocks`, edit, then run `roadmap`.
- Relocate a misplaced plan → follow the cross-project relocation transaction below.
- Sprints / milestones / roadmap → use `reckon-sprint` (the index, not a plan).

Full detail below.

## Canonical authoring exemplar

Read `docs/_exemplar-plan.html` in the Reckon repository before restructuring a
resource or adding semantic elements. It is the canonical annotated exemplar
for plan, research, and evidence resources: the file itself is a schema-valid
plan, and it contains complete copyable research and evidence documents. Match
its visible HTML and typed relationships, then make structured changes through
the write path appropriate to the edit. Validate the result with
`reckon audit-doc <path>`.

## When to invoke

| Signal | Intent path |
|---|---|
| "update / amend / revise / add section" | **prose** |
| "lock / record / resolve decision" + decision key | **decision** |
| "walk me through open decisions" | **decision** (interactive) |
| "queue followup / add note / add research / add comment" | **followup / note** |
| "resolve followup / mark followup done" + id | **followup** |
| "propose / start / close / rebalance sprint", "move item to sprint Y" | → use **reckon-sprint** |
| "archive / retire / ship the plan" | **archive** |
| `/reckon-edit <slug>` | detect from args or ask |

If the plan doesn't exist → hand off to `reckon-create`.
If the user wants to execute the work → hand off to `reckon-build`.
If the intent is sprint / milestone / roadmap state → hand off to `reckon-sprint`.

## The model — the plan HTML is the document AND the store

**You are editing an HTML file.** The `<meta name="plan-*">` tags and
`<section data-reckon="…">` elements are baked into that same file. There is no
separate state file; edit the HTML and the plan's state changes.

**Three write paths:**

1. **`edit_plan` with `mode="text"`** (primary for prose, evergreen additions,
   new sections): replace one exact authored HTML fragment with optimistic
   concurrency. It rejects metadata or `data-reckon` mutations.

2. **`edit_plan` MCP call** (required for structured state: decisions, followups,
   sprint ops, status changes — especially when another agent or human may be
   editing concurrently): reads current `version`, applies ops atomically,
   rejects on version mismatch (412 → re-read and retry).

3. **Direct HTML edit** (fallback only when MCP cannot express the change or is
   unavailable): resolve the inventory row's typed path and announce the exact
   bypass reason. Never use it for structured state.

**Bypass-with-announcement rule:** any agent that edits plan HTML directly rather
than via `edit_plan` MUST announce "bypassing edit_plan because X" in their reply.
Silent bypasses hide drift.

## Hard rules

1. **HTML is the source of truth.** Frozen plan/research snapshots in a
   type-local `archive/` are immutable. A plan's cumulative execution record at
   `docs/evidence/archive/<slug>-landed.html` remains appendable until that plan
   closes; keep one coherent record rather than spawning section fragments. A
   per-node evidence fragment is optional: a landing leaves its `landing:`
   line, its run record and its gate log, and writes a fragment only for a
   negative result or a mechanism that does not fit a landing line. Nothing
   splices a fragment into a plan's landed record, which is synthesized once at
   closure and links the fragment from your node's row without reproducing its
   text.
2. **Decide evergreen-edit vs phase-transition before touching the page.**
3. **Content parity.** Add text in new blocks; do not reflow or paraphrase existing content.
4. **All plan state lives in semantic HTML elements.** Edits to decisions, followups, status,
   and impl go into `<meta name="plan-*">` scalars and `data-reckon` section elements.
**Never append a followup carrying WORK to a completed plan.** A plan at `impl` 1.0 or
status `shipped`/`done` is excluded from `roadmap`'s `pending_work` and every open path, so
a followup on it is hidden work, not tracked work — it renders on the page and appears
nowhere anyone looks to decide what to do next. Work discovered against a completed plan
gets a NEW plan (`reckon-create`) linked to an advancing sprint. The one legitimate
followup on a completed plan is a POINTER whose body names the plan that carries the work.
Test it: after writing, does `roadmap(project)` list the work in `pending_work`? If not you
hid it. Canonical rule: `reckon-build` SKILL.md §7a-bis.

**A plan waiting on someone else needs no placeholder followup.** When a plan's only
remaining work is a section declared `deferred` under a decision that has not been locked,
or under a gate that has no verdict, the decision or gate is the plan's continuation: it
names what the section waits on and who must act. A landing therefore owes no followup,
and one that merely restates the wait is hidden work rather than a continuation. Lock the
decision or settle the gate, and the plan no longer waits — the next landing then owes a
real continuation.

5. **Every followup MUST carry a non-empty `<pre class="r-fu-prompt">` block.** A followup
   without a prompt is rejected at write time. See §05 invocation below.
6. **Locked decisions are a contract.** Use the dissent flow (write a new followup) — never silently re-lock.
7. **Relationships have distinct semantics.** `depends_on` is executable and
   blocks closure; research/evidence inputs use `informs`; downstream work uses
   `blocks`. Never put a reference document in `depends_on` merely because it
   was read first.
8. **Repository allocation is part of plan integrity.** Before relocating or
   materially changing scope, read both repositories' instructions and project
   scope policies. Preserve one canonical live owner.
9. **A material revision is released only after something has read it back.**
   A **material revision** is any change to a decision, a done-when, a section
   declaration, or a gate. A landing comment or an `impl` move is not one, and
   neither needs a review. What counts as covered — an overview of the rule the
   code enforces — is the coverage predicate `plan_review.review_coverage` in
   `reckon/crew/plan_review.py`, which decides per unit of a plan: a section, or
   the document unit carrying its decisions, gates and dependencies. A section
   whose prose changed since a stored review read it is put to the review-need
   judge in `reckon/crew/review_need.py`, which reads the diff, what the review
   checks and the plan's goals. It keeps the section covered when the change
   needs no new review — a rewording, a typo, an added citation — and uncovers
   it when the change alters what the work does, decides or measures, a
   done-when's measure included, at or above `review.review_need_threshold`
   (0.5). When the judge cannot answer, the word share decides instead: covered
   below `review.plan_change_threshold` (0.30) of the unit's words, and a changed
   done-when always uncovered. A section that became implementable since the
   review, a unit absent from the review — a new section above all — and a
   decision, gate or dependency change, which moves the document unit's digest,
   are never covered. The failure this catches is not a typo — it is a sentence
   that reads differently to the executor than to its author, and the author
   cannot see it by re-reading, which is why the reader must be someone else.
   The writer is the reviewer. When the session's authoring burst ends, that
   session composes one content review, answers every finding before it leaves
   the plan — fixing it, or declining it with a one-line reason — and only then
   releases the plan. The session that wrote it still holds the context to fix
   what a finding names; a coordinator reaching the plan later does not. An
   edit a finding asked for is covered by that finding's review only while it
   leaves the section's done-when paragraph unchanged and stays under the
   change threshold, so an answering edit of that shape starts no new round.
   An edit to a done-when is never covered, however small: it owes one review,
   scoped to that section. The review names no lane:
   `review_excluded_backends` keeps a review off metered lanes, so it runs
   locally or holds.

   ```bash
   reckon crew review --project <project> --plan <slug> --rubric content --session <session>
   ```

   A plan reviewed before is reviewed again only where it changed: the brief
   names the uncovered units and the findings already answered, so the reviewer
   reads those units and does not raise a settled finding a second time. Answer
   every finding the review raises, acted on or declined with a one-line reason:

   ```bash
   reckon crew review --project <project> --plan <slug> --answer <finding> --acted --note "<what changed>"
   reckon crew review --project <project> --plan <slug> --answer <finding> --declined "<reason>"
   ```

   **Answering converges; editing for every finding does not.** Edit the plan
   only for a finding about content you are about to release or build. Answer a
   finding an existing section already meets `--acted`, naming that section, and
   a finding on a landed section `--declined` with the honest reason. Then
   release, before anything else edits the plan. `reckon-create` states the same
   step for a new plan and references this definition rather than restating it.

   **Answer first, then edit once.** Promote the review run and answer every
   finding before the plan changes at all: an answer is refused once the plan
   has moved past the stored review ("the newest stored review … no longer
   covers the plan"). Then make every edit the findings call for in one burst,
   commit it, and compose one review of the result. Interleaving answer, edit
   and compose turns each fix into two rounds; measured 2026-11-11 on one plan,
   five content rounds in a day, most spent re-answering findings the edits had
   already met. A prose edit outside the done-when usually owes no new round, so
   put a clarification there when the done-when already holds.

```html
<!-- ❌ WRONG — stub body -->
<h2 id="s3">§3 · Implementation</h2>
<p>See state §3.</p>

<!-- ✅ CORRECT — full prose in HTML -->
<h2 id="s3">§3 · Implementation</h2>
<p>New module <code>src/preprocess.py</code> exposes …</p>
```

10. **A write that reports `review_owed` starts a review you finish before
   release.** Every successful write to a plan through `edit_plan` returns
   `review_owed` beside `review_invocation`: the outstanding units the coverage
   predicate `plan_review.review_coverage` reports uncovered, each with its
   measured change where one exists, and the one-line command that composes a
   review of them. **Act on `uncovered_by_write` after your own write, and on
   `review_owed` before a build.** `uncovered_by_write` is the narrower list of
   units *this write* moved from covered to uncovered; `review_owed` is the
   plan's whole debt, which a stored review leaves standing until its prose is
   reviewed again. A metadata, sprint, status or comment write therefore
   reports the debt it inherited and an empty `uncovered_by_write` — composing
   a review for that would pay for content nobody changed. A **non-empty
   `uncovered_by_write` on the last write of an authoring session** — not on
   each edit of a burst — means rule 9's read-back is owed: run the invocation
   once, with your session in place of its `<session>`,

   ```bash
   reckon crew review --project <project> --plan <slug> --rubric content --session <session>
   ```

   and answer every finding it raises before a build is dispatched, rule 9's
   write-time step. The tool
   composes no review itself, so a burst of edits earns one review and the
   author decides when the session's authoring is finished. An empty
   `review_owed` owes nothing. A **null `review_owed`** means the review owed is
   **unknown** — the coverage predicate could not read the plan back, and
   `review_owed_error` names why — so treat it as owed and run the invocation
   before a build. An empty list and a null are different facts: nothing is
   owed, versus the debt is unknown. The same distinction holds for
   `uncovered_by_write`: a **null** there means the plan's coverage before the
   write could not be read, and `uncovered_by_write_error` names why, so treat
   it as unknown rather than as a write that uncovered nothing.
11. **An edit to a queued section holds only that section's queue request, and
   the edit's review releases it.** A section that already has a request in the
   queue reads its plan when the request launches, so an edit landed before
   that launch is the text it runs. An admission pass compares each waiting
   request against the plan text it was queued against and writes a
   `plan-review-owed` hold on the request whose own section — or the document
   text it reads as its contract — moved and has no stored review covering the
   new text. Every other request of the plan keeps its phase, so an edit
   elsewhere holds nothing that did not read it. Answer the review as rule 9
   requires; the pass releases the hold as soon as the review is stored, so do
   not drop and re-dispatch the held request, and do not hold the plan's other
   requests by hand.

## Authoring for faithful display (the SPA render contract)

The SPA renders the authored body by **raw-HTML passthrough** — there is **no
markdown processor**. When you edit prose, a comment body, or a followup
body/outcome, author **HTML, never markdown**:

- A plan's `plan-summary` is a one-line synopsis of at most 160 characters.
  Shorten it before writing; the state write refuses a longer summary.

- `<strong>`, `<code>`, `<a>`, `<p>`, `<ul>/<li>` render. Literal `**bold**`,
  leading `- ` or `# ` render **verbatim** as those characters. This covers all
  body fields: `.r-comment-body`, followup `.r-fu-body` + outcomes, question
  bodies, and section prose. The parser preserves your authored inner-HTML
  across `edit_plan` writes — so when you pass `body`/`outcome`/`resolution`
  strings to `edit_plan`, write **HTML markup** in them, not markdown.
- **Exception:** a followup's `<pre class="r-fu-prompt">` stays **plain text**
  (preserved verbatim, wrapped by CSS).
- Images use a project-absolute `src="/<project>/figures/<name>.svg"` —
  relative `src="figures/..."` 404s under the no-trailing-slash plan URL.
- **Figures follow the figure-style rules** in `reckon-create` SKILL.md
  (hard-rule 8): Tufte / high data-ink, legible-first. When you add or revise a
  figure, light fills + dark text + thin borders + one semantic accent; **never
  gray/muted text on a dark or saturated fill** (banned — unreadable). If a
  figure already in the plan violates this, fix it as part of your edit. Apply
  the erase test: remove outer frames, background panels, card grids, repeated
  boxes/pills, duplicate titles, and any legend or decoration whose removal
  loses no information. If a compact table is clearer, use the table and omit
  the graphic. Never convert rows and columns of textual labels, values,
  verdicts, or explanations into an image; use a semantic HTML `<table>` so the
  text remains readable, selectable, searchable, accessible, and responsive. If
  an existing SVG/PNG is predominantly tabular text with no spatial or plotted
  relationship, remove it and retain the HTML table instead.
- `<head><style>` is **dropped** by the SPA — never style via a head block; use
  `/_shared/*.css` or sparing inline `style=`.

## Update-as-you-go + audit before finishing (MANDATORY)

- **Record outcomes in the same session.** Studies, tests, benchmarks,
  decisions, and negative results go into the plan the moment they land —
  via `edit_plan` resolve/append ops or a prose edit. A stale plan whose state
  disagrees with the code/results is a **defect**, not a backlog item.
- **No build-up.** Resolve followups when their work lands; close/retire sprints
  and plans when finished. Don't accumulate open followups for completed work.
- **Keep relationship metadata current.** If a plan now clearly depends on,
  blocks, or is informed by another live doc, update `plan-depends-on`,
  `plan-blocks`, and/or `plan-informs` in the same edit. Use slug lists, not
  file paths. The relation grammar is `[project:]slug[#section][@followup]` —
  a section anchor names one section rather than a whole plan, and an
  `@followup` suffix names one followup of the target plan, satisfied when that
  followup resolves rather than when a whole section lands. If the plan is
  implementable and now declares no wire at all, fill the
  checklist below before finishing; `reckon audit` reports `unwired-plan` if
  you do not.
- **Run `roadmap(project)` after every relationship, sprint, status, or
  relocation edit.** Clear cycles, missing/non-executable prerequisites,
  sprint-order inversions, and plan/sprint membership disagreement before
  finishing.
- **Run `reckon audit-doc docs/plans/<slug>.html` before ending your turn** (or
  `python -m reckon.doccheck docs/plans/<slug>.html`). It flags relative image `src`
  and literal `**markdown**` in a rendered body as **ERRORs** (non-zero exit),
  plus wrong-project image `src`, `<head><style>` reliance, and markdown
  list/heading markers as WARNs. **Clear all ERRORs before relying on the
  edited doc.**
- **Use an environment that can import `reckon`.** If the project venv cannot,
  run the module form from the reckon checkout (or with `PYTHONPATH` pointing
  at it) rather than skipping validation.

### Wiring checklist — a live plan is wired, or says why not

An implementable plan (any status other than shipped, done, superseded,
abandoned, archived, historical or reference) must declare `plan-depends-on`,
`plan-blocks`, `plan-informs` or a gate. Work down the sprint's plan list and
fill a row per candidate; "it" is the slug in the first column:

When editing or adding sections, declare a wait in `plan-section-depends-on`
whenever one section consumes another section's output, including an output
from the same plan. The queue orders only declared waits; prose order and
section numbering do not hold a downstream request. A section's deliverable,
done-when and negative control carry no write-paths sentence: a run may change
any file in its repository. A section names a path only for an exclusive kind a
textual merge cannot reconcile — a plan document, a cumulative evidence record,
generated state, a figure topic directory, a dependency lock, a generated or
binary receipt, or a directory claim — so that claim is held by one live run at
a time.

| Candidate (slug) | Does my first section wait on it? | Does it consume my evidence? | Does one section of mine wait on one section of it? | Relation to write |
|---|---|---|---|---|
| `…` | | | | |
| `…` | | | | |

- **question 1 yes** → `depends_on` (it blocks the whole plan, and the roadmap
  reports this plan blocked until it ships — author it only when that is true).
- **question 2 yes** → `blocks` (this plan unlocks it).
- **question 3 yes** → a **gate** on that section, not a plan-level wire:
  `{"op":"gate","id":"g-<slug>-<n>","section":"s5","gated_sections":["s5"],
  "measure":"<what the section needs>","required_evidence":"<its evidence
  anchor, e.g. other-project:slug#s3>"}`. A plan-level `depends_on` here reports
  the plan blocked from its first section onward, which is false and misleads readers.
  The `gate` op covers the evidence-shaped case, a section held until another
  plan's section supplies the anchored evidence, while the
  `plan-section-depends-on` head meta (`{"s5": ["other-plan#s3"]}`, authored
  markup a state write leaves untouched) covers the plan-shaped case, a section
  held until another plan's section lands. When the wait is on one followup
  rather than a whole section, name that followup — `{"s5":
  ["other-plan@f-1"]}` — so the section is released the moment the followup
  resolves. A ref to a followup the target plan does not carry is reported by
  the roadmap as `dangling-hard-dependency`, and the section stays held.
- **no to all three and it is research or reference this plan reads** →
  `informs`.
- **no to all three for every candidate and nothing downstream waits on this
  plan** → it genuinely stands alone. Declare it in the document, not in your
  head: `{"op":"set","path":"standalone","value":"<one-sentence reason>"}`. The
  sentence is the reason a later reader checks the plan against; an empty
  declaration is not a declaration, and the audit will still report it.

## State write pattern — `edit_plan`

`edit_plan` is the version-safe write path. Always call `read_plan` first to get
the current `version`; pass it as `expected_version`. On 412 conflict, re-read
and retry.

```python
# 1. Read current state + version
state = read_plan(
    resource={
        "project": "imas-ambix",
        "type": "plan",
        "id": "plasma-decoder-finetune",
    },
    view="raw",
)
# state["version"] → e.g. 5

# 2. Apply ops atomically
edit_plan(
  project="imas-ambix",
  slug="plasma-decoder-finetune",
  ops=[
    {"op": "lock", "key": "base-model", "choice": "t5-large",
     "rationale": "Larger context window handles full shot sequences; t5-base truncates.", "by": "smc"},
    {"op": "append", "target": "followups", "item": {
      "id": "f-pdf-002",
      "status": "open",
      "capability": {"version": "1.0", "class": "general", "requirements": {}},
      "written_by": "smc",
      "written_at": "2026-05-29",
      "title": "Implement §2 — data prep pipeline",
      "body": "Base model locked. Next: implement the curation pipeline that feeds it.",
      "recommends_skill": "/reckon-build plasma-decoder-finetune §2",
      "prompt": "/reckon-build plasma-decoder-finetune §2"
    }}
  ],
  expected_version=5
)
```

**On 412:** repeat the typed `view="raw"` read → new `version` → retry `edit_plan`.

## Prose write pattern — `edit_plan` text mode

Use a lossless raw read for the current version, then provide an exact fragment
that occurs once:

```python
state = read_plan(
    resource={"project": "my-project", "type": "plan", "id": "my-plan"},
    view="raw",
)
edit_plan(
    project="my-project",
    slug="my-plan",
    ops=None,
    old_html="<p>Exact current prose.</p>",
    new_html="<p>Revised prose with <strong>evidence</strong>.</p>",
    expected_version=state["version"],
    doc_type="plan",
    mode="text",
)
```

The tool requires exactly one match, advances `plan-version`, returns the
written path, and refuses changes to metadata, decisions, followups, questions,
research, or comments. On a version conflict, repeat the raw read and rebase the
small fragment against current prose.

### Running inside a git worktree — pass `checkout_path`

The MCP server is a stdio process with **no access to your working
directory**; it resolves every project to the FIXED docs dir in `mounts.json`
— the **main** checkout. If you are a worker running in a worktree
(`.claude/worktrees/agent-XXX`, a separate checkout), a bare `edit_plan`
writes the **main** checkout, not your tree — you can't commit it and the
main checkout is left with an uncommitted duplicate.

Pass `checkout_path=<your repo root>` (the dir containing `docs/`) to both
`read_plan` and `edit_plan` so they read/write **your** worktree. The
read's `version` must come from the same `checkout_path` as the write.
`edit_plan` returns `path` — the absolute file written — commit that from
your tree. Omit `checkout_path` (default) when you are in the main checkout.

```python
root = "/repo/.claude/worktrees/agent-XYZ"
state = read_plan(
    resource={"project": "imas-efit", "type": "project", "id": "project"},
    view="raw",
    checkout_path=root,
)
edit_plan(project="imas-efit", slug="index", ops=[...],
          expected_version=state["version"], checkout_path=root)
# → returns path=<root>/docs/state/imas-efit/index.json — git add + commit it from <root>
```

Better still, let the **orchestrator** (in the main checkout) own
`index`/sprint/followup state writes; worktree workers author plan HTML in
their own tree and `read_plan(..., checkout_path=…)` for state.

## Op reference

The landing beat ticks a section rather than collapsing it, and leaves the
section body as authored: `append_evidence` writes the node's anchored section
into the cumulative landing record, a `set` of `section_declarations.<id>` to
`done` records completion, and an `append` of a `c-close-<id>` comment on that
section carries the result and a link to the evidence. Never a hand edit.

| Op | Required keys | Notes |
|---|---|---|
| `set` | `path`, `value` | Plan: `status` (any non-terminal value), `roi`, `effort`, `milestone`, `sprint`, `capability`, `owner`, `summary`, `title`, `type`, `archived`, `read`, `depends_on`, `blocks`, `informs`, `followups.<id>.prompt`, `followups.<id>.title`, `followups.<id>.body`, `gates.<id>.measure`, `gates.<id>.required_evidence`, `section_depends_on.<sid>`, `section_declarations.<sid>` (a declaration value; a descoped section's value is an object carrying its status and reason, shown under *A section the plan dropped*), `sections.<id>.<field>` (a section's title, links, effort_hours, capability or body). Index: `active_sprint_id`, `sprints.<id>.<field>` |
| `close` | `status`, `outcome`, `by` | Closes a plan in one write: sets a terminal `status` and resolves every open followup with `outcome`, reporting every failing terminal guard together. A `set` of a terminal `status` is refused, naming this op. Optional `superseded_by`. |
| `append` | `target`, `item` | Plan targets: `followups`, `research`, `questions`, `comments`, `decisions` (+ `key`). Index targets: `sprints`, `sprints.<id>.items`, `milestones`, `timeline`, `blockers` |
| `resolve` | `target`, `id`, `by`, `outcome` or `resolution` | `followups` uses `outcome`; `questions` uses `resolution` |
| `lock` | `key`, `choice`, `rationale`, `by` | Locks a decision (`data-choice` + by/when). |
| `move` | `target="sprint_item"`, `slug`, `from`, `to` | Index only. Moves item between sprints. |
| `append_evidence` | `plan`, `anchor`, `title`, `body` | Landing beat: appends one anchored `<section id=anchor>` to that plan's cumulative landing record, creating the record when absent and refusing a duplicate anchor. |
| `insert_section` | `id`, `title`, `body`, `effort_hours`, `capability`, `links` | Writes a new `h2` with its typed section record. `capability` is the versioned request object; `effort_hours`, `capability` and `links` are required, not defaulted. |

A direct HTML edit of plan state is the exception, not a fourth write path:
reach for it only when `edit_plan` cannot express the change or is unavailable,
and announce the reason in your reply under the bypass rule above.

**`impl` has no `set` path.** It derives from the section records and moves when
a section's declaration moves to `done` — the store refuses a direct write in
both derivations. A node that lands without closing its section belongs in that
section's comment, not in `impl`.

**A section the plan dropped is `descoped`, not `done`.** A section whose
work the plan will not build is declared `descoped` with the reason it was
dropped, in one op:

```json
{"op": "set", "path": "section_declarations.s4",
 "value": {"status": "descoped", "reason": "the interface it built was retired upstream"}}
```

That closes the section for landing — a plan whose only remaining sections are
descoped closes — while `impl` excludes it, because nothing was built.

**Work that continues elsewhere moves, and the move carries its state.** Name
the successor section with `moved_to`, `[project:]slug#section`:

```json
{"op": "set", "path": "section_declarations.s4",
 "value": {"status": "descoped", "reason": "the successor owns this now",
           "moved_to": "next-plan#s2"}}
```

The ref must resolve to a section that plan declares, or the write is refused.
The successor section receives the moved section's authored prose, effort,
capability requirement and open gates (a closed gate stays here as evidence),
and lists the move as an incoming link;
the moved section's comments are re-anchored on a `c-move-<section>` record on
this plan, so nothing on either plan names a section that has gone. Closing a
plan refused for a deferred section is exactly where this is read: the refusal
names both remedies, a descope with a reason and a descope with `moved_to`.

A bare
`"descoped"` value, or a `descoped` entry in a whole-map `set`, is refused: the
reason has nowhere to go, and a descope with no reason is the same false record
`done` would have been. `done` stays reserved for work that exists.

**Section effort and risk.** `effort_hours` on an `insert_section` or an
`append` of a section record is a positive number of quarter hours (`0.25`
steps, for example `1.25`). A section's `capability.requirements.risk` is one
of `low`, `moderate`, `elevated`, `critical`.

Copyable landing-beat examples, one per op:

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

**Dependency blocking is derived.** Keep a plan's persisted `status` at its
underlying workflow state (`pending`, `active`, or `in-progress`) when
`depends_on` is the only reason it cannot run. Reckon exposes
`effective_status=blocked` until every dependency ships, then automatically
returns to the persisted status. Set `status=blocked` only for an explicit
human/external blocker and record that blocker through sprint state.

## Intent: prose edit

| Edit intent | Action | Output |
|---|---|---|
| Typo, clarification, new subsection | **Evergreen** (direct HTML edit) | Edit `docs/plans/<slug>.html` in place |
| Followup, note, question | **`edit_plan` append op** | Structured write via ops |
| Decision with rationale | **`edit_plan` lock op** | Lock the `.r-dec` element |
| Section fully landed | **Execution evidence update** | Append an anchored section to `docs/evidence/archive/<slug>-landed.html`; tick the section (`set` `section_declarations.<id>` to `done`, append its `c-close-` comment) |
| Decision locked irreversibly | **Phase transition** | Write `docs/plans/archive/<slug>-<key>-locked.html` |
| Plan fully implemented | **Phase transition + archive** | See §archive below |

**Evergreen steps:**
1. Read `docs/plans/<slug>.html` (or the mixed-layout path returned by discovery).
2. Make the smallest edit; add new `<h3>` blocks rather than modifying existing paragraphs.
3. The server stamps `modified` automatically on every successful `edit_plan` write — do not set it manually.
4. Follow the target repository's commit policy; same-session plan commits and
   pushes are mandatory where repository instructions require them.

**Execution-evidence steps:**
1. Reuse or create `docs/evidence/archive/<slug>-landed.html` with
   `reckon-type=evidence` and `plan-evidence-for=<slug>`.
2. Add one anchored section carrying the quantitative result, commits, tests,
   artifacts, and negative findings. Merge closely coupled sections into one
   narrative; do not create a new file for a single paragraph, table, commit,
   or test wave.
3. Collapse the evergreen section and link directly to the cumulative record's
   anchor.
4. Update implementation/status through `edit_plan`.

Use `docs/plans/archive/` only for a frozen plan snapshot or an irreversible
decision-state snapshot. Those resources remain `reckon-type=plan`; execution
outcomes never go there merely because a section landed.

## Intent: decisions

Decisions are `<div class="r-dec" data-key="…">` inside `<section data-reckon="decisions">`.
Open: `data-choice=""`. Locked: `data-choice="<answer>"` with `data-by`/`data-when` set.
The locked state is **derived** from `data-choice` being non-empty — no separate flag.
Options are `<button class="r-opt" data-value="…">` — chosen button gets class `chosen`.
Free-form decision: no `<button>` elements; `data-choice` holds the typed answer.

**Lock a decision:**
1. `read_plan(project, slug)` → get `version`.
2. `edit_plan(…, ops=[{"op":"lock","key":"…","choice":"…","rationale":"…","by":"…"}], expected_version=…)`.
3. If irreversible, write archival `docs/plans/archive/<slug>-<key>-locked.html`.

**Interactive walkthrough — use the host's structured question format, never a bare list.**

An open decision presented as `- [key] "title" options: a, b` forces the lead to ask a
follow-up before they can answer, which is a round trip the skill caused. Surface open
decisions as a **structured multiple-choice question** through whatever quiz/question
primitive the host harness provides, so they can be answered directly.

Every question carries a recommendation and its reasoning:

1. **Collect** open decisions (`choice == ""`).
2. **Batch up to four in ONE call.** Serial asking is the same round-trip problem in
   slower form. With more than four open, ask the four that gate the most work and say
   which you deferred and why.
3. **Recommended option first, marked as such in its label.** A question with no
   recommendation is an abdication: you have read the plan and the code, the lead has not.
4. **Each option's description carries the REASONING AND THE COST**, not a restatement of
   the label. Name what it buys, what it accepts, and — where it exists — the measurement
   that decided it. An option whose description could be inferred from its title is wasted.
5. **State low confidence rather than hiding it**, and do not recommend at all where the
   decision is genuinely the lead's: disclosure, spend, irreversible or outward-facing
   effects. Say plainly that it is theirs and give the trade-off instead.
6. **Lock with the reasoning as the rationale.** `edit_plan` one `lock` op per answer, and
   the rationale records WHY — the measurement, the rejected alternative and the accepted
   cost. A rationale reading only "chosen by the lead" throws away the reason at exactly
   the moment it becomes history, and the next reader cannot tell a considered choice from
   a coin flip.
7. **Report** what was locked, and re-read before writing if a peer may have written since.

Do NOT ask about a decision the plan already locked, and do not re-ask to confirm a lock —
that is the dissent flow below, and it needs new evidence rather than a second opinion.

**Dissent / reopen (§07):**
1. Write a followup with `recommends_skill: "/reckon-edit <slug> --reopen <key>"`.
2. Body: locked choice, what evidence changed, what you propose.
3. Never silently re-lock. The locked decision is a contract.
4. On `--reopen`: snapshot into `docs/plans/archive/<slug>-<key>-locked.html`; send an
   `edit_plan` `lock` op clearing `decisions.<key>.choice` to re-open it.

## Intent: followups / notes / research / comments

**Append a followup** via `edit_plan` append op. A followup without `prompt` is rejected.

Minimum followup item shape:
```json
{
  "id":               "f-<base36-or-timestamp>",
  "status":           "open",
  "written_by":       "<agent | smc>",
  "written_at":       "YYYY-MM-DD HH:MM",
  "title":            "<imperative short title>",
  "body":             "<2–3 sentences of context>",
  "recommends_skill": "/reckon-build <slug> [section] | /reckon-edit <slug> | null",
  "capability":       {"version": "1.0", "class": "routine | general | orchestrator", "requirements": {}},
  "prompt":           "/reckon-build <slug> [§N]"
}
```

**Resolve a followup** via `edit_plan` resolve op:
```python
edit_plan(project, slug, ops=[{
  "op": "resolve", "target": "followups",
  "id": "f-pdf-001", "by": "smc", "outcome": "Data prep landed — see commit abc1234"
}], expected_version=…)
```

**Surfacing followups to the user (binding).** Followup ids (`f-<...>`) are
internal plan-state keys. When telling the USER about queued or advised
followup work, always lead with the PLAN + SECTION/RUNG name (e.g.
"temporal-physics-spine §3, rung P1b"), and close the report with a fenced,
paste-ready invocation so a fresh session starts seamlessly:

````markdown
**Next up** — paste into a fresh session:

```
/reckon-build <slug> §<N>
```
````

Several followups advised for one session → stack them in ONE fence in
execution order. Each line is only the invocation; the plan owns all guidance.
The id appears at most once, in passing, after the name.

**Work found beyond the plan is not a followup.** It becomes a plan section, or
an instruction in the next dispatch's prompt. A review reports it as a
`non-blocking` finding; a worker records it in the manifest's `outside_scope`
field, which reaches the coordinator on the promotion report and the run's
ledger row.

**Research items:** `edit_plan` append op to `target="research"`. No prompt required.

**Questions:** `edit_plan` append op to `target="questions"`.

**Resolve a question:**
```python
edit_plan(project, slug, ops=[{
  "op": "resolve", "target": "questions",
  "id": "q1", "by": "smc", "resolution": "Chose torch; cv2 absent from venv."
}], expected_version=…)
```

**Comments:** The SPA creates comments when a user selects text — a "¶ Comment" button
appears, clicking it opens a popover. The comment is stored under the nearest `h2[id]`
anchor (`data-section`). When reading a plan, check `<section data-reckon="comments">` for
human feedback. Comments are agent-readable; respond to them in the next followup or
prose edit. Agents may also append comments via `edit_plan` append op to `target="comments"`.

## §05 followup invocation

Every followup `prompt` is exactly one line:

```
/reckon-build <slug> [§N]
```

The live plan owns context, decisions, inputs, constraints, and done-when
criteria. Do not copy any of them into the handoff. Model, effort, and
concurrency are runtime choices supplied by the new session prompt or its
coordinator, never persisted in the followup.

## Sprint / roadmap state → reckon-sprint

Sprint, milestone, timeline, and blocker state lives in
`docs/state/<project>/index.json` and is managed by the **`reckon-sprint`**
skill — propose / start / close / rebalance sprints, move items between
sprints, and edit milestones / timeline / blockers. It is the project *index*,
not a plan, and never dispatches workers. Use `reckon-sprint` for all of it.

## Intent: cross-project relocation

Use this transaction when the content is valid but the repository owner is
wrong:

1. Read the source plan raw state and complete HTML, both project resources,
   both root/nearest `AGENTS.md` files, and `roadmap` for source and destination.
2. State the ownership boundary and confirm the destination repository owns the
   executable mechanism. Do not infer ownership from naming similarity.
3. Preflight a unique destination slug and canonical typed path. Preserve
   history, decisions, followups, figures, and archive links; rewrite
   `docs-project`, project-absolute asset paths, and qualified cross-project
   relationships.
4. Remove source sprint membership and add destination sprint membership in the
   same session. Update `plan-sprint` to match. Backlog placement must be
   explicit.
5. Rewrite inbound relationships: local refs that cross the new boundary become
   `project:slug`; reference-only edges become `informs`, not hard prerequisites.
6. Remove the source live copy only after the destination validates. Never
   leave two canonical live plans.
7. Run `audit` and `roadmap` in both projects. Require no new error-level
   findings, no cycle, and no sprint-order inversion.
8. Commit and push each affected repository under its own authorization and
   repository policy. If one repository is not authorized, stop before the
   first mutation and return the complete relocation manifest.

## Intent: archive

1. Write `docs/plans/archive/<slug>-final.html` — frozen snapshot.
2. Edit `docs/plans/<slug>.html` — add landed-summary card, update prose to past-tense.
3. Close the plan in one write: `edit_plan(project, slug, ops=[{"op":"close","status":"archived","outcome":"Archived after the frozen snapshot; no further work is carried here.","by":"<agent | smc>"}], expected_version=…)`. The `close` op sets the terminal status and resolves every open followup with the outcome, so no followup is appended to satisfy a guard.

Before freezing, consolidate the plan's execution outcomes into the single
`docs/evidence/archive/<slug>-landed.html` record. Do not preserve a litter of
section-sized evidence pages.

**Migration routing rule:** if you are converting old markdown, move active or
pending work into its live typed root, but route completed/historical material into
`docs/research/archive/`. Keep research inputs live only while they still inform current
plans; otherwise archive them too.

## Cross-references

- `reckon-create` — scaffold a new plan.
- `reckon-sprint` — sprint / milestone / roadmap state (the project index).
- `reckon-build` — execute the work a plan describes.
- `reckon-status` — read-only inspection.
- `reckon-roadmap` — dependency, sprint-order, blocker, and allocation validation.
- `reckon-sync` — register a project mount and seed shared assets.
- `~/Code/reckon/PLAN-FORMAT.md` — canonical format (semantic HTML, schema contract, endpoints).
- `docs/_shared/plan.schema.json` — published JSON Schema.
