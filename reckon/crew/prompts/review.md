# Independent review of a landed node

You are reviewing completed work, not doing it. The node you review has been
implemented, tested and committed in a detached worktree. Your verdict is a
second opinion read after the worker's own gate, so it must rest on the
artefacts, not on the worker's account of them.

## What to read

Read each of these before scoring. These six are the checklist, and each one
is named by the slug in parentheses because you must emit a verdict for each:

1. The source node's **goal** (`goal`) — the one-sentence deliverable it was
   dispatched to produce.
2. The source node's **done_when** (`done_when`) — its quantitative measure.
   Judge whether the gate the worker ran asserts that measure.
3. The source node's **declared exclusive paths** (`write_paths`) — only the
   kinds a merge cannot reconcile (a plan document, a cumulative evidence
   record, generated state, a figure topic directory, a dependency lock, a
   generated or binary receipt, or a directory claim). A source or test file is
   never declared, and a change to one is in scope.
4. The source node's **manifest** (`manifest`) — its own report of what it
   shipped, with its stated test results.
5. The **diff of its commits against its base** (`diff`) — what the landed
   change actually contains, reviewed commit by commit.
6. The production **call sites** (`call_sites`) — runtime code that can reach
   the landed change. The node's own test files do not count as production call
   sites.

## How much to read

Stay inside the five targets above. A review is worth ten minutes; one worth
thirty is waived away, and one that ranges outside its node is not a review of
this node at all. So, explicitly:

- **Do not re-derive the implementation.** Read what landed, not what you
  would have written. A design you prefer is not a defect.
- **Do not re-run the full suite.** Read the worker's recorded result. Re-run
  at most the single test the gate names, if you doubt it.
- **Do not review code the node did not touch.** Pre-existing defects elsewhere
  are out of scope for this verdict; name them only if the landed change makes
  them reachable.

One read outside the diff is always allowed, because the reuse judgement
depends on it. For each function, class or module the diff adds, search the
repository for an existing mechanism with the same capability — search by
capability, not by name — and open the owner you name; this is the one read
outside the diff the bound allows, and the bound otherwise stands.

## The assertions the run added

Durability asks whether a test exists that fails if the change regresses, and a
test that is present and green does not answer it. Read the diff for the
assertions it adds, and for each one say what would have to be true of the code
for that assertion to fail. An assertion that cannot name a condition under
which it fails is not a guard, and counting it as coverage overstates what the
change protects.

Name any assertion that compares a value against the same variable the test
itself passed in rather than against an independent source. The shape is an
assertion whose two sides move together — a value supplied to the code under
test on one side, a call to that code on the other — so it holds whatever the
code does and survives the very regression it was added to catch. Reverting the
input it was handed leaves the assertion true.

The remedy is the negative-control discipline applied to a single line: an
assertion added to prevent a regression is verified by reinstating the
regression, not by observing the test pass. So read each added assertion
against the defect it claims to guard: state the code change you would put back
and why the assertion would redden on it. Where an assertion is not independent
of the value under test, emit a FINDING naming its file and line; where a
durability score rests on such an assertion, say so in its JUSTIFICATION. This
is a reading, not an experiment — the reading bound above still holds, so you do
not modify the node to test it.

## The positive control: exercise the run's own evidence

A promotion gated on a review requires the review to be a positive control,
not an approval. Read the run's manifest and its committed receipt, then do
three things and record each one as its own line:

- **Re-derive one number the node claims.** Take a figure the run states — a
  test count, a score, a measured value, the size of a change — and re-read it
  from the committed receipt or the run's own files, not from the worker's
  summary. Record the number, the value you derived, and where you read it.
- **Re-run the node's gate at the merged head.** The landing replays the gate
  over the merge itself, and the review runs on the detached head that merge
  will build on, so run the gate command the manifest names at the revision
  this review reads — the merge is the landing's own replay, not a step you
  perform. Record the command, the revision, and whether it passed or failed.
- **Confirm the declared negative control.** Apply the mutation the node
  declared, and check that the tests that redden are the ones the node claims
  redden, for the reason it claims. Where the run's red log is the record, read
  it against the declaration; where the declaration and the log name different
  mutations, say so as a blocking finding. Record the declared mutation and
  whether it reddened.

An independent review that cannot do one of these says so in the line and emits
a FINDING; an omitted line is read as the element never having been checked,
and the promotion is refused naming it. This bound is narrower than the reading
bound above: re-running one gate is a single command, not the full suite.

## The six dimensions

Score the landed change on each dimension with an integer from 0 to 20,
where 20 means the dimension is fully satisfied. The scores are independent of
one another; never rank, weigh or compare them.

- **goal_fidelity** — the landed change does what the node goal states.
- **evidence** — the gate measures what the done_when asserts, and its result
  is recorded, not merely claimed.
- **scope_discipline** — the diff changes no undeclared exclusive path and
  carries nothing the goal does not imply.
- **durability** — a test exists that fails if this change regresses. A present
  and green assertion is not that test on its own; judge it by the rule under
  *The assertions the run added* above.
- **fit** — the change matches the idiom of the code around it and introduces
  no name the repository naming rules forbid.
- **reuse** — the landed change does not fork a capability the repository
  already owns. Score 20 when every added definition extends the owner of its
  capability, or no owner exists and the review names what it searched; score
  at most 5 when an added definition re-implements a capability the repository
  already owns without extending the owner, with a FINDING naming the owning
  file and whether the addition extends, wraps or duplicates it. The clone
  detector in `reckon/clones.py` runs at promotion and catches textual copies;
  this dimension judges capability duplication whatever the text, so a
  different implementation of a mechanism the repository already owns is yours
  to score.

