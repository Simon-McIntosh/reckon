"""Count operator uses of the two retired refusal escapes over a window.

A use is a promotion invocation -- `crew complete` or `crew merge`, CLI or the
`mcp__reckon__crew` action -- that carries `--no-impl-change` or `--outcome`
with a non-empty value. Text mentions, empty values, `--outcomes`, heredoc and
script bodies, and sidechain records are excluded. The population is the
coordinator sessions the run store records for the window; the denominators are
the runs those covered coordinators completed in the same window.

The transcript walk, the shell-token split, the crew-verb scan, the run-id
pattern and the run-store read are `reckon.velocity`'s, so the two transcript
readers cannot drift apart. This module adds only what the escape census needs
on top: heredoc stripping, segment grouping, pairing every flag occurrence with
its value, and resolving a run named through a same-command variable.

Read-only over the run store and the harness transcripts. Prints the result as
JSON and writes the same document to --out.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import pathlib
import re
import sqlite3

from reckon import run_store, velocity

RUN_ID = velocity.RUN_ID
PROMOTION_VERBS = velocity.PROMOTION_VERBS | {"merge"}
HEREDOC = re.compile(
    r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[^\n]*\n.*?\n\1\b", re.DOTALL
)
VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
CORRECTIVE_KINDS = frozenset({"resume", "redispatch"})
FLAGS = ("--no-impl-change", "--outcome")
SHELL_TOOLS = ("Bash", "exec_command", "shell_command")


def stamp(value):
    """Parse a timestamp; a value with no offset is UTC, never host-local.

    The window bounds are written as bare dates, so reading them as host-local
    would move both edges by the host's offset and make the window depend on
    where the census ran.
    """
    try:
        moment = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(dt.UTC)


def projects(db_path):
    """Each project the store holds runs for, so its reader can be asked per project.

    The store's reader answers one project at a time. Listing the projects is
    the only direct read of the store file this module keeps; every run record
    comes back through the same reader the velocity ledger uses.
    """
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT DISTINCT project FROM runs ORDER BY project")
        return [name for (name,) in rows if name]
    finally:
        connection.close()


def load_runs(db_path):
    """Every stored run, keyed by run id, with the store reader's own record."""
    rows = {}
    for name in projects(db_path):
        for record in run_store.stored_run_rows(name, path=db_path) or []:
            run_id = record.get("run_id")
            if run_id:
                rows[run_id] = {"project": name, "record": record}
    return rows


def coordinator_session(record):
    node = record.get("node_definition") or {}
    coordinator = node.get("coordinator") or {}
    return coordinator.get("runtime_session_id") or coordinator.get("session_id")


def segments(command):
    """Split a command into shell-separated segments, script bodies removed.

    The token split is velocity's, so a command that splits here splits the same
    way for the promotion reader. Grouping the tokens back into segments is what
    this census adds: a segment carrying a promotion verb is one invocation.
    """
    text = command or ""
    while True:
        stripped = HEREDOC.sub("", text)
        if stripped == text:
            break
        text = stripped
    out, current = [], []
    for token in velocity._shell_tokens(text):
        if token and set(token) <= set("&|;()"):
            if current:
                out.append(current)
            current = []
            continue
        current.append(token)
    if current:
        out.append(current)
    return out


def flag_values(tokens):
    found = []
    for index, token in enumerate(tokens):
        if token not in FLAGS:
            continue
        value = tokens[index + 1] if index + 1 < len(tokens) else ""
        if value.startswith("--"):
            value = ""
        found.append((token, value))
    return found


def assignments_in(tokens_by_segment):
    assignments = {}
    for tokens in tokens_by_segment:
        for token in tokens:
            match = ASSIGNMENT.match(token)
            if not match:
                continue
            value = match.group(2).strip("\"'")
            if RUN_ID.fullmatch(value):
                assignments[match.group(1)] = value
    return assignments


def resolve_run(tokens, assignments):
    for token in tokens:
        if RUN_ID.fullmatch(token):
            return token, "literal"
    for token in tokens:
        for name in VARIABLE.findall(token):
            if name in assignments:
                return assignments[name], "variable"
    return None, "unresolved"


