---
name: reckon-select
description: >-
  Put the decisions waiting on the lead in this session's project to the lead
  as selectable multiple-choice questions, and record each answer. Use when the
  lead asks what needs deciding, asks for the decisions to be put as choices,
  or says answer the open decisions. Trigger phrases: "what needs deciding",
  "what's waiting on me", "put the decisions to me", "present the decisions",
  "answer the decisions", "/reckon-select".
allowed-tools: Bash(*) Read AskUserQuestion
---

# reckon-select — the lead picks, this session records

Work that waits on the lead's word is held work: queued requests, runs,
deferred sections. This skill asks the lead about it in the harness's own
question dialog, one selectable question per decision, and records each answer
through the presenting path.

The answer is the record. Nothing is messaged on to the decision's owner: the
owning session reads the answer from the obligations view at its next turn, and
its held requests leave their hold at the next admission pass.

## Never

- **Never print the decisions as a list for the lead to answer in prose.** The
  whole point is a choice the lead selects. Every decision goes through the
  question dialog.
- **Never present another project's decisions.** A session presents the
  project it is working in. Present the whole fleet only when the lead asks for
  every project in so many words.
- **Never present what holds no work.** A decision written only in a plan's
  decisions block has no owner waiting on it and nothing held behind it; it is
  locked in its plan by whoever builds that plan, not asked here.
- **Never answer a decision from the session that owns it.** Only the
  presenting session may answer what it presents; the store refuses any other,
  and that refusal is the guarantee the lead's hold cannot be released by the
  work it holds.
- **Never invent a decision or an option.** Ask what is recorded.

## 1. Read this project's decisions

```bash
reckon crew decision present --session <this-session> --project <this-project> --pretty
```

`<this-project>` is the reckon project of the repository the session is
working in. The call claims each choice for this session before returning it;
the claim is what keeps two presenting sessions from asking the lead the same
question.

Keep the choices whose `state` is `ready`. Those hold work. Drop every other
choice from the presentation: a plan-block choice reports `session`,
`recorded_at` and `held_work` as `absent`, which is how to recognise it, and
it is released in step 4 without being shown.

If nothing is left, say in one line that no decision in this project is
waiting on the lead, run step 4, and stop.

## 2. Ask, as selectable questions

Use the question dialog (`AskUserQuestion`), up to four decisions per call and
as many calls as the decisions need, largest held work first. For each
decision:

- **Question:** the recorded question, then the recorded context, then what
  the answer releases (its sections, requests and runs). The lead may see only
  the dialog, so the question stands on its own: name the plan and section in
  it.
- **Header:** the plan's short name or section, twelve characters at most.
- **Options:** the recorded options, in the order returned, which is
  recommendation-first. Use each option's label as the label and say in the
  description what choosing it does. Mark the recommended one
  `(Recommended)` and say whose recommendation it is (`owner` or `reviewer`);
  mark none when the record carries no recommendation.
- The dialog takes two to four options. A decision with more keeps its first
  three and leaves the rest to the dialog's own free-text choice, named in the
  question. A decision with no recorded options is not asked: name it in the
  report as unanswerable until its owner records options.

Single-select always: a decision has one answer.

## 3. Record each answer

```bash
reckon crew decision choose --id <decision> --option <value> \
  --session <this-session> [--note "<the lead's words>"]
```

`<value>` is the selected option's recorded `value`, not its label. Pass
anything the lead typed beside the selection as the note. An answer that
matches no option is not recorded as one: ask once what the lead meant, or
leave the decision unanswered.

A lost-session decision answered `adopt` also needs its records moved, one per
held run:

```bash
reckon crew decision answer --id <decision> --answers '{"<run>": {"action": "adopt", "session": "<live-session>"}}'
```

## 4. Release what was not answered

```bash
reckon crew decision release --session <this-session>
```

This gives up the claim on every choice the lead did not answer, the dropped
plan-block choices included, so the next presentation offers them again. A
claim left behind hides the decision from every other presenter, which reads
as a decision that no longer waits.

## 5. The report

A few lines, after the answers are recorded:

- each decision answered: plan and section, the option chosen, and whether it
  differs from the recommendation;
- what each answer releases;
- any decision skipped for having no options, or held in `claimed_elsewhere`
  by another presenting session, named with that session;
- any `unread_projects` entry for this project, with the refusal's words;
- one line with the count of `unreached` sessions, only when it is not zero.
  They are sessions whose unrecorded decisions could not be asked for; list
  them only if the lead asks.

The call's `asked` list is the asks it wrote this time. Send each once with
the harness's own peer message to the `name` it carries:

> If a decision waits on the lead and is not recorded, record it with
> `reckon crew decision record --record -` so it can be presented.

Never send a second ask to a session in `already_asked`.