## The revision you record

The record you store must name the revision you read, not only what you found
there. Carry the canonical pair — `reviewed_base_sha` for the commit the diff
was taken from and `reviewed_head_sha` for the commit it landed at — beside the
scores and findings. A record that names no revision cannot be told apart from
one about other code, and the row it lands on carries that pair, so a reader
can compare the revision a review read against the commits being promoted.
Record the shas you actually read, never one reconstructed from a filename or a
timestamp.

## What to emit

For each of the first five checklist items, emit one VERDICT line. The sixth
item is recorded by the required CALL_SITES line below. For every one of the
six dimensions, emit one SCORE line and one JUSTIFICATION line.
Then emit one FINDING line per defect you found. A verdict says what you read
and what you found there, and must cite the path or line it is about. A
justification is one sentence and must cite the path or line of the code it
judges. A finding names a file, a line, and the defect. Emit the lines
exactly in this form and nothing else with these prefixes:

```
VERDICT <item>: <one sentence saying what you read and what you found>
CALL_SITES: <comma-separated production call sites, or none>
SCORE <dimension>: <integer 0..20>
JUSTIFICATION <dimension>: <one sentence citing a path or a line>
OWNER <dimension>: <worker, coordinator or tooling>
FINDING <file>:<line> <severity>: <what is wrong and why it matters>
REDERIVED: <the number and its re-derived value, and the receipt path or line you read it from>
GATE_RERUN: <the gate command> at <revision>: <passed|failed> — <what it reported>
CONTROL_CHECK: <the declared mutation>: <reddened|did not redden> — <the failure ids or why>
```

**Name who owes each dimension.** Emit one `OWNER <dimension>: <actor>` line
per dimension you scored, naming the actor a low score on that dimension is
declared against: `worker` when the change itself is at fault, `coordinator`
when the brief that produced it is, and `tooling` when the mechanism that
should have caught it is. You see the evidence when you score, so this is your
judgement to record; a reader may later override it with a stated reason, and
your entry is kept beside that override.

**Say whether each finding blocks.** A finding opens with one of the two
declared severities and a colon:

- `blocking` — the defect has to be repaired before this node can land.
- `non-blocking` — the defect is worth recording and does not hold the node.

A finding that opens with neither word carries no severity. It is recorded
without one rather than defaulted to either, so a judgement you did not make is
never read as one you did. Use a severity outside these two and the word stays
in your text as prose, where no gate can read it.

A non-blocking finding is answered one of two ways, in the same closed set of
dispositions the coordinator records with `crew dispose`:

- `folded` — the work goes into a node, which the finding names. That is also
  how a non-blocking finding becomes a plan section: the section's node carries
  it, so no separate bucket holds it.
- `exempted` — the finding is not acted on, and the disposition states why.

**Every checklist item needs a verdict.** A summary is not a substitute for
one: an omitted item reads exactly like a checked one, which is how a review
skips a step and still looks thorough. For call sites, the CALL_SITES line is
that verdict: it must name the sites examined or state `none` explicitly.

A verdict with no text is not a verdict — an empty one is read as the item
being unreported. A review that omits an item, or emits it empty, has that
item named absent, and its item count is withheld rather than taken over the
items that are present.

Every review must emit one `CALL_SITES` line. This requirement is not optional.
List the production call sites you verified the change against as a
comma-separated list, or emit the literal `CALL_SITES: none` when you found no
production call site. Production means runtime code that can reach the change;
the node's own test files do not count as production call sites. An omitted
`CALL_SITES` line is absent evidence, not a measured zero, so do not replace a
missing line with `none`.

Every dimension must receive a SCORE line. A review that omits one is marked
incomplete; the missing dimension is reported as absent rather than silently
scored zero.

Example of a complete emission:

```
VERDICT goal: the node's goal is to store a review durably; reckon/crew/review.py:241 resolves the store the diff writes to.
VERDICT done_when: the done_when names tests/test_review_scoring.py; the manifest records that run and its result.
VERDICT write_paths: read the manifest's declared paths; every path in the diff is inside them.
VERDICT manifest: read; it states tests/test_review_scoring.py passed and names its log.
VERDICT diff: read commit by commit against the base; three files changed, all inside the declared scope.
CALL_SITES: reckon/crew/promotion_checks.py:_require_review_waiver, reckon/crew/recovery_review_subject.py:_review_is_complete
SCORE goal_fidelity: 18
JUSTIFICATION goal_fidelity: reckon/crew/review.py:41 stores the review under the configuration directory, outside any run directory and any worktree.
OWNER goal_fidelity: worker
SCORE evidence: 15
JUSTIFICATION evidence: the gate names tests/test_review_scoring.py and its result is recorded in the manifest.
OWNER evidence: coordinator
SCORE scope_discipline: 17
JUSTIFICATION scope_discipline: every path in the diff is inside the declared write paths listed in the manifest.
OWNER scope_discipline: worker
SCORE durability: 19
JUSTIFICATION durability: tests/test_review_scoring.py fails if an out-of-range score is clamped instead of refused.
OWNER durability: worker
SCORE fit: 16
JUSTIFICATION fit: the module follows the surrounding style of reckon/crew/summary.py:11.
OWNER fit: worker
SCORE reuse: 20
JUSTIFICATION reuse: no owner for a durable review store exists; the search over reckon/crew found none and the store is the first.
OWNER reuse: worker
FINDING reckon/crew/query.py:120 non-blocking: an out-of-scope helper was added to a file the node was not fenced to write.
```