def crew_verbs(tokens):
    """The verb token following each ``crew`` token, velocity's adjacency rule.

    ``velocity._crew_verbs`` applies this rule by splitting the command text
    itself. The census already holds that split, and re-joining the tokens to
    hand them back would lose an escaped quote and make the second split read
    the command differently, so the rule is applied to the tokens in place.
    """
    return {
        tokens[index + 1] for index, word in enumerate(tokens[:-1]) if word == "crew"
    }


def promotion_segments(tokens_by_segment):
    """Each segment that carries a promotion verb, with its index.

    The verb vocabulary is velocity's, widened by ``merge``, the other way the
    operator completes a run.
    """
    for index, tokens in enumerate(tokens_by_segment):
        if crew_verbs(tokens) & PROMOTION_VERBS:
            yield index, tokens


def classify(record):
    attempt = str(record.get("attempt_kind") or "")
    role = str(record.get("role") or "")
    repairs = str(record.get("repairs") or "").strip()
    impl_move = record.get("impl_move") or {}
    return {
        "role": role,
        "attempt_kind": attempt,
        "gate": str(record.get("gate") or ""),
        "repairs": repairs,
        "corrective": attempt in CORRECTIVE_KINDS or bool(repairs),
        "review": role == "review",
        "verdict": str(impl_move.get("verdict") or ""),
        "impl_reason": str(impl_move.get("reason") or ""),
    }


def session_uses(path, start, end):
    """Return (uses, raw command texts, tool calls read) for one transcript.

    The record walk is velocity's ``transcript_tool_blocks``: it skips sidechain
    records and anything outside the window, exactly as the promotion reader
    does. The window's end is passed one microsecond short because that reader's
    bound is inclusive while a census window is half-open, so adjacent windows
    share no record. Streaming duplicates are collapsed by block id, which the
    reader leaves to its callers.
    """
    uses, commands = [], []
    seen, blocks = set(), 0
    end_edge = stamp(end) - dt.timedelta(microseconds=1)
    for block in velocity.transcript_tool_blocks(
        path, window_start=start.isoformat(), window_end=end_edge.isoformat()
    ):
        if block.get("type") != "tool_use":
            continue
        identity = block.get("id")
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        blocks += 1
        name = block.get("name") or ""
        tool_input = block.get("input") or {}
        if name in SHELL_TOOLS:
            command = str(tool_input.get("command") or tool_input.get("cmd") or "")
            commands.append(command)
            tokens_by_segment = segments(command)
            if not tokens_by_segment:
                continue
            assignments = assignments_in(tokens_by_segment)
            for index, tokens in promotion_segments(tokens_by_segment):
                values = flag_values(tokens)
                if not values:
                    continue
                run, how = resolve_run(tokens, assignments)
                for flag, value in values:
                    if not value:
                        continue
                    uses.append(
                        {
                            "flag": flag,
                            "value": value,
                            "run": run,
                            "resolution": how,
                            "segment": index,
                            "command_sha": hashlib.sha256(command.encode()).hexdigest()[
                                :16
                            ],
                            "source": f"{path}:{identity or ''}",
                        }
                    )
        elif name == "mcp__reckon__crew":
            action = str(tool_input.get("action") or "").lower()
            if action not in ("complete", "merge", "promote"):
                continue
            text = json.dumps(tool_input, sort_keys=True)
            commands.append(text)
            run = str(tool_input.get("run") or tool_input.get("run_id") or "")
            for flag, key in (
                ("--no-impl-change", "no_impl_change"),
                ("--outcome", "outcome"),
            ):
                value = str(tool_input.get(key) or "")
                if not value.strip():
                    continue
                uses.append(
                    {
                        "flag": flag,
                        "value": value,
                        "run": run if RUN_ID.fullmatch(run) else None,
                        "resolution": "literal"
                        if RUN_ID.fullmatch(run)
                        else "unresolved",
                        "segment": 0,
                        "command_sha": hashlib.sha256(text.encode()).hexdigest()[:16],
                        "source": f"{path}:{identity or ''}",
                    }
                )
    return uses, commands, blocks


def bucket_for(flag, kind, use):
    if kind is None:
        return (
            "target-unresolved"
            if use["resolution"] == "unresolved"
            else "target-not-in-store"
        )
    if flag == "--no-impl-change":
        if kind["corrective"]:
            return "corrective-run"
        if kind["gate"] != "passed":
            return "non-passing-gate"
        if kind["review"]:
            return "review-run"
        return "ordinary-implement-run"
    if kind["review"]:
        return "review-run"
    return "other-run"


def rate(numerator, denominator):
    return round(100.0 * numerator / denominator, 1) if denominator else None


SELFTEST_CASES = [
    (
        "a promotion carrying a value counts",
        (
            "reckon crew complete --run r-20261119T181844971547-polygon "
            '--gate passed --no-impl-change "diagnosis node"'
        ),
        1,
    ),
    (
        "an empty value is not a use",
        (
            "reckon crew complete --run r-20261119T181844971547-polygon "
            '--gate passed --no-impl-change ""'
        ),
        0,
    ),
    (
        "the plural --outcomes is a different option",
        (
            "reckon crew complete --run r-20261119T181844971547-polygon "
            "--gate passed --outcomes summary"
        ),
        0,
    ),
    (
        "a heredoc body is a script, not an outcome",
        (
            "cat > /tmp/land.sh <<'EOF'\n"
            "reckon crew complete --run r-20261119T181844971547-polygon "
            "--no-impl-change inside-a-scaled-script\n"
            "EOF"
        ),
        0,
    ),
    (
        "a read that greps the flag is not a use",
        "grep -n --no-impl-change docs/plans/example.html",
        0,
    ),
    (
        "two promotion segments are two invocations",
        (
            "reckon crew complete --run r-20261120T101010101010-other "
            '--outcome "one"; reckon crew complete '
            '--run r-20261121T101010101010-third --outcome "two"'
        ),
        2,
    ),
    (
        "a run named through a same-command variable resolves",
        (
            "R=r-20261119T181844971547-polygon; reckon crew complete --run $R "
            '--outcome "three"'
        ),
        1,
    ),
]


def selftest():
    """Check the discriminating rules fire, against a naive substring count.

    The red arm repeats every case with all rules switched off. It must
    over-count exactly where a rule does work, so a passing run shows the rules
    fire rather than that the scanner is blind.
    """
    failures = 0
    red_differences = 0
    for label, command, expected in SELFTEST_CASES:
        tokens_by_segment = segments(command)
        got = sum(
            sum(1 for _, value in flag_values(tokens) if value)
            for _, tokens in promotion_segments(tokens_by_segment)
        )
        naive = len(re.findall(r"--no-impl-change|--outcome", command))
        print(
            f"{'PASS' if got == expected else 'FAIL'} counted={got} "
            f"naive={naive} expected={expected} | {label}"
        )
        failures += got != expected
        red_differences += naive != got
    tokens = segments(SELFTEST_CASES[-1][1])
    run, how = resolve_run(tokens[-1], assignments_in(tokens))
    if run == "r-20261119T181844971547-polygon" and how == "variable":
        print("PASS variable run resolution")
    else:
        print(f"FAIL variable run resolution: {run} via {how}")
        failures += 1
    print(
        f"cases={len(SELFTEST_CASES)} failures={failures} "
        f"red-arm-differences={red_differences}"
    )
    return 0 if failures == 0 and red_differences >= 4 else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--selftest", action="store_true", help="check the scanning rules only"
    )
    parser.add_argument("--window", help="start..end in ISO UTC")
    parser.add_argument("--out")
    parser.add_argument(
        "--transcripts",
        default=str(pathlib.Path.home() / ".claude" / "projects"),
    )
    parser.add_argument(
        "--db",
        default=str(
            pathlib.Path.home() / ".config" / "reckon" / "crew" / "run_store.db"
        ),
    )
    args = parser.parse_args()
    if args.selftest:
        raise SystemExit(selftest())
    if not args.window or not args.out:
        parser.error("--window and --out are required unless --selftest is given")
    start, end = (stamp(part) for part in args.window.split(".."))
    root = pathlib.Path(args.transcripts)
    runs = load_runs(args.db)

    dispatched = collections.defaultdict(list)
    for run_id, item in runs.items():
        at = stamp(item["record"].get("dispatched_at"))
        if at and start <= at < end:
            session = coordinator_session(item["record"])
            if session:
                dispatched[session].append(run_id)

    covered, missing = {}, []
    for session in sorted(dispatched):
        paths = sorted(root.glob(f"*/{session}.jsonl"))
        if paths:
            covered[session] = paths
        else:
            missing.append(session)

    uses, commands = [], []
    call_counts = {}
    for session, paths in covered.items():
        call_counts[session] = 0
        for path in paths:
            found, found_commands, found_calls = session_uses(path, start, end)
            for use in found:
                use["session"] = session
            uses.extend(found)
            commands.extend(found_commands)
            call_counts[session] += found_calls

    completed = collections.Counter()
    corrective_exempt = 0
    exempt_with_flag = 0
    for run_id, item in runs.items():
        record = item["record"]
        at = stamp(record.get("completed_at"))
        if not at or not (start <= at < end):
            continue
        if coordinator_session(record) not in covered:
            continue
        kind = classify(record)
        completed["total"] += 1
        if kind["review"]:
            completed["review"] += 1
        if kind["corrective"]:
            completed["corrective"] += 1
        if kind["gate"] != "passed":
            completed["non_passing_gate"] += 1
        if kind["impl_reason"].startswith("corrective-run:"):
            corrective_exempt += 1
            if any(
                use["run"] == run_id and use["flag"] == "--no-impl-change"
                for use in uses
            ):
                exempt_with_flag += 1

    buckets = collections.Counter()
    distinct_by_bucket = collections.defaultdict(set)
    distinct_all = collections.defaultdict(set)
    for use in uses:
        target = runs.get(use["run"]) if use["run"] else None
        kind = classify(target["record"]) if target else None
        use["bucket"] = bucket_for(use["flag"], kind, use)
        buckets[(use["flag"], use["bucket"])] += 1
        key = (
            use["run"] or f"unresolved:{use['session']}:{use['segment']}",
            use["flag"],
            use["value"],
        )
        distinct_by_bucket[(use["flag"], use["bucket"])].add(key)
        distinct_all[use["flag"]].add(key)

    mentions = collections.Counter()
    for command in commands:
        for flag in FLAGS:
            mentions[flag] += command.count(flag)

    invocations = collections.Counter(use["flag"] for use in uses)
    no_impl_corrective = buckets[("--no-impl-change", "corrective-run")]
    no_impl_corrective_distinct = len(
        distinct_by_bucket[("--no-impl-change", "corrective-run")]
    )
    outcome_review = buckets[("--outcome", "review-run")]
    outcome_review_distinct = len(distinct_by_bucket[("--outcome", "review-run")])

    result = {
        "window": [start.isoformat(), end.isoformat()],
        "population": {
            "coordinator_sessions_known": len(dispatched),
            "with_transcript": len(covered),
            "without_transcript": len(missing),
            "with_tool_calls_in_window": sum(
                1 for count in call_counts.values() if count
            ),
            "tool_calls_read": sum(call_counts.values()),
        },
        "runs_completed_by_covered_coordinators": dict(completed),
        "invocations": dict(invocations),
        "distinct": {flag: len(keys) for flag, keys in distinct_all.items()},
        "raw_mentions_in_commands": dict(mentions),
        "buckets": {
            f"{flag} {bucket}": count
            for (flag, bucket), count in sorted(buckets.items())
        },
        "rates_per_hundred": {
            "--no-impl-change on corrective": rate(
                no_impl_corrective, completed["corrective"]
            ),
            "--no-impl-change on corrective, distinct": rate(
                no_impl_corrective_distinct, completed["corrective"]
            ),
            "--outcome on review": rate(outcome_review, completed["review"]),
            "--outcome on review, distinct": rate(
                outcome_review_distinct, completed["review"]
            ),
        },
        "ledger_control": {
            "corrective_run_exempt_promotions": corrective_exempt,
            "of_those_carrying_no_impl_change": exempt_with_flag,
        },
        "sessions": {
            session: {
                "tool_calls": call_counts.get(session, 0),
                "uses": dict(
                    collections.Counter(
                        use["flag"] for use in uses if use["session"] == session
                    )
                ),
            }
            for session in covered
        },
        "every_use": uses,
    }
    pathlib.Path(args.out).write_text(json.dumps(result, indent=1, default=str))
    summary = {k: v for k, v in result.items() if k != "every_use"}
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
