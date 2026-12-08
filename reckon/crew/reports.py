"""Read a worker's manifest through a declared schema, not by scanning lines.

A worker writes its manifest as ``key: value`` text, commonly with prose around
it and Markdown decoration on the ``key:`` lines. That text form is YAML's own
shape — a ``|`` block scalar, a quoted scalar, an indented body, a ``- `` list —
so the reader declares a schema of fields and parses each field's body with a
real parser, :func:`yaml.compose`. Seven point repairs to the previous line
scanner did not generalise, because the scanner inferred a field's *type* from
how it happened to join and split a string: a comma in a manifest body then
applies to the wrong things. Measured cases the schema removes: a comma inside a
commit subject manufactured a fourth revision; a nested mapping arrived as the
empty string; a quoted item in a flow list was cut on the comma it had quoted
to protect; and a nested key was read out of its parent.

``yaml.compose`` rather than ``yaml.safe_load``: ``compose`` decodes the
structure — a sequence is a list, an indented body is a mapping, a quoted scalar
loses its quotes — while leaving every scalar's literal *text* alone, so an
identifier that happens to look numeric is never re-typed. ``compose`` is what
keeps the reader's two fixed defects fixed: ``1e5`` is an object id, not a
float, and a value's type comes from the schema rather than from splitting.

A list field is commonly written with its entries labelled — ``test_logs:``
followed by ``gate_after: <path>`` lines, or a ``commits`` block of
sha-and-subject lines carrying no bullet — and that text composes as a mapping
where the field declares a list. What a mapping in a list field means is one
item per line, each item the worker's own text for that line in the order
written. Both alternatives are worse than reading it: refusing it turned 27
delivered manifests on disk into refusals the previous line-scanning reader had
accepted, and taking it as the mapping itself hands a consumer a dict's keys
where paths and object ids belong.

Tolerance is preserved deliberately. A body whose composed shape the field
accepts is that shape; a body that is not well-formed YAML, or whose shape the
field does not declare, falls back to the text the worker wrote whenever the
field accepts text. A field that accepts neither the composed shape nor text is
refused, naming the field and the shapes the schema declares, because a wrong
value carried forward as a plausible one is worse than an honest refusal. A
mapping that composes as another mapping's key is unhashable, and it is read as
its own text rather than raising: no manifest a worker delivered may crash the
reader.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import tempfile
import time
import tokenize
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, NotRequired, TypedDict

import yaml

from reckon import doccheck, ledger
from reckon._plan_html import SECTION_NUMBER_PATTERN
from reckon.crew import manifest_faults
from reckon.crew import review as review_module
from reckon.crew.node import (
    NEEDS_HELP_FIELDS,
    NEEDS_HELP_MARKER,
    CrewError,
    TaskNode,
    is_test_path,
    negative_control_is_none,
    parse_duration,
)
from reckon.crew.runs import runs_dir

# ── Worker reports ──────────────────────────────────────────────────────────

# The manifest field naming the work a worker found beyond its own write scope,
# and the spelling it replaced. A manifest written before the rename carries the
# retired key; the parser maps it onto the current one on the way in, so an old
# manifest and a new one answer alike, and the retired spelling is never written
# back. The committed ledger row's key is a separate rename.
OUTSIDE_SCOPE = "outside_scope"
RETIRED_OUTSIDE_SCOPE = "follow_ons"

_MANIFEST_LIST_KEYS = (
    "commits",
    "changed_paths",
    "retry_failures",
    "test_logs",
    "orientation_write_paths",
    "artifacts",
    "evidence_inputs",
    OUTSIDE_SCOPE,
    "blockers",
)
_NONE_VALUES = {"", "none", "n/a", "-", "nil"}

# The list fields whose entries a guard consumes one at a time, each as its own
# path or its own token. A value joined by a separator the parser does not split
# is refused for these fields only, because that guard reads the entries
# separately and a joined value hands it a single entry: the write-scope audit
# checks the first path and passes every path after the separator, the cited-log
# audit opens the first log and never reads the rest, and a commit citation
# resolves the first identifier and hides the second. The rule for membership is
# that shape — some guard consumes the entries one by one — and the prose list
# fields (``artifacts``, ``evidence_inputs``, ``outside_scope``, ``blockers``) are
# outside it: a semicolon before a path there is ordinary punctuation rather
# than a join, so those fields keep the reading they had. ``test_logs`` and
# ``commits`` are drawn in beside the delivered paths because each is read that
# way. ``orientation_write_paths`` is included as a declaration of paths rather
# than a delivery, though a join there is already loud rather than silent:
# dispatch compares the field as a set against the declared write paths, so a
# joined value surfaces as an orientation mismatch. It is refused all the same,
# so the declaration is refused at the parse rather than at the dispatch that
# reads it.
_GUARDED_LIST_KEYS = frozenset(
    {"changed_paths", "orientation_write_paths", "test_logs", "commits"}
)

# The status spellings a worker writes. This is the single statement of the
# vocabulary: the classifier decides "was the worker working, not done" against
# these same sets, and the reader refuses a status word that is in neither set
# rather than carrying it forward as a state. A declared wait is its own
# outcome (recovery's WAITING_STATUS is the ``waiting`` member), and an
# unrecognised spelling is not proof of work, so neither is a member of the
# terminal or non-terminal sets.
TERMINAL_MANIFEST_STATUSES = frozenset({"complete", "blocked", "failed"})
NON_TERMINAL_MANIFEST_STATUSES = frozenset(
    {"in-progress", "in_progress", "running", "pending"}
)
# Every status value the reader accepts: terminal, still working, a declared
# wait, or a recovery artifact. ``derived`` is written by recovery's own
# manifest-fabrication (never by a worker) and the classifier reads it back
# through the ``derived`` field, so the reader must recognise it as a status
# rather than refuse the recovery pipeline's own file. A status outside this
# set and outside the unsubstituted template below leaves the outcome
# undetermined and the manifest is refused rather than the word being carried
# forward as a state.
MANIFEST_STATUSES = (
    TERMINAL_MANIFEST_STATUSES | NON_TERMINAL_MANIFEST_STATUSES | {"waiting", "derived"}
)


def manifest_status_is_template(value: Any) -> bool:
    """Whether a status still carries the dispatch contract's placeholder.

    An unsubstituted template is evidence the worker never wrote a verdict, not
    a fourth spelling of one, so it outlives the reader and reaches the
    classifier's unwritten handling rather than being refused as an unrecognised
    word.
    """
    status = str(value or "").strip().lower()
    choices = {part.strip(" <>\t") for part in status.split("|")}
    return "|" in status and choices == set(TERMINAL_MANIFEST_STATUSES)


# The declared schema: every manifest field and the shapes it accepts, as the
# single statement of what each field's value *is*. The parser is driven by this
# mapping rather than by the spelling of a line, so a field's type is what the
# schema says and not whatever joining-and-splitting a string happened to
# produce. ``text`` is one literal scalar; ``list`` is an ordered set of literal
# items; ``mapping`` is a nested key/value body. A field that carries more than
# one shape in the manifests on disk declares all of them — ``tests`` is commonly
# a sentence and sometimes a nested result map, and ``evidence_inputs`` is a list
# in the text form and a mapping in the JSON form.
_TEXT_SHAPE = frozenset({"text"})
_LIST_SHAPE = frozenset({"list"})
_MAPPING_SHAPE = frozenset({"mapping"})
_MANIFEST_SCHEMA: dict[str, frozenset[str]] = {
    **dict.fromkeys(_MANIFEST_LIST_KEYS, _LIST_SHAPE),
    "evidence_inputs": frozenset({"list", "mapping"}),
    "tests": frozenset({"text", "mapping"}),
    "failure_attribution": frozenset({"text", "mapping"}),
    "baseline_suite": frozenset({"text", "mapping"}),
    "after_suite": frozenset({"text", "mapping"}),
    "node": _TEXT_SHAPE,
    "status": _TEXT_SHAPE,
    "needs_help": _TEXT_SHAPE,
    "derived": _TEXT_SHAPE,
    "orientation_worktree": _TEXT_SHAPE,
    "orientation_base_sha": _TEXT_SHAPE,
    "measurement_module": _TEXT_SHAPE,
    "measurement_cwd": _TEXT_SHAPE,
}

# A text body whose parsed top-level fields are all outside the schema is
# incidental prose wearing a ``key: value`` shape — the body carries no field a
# manifest carries, so its status cannot be determined.
_MANIFEST_FIELD_KEYS = frozenset(_MANIFEST_SCHEMA)

# Fields whose items are identifiers a later command resolves, so their
# spelling must survive the parse. YAML's implicit typing would rewrite an
# identifier that resembles a number, and the reader has twice had to undo that
# (``1e5`` written as ``100000.0``); composing their flow sequences as literal
# text also keeps a quoted item whole, comma and all.
_IDENTIFIER_FIELDS = frozenset({"commits"})

# A manifest field whose presence alongside a missing status key still leaves
# the outcome undetermined. The list-attribute fields are exempt from this: a
# bare ``commits:``-shaped excerpt is a fragment of a manifest being read for
# its attributes, not a manifest that failed to declare a verdict, and the
# nested-key handling pins that such a fragment keeps parsing.
_OUTCOME_MANIFEST_FIELDS = (
    _MANIFEST_FIELD_KEYS
    - frozenset(_MANIFEST_LIST_KEYS)
    - frozenset({"status", "derived"})
)


# A line whose value is one of these has no value on that line at all — the
# indented body below it is the value, YAML block-scalar style. Returning the
# indicator itself is how a parse failure became a display that lied: a
# blocked run's reason once read as a single "|" character.
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?$")


def _is_block_indicator(value: str) -> bool:
    return bool(_BLOCK_SCALAR_RE.match(value)) or value in ('"', "'")


# A scalar a worker surrounded with one matching quote pair carries the quotes
# as presentation, YAML-style, not as part of the value. A worker that writes
# ``status: "complete"`` is stating a recognised verdict; leaving the quotes on
# the value turns it into an unrecognised status word, and the reader refuses
# the whole manifest — one field's formatting costs every field. The pair is
# stripped wherever a top-level scalar is read, before the status vocabulary,
# the block indicator and the embedded-key check all see it. Only a matching
# pair is removed, so an apostrophe inside a word keeps its place and a lone
# quote is left as written rather than half-stripped.
_QUOTE_CHARS = ('"', "'")


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in _QUOTE_CHARS:
        return value[1:-1]
    return value


# A manifest field key appearing later on the same line as another key's value.
# The tolerant reader captures the whole remainder of the line as the first
# key's value, so ``commits: ...; changed_paths: ...`` turns the commit into a
# corrupted string and the changed paths into an empty list — the shape the
# promotion guard for changed paths without a commit was built to catch. That
# pair is unambiguously structural because both fields are machine attributes.
# Other manifest words may occur naturally inside free prose, so matching the
# whole vocabulary would invent a top-level field that the author never wrote.
# A value that is itself a JSON literal is read whole because its keys are
# nested data rather than another top-level field.
_MANIFEST_KEY_ALTERNATION = "|".join(
    re.escape(key) for key in sorted(_MANIFEST_FIELD_KEYS, key=len, reverse=True)
)
_MANIFEST_KEY_ON_LINE_RE = re.compile(
    rf"\b({_MANIFEST_KEY_ALTERNATION})\s*:", re.IGNORECASE
)
_MARKDOWN_MANIFEST_FIELD_RE = re.compile(
    rf"^\s*(?:[-*]\s+)?(?:\*\*)?"
    rf"(?P<key>{_MANIFEST_KEY_ALTERNATION})(?:\*\*)?\s*:"
    rf"(?:\*\*)?\s*(?P<value>.*)$",
    re.IGNORECASE,
)
_SAME_LINE_FIELD_PAIRS = {"commits": frozenset({"changed_paths"})}


def _embedded_manifest_key(first: str, value: str) -> str | None:
    """Return the manifest key a top-level value carries, or None."""
    if not value:
        return None
    try:
        json.loads(value)
    except (TypeError, json.JSONDecodeError):
        pass
    else:
        return None
    permitted_seconds = _SAME_LINE_FIELD_PAIRS.get(first, ())
    for match in _MANIFEST_KEY_ON_LINE_RE.finditer(value):
        second = match.group(1).lower()
        if second in permitted_seconds:
            return second
    return None


def _two_keys_on_one_line_message(
    path: str | None, line_no: int, line: str, first: str, second: str
) -> str:
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: line {line_no} ({line!r}) carries two "
        f"keys on one line — '{first}:' is followed by '{second}:' before the "
        "line ends; the format is one key per line, and reading both would turn "
        "the earlier value into a corrupted string and the later key into an "
        "empty list, so the line is refused rather than silently misparsed"
    )


def _two_gate_commands_message(path: str | None, lines: list[str]) -> str:
    """The refusal for a manifest naming more than one gate command.

    Which of several ``tests:`` lines is the command cannot be decided from the
    file, and the reader that kept the last one ran a review answer as a shell
    command. Only one line can be the gate, so the ambiguity is refused with
    every line quoted rather than resolved by position.
    """
    quoted = "; ".join(repr(line) for line in lines)
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: {len(lines)} 'tests:' lines each name a "
        f"gate command — {quoted} — and a manifest names exactly one, because "
        "nothing in the file says which of them is the command to run. Keep one "
        "'tests:' line carrying the command and move every other line into the "
        "field it belongs to, such as the outcome or a note"
    )


class ManifestParseError(CrewError, ValueError):
    """A manifest the reader can read as neither supported format.

    Subclasses both :class:`CrewError` and :class:`ValueError` so the refusal
    lands loudly on the classification and CLI surfaces (which catch
    ``CrewError``) and is still accepted by the promotion guards (which
    tolerate ``ValueError`` around a worker-authored file).
    """


class SuiteObservation(TypedDict):
    """One machine-readable suite result carried by a worker manifest."""

    revision: str
    command: str
    exit_status: int | None
    log_path: str
    log_digest: str
    completed: bool | None
    failure_count: int | None
    failure_ids: list[str] | None
    incomplete_processes: NotRequired[list[str]]


def parse_manifest(
    text: str,
    *,
    path: str | None = None,
    shape_findings: list[str] | None = None,
) -> dict[str, Any]:
    """Parse a worker manifest into structured fields.

    Two formats are read. A body whose first character is ``{`` or ``[`` is a
    JSON document and must be a JSON object; any other body is the tolerant
    ``key: value`` text form a worker writes around prose. A body that
    declares itself JSON and is not a readable object raises
    :class:`ManifestParseError` rather than falling back to the text reader —
    the text reader would return a well-formed-looking partial mapping, which
    is how a JSON manifest carrying ``"status": "complete"`` once came back
    with eight recognised keys and no status. A body whose status cannot be
    determined raises the same error: a non-blank text body that yields no
    ``key: value`` field at all — its ``status`` and ``commits`` under
    markdown headings, say — a body whose parsed fields are all incidental
    prose rather than manifest fields, a body whose parsed fields read as
    manifest fields but omit the status key altogether (a report wearing the
    ``node:`` shape), and a status that names a word no part of the system
    recognises. Each of these once fell back to the normalised partial mapping
    with no usable status, which the classifier read as a dead worker. Unknown
    keys are kept in both forms so nothing a worker took the trouble to state
    is silently dropped.

    Tolerant on purpose for the text form: a worker writes prose around its
    manifest and a strict parser would reject a delivered report over
    formatting.
    """
    if text.lstrip().startswith(("{", "[")):
        fields = _read_json_manifest(text, path=path, shape_findings=shape_findings)
    else:
        fields = _parse_text_manifest(text, path=path, shape_findings=shape_findings)
        if not fields and text.strip():
            # A non-blank text body from which no ``key: value`` field could be
            # read at all — a markdown-heading layout, say, where ``status`` and
            # ``commits`` sit under headings rather than at column 0 — parses to
            # an empty field set and then to the normalised shape with no
            # status and no commits, which the classifier reads as a vanished
            # worker. Such a body raises rather than half-succeeding.
            raise ManifestParseError(_unreadable_text_manifest_message(path))
    fields = _refuse_undetermined_status(fields, path)
    fields = _normalise_manifest_fields(fields, path=path)
    fields["needs_help"] = parse_needs_help(text) if NEEDS_HELP_MARKER in text else None
    return fields


def _line_indent(raw: str) -> int:
    """Return the number of leading whitespace characters on a line's raw form."""
    return len(raw) - len(raw.lstrip(" \t"))


def _parse_text_manifest(
    text: str,
    *,
    path: str | None = None,
    shape_findings: list[str] | None = None,
) -> dict[str, Any]:
    """Read the tolerant ``key: value`` text form, keeping unknown keys.

    The least-indented recognised manifest field establishes the top-level
    column. This preserves a whole manifest presented inside an indented
    Markdown block while preventing a key indented beneath a parent from being
    promoted into the top-level mapping. That same column is the block scalar's
    floor: a block body is written deeper than the fields around it, so a
    following field ends the block. Anchoring the end at column zero instead
    folds every field after a block scalar into its value whenever the manifest
    is wholly indented, because there the fields themselves begin with
    whitespace; the field that quietly empties is the commit list a promotion
    reads.

    A top-level line carrying a second manifest key after its value is refused
    here rather than misparsed: the tolerant reader would otherwise fold the
    whole remainder of the line into the first key's value and leave the later
    field absent (an empty list), which reads as a protection the worker never
    wrote. ``path`` names the file in the refusal.
    """
    fields: dict[str, Any] = {}
    key: str | None = None
    body_lines: list[str] = []
    body_is_block = False
    gate_command_lines: list[str] = []
    manifest_indent = min(
        (
            _line_indent(raw)
            for raw in text.splitlines()
            if _MARKDOWN_MANIFEST_FIELD_RE.match(raw)
        ),
        default=0,
    )

    def flush() -> None:
        nonlocal key, body_lines, body_is_block
        if key is not None:
            fields[key] = _read_field_body(
                key,
                body_lines,
                body_is_block,
                path=path,
                shape_findings=shape_findings,
            )
        key = None
        body_lines = []
        body_is_block = False

    def read_field(raw: str, line: str) -> re.Match[str] | None:
        # Workers commonly present manifest fields as Markdown list items or
        # emphasize their keys. Restrict the decorated form to the manifest
        # vocabulary so a prose bullet containing a colon stays prose.
        indent = _line_indent(raw)
        if indent != manifest_indent:
            return None
        decorated = _MARKDOWN_MANIFEST_FIELD_RE.match(raw)
        if decorated:
            return decorated
        return re.match(
            r"^(?P<key>[a-z][a-z0-9_-]*)\s*:\s*(?P<value>.*)$",
            line,
            re.IGNORECASE,
        )

    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        match = read_field(raw, line)
        if key is not None and match is None:
            # The body of the field just opened. It continues over blank lines,
            # over lines indented past the column the manifest's own fields
            # occupy, and over ``- item`` lines at the column itself; a field
            # line at that column ends it and is read below. The block ends at
            # the field column rather than at column zero because a manifest is
            # commonly presented wholly indented, where a trailing block would
            # otherwise swallow every field after it — the field that quietly
            # empties there is the commit list a promotion reads. The body is
            # parsed as a whole when the field closes, so its inner commas and
            # its nesting follow the declared shape rather than a join-and-split
            # of the lines.
            if (
                line == ""
                or _line_indent(raw) > manifest_indent
                or line.startswith(("-", "*"))
            ):
                body_lines.append(line)
            # A prose line inside the body belongs to no field and is dropped,
            # but it does not close the field it sits in: the old reader kept
            # the key open, so a list item written after a stray prose line
            # still reached its key.
            continue
        flush()
        if match:
            key = match.group("key").lower().replace("-", "_")
            if key == "tests":
                gate_command_lines.append(line)
                if len(gate_command_lines) > 1:
                    raise ManifestParseError(
                        _two_gate_commands_message(path, gate_command_lines)
                    )
            raw_value = match.group("value").strip()
            embedded = _embedded_manifest_key(key, _strip_matching_quotes(raw_value))
            if embedded:
                raise ManifestParseError(
                    _two_keys_on_one_line_message(
                        path, line_no=line_no, line=line, first=key, second=embedded
                    )
                )
            if key == "status" and re.fullmatch(r"`[^`]+`", raw_value):
                raw_value = raw_value[1:-1].strip()
            if raw_value == "":
                fields.setdefault(key, "")
                continue
            if _is_block_indicator(_strip_matching_quotes(raw_value)):
                fields.setdefault(key, "")
                body_is_block = True
                continue
            fields[key] = _read_inline_value(
                key, raw_value, path=path, shape_findings=shape_findings
            )
            key = None
    flush()
    return fields


def _shape_of(value: Any) -> str:
    """The composed shape of a field value, for comparison with the schema."""
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "mapping"
    return "text"


def _span_source_text(source: str, first: Any, last: Any) -> str:
    """The worker's own text between two composed nodes, whitespace-normalised."""
    return " ".join(source[first.start_mark.index : last.end_mark.index].split())


def _decode_yaml_node(node: Any, source: str) -> Any:
    """Decode a composed YAML node, keeping every scalar's literal text.

    A sequence becomes a list, a mapping becomes a dict, and a scalar becomes
    ``node.value`` — the text the worker wrote, after YAML removes the quoting it
    applied. Reading ``node.value`` rather than the resolved Python object is
    what stops an object identifier that resembles a number (``1e5``) being
    written as one (``100000.0``): the schema, not YAML's implicit typing,
    decides a field's type.

    ``source`` is the composed text, which a key that is not a scalar composes
    into more than a string and so cannot become a dict key. Such a key stands in
    as its own span of the source rather than raising out of the reader.
    """
    if isinstance(node, yaml.SequenceNode):
        return [_decode_yaml_node(child, source) for child in node.value]
    if isinstance(node, yaml.MappingNode):
        return {
            _decode_mapping_key(key, source): _decode_yaml_node(value, source)
            for key, value in node.value
        }
    return node.value


def _decode_mapping_key(node: Any, source: str) -> Any:
    """A mapping key, taken as its own text when it is not hashable."""
    key = _decode_yaml_node(node, source)
    return (
        _span_source_text(source, node, node) if isinstance(key, (dict, list)) else key
    )


def _compose_node(text: str) -> Any:
    """The composed node for a manifest body, or None if it will not compose.

    A body that will not compose returns None rather than raising: a worker
    writes prose around its manifest, and the caller falls back to the text as
    written wherever the field's schema accepts text.
    """
    try:
        return yaml.compose(text)
    except yaml.YAMLError:
        return None


def _compose_document(text: str) -> Any:
    """Parse a manifest body, returning None when it is not well-formed YAML.

    ``yaml.compose`` is used rather than ``safe_load`` so the parse yields the
    structure while leaving implicit scalar typing alone.
    """
    node = _compose_node(text)
    if node is None:
        return None
    return _decode_yaml_node(node, text)


def _literal_list_items(text: str) -> list[str] | None:
    """A field body's items as the worker wrote them, each one literal text.

    Two shapes are read, and an item is literal text in both. A sequence's items
    are the writer's items, and an item that YAML types as a mapping is not the
    writer's intent for a field whose items are identifiers: a commit subject
    carrying a colon composes as a one-key mapping, and reading that as a dict
    hands a later command a mapping where an object id belongs. A mapping's
    entries are the lines a worker labelled its list with, so each entry is one
    item, keeping its label attached to the value it was written for rather than
    splitting the pair on its colon. In both shapes the writer's own span of the
    source stands in for the item, which is what keeps it whole however it is
    punctuated.
    """
    node = _compose_node(text)
    if isinstance(node, yaml.MappingNode):
        return [_span_source_text(text, key, value) for key, value in node.value]
    if not isinstance(node, yaml.SequenceNode):
        return None
    items = []
    for child in node.value:
        if isinstance(child, yaml.ScalarNode):
            items.append(child.value)
        else:
            items.append(_span_source_text(text, child, child))
    return items


def _body_document(lines: list[str]) -> str:
    """Dedent a field's body into a document the parser can read.

    The body is collected at the column the worker wrote it at, which for a
    wholly indented or tab-indented manifest is not column zero. Tabs are
    expanded first because YAML forbids them for indentation, and the common
    indent is then removed so the body stands as its own document.
    """
    expanded = [line.expandtabs(8) for line in lines]
    indents = [len(line) - len(line.lstrip()) for line in expanded if line.strip()]
    floor = min(indents, default=0)
    dedented = [line[floor:] if line.strip() else "" for line in expanded]
    return "\n".join(dedented).strip("\n")


def _joined_body_text(lines: list[str]) -> str:
    """Join a body written as list items into prose, dropping the bullets."""
    parts = [line.lstrip("-* ").strip() for line in lines if line.strip()]
    return ", ".join(parts)


def _schema_shape_message(
    path: str | None = None,
    field: str = "",
    shape: str = "",
    allowed: frozenset[str] = frozenset(),
) -> str:
    where = f" at {path}" if path else ""
    accepts = " or ".join(sorted(allowed))
    return (
        f"cannot read manifest{where}: field '{field}' carries a {shape} where "
        f"the manifest schema accepts {accepts}; the field is refused rather "
        "than carried forward as a plausible value"
    )


def _read_field_body(
    name: str,
    lines: list[str],
    is_block: bool,
    *,
    path: str | None,
    shape_findings: list[str] | None = None,
) -> Any:
    """Build a field's value from the body written beneath its key."""
    allowed = _MANIFEST_SCHEMA.get(name)
    if is_block:
        # ``|`` or ``>``: the body is the value's text, which is what a worker
        # writes for a prose field whatever shape the schema declares.
        return "\n".join(lines).strip()
    if not any(line.strip() for line in lines):
        return ""
    body = _body_document(lines)
    if name in _IDENTIFIER_FIELDS or allowed == _LIST_SHAPE:
        # A list field's items are the text the worker wrote, not whatever YAML
        # types that text to be: an item carrying a colon composes as a mapping,
        # and so does a field whose entries the worker labelled. Both are read
        # as one item per line — an object id, a path and a labelled entry are
        # not dicts, and a dict's keys where they belong is a silent misread.
        items = _literal_list_items(body)
        if items is not None:
            return items
    value = _compose_document(body)
    if value is None:
        # Not well-formed YAML: prose, kept as written.
        return (
            _joined_body_text(lines)
            if allowed == _LIST_SHAPE
            else "\n".join(lines).strip()
        )
    shape = _shape_of(value)
    if allowed is None or shape in allowed:
        return value
    if shape == "mapping":
        # A nested mapping under a field whose schema accepts text alone is the
        # malformed pair this reader refuses, rather than flattening it into a
        # comma list or emptying it to a blank — either of which reads as a
        # protection the worker never wrote. A list field does not reach here:
        # its mapping body was read as one item per labelled line above.
        raise ManifestParseError(_schema_shape_message(path, name, shape, allowed))
    if shape == "list":
        # A list under a field whose schema declares text or a mapping is a
        # shape no reader of that field declares. The parse still yields the
        # joined text the tolerant reader has always produced, so an older
        # manifest keeps reading, but the manifest check collects the refusal
        # and names the field, because the joined value looks like the text the
        # reader expects while the entries the worker wrote are no longer
        # separable.
        if shape_findings is not None:
            shape_findings.append(_schema_shape_message(path, name, "list", allowed))
        return _joined_body_text(lines)
    return "\n".join(lines).strip()


def _read_inline_value(
    name: str,
    raw_value: str,
    *,
    path: str | None = None,
    shape_findings: list[str] | None = None,
) -> Any:
    """Build a field's value from the text written after its key on one line.

    An inline value is one scalar in this format, so it is returned as the
    worker's literal text with one matching quote pair removed; a ``list``
    field's comma-separated items are split downstream by :func:`_as_list`. The
    exception is a flow sequence in a field whose schema declares its items to
    be identifiers rather than data: there the sequence is composed through the
    parser as literal text, so a quoted item keeps the comma it quoted to
    protect instead of being cut on it, while every other field's flow list keeps
    the numeric decoding it has always had, where ``[1e5]`` is the number it
    names.
    """
    if name in _IDENTIFIER_FIELDS and raw_value.startswith("["):
        items = _literal_list_items(raw_value)
        if items is not None:
            return items
    stripped = _strip_matching_quotes(raw_value)
    allowed = _MANIFEST_SCHEMA.get(name)
    if allowed is not None and "list" not in allowed and stripped.startswith("["):
        # A JSON array written on the key's own line is the same shape defect a
        # block list under a non-list field is: the reader would carry the
        # array's literal text where it expects one command, so the field is
        # named rather than read as a plausible string.
        try:
            parsed = json.loads(stripped)
        except (TypeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, list) and shape_findings is not None:
            shape_findings.append(_schema_shape_message(path, name, "list", allowed))
    return stripped


class _RepeatedKeysObject(dict):
    """A decoded JSON object that also carries the values of a repeated key.

    ``dict`` semantics are kept — the last value written wins, as the decoder
    does — so every reader seeing the mapping is unaffected. The repeated values
    ride beside it only so a refusal can name what was dropped.
    """

    repeated_tests_values: tuple[str, ...] = ()


def _object_keeping_repeated_keys(pairs: list[tuple[str, Any]]) -> _RepeatedKeysObject:
    """Decode one JSON object, keeping every value written under ``tests``."""
    value = _RepeatedKeysObject(pairs)
    value.repeated_tests_values = tuple(
        item_value if isinstance(item_value, str) else json.dumps(item_value)
        for item_value in (v for k, v in pairs if k == "tests")
    )
    return value


def _read_json_manifest(
    text: str,
    *,
    path: str | None,
    shape_findings: list[str] | None = None,
) -> dict[str, Any]:
    """Read a JSON manifest body, refusing anything that is not an object.

    A repeated key is legal JSON but has no defined meaning: the decoder keeps
    the last value and drops the others, which is how a second ``tests`` key
    became the gate command. The body is decoded through a hook that keeps every
    value written under ``tests``, so the refusal can quote all of them rather
    than the one the decoder happened to keep.
    """
    try:
        raw = json.loads(text, object_pairs_hook=_object_keeping_repeated_keys)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ManifestParseError(_unreadable_manifest_message(path)) from exc
    if not isinstance(raw, dict):
        raise ManifestParseError(_unreadable_manifest_message(path))
    repeated = getattr(raw, "repeated_tests_values", ())
    if len(repeated) > 1:
        raise ManifestParseError(
            _two_gate_commands_message(path, [f"tests: {value}" for value in repeated])
        )
    for name, value in raw.items():
        allowed = _MANIFEST_SCHEMA.get(name)
        if not allowed:
            # A key the schema does not declare has no declared shape to judge.
            continue
        shape = _shape_of(value)
        if shape in allowed:
            continue
        if shape == "list":
            # The same rule the text reader applies: a list under a field whose
            # reader declares text or a mapping is carried forward as written,
            # and the value is not separable the way its reader expects, so the
            # manifest check names the field. Every other shape is left to the
            # readers that already judge it — a JSON manifest writes a scalar
            # where the schema declares a list, and refusing that here would
            # reject records the text form has always accepted.
            if shape_findings is not None:
                shape_findings.append(_schema_shape_message(path, name, shape, allowed))
            continue
    return raw


def _unreadable_manifest_message(path: str | None) -> str:
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: the body starts as JSON but is not a "
        "well-formed JSON object; expected a JSON object or the "
        "'key: value' text form"
    )


def _unreadable_text_manifest_message(path: str | None) -> str:
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: the body is present but no 'key: value' "
        "field could be read, so its status cannot be determined; expected a "
        "JSON object or the 'key: value' text form"
    )


def _refuse_undetermined_status(
    fields: dict[str, Any], path: str | None
) -> dict[str, Any]:
    """Raise when the parsed fields still leave the status undetermined.

    Three shapes are undetermined rather than merely absent. A body whose
    parsed top-level fields are all outside the manifest vocabulary is prose
    wearing a ``key: value`` shape, not a manifest; a body whose parsed fields
    read as manifest fields but omit the status key entirely is a report
    wearing a manifest shape, not a worker verdict; and a status naming a word
    no part of the system recognises would be carried forward as a state it
    never was. All three raise. A bare list-attribute excerpt (``commits:``
    without a status, say) keeps parsing — it is a fragment of a manifest being
    read for its attributes, not a verdictless manifest — and a body declaring
    itself a recovery artifact through a truthy ``derived`` field keeps parsing
    too, because recovery fabricates that shape without a status when it
    preserves a terminal run's evidence. A well-formed terminal, non-terminal
    or waiting status — and an unsubstituted terminal template, which the
    classifier reads as unwritten rather than refused — keeps parsing.
    """
    if fields and not (set(fields) & _MANIFEST_FIELD_KEYS):
        raise ManifestParseError(
            _incidental_prose_manifest_message(path, sorted(fields))
        )
    if "status" not in fields and not _declares_derived(fields):
        outcome_fields = set(fields) & _OUTCOME_MANIFEST_FIELDS
        if outcome_fields:
            raise ManifestParseError(
                _missing_status_manifest_message(path, sorted(outcome_fields))
            )
    status = fields.get("status")
    if (
        status is not None
        and not manifest_status_is_template(status)
        and str(status).strip().lower() not in MANIFEST_STATUSES
    ):
        raise ManifestParseError(
            _unknown_status_word_manifest_message(path, status, fields)
        )
    return fields


def _incidental_prose_manifest_message(path: str | None, keys: list[str]) -> str:
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: the body reads as fields "
        f"({', '.join(keys)}) but none of them is a manifest field, so its "
        "status cannot be determined; expected a JSON object or the "
        "'key: value' text form carrying a status line"
    )


def _unknown_status_word_manifest_message(
    path: str | None, word: object, fields: Mapping[str, Any] | None = None
) -> str:
    where = f" at {path}" if path else ""
    recognised = ", ".join(sorted(MANIFEST_STATUSES))
    message = (
        f"refused manifest{where}: field 'status' rejected value {word!r} "
        f"because it is not a recognised manifest status (recognised: "
        f"{recognised}); the manifest structure and all remaining fields "
        "parsed successfully"
    )
    # A body refused for its status word can also carry a wait declaration, and
    # a declaration beside a status no reader accepts can never be probed.
    # Quoting it here is the only place both are still in hand: the classifier
    # reads a manifest the reader refused as an error text, which keeps the
    # probe line out of everything downstream, and a coordinator otherwise
    # repairs the status and leaves the wait still unrunnable.
    declared_wait = _declared_wait_text(fields or {})
    if declared_wait:
        message += (
            f"; the body also declares the wait {declared_wait}, which no reader "
            "can probe while the status names no wait"
        )
    return message


def _declared_wait_text(fields: Mapping[str, Any]) -> str:
    """The wait a refused manifest declares, as the field and value a repair edits."""
    for key in ("wait_probe", "wait_file"):
        value = fields.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, list):
            # The parsed array is quoted in the form a repair writes it back.
            return f"{key} {json.dumps(value)!r}"
        return f"{key} {str(value).strip()!r}"
    return ""


def _missing_status_manifest_message(path: str | None, keys: list[str]) -> str:
    where = f" at {path}" if path else ""
    return (
        f"cannot read manifest{where}: the body reads as manifest fields "
        f"({', '.join(keys)}) but carries no status key, so its status cannot "
        "be determined; expected a JSON object or the 'key: value' text form "
        "carrying a status line"
    )


def _declares_derived(fields: dict[str, Any]) -> bool:
    """Whether the body declares itself a recovery artifact via ``derived``.

    Mirrors recovery's truthy reading so the reader never refuses the artifact
    recovery fabricates to preserve a terminal run whose worker omitted its
    manifest: that body carries no status key, only ``derived`` and whatever
    evidence existed alongside it.
    """
    return str(fields.get("derived") or "").strip().lower() in {"1", "true", "yes"}


def _suite_arm_field_names(fields: Mapping[str, Any] | dict[str, Any]) -> list[str]:
    """The suite-arm keys a manifest records, unlabelled pair first.

    A run armed on more than one population reports each population's arms
    apart, as ``baseline_suite_UNIT`` beside ``after_suite_UNIT`` and so on, so
    neither population's failures are judged against the other's baseline. A
    labelled arm is typed exactly as the unlabelled one is, so a reader of the
    parsed mapping sees a decoded observation whether the arm is labelled or
    not.
    """
    names = ["baseline_suite", "after_suite"]
    for key in fields:
        for prefix in ("baseline_suite_", "after_suite_"):
            if key.startswith(prefix) and key != prefix and key not in names:
                names.append(key)
    return names


def _normalise_manifest_fields(
    fields: dict[str, Any], *, path: str | None = None
) -> dict[str, Any]:
    """Apply the typed post-processing shared by both manifest formats."""
    # The retired spelling of the outside-scope field is mapped onto the current
    # one and dropped, so a manifest written either way presents one key.
    if RETIRED_OUTSIDE_SCOPE in fields:
        retired = fields.pop(RETIRED_OUTSIDE_SCOPE)
        fields.setdefault(OUTSIDE_SCOPE, retired)
    has_retry_failures = "retry_failures" in fields
    _refuse_glued_suite_arm_key(fields, path=path)
    for name in _GUARDED_LIST_KEYS:
        _refuse_joined_list_separator(name, fields.get(name), path=path)
    for name in _MANIFEST_LIST_KEYS:
        value = fields.get(name)
        coerced = (
            _coerce_commit_identifiers(value)
            if name == "commits"
            else _coerce_list_field(value)
        )
        if name in _GUARDED_LIST_KEYS:
            coerced = _split_entry_tokens(coerced)
        fields[name] = coerced
    _refuse_changed_path_redirections(fields.get("changed_paths"), path=path)
    for name in _suite_arm_field_names(fields):
        fields[name] = _typed_suite_observation(fields.get(name))
    fields["failure_attribution"] = _typed_failure_attribution(
        fields.get("failure_attribution")
    )
    retry_failures = fields["retry_failures"]
    fields["retry_counted_failures"] = (
        counted_retry_failures(retry_failures, fields["failure_attribution"])
        if has_retry_failures and isinstance(retry_failures, list)
        else None
    )
    return fields


def _refuse_changed_path_redirections(value: Any, *, path: str | None) -> None:
    """Keep shell redirections from being read as repository-relative paths."""
    if not isinstance(value, list):
        return
    for item in value:
        if not isinstance(item, str) or not re.match(r"^(?:\d*|&)[<>]", item):
            continue
        where = f" at {path}" if path else ""
        raise ManifestParseError(
            f"cannot read manifest{where}: changed_paths item {item!r} is a "
            "shell redirection, not a changed file path; remove this item "
            "from changed_paths or replace it with the actual file path"
        )


def _coerce_list_field(value: Any) -> Any:
    """Type a list-carrying field, keeping a structured value intact.

    A JSON manifest may carry a dict where the text form carries a comma- or
    newline-separated list (structured ``evidence_inputs`` is the real case);
    splitting a dict's repr would mangle it, so only a list or a string is
    split.
    """
    if value is None or isinstance(value, (list, str)):
        return _as_list(value)
    return value


# The separator a worker reaches for when writing several list entries on one
# line. A list value is split on commas and newlines only, so a value joined by
# a semicolon is read as a single entry: the guard that consumes the entries one
# at a time then reads only the first and every entry after the separator is
# never read, so the guard looks applied while covering one entry. A semicolon
# that stands before an entry-shaped token is that join rather than ordinary
# prose, so it is refused naming the field and the separator instead of being
# read as the one entry it is not. The entry-shaped test keeps a semicolon
# inside a sentence — a blocker or a non-blocking finding — from being mistaken
# for a join, because the token after it there is a word and neither a path nor
# an identifier.
_JOINED_LIST_SEPARATOR = ";"
_PATH_LIKE_TOKEN = re.compile(r"[A-Za-z0-9_.-]+\.[A-Za-z0-9]+")
_COMMIT_IDENTIFIER_TOKEN = re.compile(r"[0-9a-fA-F]{7,40}")
_SEMICOLON_THEN_TOKEN = re.compile(r";[^\S\n]*([^\s;]+)")


def _looks_like_a_list_entry_token(token: str) -> bool:
    """Whether a token reads as an entry of a guarded list field.

    The guard for each field consumes its entries as paths or as identifiers, so
    an entry-shaped token is either a path — a dotted filename or one carrying a
    separator — or a commit identifier. Anything else is prose, and a semicolon
    before prose is punctuation rather than a join.
    """
    bare = token.strip("\"'")
    if not bare:
        return False
    return (
        "/" in bare
        or bool(_PATH_LIKE_TOKEN.fullmatch(bare))
        or bool(_COMMIT_IDENTIFIER_TOKEN.fullmatch(bare))
    )


def _joined_list_separator_candidates(value: Any) -> list[str]:
    """The strings a list field's raw value offers for a separator scan.

    A value written as a string is scanned whole, so the joined case is caught
    before splitting; a value that already arrived as a list has each entry
    scanned, which catches an entry that kept a semicolon through its own
    split — a JSON array element, say. Any other shape carries no text this
    rule judges.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _split_entry_tokens(value: Any) -> Any:
    """Split one guarded list entry that holds several entry-shaped tokens.

    A worker commonly writes several paths or commit ids on one line separated by
    spaces, and the list parser splits on commas and newlines only, so the line
    is one entry: the guard that consumes the entries one at a time reads the
    first token as the whole path or identifier and every token after it is never
    read. A value whose whitespace-separated tokens are each entry-shaped is
    therefore read as those tokens in order. Anything carrying a token that is
    not entry-shaped keeps its present reading, so a commit id followed by its
    subject — or a path followed by a prose word — stays one entry. The commit
    field and every other guarded list field split here, so a line of commit ids
    and a line of log paths are read by one rule.
    """
    if not isinstance(value, list):
        return value
    split: list[Any] = []
    for item in value:
        tokens = item.split() if isinstance(item, str) else []
        if len(tokens) > 1 and all(
            _looks_like_a_list_entry_token(token) for token in tokens
        ):
            split.extend(tokens)
        else:
            split.append(item)
    return split


def _refuse_joined_list_separator(field: str, value: Any, *, path: str | None) -> None:
    """Refuse a guarded list field whose entries a semicolon joins.

    Called only for the fields in :data:`_GUARDED_LIST_KEYS`, whose entries a
    guard consumes one at a time: a joined value is read as one entry, so the
    guard sees only what precedes the first separator and every entry after it
    goes unread. The finding names the field and the separator, and the entry
    the separator stands before, so its author can rewrite the value as a comma
    list or a JSON array. ``None`` and an explicit nothing are left alone: this
    rule judges a joined value, not an empty one.
    """
    for candidate in _joined_list_separator_candidates(value):
        for match in _SEMICOLON_THEN_TOKEN.finditer(candidate):
            token = match.group(1)
            if not _looks_like_a_list_entry_token(token):
                continue
            where = f" at {path}" if path else ""
            raise ManifestParseError(
                f"cannot read manifest{where}: field '{field}' joins its "
                f"entries with {_JOINED_LIST_SEPARATOR!r} before {token!r}, a "
                "separator the list parser does not split on; the value is "
                "refused rather than read as a single entry, which would leave "
                "every entry after the separator unread by the guard that "
                "consumes them one at a time — write the entries "
                "comma-separated or as a JSON array"
            )


# A suite-observation key glued onto the word before it, with no separator and an
# object after it: a missing newline folded ``baseline_suite: {…}`` into the
# trailing prose of the field above. The lookbehind requires a letter or digit
# immediately before the key, so prose that quotes the key after a space or a
# backtick is ordinary text and keeps parsing. The arm is not a field then — the
# parser reads it as prose — so the manifest records no suite observation at all.
_GLUED_SUITE_ARM_KEY = re.compile(
    r"(?<=[A-Za-z0-9])(baseline_suite|after_suite):[^\S\n]*\{",
    re.IGNORECASE,
)
_SUITE_ARM_KEYS = ("baseline_suite", "after_suite")


def _refuse_glued_suite_arm_key(fields: dict[str, Any], *, path: str | None) -> None:
    """Refuse a suite observation folded into another field's prose.

    A worker's missing newline writes ``resolved herebaseline_suite: {…}``, and
    the reader keeps the whole line as the value of the field above it: the arm
    is never a field, so the manifest records no suite observation and a red-base
    admission has nothing to read. The refusal names the field the observation
    sits in and the arm, so its author moves the observation onto its own line.
    An arm the manifest does record on a line of its own is not this shape; the
    glued copy is then a quotation and is left as written.
    """
    for field, value in fields.items():
        for candidate in _joined_list_separator_candidates(value):
            for match in _GLUED_SUITE_ARM_KEY.finditer(candidate):
                arm = match.group(1).lower()
                if arm in fields:
                    continue
                where = f" at {path}" if path else ""
                raise ManifestParseError(
                    f"cannot read manifest{where}: field '{field}' carries "
                    f"'{arm}:' glued onto the prose before it with no separator, "
                    f"and the manifest has no '{arm}' line of its own, so the "
                    "observation is read as prose and the arm is lost; write the "
                    f"'{arm}' observation on its own line"
                )


_PARENTHESISED_GROUP = re.compile(r"\([^)]*\)")


def _without_parenthesised_path_list(value: Any) -> Any:
    """Drop a parenthesised path list written beside a commit id.

    A worker pairs each commit with the paths it touched — ``<sha> (a.py,
    b.py), <sha> (c.html)``. The comma reader splits inside the group, so the
    id keeps a lead-in and the paths arrive as entries no resolver can read.
    The group is an annotation rather than evidence, so it is dropped when every
    piece of what remains is entry-shaped. Anything else, such as a commit id
    followed by its subject, is kept as written.
    """
    if isinstance(value, str):
        if "(" not in value:
            return value
        stripped = _PARENTHESISED_GROUP.sub(" ", value)
        for piece in stripped.split(","):
            tokens = piece.split()
            if tokens and not all(
                _looks_like_a_list_entry_token(token) for token in tokens
            ):
                return value
        return stripped
    if isinstance(value, list):
        return [_without_parenthesised_path_list(item) for item in value]
    return value


def _coerce_commit_identifiers(value: Any) -> Any:
    """Type commit identifiers without interpreting their spelling as numbers.

    A comma- or newline-separated value is read as its items, and a bracketed
    list as its elements. A parenthesised path list beside the id is dropped
    first, because the comma reader would otherwise split inside it. Splitting
    several identifiers written on one line is left to the guarded-list rule
    that every such field shares, so the commits field is split once. An entry's
    optional ``commit:`` key labels the identifier rather than being part of it.
    """
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            value = _split_bracketed_list(text)
    entries = _coerce_list_field(_without_parenthesised_path_list(value))
    if isinstance(entries, list):
        return [
            re.sub(r"^commit:\s*", "", _commit_object_entry(entry)) for entry in entries
        ]
    return entries


#: The keys a commit written as an object names its revision under, in the
#: order they are read.
_COMMIT_OBJECT_REVISION_KEYS = ("sha", "commit", "revision")


def _commit_object_entry(entry: Any) -> str:
    """A commit citation in the ``<revision> <subject>`` spelling.

    A worker may write each commit as an object carrying its revision and
    subject, ``{"sha": "4c66de6", "subject": "fix: ..."}``. Every reader of the
    field reads a revision followed by its subject, so an object is spelled that
    way here, once, rather than each reader meeting the object's JSON text and
    finding no revision at its head. An object naming no revision under any
    known key keeps its text, so the reader that refuses it quotes what the
    worker wrote.
    """
    decoded = entry
    if isinstance(entry, str):
        text = entry.strip()
        if not (text.startswith("{") and text.endswith("}")):
            return entry
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return entry
    if not isinstance(decoded, dict):
        return entry if isinstance(entry, str) else json.dumps(entry)
    for key in _COMMIT_OBJECT_REVISION_KEYS:
        revision = str(decoded.get(key) or "").strip()
        if revision:
            subject = " ".join(str(decoded.get("subject") or "").split())
            return f"{revision} {subject}".strip()
    return entry if isinstance(entry, str) else json.dumps(entry)


def _typed_suite_observation(value: Any) -> SuiteObservation | str | None:
    """Type a suite observation whether it arrived as text or a JSON object."""
    if isinstance(value, dict):
        return _validate_suite_observation(value)
    return _parse_suite_observation(value)


def _parse_suite_observation(value: Any) -> SuiteObservation | str | None:
    """Decode an inline JSON observation while preserving malformed evidence.

    The same object written in YAML's flow style — ``{revision: abc, exit_status:
    1, completed: true}``, unquoted keys — is the record the worker meant, and
    the nested YAML form of it is already read as one. It is decoded here too,
    so neither the check nor promotion mistakes it for a prose arm.
    """
    if value is None or str(value).strip().lower() in _NONE_VALUES:
        return None
    try:
        raw = json.loads(str(value))
    except (TypeError, json.JSONDecodeError):
        raw = _flow_mapping_observation(str(value))
        if raw is None:
            return str(value)
    if not isinstance(raw, dict):
        return str(value)
    return _validate_suite_observation(raw)


_PLAIN_INTEGER = re.compile(r"[+-]?\d+")


def _flow_mapping_observation(text: str) -> dict[str, Any] | None:
    """A one-line YAML flow mapping as the object it writes, or None.

    Scalars keep their literal text, as everywhere else in this reader, so a
    revision that happens to be all digits stays a revision. Only the fields the
    observation types are converted, as JSON would have given them: the exit
    status and the failure count to integers, ``completed`` to a boolean.
    """
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    node = _compose_node(stripped)
    if not isinstance(node, yaml.MappingNode):
        return None
    decoded = _decode_yaml_node(node, stripped)
    if not isinstance(decoded, dict):
        return None
    for name in ("exit_status", "failure_count"):
        literal = decoded.get(name)
        if isinstance(literal, str) and _PLAIN_INTEGER.fullmatch(literal.strip()):
            decoded[name] = int(literal)
    completed = decoded.get("completed")
    if isinstance(completed, str) and completed.strip().lower() in {"true", "false"}:
        decoded["completed"] = completed.strip().lower() == "true"
    return decoded


def _validate_suite_observation(raw: dict[str, Any]) -> SuiteObservation:
    """Type the fields of an already-decoded suite observation."""
    exit_status = raw.get("exit_status")
    if isinstance(exit_status, bool) or not isinstance(exit_status, int):
        exit_status = None
    completed = raw.get("completed")
    if not isinstance(completed, bool):
        completed = None
    failure_count = raw.get("failure_count")
    if (
        isinstance(failure_count, bool)
        or not isinstance(failure_count, int)
        or failure_count < 0
    ):
        failure_count = None
    failure_ids = raw.get("failure_ids")
    if not isinstance(failure_ids, list) or any(
        not isinstance(item, str) or not item.strip() for item in failure_ids
    ):
        failure_ids = None

    def string_field(name: str) -> str:
        candidate = raw.get(name)
        return candidate.strip() if isinstance(candidate, str) else ""

    observation: SuiteObservation = {
        "revision": string_field("revision"),
        "command": string_field("command"),
        "exit_status": exit_status,
        "log_path": string_field("log_path"),
        "log_digest": string_field("log_digest"),
        "completed": completed,
        "failure_count": failure_count,
        "failure_ids": failure_ids,
    }
    incomplete = raw.get("incomplete_processes")
    if (
        isinstance(incomplete, list)
        and incomplete
        and all(isinstance(item, str) and item.strip() for item in incomplete)
    ):
        observation["incomplete_processes"] = [item.strip() for item in incomplete]
    return observation


# ── A suite record keyed by arm is refused where its author can fix it ───────
# The manifest template defines one flat record per suite arm, carrying
# ``revision``, ``command``, ``exit_status``, ``log_path``, ``completed`` and
# ``failure_ids`` at its top level. A worker whose gate has several arms
# naturally records an object keyed by arm instead, and validation folds that
# object into a canonical observation whose every field is empty: the arm then
# reads as one that declares no completion, and the refusal arrives at
# promotion, after the worker's process has ended and only a coordinator can
# restructure the record. The shape is judged here so its author sees the
# finding while the fix is still theirs.


def suite_observation(value: Any) -> Mapping[str, Any] | None:
    """The suite observation an arm carries, or ``None`` when it carries none.

    One reader for the manifest check and for the landing guard, so the two
    cannot disagree about which arms state a gate result — the disagreement that
    let a pair written as prose pass the check and be refused at landing, hours
    after the worker that wrote it had ended.

    An arm is the template's inline JSON observation only when it decodes to an
    arm's object: the JSON form, or the same object written as nested YAML (the
    parser hands back a mapping either way). Text states no observation at all —
    a prose sentence about the suite and a bare command string are the same
    shape, and neither carries a revision, an exit status or a list of failures.
    """
    return value if isinstance(value, Mapping) else None


# A prose arm cites the log its run wrote as a whitespace-delimited token ending
# in ``.log``, so the citation is read by that suffix rather than by a label a
# worker may or may not have written beside it.
_PROSE_ARM_LOG_CITATION = re.compile(r"[^\s,;\"'`()<>\[\]{}]+\.log\b")

# The two header lines a self-describing arm log opens with. They are read in
# the log's leading ``#`` block, which is where the capture and the landing both
# write them before the runner's own output begins.
_PROSE_ARM_LOG_REVISION = re.compile(r"^#\s*revision:\s*(\S+)\s*$", re.IGNORECASE)
_PROSE_ARM_LOG_COMMAND = re.compile(r"^#\s*command:\s*(\S.*?)\s*$", re.IGNORECASE)


def prose_suite_arm(
    value: Any,
    *,
    name: str,
    manifest_path: str | Path | None,
) -> tuple[Mapping[str, Any] | None, str]:
    """Read a suite arm written as prose from the headed log it cites.

    The plan's landing defect: workers record an arm as a sentence — "base arm
    at <rev>: 32 failed, 1137 passed, EXIT=1, log logs/base.log" — while the log
    it cites already carries the revision, the command, the ``FAILED`` ids and
    the terminal ``EXIT=`` line a JSON arm would supply. Reading the arm from
    that log is what stops the prose form being refused for evidence the run
    actually produced.

    The citation resolves against the manifest's own run directory and must stay
    inside it, so a sentence naming a log elsewhere is not accepted as this
    run's evidence. The log must open with ``# revision:`` and ``# command:``
    and end in a terminal ``EXIT=<n>`` line; each absence is refused naming the
    part, which is the field the caller reports.

    Returns the observation and ``""`` when the log supplies one, and ``None``
    and the missing field's name otherwise. A value that is already a mapping is
    returned untouched, so a JSON arm is read exactly as before.
    """
    if isinstance(value, Mapping):
        return value, ""
    if not isinstance(value, str):
        return None, ""
    if value.strip().lower() in _NONE_VALUES:
        # An arm recorded as explicitly absent states no evidence to read; the
        # caller's missing-field check judges it, not a log read.
        return None, ""
    citation = _PROSE_ARM_LOG_CITATION.search(value)
    if citation is None:
        return None, f"{name}.log"
    token = citation.group(0).strip("\"'`")
    if not manifest_path:
        return None, f"{name}.log"
    root = Path(manifest_path).expanduser().parent.resolve()
    path = Path(token).expanduser()
    if not path.is_absolute():
        path = Path(manifest_path).expanduser().parent / path
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return None, f"{name}.log"
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        return None, f"{name}.log"
    revision = ""
    command = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _is_fence_prologue(line):
            continue
        if not line.startswith("#"):
            break
        revision_match = _PROSE_ARM_LOG_REVISION.match(line)
        if revision_match is not None:
            revision = revision_match.group(1)
            continue
        command_match = _PROSE_ARM_LOG_COMMAND.match(line)
        if command_match is not None:
            command = command_match.group(1)
    if not revision:
        return None, f"{name}.log_revision"
    if not command:
        return None, f"{name}.log_command"
    exit_status = _terminal_exit_status(text)
    if exit_status is None:
        return None, f"{name}.log_exit"
    from reckon.crew import promotion_evidence

    described = promotion_evidence._text_the_receipt_describes(text)
    failure_ids = review_module.gate_log_failure_ids(described)
    if failure_ids is None:
        return None, f"{name}.failure_ids"
    ordered = sorted(failure_ids)
    return (
        {
            "revision": revision,
            "command": command,
            "exit_status": exit_status,
            "log_path": str(resolved),
            "completed": True,
            "failure_count": len(ordered),
            "failure_ids": ordered,
        },
        "",
    )


def _is_flat_suite_record(observation: Mapping[str, Any]) -> bool:
    """Whether a parsed observation carries a flat record's required fields.

    Presence is asked of the canonical observation every parsed suite field
    arrives in, because validation keeps what it could type and empties the
    rest: a field the record does not genuinely carry is an empty string or
    ``None``. ``log_digest`` stands in for ``log_path`` exactly as the manifest
    template and the field-level checks allow, so a record citing only a digest
    is flat.
    """
    if not str(observation.get("revision") or "").strip():
        return False
    if not str(observation.get("command") or "").strip():
        return False
    if observation.get("exit_status") is None:
        return False
    if not (
        str(observation.get("log_path") or "").strip()
        or str(observation.get("log_digest") or "").strip()
    ):
        return False
    if observation.get("completed") is None:
        return False
    return observation.get("failure_ids") is not None


def _flat_suite_record_finding(name: str, observation: Mapping[str, Any]) -> str | None:
    """Refuse a suite observation that is not one flat record.

    A record keyed by arm or by measurement carries none of the flat record's
    required fields at its top level, and the finding names the field and the
    keys a flat record needs so its author can restructure it before
    delivering. A record carrying them is left to the field-level checks, which
    judge the values themselves.
    """
    if _is_flat_suite_record(observation):
        return None
    return (
        f"{name} is not a flat suite record: a flat record carries revision, "
        "command, exit_status, log_path (or log_digest), completed and "
        "failure_ids at its top level"
    )


def _typed_failure_attribution(value: Any) -> dict[str, str] | str | None:
    """Type a failure attribution whether it arrived as text or a JSON object."""
    if isinstance(value, dict):
        return _validate_failure_attribution(value)
    return _parse_failure_attribution(value)


def _parse_failure_attribution(value: Any) -> dict[str, str] | str | None:
    """Decode an inline JSON failure-id -> candidate-commit map.

    Tolerant like :func:`_parse_suite_observation`: malformed evidence is kept
    as a string rather than silently dropped, and an entry with a non-string
    key or value is skipped rather than rejecting the whole manifest.
    """
    if value is None or str(value).strip().lower() in _NONE_VALUES:
        return None
    try:
        raw = json.loads(str(value))
    except (TypeError, json.JSONDecodeError):
        return str(value)
    if not isinstance(raw, dict):
        return str(value)
    return _validate_failure_attribution(raw)


def _validate_failure_attribution(raw: dict[str, Any]) -> dict[str, str]:
    """Type the entries of an already-decoded failure attribution map."""
    attribution: dict[str, str] = {}
    for failure_id, commit in raw.items():
        if not isinstance(failure_id, str) or not failure_id.strip():
            continue
        if not isinstance(commit, str) or not commit.strip():
            continue
        attribution[failure_id.strip()] = commit.strip()
    return attribution


def counted_retry_failures(
    failure_ids: Iterable[str], attribution: Mapping[str, str] | str | None
) -> int:
    """Count failures unless an explicit scaffolding cause exempts them."""
    marks = attribution if isinstance(attribution, Mapping) else {}
    return sum(
        not (
            isinstance(mark := marks.get(failure_id), str)
            and mark.startswith("scaffolding: ")
            and mark.removeprefix("scaffolding: ").strip()
        )
        for failure_id in failure_ids
    )


def _as_list(value: Any) -> list[str]:
    """Split a manifest field into items, treating explicit nothing as empty."""
    if value is None:
        return []
    if isinstance(value, list):
        items = [str(item).strip() for item in value]
    else:
        bracketed = _leading_bracketed_list(str(value).strip())
        if bracketed is not None:
            # A bracketed list decodes to its elements; splitting a bracketed
            # value on commas leaves the bracket and quote characters in the
            # items, which then travel verbatim into rendered commands. Prose
            # beside the list annotates it, so it is not an item of it.
            items = _decode_bracketed_list(bracketed)
        else:
            items = [part.strip() for part in re.split(r"[,\n]", str(value))]
    return [item for item in items if item and item.lower() not in _NONE_VALUES]


def _leading_bracketed_list(text: str) -> str | None:
    """Return a value's leading bracketed list, or ``None`` when it has none.

    A writer annotates a list in place — ``changed_paths: [] (a review writes no
    repository path)`` — and the annotation explains the value rather than
    being an element of it. Read whole, the explanation becomes an item, and in
    a path field that item is a changed path the writer never named. The
    closing bracket is found outside any quoted element, so a bracket or quote
    inside one does not end the list.
    """
    if not text.startswith("["):
        return None
    quote = ""
    depth = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return text[: index + 1]
    return None


def _decode_bracketed_list(text: str) -> list[str]:
    """Decode a bracketed list value into clean, unquoted elements."""
    try:
        raw = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        raw = None
    if isinstance(raw, list):
        return [str(item).strip() for item in raw]
    return _split_bracketed_list(text)


def _split_bracketed_list(text: str) -> list[str]:
    """Split bracketed text without interpreting an item's scalar type."""
    return [part.strip().strip("\"'") for part in text[1:-1].split(",") if part.strip()]


def parse_needs_help(text: str) -> dict[str, Any]:
    """Parse an escape-hatch report, naming any of the four fields missing.

    A vague "I'm stuck" wastes as much time as thrashing, so the four fields are
    required: together they turn a plea into a decision brief the orchestrator
    can answer in one turn.
    """
    lines = text.splitlines()
    headline = ""
    for line in lines:
        if NEEDS_HELP_MARKER in line:
            headline = line.split(NEEDS_HELP_MARKER, 1)[1].strip()
            break
    fields: dict[str, str] = {}
    current: str | None = None
    for line in lines:
        stripped = line.strip()
        match = re.match(
            r"^(tried|options|leaning|cost-if-wrong)\s*:\s*(.*)$",
            stripped,
            re.IGNORECASE,
        )
        if match:
            current = match.group(1).lower()
            fields[current] = match.group(2).strip()
        elif current and stripped:
            fields[current] = f"{fields[current]} {stripped}".strip()
    missing = [name for name in NEEDS_HELP_FIELDS if not fields.get(name)]
    return {
        "headline": headline,
        "fields": {name: fields.get(name, "") for name in NEEDS_HELP_FIELDS},
        "missing": missing,
        "complete": not missing and bool(headline),
    }


def _role_owes_a_commit(node: TaskNode | None) -> bool:
    """Whether the manifest's role has repository work a commit would record.

    A review delivers the record it stores beside the run it read and an
    investigation delivers findings, so neither has a commit to cite and a
    manifest that says so is complete. Asking one of them refuses the manifest
    the run's own delivery satisfies. The role set is promotion's, imported
    rather than restated so the check a worker runs and the gate promotion
    applies hours later cannot disagree about which roles promote with no
    commits; an unknown role keeps the finding, so a manifest the audit cannot
    attribute a role to is judged as a working run.
    """
    if node is None:
        return True
    from reckon.crew.promotion import _COMMITLESS_ROLES

    return str(node.role or "").strip() not in _COMMITLESS_ROLES


# ── A control log is judged where its writer can still repair it ─────────────

# The manifest key a worker writes when the log its declaration is discharged
# by cannot be named as a path at the write. The promotion gate judges the log
# itself, so a recorded reason keeps a genuine control from costing a
# corrective node, and the reason stays on the delivered record for whoever
# reads it next rather than being silent.
NEGATIVE_CONTROL_WAIVER_FIELD = "negative_control_waiver"

# The capture convention writes a command's own status as a final ``EXIT=<n>``
# line, so only an end-of-log record is read: a status token inside the
# runner's own output is not the evidence the convention names.
_EXIT_RECORD = re.compile(r"EXIT=(-?\d+)")


def _terminal_exit_status(log_text: str) -> int | None:
    """The status a capture wrote as its final ``EXIT=<n>`` line, or ``None``."""
    for raw_line in reversed(log_text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        match = _EXIT_RECORD.fullmatch(line)
        return int(match.group(1)) if match else None
    return None


def _read_control_log(
    delivered: str, *, manifest_path: Path | None
) -> tuple[str | None, Path]:
    """Read a named control log, resolving a relative path beside its manifest.

    A worker commonly writes the path relative to the manifest it delivered, so
    the manifest's own directory is what a relative value resolves against.
    Resolving against the calling process's working directory instead would
    judge one manifest two ways depending on where the check was invoked.
    """
    path = Path(delivered).expanduser()
    if not path.is_absolute() and manifest_path is not None:
        path = manifest_path.expanduser().parent / path
    try:
        return path.read_text(encoding="utf-8"), path
    except (OSError, UnicodeError):
        return None, path


# The arms whose gate log the audit can compare against a revision the manifest
# itself records. The control log is judged by its exit status instead: no
# manifest field records the revision that mutation was applied at, so a first
# line has nothing to be compared against there.
_GATE_LOG_ARMS = (("baseline_suite", "base"), ("after_suite", "head"))

# A gate log names the revision it ran at behind one of the labels the fleet's
# capture scripts write — ``rev=<sha>``, ``revision: <sha>``, ``# arm=base
# revision=<sha> tree=...``. The label is required rather than any hexadecimal
# run: a first line naming only a tree or a working directory carries digits
# that a bare hex scan would read as a revision, and reading a timestamp as the
# revision is how this check would pass a log that names none. The label is read
# in any case, because a capture that wrote ``REV=`` or ``Revision:`` names the
# same revision and the audit must reach it as written, rather than driving a
# writer to rewrite its own log's first line after the run. Requiring the label
# still refuses a bare hex run under any case.
_GATE_LOG_REVISION = re.compile(
    r"\brev(?:ision)?\b[^0-9A-Za-z]{0,8}([0-9a-fA-F]{7,64})",
    re.IGNORECASE,
)

# A revision the audit can hold a first line against: a hexadecimal object id
# as the manifest records it. A symbolic value is left alone rather than
# compared, because no abbreviation of ``<output of git rev-parse HEAD>`` or of
# a branch name can be told from a log naming nothing.
_RECORDED_REVISION = re.compile(r"[0-9a-fA-F]{7,64}")


def _names_the_same_revision(left: str, right: str) -> bool:
    """Whether two revision spellings name one commit, abbreviation included."""
    first, second = left.lower(), right.lower()
    return first.startswith(second) or second.startswith(first)


# The tool whose name prefixes the fence notice, so a log line is recognised as
# the launch's prologue only when a scheduler's own name stands in front of the
# notice's text rather than merely quoting it.
_FENCE_NOTICE_TOOLS = frozenset({"salloc", "sbatch", "srun"})


# The notices a fence has written as its launch prologue. A log written before
# the notice was reworded is still a log whose first line is the launch's, so
# the retired wording is kept here rather than dropped: recognition is what
# keeps a measure's own header reading as the first recorded line in every log
# a review may still open.
_RETIRED_FENCE_NOTICE_TEXTS = (
    "task re-enters the worker fence; absolute scheduler paths bypass this guard.",
)


def _fence_notice_texts() -> tuple[str, ...]:
    """The fence notice, current wording first, with its tool prefix removed.

    Read at call time: the launcher imports ``reckon.nested_launch`` first, and
    that module reaches this one while it is still initialising, so a
    module-level import of the notice here would close an import cycle.
    """
    from reckon.nested_launch import SCHEDULER_FENCE_NOTICE

    current = SCHEDULER_FENCE_NOTICE.split("{tool}", 1)[1].lstrip(": ").strip()
    return (current, *_RETIRED_FENCE_NOTICE_TEXTS)


# The fence's second prologue line, written when the worker's temp directory is
# absent on the job node: the task's own empty temp stands in for it, and the
# line names which overlay did so a gate log states what it measured under.
# A node-local temp directory is absent on every other node by construction, so
# a fenced gate records this line on any measurement it takes.
_FENCE_TEMP_NOTICE = re.compile(
    r"temp directory \S+ is absent on \S+; the task's own empty temp directory "
    r"stands in for it"
)

# The launch's third prologue line: a landing job settles its node's stale run
# scratch before it takes the measurement, and prints each removal and the
# summary. The launch writes it, not the measure, so a gate log that opened
# with it would otherwise read that line as its first record and hide the
# revision and command the checks read from the head.
_FENCE_SCRATCH_SETTLE = "scratch settle on "


def _is_fence_prologue(line: str) -> bool:
    """Whether a log line is the launch's own prologue rather than a record."""
    tool, _, rest = line.partition(":")
    if tool.strip() == "fence":
        return _FENCE_TEMP_NOTICE.fullmatch(rest.strip()) is not None
    if tool.strip().startswith(_FENCE_SCRATCH_SETTLE):
        return True
    return tool.strip() in _FENCE_NOTICE_TOOLS and rest.strip() in _fence_notice_texts()


def _first_recorded_line(text: str) -> str:
    """The first line a log records, past the launch's own prologue.

    A fenced launch writes its notice to the task's stderr before the task
    itself runs, and a landing job settles its node's stale scratch there as
    well, so a job log a measure captures opens with those lines rather than
    with the header the measure writes. The notice is the launch's, not
    the log's, so it is skipped; only that exact notice with a scheduler's own
    name in front of it is, and a log whose next line still names no revision
    is reported exactly as before.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    index = 0
    while index < len(lines) and _is_fence_prologue(lines[index]):
        index += 1
    return lines[index] if index < len(lines) else ""


def _gate_log_revision_findings(
    manifest: dict[str, Any],
    *,
    manifest_path: Path | None,
) -> list[str]:
    """Judge each arm's gate log against the revision that arm records.

    The manifest template requires a gate log's first line to name the revision
    it ran at, the tree and the command, and nothing checked it: a log called
    for one arm could carry another arm's run — measured as a log named for the
    new file alone carrying the whole population — and a claim about one arm
    then rested on a different log than the one cited. Of the three facts the
    template names, the revision is the one the audit can hold against a
    record, because each suite arm carries the revision its own run measured on.
    The finding states the full requirement; the comparison is the revision.

    A log that cannot be read is left to the readers that judge citations and
    temporary paths, since whether a log resolves is a different question from
    what its first line says. A manifest that records a symbolic revision is
    not compared, and one that cites no log for an arm is not judged. A
    relative path resolves beside the manifest, the same way the control log's
    does, so one manifest is not judged two ways by where the check is called.

    The line judged is the first one the log records, which is not always the
    file's first line: a launch through the worker fence writes its notice to
    the task's stderr before the task runs, so every arm log the suite
    measurement captures on a fenced partition opens with that notice and the
    header the measure writes lands second. Judging the literal first line
    reported a log its own writer had produced, so the notice is skipped and
    the header it precedes is judged in its place.
    """
    findings: list[str] = []
    for key, arm in _GATE_LOG_ARMS:
        observation = manifest.get(key)
        if not isinstance(observation, dict):
            continue
        recorded = str(observation.get("revision") or "").strip()
        cited = str(observation.get("log_path") or "").strip()
        if not recorded or not cited:
            continue
        if not _RECORDED_REVISION.fullmatch(recorded):
            continue
        text, resolved = _read_control_log(cited, manifest_path=manifest_path)
        if text is None:
            continue
        first_line = _first_recorded_line(text)
        named = [match.group(1) for match in _GATE_LOG_REVISION.finditer(first_line)]
        if not named:
            findings.append(
                f"{key} gate log {str(resolved)!r} names no revision on its "
                "first line: the manifest template requires a gate log's first "
                "line to name the revision it ran at, the tree and the command, "
                "and this log's does not"
            )
            continue
        if not any(_names_the_same_revision(token, recorded) for token in named):
            findings.append(
                f"{key} gate log {str(resolved)!r} names {named[0]} on its first "
                f"line, but the {arm} arm of this manifest records {recorded}: "
                "the log named for one arm carries another arm's run"
            )
    return findings


# A gate log carries the command it ran near its head, written behind the label
# the capture convention and the replay header share — ``# command: <cmd>`` or a
# compact ``cmd=<cmd>``. The label is what makes a command extractable: without
# it a head of bare pytest output names none, and the check would have to guess
# which line is a command rather than reading the one the log declares.
_TEST_LOG_COMMAND_LABEL = re.compile(
    r"\b(?:command|cmd)\b[^\S\n]*[:=][^\S\n]*(\S.*?)[^\S\n]*$",
    re.IGNORECASE,
)

# "Near its head" is the header block a capture writes before the command's own
# output begins, read as the first few non-blank lines.
_TEST_LOG_HEAD_LINES = 5


def _test_log_command(text: str) -> str | None:
    """The command a test log names near its head, or ``None`` when it names none."""
    seen = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or _is_fence_prologue(line):
            continue
        seen += 1
        if seen > _TEST_LOG_HEAD_LINES:
            break
        match = _TEST_LOG_COMMAND_LABEL.search(line)
        if match is not None:
            return match.group(1).strip()
    return None


def _log_location_findings(
    manifest: dict[str, Any],
    *,
    manifest_path: Path | None,
) -> list[str]:
    """Require cited logs to be readable files inside the manifest's run directory.

    Relative paths use the same manifest-relative reader as the gate and control
    checks. Resolve symbolic links before testing containment so a durable name
    cannot stand in for a file that disappears with node-local scratch.
    """
    if manifest_path is None:
        return []
    root = manifest_path.expanduser().parent.resolve()
    findings: list[str] = []
    for key, cited in _cited_log_paths(manifest):
        try:
            text, path = _read_control_log(cited, manifest_path=manifest_path)
            if not path.resolve().is_relative_to(root):
                reason = "resolves outside the run directory"
            elif text is None:
                reason = "does not resolve to a readable log file"
            else:
                continue
        except (OSError, RuntimeError, ValueError) as exc:
            reason = f"cannot be resolved or read ({exc})"
        findings.append(
            f"{key} log {cited!r} {reason}: every cited log must exist "
            f"under the run directory {str(root)!r}"
        )
    return findings


def _test_log_findings(
    manifest: dict[str, Any],
    *,
    manifest_path: Path | None,
) -> list[str]:
    """Judge every log the manifest says is a test log for the evidence it holds.

    A test log is the manifest's own evidence for the run that passed: a
    coordinator reads the command it ran and the status it exited with. A log
    that names no command near its head, or that records none of the status
    lines, cannot show either, and nothing checked it — so a log holding only
    the command's output read as evidence of a run nobody could reconstruct.

    The command is extracted from the log's head and judged by the same reader
    promotion applies to a recorded gate command (``gate_command_prose``), so an
    abbreviated command — a placeholder like ``<five tests>`` — is refused
    identically whether it is written in the manifest or in the log. The exit
    status is read through the reader the manifest's own status field uses
    (``_terminal_exit_status``), which reads only an end-of-log ``EXIT=<n>``
    record, so a status token inside the command's output is not the evidence
    the capture convention names. A log that cannot be read is left to the
    readers that judge citations, since whether a path resolves is a different
    question from what the log it names contains.
    """
    findings: list[str] = []
    for entry in manifest.get("test_logs") or ():
        cited = str(entry).strip()
        if not cited:
            continue
        text, resolved = _read_control_log(cited, manifest_path=manifest_path)
        if text is None:
            continue
        command = _test_log_command(text)
        if command is None:
            findings.append(
                f"test log {str(resolved)!r} carries no command near its head: "
                "every file named in test_logs must carry its literal command "
                "near its head and end with an EXIT=<n> line"
            )
        else:
            prose = _gate_command_prose(command)
            if prose is not None:
                token_class, token = prose
                findings.append(
                    f"test log {str(resolved)!r} records the command "
                    f"{command!r}, which carries a {token_class} ({token!r}): "
                    "that describes the check rather than running it, so the "
                    "log names no command that could be re-executed"
                )
        if _terminal_exit_status(text) is None:
            findings.append(
                f"test log {str(resolved)!r} ends with no EXIT=<n> line: a "
                "gate log must record the command's own status as its final "
                "line, so a reader can tell a passing run from a truncated one"
            )
    return findings


def _gate_command_prose(command: str) -> tuple[str, str] | None:
    """Judge a command with promotion's own reader, imported at the use.

    The deferred import keeps this module importable while promotion, which
    imports this one, is loading. Reading the command through the same function
    promotion applies to a recorded gate command is what keeps the two judges
    from disagreeing about what an abbreviated command is.
    """
    from reckon.crew.promotion_gate import gate_command_prose

    return gate_command_prose(command)


# A plan-section reference: the section sign followed by a section number,
# composed from the shared section-number core so the report reads a section
# finder exactly as every other reader spells one. The plan system's own labels
# never belong in production source, because the source must stand without the
# plan that motivated it.
_SECTION_REFERENCE_GRAMMAR = rf"§\s*{SECTION_NUMBER_PATTERN}"
_PLAN_SECTION_REFERENCE = re.compile(_SECTION_REFERENCE_GRAMMAR)

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _is_production_python(path: str) -> bool:
    """Whether a repository-relative path is production Python source.

    Test source is exempt from the plan-label check, because a fixture
    legitimately carries a section identifier as data; anything under the
    ``tests`` directory is therefore not production source.
    """
    parts = PurePosixPath(path).parts
    if not parts or parts[-1].endswith(".py") is False:
        return False
    return "tests" not in parts


def _comment_or_docstring_lines(source: str) -> set[int]:
    """The 1-based line numbers a source carries in a comment or a docstring.

    Comment lines come from the tokenizer so a ``#`` inside a string is not
    read as a comment. Docstring ranges come from the parse tree, so an ordinary
    string literal — a fixture or a message — is not read as a docstring. A
    source that does not parse contributes whatever the tokenizer already found.
    """
    lines: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                lines.add(token.start[0])
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return lines
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if not isinstance(first, ast.Expr):
            continue
        value = first.value
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            continue
        start = getattr(value, "lineno", None)
        end = getattr(value, "end_lineno", None)
        if start is None:
            continue
        for line in range(start, (end if end is not None else start) + 1):
            lines.add(line)
    return lines


def _added_lines_since(store: Path, base: str) -> dict[str, dict[int, str]]:
    """The lines added to ``store`` since ``base``, keyed by path then line.

    The diff is read post-image: a hunk header names the first new-side line,
    and each added line advances it, so the line number a finding reports is the
    one a reader opens the file at. A diff that a store cannot produce — an
    unresolvable base — yields no added lines rather than an error, because an
    unanswerable store measures the absence of a store rather than of a defect.
    """
    probe = subprocess.run(
        ["git", "-C", str(store), "diff", "--unified=0", "--no-color", base],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return {}
    added: dict[str, dict[int, str]] = {}
    path: str | None = None
    new_line = 0
    for raw in probe.stdout.splitlines():
        if raw.startswith("+++ "):
            header = raw[4:].strip()
            path = None if header == "/dev/null" else header.removeprefix("b/")
            continue
        if raw.startswith("@@"):
            match = _HUNK_HEADER.match(raw)
            new_line = int(match.group(1)) if match else 0
            continue
        if path is None:
            continue
        if raw.startswith("+"):
            added.setdefault(path, {})[new_line] = raw[1:]
            new_line += 1
    return added


def _committed_paths_since(store: Path, base: str, *, added_only: bool) -> set[str]:
    """The paths ``store``'s committed head changes since ``base``.

    The run's own commits are what a named path is judged on, so the diff is
    taken against the committed head rather than the working tree: a file a
    worker rendered to look at but never staged is not a finding, because it
    reaches no commit. ``added_only`` picks the population — a path this run
    introduces, or any path it adds or modifies. A figure is carried by either
    act, because a node that redraws a figure already present at its base has
    delivered that figure although the path itself is old; a PNG twin is a
    new path by definition, so its check reads the narrower set. A diff a
    store cannot produce leaves the set empty rather than an error, since an
    unanswerable store measures the absence of a store.
    """
    probe = subprocess.run(
        [
            "git",
            "-C",
            str(store),
            "diff",
            "--name-only",
            "--no-renames",
            "--diff-filter=A" if added_only else "--diff-filter=AM",
            "--no-color",
            base,
            "HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return set()
    return {line.strip() for line in probe.stdout.splitlines() if line.strip()}


def _committed_paths_added_since(store: Path, base: str) -> set[str]:
    """The paths ``store``'s committed head adds since ``base``."""
    return _committed_paths_since(store, base, added_only=True)


def _committed_paths_added_or_modified_since(store: Path, base: str) -> set[str]:
    """The paths ``store``'s committed head adds or modifies since ``base``."""
    return _committed_paths_since(store, base, added_only=False)


def _revision_is_committed(store: Path, revision: str) -> bool:
    """Whether ``store`` holds ``revision`` as a commit it can diff against.

    A base the store cannot resolve makes ``git diff`` fail, and a failed diff
    is indistinguishable from a run that added nothing — so a check that read
    the empty answer as evidence would report every path as uncommitted against
    a store that simply cannot answer. Asking first keeps that refusal to a
    readable store.
    """
    from reckon.crew.recovery import _resolve_commit

    return bool(_resolve_commit(store, revision))


def _committed_head_paths(store: Path) -> set[str]:
    probe = subprocess.run(
        ["git", "-C", str(store), "ls-tree", "-r", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return set()
    return {line.strip() for line in probe.stdout.splitlines() if line.strip()}


def _png_twin_findings_for_base(
    base: str,
    *,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> list[str]:
    """Report each PNG the run's commits add beside an SVG of the same stem.

    The figure rule keeps one SVG per figure and bans a PNG copy beside it: the
    reckon page renders the SVG and a second copy drifts out of step with it,
    and a worker that rasterises its SVG to look at it leaves exactly that copy
    behind. A PNG already present at base is not a finding, so a run that
    regenerates an SVG/PNG pair kept in both formats on purpose is not refused;
    a PNG with no SVG beside it is accepted, since the rule allows PNG for
    raster content.
    """
    if not base or base.lower() in _NONE_VALUES or "<" in base or "|" in base:
        return []
    stores = _citation_stores(worktree=worktree, repository=repository)
    if not stores:
        return []
    store = _run_diff_store(stores, worktree=worktree, repository=repository)
    added = _committed_paths_added_since(store, base)
    if not added:
        return []
    if not any(path.endswith(".png") for path in added):
        return []
    head = _committed_head_paths(store)
    findings: list[str] = []
    for png in sorted(path for path in added if path.endswith(".png")):
        svg = png[:-4] + ".svg"
        if svg not in head:
            continue
        if png not in head:
            # Added and then removed by the run itself: the committed head
            # holds no copy, so there is nothing left to remove.
            continue
        findings.append(
            f"{png} adds a PNG twin of the SVG figure {svg} in the same "
            "directory; the figure rule keeps one SVG per figure and bans a "
            "PNG copy beside it, because the page renders the SVG and the copy "
            f"drifts out of step, so remove {png}"
        )
    return findings


def _png_twin_findings(
    manifest: dict[str, Any],
    *,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> list[str]:
    """Report PNG twins among the commits a manifest's run made since its base.

    The base is the revision the manifest records at orientation, so the diff
    judges the change this run made rather than every PNG the repository
    already carries. A manifest that records no resolvable base, or a tree that
    is not a repository, leaves the check unarmed rather than refusing on work
    no one can inspect.
    """
    base = str(manifest.get("orientation_base_sha") or "").strip()
    return _png_twin_findings_for_base(base, worktree=worktree, repository=repository)


def _figure_relative_path(name: str) -> str | None:
    """Return a figure name as a repository-relative POSIX path, or ``None``.

    A name is written the way the prompt states it — a path under the plan's
    figure directory, relative to the repository root. An absolute path or one
    climbing out with ``..`` names a file no commit under the repository can
    carry, so it resolves to ``None`` and the caller refuses it on location.
    """
    text = str(name).strip().replace("\\", "/")
    if not text:
        return None
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts:
        return None
    return str(path)


def _figure_findings(
    manifest: dict[str, Any],
    *,
    node: TaskNode | None = None,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> list[str]:
    """Report each figure a manifest names that the run does not carry in place.

    A node whose result is a measurement, a comparison or a rendered surface
    keeps one figure under the plan's figure directory and names it on a
    ``figures:`` line; a node with nothing to show names none, so an absent or
    empty line is accepted rather than read as a shortfall. A named figure is
    held to three facts, because a name alone establishes none of them: the
    path lies inside ``docs/figures/``, it lies under the figure directory of
    the plan this run builds, and the run's own commits carry that path. The
    third is read from the committed head against the base the manifest records
    at orientation, so a figure rendered to look at but never staged does not
    pass as delivered. A commit that adds the path and one that modifies it
    both carry it: a node that redraws a figure already present at its base
    has delivered that figure, and reading only added paths refused it on a
    path its own commit changed.

    A manifest that records no base the run's store can resolve leaves the
    third fact unarmed rather than refusing on work no one can inspect — the
    same ground the PNG-twin check stands on. The plan half needs the node's
    plan, so a run whose node names none is held only to the location and the
    commit, never to another plan's directory it cannot be compared against.
    """
    figures = _as_list(manifest.get("figures"))
    if not figures:
        return []
    plan = str(getattr(node, "plan", "") or "").strip()
    findings: list[str] = []
    candidates: list[str] = []
    for name in figures:
        relative = _figure_relative_path(name)
        parts = () if relative is None else PurePosixPath(relative).parts
        if relative is None or parts[:2] != ("docs", "figures") or len(parts) < 4:
            findings.append(
                f"named figure {name!r} lies outside docs/figures/, where a node "
                "keeps its figures; write it under the plan's figure directory "
                "docs/figures/<plan>/"
            )
            continue
        if plan and parts[2] != plan:
            findings.append(
                f"named figure {name!r} lies under another plan's figure "
                f"directory (docs/figures/{parts[2]}/), but this run builds "
                f"plan {plan!r}; its figures belong under docs/figures/{plan}/"
            )
            continue
        candidates.append(relative)
    if not candidates:
        return findings
    base = str(manifest.get("orientation_base_sha") or "").strip()
    stores = _citation_stores(worktree=worktree, repository=repository)
    if not stores:
        return findings
    store = _run_diff_store(stores, worktree=worktree, repository=repository)
    if not base or base.lower() in _NONE_VALUES or "<" in base or "|" in base:
        return findings
    if not _revision_is_committed(store, base):
        return findings
    carried = _committed_paths_added_or_modified_since(store, base)
    findings.extend(
        f"named figure {relative!r} is not carried by this run's commits: no "
        f"commit since {base} adds that path, so the manifest names a figure "
        "the run does not deliver"
        for relative in candidates
        if relative not in carried
    )
    return findings


def _fragment_reconciliation_findings(
    text: str,
    *,
    node: TaskNode | None = None,
    worktree: Path | None = None,
) -> list[str]:
    """Report each figure a node's landing record states that its logs contradict.

    A record can quote a timing no arm produced, and every other reader of a
    manifest reads the log's own header without ever comparing it to the prose
    beside it, so the comparison belongs where the worker still holds the turn.
    The record lives at ``docs/evidence/fragments/<plan>/<node>.html``; a node
    that wrote none is not held to it, and a body the reader cannot use is left
    to the arm rules that already refuse it.

    Every finding carries the module's own words, because the repair is always
    the same one: quote the figure the log recorded, under the revision that log
    names, or repoint the arm at the log that holds the figure.
    """
    if worktree is None or node is None:
        return []
    plan = str(getattr(node, "plan", "") or "").strip()
    node_id = str(getattr(node, "id", "") or "").strip()
    if not plan or not node_id:
        return []
    fragment_path = (
        Path(worktree) / "docs" / "evidence" / "fragments" / plan / f"{node_id}.html"
    )
    if not fragment_path.is_file():
        return []
    from reckon.crew.fragment_reconcile import ManifestUnreadableError, reconcile

    try:
        fragment = fragment_path.read_text(encoding="utf-8")
        failures = reconcile(fragment, text)
    except (OSError, UnicodeDecodeError):
        return []
    except ManifestUnreadableError:
        return []
    return [
        f"the landing record {fragment_path.name!r} does not reconcile with the "
        f"logs the manifest cites: {failure}"
        for failure in failures
    ]


def _read_source_or_none(path: Path) -> str | None:
    """Read a source file, returning ``None`` when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _run_diff_store(
    stores: tuple[Path, ...], *, worktree: Path | None, repository: Path | None
) -> Path:
    """The store a run's own added lines live in.

    The change this run made sits in the worktree it worked in, not in the
    repository that worktree belongs to. The repository is commonly the main
    checkout, which does not yet hold the run's unmerged commit, so diffing it
    against the orientation base reports the checkout's own later changes and
    never the lines this run added — the plan-label half of the check then never
    fires on the run it audits. The worktree is therefore chosen whenever git
    reported it as a repository; the repository is the fall-back for a run that
    recorded no separate worktree.
    """
    for candidate in (worktree, repository):
        if candidate is None:
            continue
        root = Path(candidate)
        if root in stores:
            return root
    return stores[0]


def _plan_label_findings(
    manifest: dict[str, Any],
    *,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> list[str]:
    """Report plan-section labels added to production Python source.

    A production comment or docstring that cites a plan section ties the source
    to a plan that can be renamed or deleted, so the source stops standing on
    its own. The label is judged only on lines the change *adds* — an untouched
    file carrying one is not this change's to answer for — and only in comment
    or docstring text, because a string literal is data and a fixture may
    legitimately record a section as such.

    The base revision is the one the manifest records at orientation and the
    diff is read from the worktree the run worked in, so the check judges the
    change this run made rather than the whole file. A manifest that records no
    resolvable base, or a tree that is not a repository, leaves the check
    unarmed rather than refusing on work no one can inspect.
    """
    base = str(manifest.get("orientation_base_sha") or "").strip()
    if not base or base.lower() in _NONE_VALUES or "<" in base or "|" in base:
        return []
    stores = _citation_stores(worktree=worktree, repository=repository)
    if not stores:
        return []
    store = _run_diff_store(stores, worktree=worktree, repository=repository)
    added = _added_lines_since(store, base)
    findings: list[str] = []
    for path in sorted(added):
        if not _is_production_python(path):
            continue
        source = _read_source_or_none(store / path)
        if source is None:
            continue
        eligible = _comment_or_docstring_lines(source)
        if not eligible:
            continue
        for lineno in sorted(added[path]):
            if lineno not in eligible:
                continue
            match = _PLAN_SECTION_REFERENCE.search(added[path][lineno])
            if match is None:
                continue
            findings.append(
                f"{path}:{lineno} adds a plan-section reference "
                f"{match.group(0)!r} in a comment or docstring, which ties "
                "production source to a plan that can be renamed or deleted"
            )
    return findings


# ── A finding with no declared severity cannot be acted on ───────────────────
# A review run's whole deliverable is the record it stores, and a finding in
# that record says whether it blocks the reviewed node's landing by opening
# with one of the declared severities. A finding that states none is recorded
# without the key rather than defaulted, which keeps a judgement nobody made
# out of the record — and leaves the gate that reads the record unable to tell
# a blocking defect from a non-blocking finding. Judging the record at the
# write, while the reviewer still holds its turn, is what lets the reviewer
# restate the severities instead of costing a corrective node hours later. The
# record is read through the review store's own reader so this check and every
# other consumer see one parse of one file.

_HEAD_KEYED_RECORD_NAME = re.compile(r"\.at-[0-9A-Fa-f]{7,64}\Z")


def _record_name_reviewed_run(name: str) -> str:
    """The reviewed run a store record's name keys, or ``""`` when it names none.

    The store spells a record's name two ways — ``<reviewed run id>.json`` and
    the head-keyed ``<reviewed run id>.at-<head>.json`` — so the reviewed run
    is the stem before either suffix, and a declared path whose name is neither
    is not a record this check reads.
    """
    stem = Path(name).stem
    match = _HEAD_KEYED_RECORD_NAME.search(stem)
    return stem[: match.start()] if match else stem


def _node_is_a_reviewer(node: TaskNode) -> bool:
    """Whether a node's role is the review role recovery mints for a review."""
    from reckon.crew.recovery import REVIEW_ROLE

    return str(node.role or "").strip() == REVIEW_ROLE


def _severity_stated(finding: dict[str, Any]) -> bool:
    """Whether a stored finding carries one of the declared severities.

    The store records a severity in its declared spelling, and only then: a
    finding that states none has no key here. A value outside the vocabulary —
    is not a severity any gate can read, so it is judged as absent rather than
    as a declaration. The vocabulary decision is :func:`declared_severity`'s,
    so this audit cannot disagree with the repair reflex about a finding.
    """
    return review_module.declared_severity(finding) is not None


def _reviewer_store_records(
    node: TaskNode | None,
) -> list[tuple[Path, str, dict[str, Any]]]:
    """The stored records a reviewer's own declaration grants, once each.

    The dispatch grants the review store's record paths on the node, so the
    records to judge are read from those declarations: the project is the
    directory beneath the store root and the reviewed run is the id the
    record's own name keys. The legacy and head-keyed declarations name one
    run, and the reader selects one record for it, so the record is returned
    once however many spellings the dispatch granted. A declared record path
    that is not a record this store would read, or that cannot be read yet, is
    not a finding of its own — a review that has not stored its record is
    judged by the gates that require one, and the checks built on this only
    report what a readable record says. A body that is not a review — it names
    no subject and carries no review material — is a placeholder rather than a
    record whose fields a reader reads, so it is left to the gates that require
    the record as well.

    A node that is not a review is not judged: its deliverable is repository
    work, and a path that happens to sit under the store root belongs to
    another run's delivery.
    """
    if node is None or not _node_is_a_reviewer(node):
        return []
    store_root = review_module.review_store_root()
    records: list[tuple[Path, str, dict[str, Any]]] = []
    read: set[tuple[str, str]] = set()
    for declared in node.write_paths or ():
        candidate = Path(str(declared)).expanduser()
        if candidate.parent.parent != store_root:
            continue
        reviewed_run_id = _record_name_reviewed_run(candidate.name)
        if not reviewed_run_id:
            continue
        key = (candidate.parent.name, reviewed_run_id)
        if key in read:
            continue
        read.add(key)
        try:
            stored_at, record = review_module.stored_record(*key)
        except (OSError, ValueError):
            # A store file that will not read is left to the readers that
            # judge the store itself; this check reports what a readable
            # record says, never a guess about an unreadable one.
            continue
        if record is None:
            continue
        if not (
            review_module.names_a_review_subject(record)
            or review_module.carries_review_material(record)
        ):
            continue
        records.append(
            (stored_at or candidate, reviewed_run_id, ledger.normalize_identity(record))
        )
    return records


def _unmarked_finding_severity_findings(node: TaskNode | None) -> list[str]:
    """Report a review run's stored findings that declare no severity.

    A finding that declares no severity cannot be told from a non-blocking one by
    the gate that reads the stored record, so the reviewer's judgement is missing
    rather than negative, and the reviewer is the only party that can restate
    it. Each unmarked finding is reported on its own, naming the finding's file
    and line, so the reviewer can restate the severities in the same turn;
    nothing is rewritten here, because the fix belongs in the record's next
    write by the party that authored it.
    """
    findings: list[str] = []
    for record_path, _run_id, record in _reviewer_store_records(node):
        findings.extend(_unmarked_findings_in_record(record, record_path))
    return findings


def _unresolved_revision_findings(node: TaskNode | None) -> list[str]:
    """Report a review run's stored revisions that name no commit.

    A record's base and head are typed by hand, and a sha that lost characters
    mid-value still looks like one, so the pair is resolved against the
    reviewed run's own repository before the review run may complete. The
    refusal names the stored value beside the head the reviewed worktree
    actually carries, so the reviewer corrects its own record in the same turn
    — the alternative is a clean promotion here and a reviewed run that finds
    no review of its revision hours later, which buys a whole second review.
    """
    findings: list[str] = []
    for record_path, _run_id, record in _reviewer_store_records(node):
        refusal = review_module.unresolved_reviewed_revision(record)
        if refusal:
            findings.append(f"review record {str(record_path)!r} {refusal}")
    return findings


def _review_record_status_findings(node: TaskNode | None) -> list[str]:
    """Report a review run's stored records no reader can act on.

    A reviewer can bypass :func:`reckon.crew.review.store_review`'s check
    by writing its record straight into the record path its dispatch granted,
    leaving an unreadable status or a finding that states no claim. Every
    reviewer passes crew check --manifest before it finishes, so the
    check the store applies is re-applied here, to each record the node's own
    declarations grant, through the one shared
    :func:`reckon.crew.review.review_status_refusal`. The refusal names the
    record path and the missing status or claim, so the reviewer repairs
    its own record while it still holds its turn rather than leaving a
    coordinator to find it hours later.

    Stored records retain the legacy status check. Run-directory deliveries
    also receive the complete filing contract before they can be copied into
    the store; those records are read from the reviewer's declared paths.
    """
    findings: list[str] = []
    for record_path, _run_id, record in _reviewer_store_records(node):
        refusal = review_module.review_status_refusal(record)
        if refusal:
            findings.append(f"review record {str(record_path)!r} {refusal}")
    if node is None or not _node_is_a_reviewer(node):
        return findings
    for declared in node.write_paths or ():
        path = Path(str(declared)).expanduser()
        if (
            path.parent.name != review_module.RUN_REVIEW_RECORD_DIRNAME
            or path.parent.parent.parent != runs_dir()
            or not path.is_file()
        ):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            findings.append(f"review record {str(path)!r} could not be read: {exc}")
            continue
        if not isinstance(record, dict):
            findings.append(f"review record {str(path)!r} is not an object")
            continue
        findings.extend(
            f"review record {str(path)!r} {refusal}"
            for refusal in review_module.review_record_refusals(record)
        )
    return findings


def _unmarked_findings_in_record(
    record: dict[str, Any], record_path: Path
) -> list[str]:
    """The audit findings for each stored finding that declares no severity.

    The findings are the record's own when it carries them, and otherwise the
    ones its verbatim emitted text parses to, so a record written through the
    store and one carrying only the reviewer's emission yield one list. A
    malformed entry is skipped rather than given an invented location: a
    finding that names no file and no line cannot be restated by the reviewer,
    and the store's own readers drop it on the same rule.
    """
    entries = record.get("findings")
    if not isinstance(entries, list):
        raw_text = str(record.get("raw_text") or "")
        entries = (
            review_module.parse_review(raw_text).get("findings", []) if raw_text else []
        )
    declared = ", ".join(review_module.FINDING_SEVERITIES)
    findings: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or _severity_stated(entry):
            continue
        file = str(entry.get("file") or "").strip()
        line = str(entry.get("line") or "").strip()
        if not file or not line:
            continue
        findings.append(
            f"review record {str(record_path)!r} carries finding {file}:{line} "
            f"with no declared severity: a finding says whether it blocks by "
            f"opening with one of {declared}, so an unstated severity leaves "
            "the gate that reads this record unable to tell a blocking defect "
            "from a non-blocking finding — restate the severity on the finding "
            "and store "
            "the record again"
        )
    return findings


def _control_log_findings(
    manifest: dict[str, Any],
    node: TaskNode | None,
    *,
    manifest_path: Path | None,
) -> list[str]:
    """Judge the control log a node's declaration is discharged by, at the write.

    A node whose write paths include a test file declares the mutation that
    check must fail against, and its manifest discharges the declaration by
    naming the log that mutation produced. That field is judged here, while its
    writer still holds a turn, rather than only hours later when a malformed
    value costs a corrective node instead of an edit. The value is required to
    be the bare path to a readable file whose terminal record is a non-zero
    ``EXIT=<code>``: a field that is empty, carries anything besides a path, or
    names a log that does not resolve, records no exit status, or exited zero
    states too little to show the mutation ever failed.

    A node that declared no control, and one whose declaration is ``none`` with
    its reason, have nothing to discharge and are not judged here. A manifest
    that records a waiver reason is left for a person to judge rather than
    refused, because the honesty of that reason is not a fact this reader can
    establish. The log's wording is deliberately not compared against the
    declaration: a declaration pasted into a log satisfies that comparison
    while proving nothing, so the match stays a human judgement rather than a
    test that manufactures agreement.
    """
    if node is None:
        return []
    test_paths = sorted(
        str(path) for path in node.write_paths or () if is_test_path(str(path))
    )
    if not test_paths:
        return []
    declaration = str(node.negative_control or "").strip()
    if not declaration or negative_control_is_none(declaration):
        return []
    if str(manifest.get("status", "")).strip().lower() != "complete":
        return []
    if str(manifest.get(NEGATIVE_CONTROL_WAIVER_FIELD) or "").strip():
        return []
    value = manifest.get("negative_control_log")
    if value is not None and not isinstance(value, str):
        shorthand = (
            "negative_control_log must be the bare path to the log the node's "
            f"mutation produced; it carries a {type(value).__name__} "
            f"({str(value)!r})"
        )
        return [shorthand]
    delivered = str(value or "").strip()
    if not delivered:
        empty = (
            "negative_control_log is empty: the node writes a check "
            f"({', '.join(test_paths)}) and declares the mutation "
            f"{declaration!r}, but no log path is recorded — name the log that "
            "mutation produced, or record why it cannot be named on a "
            f"{NEGATIVE_CONTROL_WAIVER_FIELD}: line"
        )
        return [empty]
    text, resolved = _read_control_log(delivered, manifest_path=manifest_path)
    if text is None:
        unresolved = (
            f"negative_control_log {delivered!r} does not resolve to a readable "
            "file, so the mutation it was to evidence was never shown to fail"
        )
        return [unresolved]
    status = _terminal_exit_status(text)
    if status is None:
        unrecorded = (
            f"negative_control_log {str(resolved)!r} records no exit status: its "
            "last non-blank line is not a bare EXIT=<code> line, so whether its "
            "run failed is unknown"
        )
        return [unrecorded]
    if status == 0:
        passed = (
            f"negative_control_log {str(resolved)!r} records EXIT=0, so the "
            "control did not fail and shows nothing about the mutation it was "
            "to evidence"
        )
        return [passed]
    return []


# ── A citation that names no object is not evidence ──────────────────────────
# The ``commits`` field is a citation list: the revisions the run created, and
# the pointer a coordinator follows to the work. A citation that resolves to no
# object is worse than an unpopulated field, because it reads as evidence and
# points at nothing — and a value assembled rather than copied passes every
# shape check while naming nothing, so the store is asked about the value as
# cited and never about its form. This is the same reading promotion applies,
# taken at the write. Measured on a delivered manifest: a cited object id
# differed from the real commit in a single nibble and reached the coordinator,
# because nothing between the worker's own check and the promotion read the
# store.

# Punctuation a citation can be wrapped in by the prose or list syntax around
# it, stripped before the token is asked about.
_CITATION_EDGE_PUNCTUATION = "[](){}<>'\",;.:…*`"


def _opens_with_an_absence_word(value: str) -> bool:
    """Whether a text value opens with an absence word standing alone.

    The word must end at the value's edge or at any character that is not a
    letter, digit or underscore, so ``none — the scope is outside the
    repository`` is the declaration it is while ``nonesuch`` is a longer word
    and is read as the citation attempt it looks like. The vocabulary is this
    module's own statement of what an explicit nothing looks like in a
    manifest field.
    """
    stripped = value.strip()
    return any(
        re.match(rf"{re.escape(word)}(?!\w)", stripped, re.IGNORECASE)
        for word in _NONE_VALUES
        if word
    )


def _citation_tokens(entry: str) -> list[str]:
    """The commit-id shaped tokens one citation entry carries, in order.

    An entry is the worker's own line — a single revision, several revisions
    separated by spaces or commas, or a revision followed by the subject it was
    committed under — so the ids are read as the tokens they are rather than
    the entry being resolved whole, which would refuse an honest entry holding
    more than one. A token that is not hexadecimal object-id shaped is left
    alone; the shape only decides what is worth asking about, the store still
    decides what resolves.
    """
    tokens: list[str] = []
    for raw in entry.split():
        token = raw.strip(_CITATION_EDGE_PUNCTUATION)
        if token and _RECORDED_REVISION.fullmatch(token) and token not in tokens:
            tokens.append(token)
    return tokens


def __getattr__(name: str) -> Any:
    """Serve a name this module reaches from a module that imports it.

    The commit-citation resolver has one definition, in
    ``reckon.crew.promotion_evidence``, which imports this module at module
    scope; a top-level import of it here would close that cycle. Assigning the
    one function object to this name keeps ``reports._commit_resolves_in`` the
    same object a caller gets from promotion_evidence, without a second
    definition. The call that needs it imports it where it is used.
    """
    if name == "_commit_resolves_in":
        from reckon.crew.promotion_evidence import _commit_resolves_in

        return _commit_resolves_in
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _citation_stores(
    *, worktree: Path | None, repository: Path | None
) -> tuple[Path, ...]:
    """The stores a citation may resolve in, each one shown able to answer.

    The run records the worktree it worked in and the repository that worktree
    belongs to, and either shares the object store the citations name, so a
    citation resolves when any recorded tree can find it. A candidate is only
    used once git reports a repository there: a pointer into a tree that is not
    a repository leaves the check unarmed, because asking a store that cannot
    answer would report every citation as unresolvable and measure the absence
    of a store rather than of a commit.
    """
    stores: list[Path] = []
    for candidate in (repository, worktree):
        if candidate is None:
            continue
        root = Path(candidate)
        if not root.is_dir() or root in stores:
            continue
        probe = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--quiet", "--git-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            stores.append(root)
    return tuple(stores)


def _commit_citation_findings(
    manifest: dict[str, Any],
    *,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> list[str]:
    """Report each ``commits`` citation none of the run's stores can resolve.

    The field opens with a declaration when it opens with an absence word — a
    report-only node writes ``none — the store is outside the repository`` —
    and that is a statement about the run rather than a citation, so the whole
    field is left alone. Every other entry is read token by token: each token
    the stores cannot resolve is reported by value, and an entry carrying no
    commit-id shaped token is left to the readers that judge prose.
    """
    entries = [str(entry).strip() for entry in (manifest.get("commits") or ())]
    entries = [entry for entry in entries if entry]
    if not entries or _opens_with_an_absence_word(entries[0]):
        return []
    stores = _citation_stores(worktree=worktree, repository=repository)
    if not stores:
        return []
    # Imported where it is used: promotion_evidence imports this module at
    # module scope, so a top-level import of its resolver would close the cycle.
    from reckon.crew.promotion_evidence import _commit_resolves_in

    findings: list[str] = []
    for entry in entries:
        unresolved = [
            token
            for token in _citation_tokens(entry)
            if not any(_commit_resolves_in(store, token) for store in stores)
        ]
        if not unresolved:
            continue
        named = ", ".join(repr(token) for token in unresolved)
        verb = "does not resolve" if len(unresolved) == 1 else "do not resolve"
        named_stores = ", ".join(str(store) for store in stores)
        findings.append(
            f"commits entry {entry!r} cites {named}, which {verb} to a commit "
            f"object in the run repository ({named_stores})"
        )
    return findings


def _wait_declaration_refusal(
    manifest: dict[str, Any], manifest_path: Path | None
) -> str:
    """The reason a waiting manifest's declaration is refused, or "".

    The declaration is read by the fleet's own wait reader rather than by a
    second copy of the grammar, so the audit cannot disagree with the
    classifier and the worker stop hook about what a parked worker declared.
    A declaration the reader honours keeps its state: the audit's other
    findings for the fleet's own manifest fields are reported beside it as
    attachments. A declaration the reader refuses is refused here too, with the
    reader's own error text, so a malformed wait block is never read as an
    accepted state.
    """
    from reckon.crew.recovery import _manifest_wait

    try:
        wait = _manifest_wait(
            manifest,
            manifest_path or Path("manifest.md"),
            now_seconds=time.time(),
            stale_after_seconds=0,
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable wait refuses, never crashes
        return f"the wait declaration could not be validated: {exc}"
    if wait is None:
        return (
            "status 'waiting' holds no wait declaration the fleet can act on: "
            "wait_condition, wait_probe (or wait_file), wait_terminal and "
            "resume_brief. A waiting manifest must declare a condition that "
            "can end"
        )
    if not wait["valid"]:
        return (
            f"status 'waiting' but the wait declaration is incomplete: {wait['error']}"
        )
    return ""


# The expiry verbs a blocker uses when it claims the attempt's clock has run
# out. Narrow on purpose: a blocker that merely names a fence — the write
# fence, the evidence fence — is not a claim about the time fence, so the
# phrase must carry the expiry beside the noun.
_FENCE_EXPIRY = re.compile(
    r"(?i)\b(?:time[ -]fence|fence|deadline)\b[^\n]{0,80}?"
    r"\b(?:expired|expires|spent|exhausted|reached|passed|elapsed|exceeded|out of time)\b"
)

# The fence statement the dispatch prompt writes verbatim, as a manifest
# records it when the worker quotes its own fence back instead of only naming
# it. Both the launch instant and the deadline are ISO-8601 UTC.
_FENCE_STATEMENT = re.compile(
    r"Launched ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z) UTC; "
    r"deadline ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)"
)


def _instant(text: str) -> float | None:
    """The POSIX instant an ISO-8601 ``Z`` stamp names, or None."""
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _utc_stamp(seconds: float) -> str:
    """Render a POSIX instant the way attempt records and fences write it."""
    return (
        datetime.fromtimestamp(seconds, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _recorded_manifest_instant(manifest_path: Path | None, fallback: float) -> float:
    """When the manifest was recorded, from its own stat identity, or ``fallback``.

    The manifest's last write is the moment the blocker was delivered, which is
    what a fence claim is judged against; a manifest the reader cannot stat
    falls back to the moment of the audit rather than silently exempting the
    claim.
    """
    if manifest_path is None:
        return fallback
    try:
        return manifest_path.stat().st_mtime
    except OSError:
        return fallback


def _attempt_deadline_seconds(
    text: str, node: TaskNode | None, manifest_path: Path | None
) -> float | None:
    """The attempt's recorded deadline, or None when nothing records one.

    Two records are read, in order. The fence statement a manifest quotes back
    names its deadline directly. Failing that, the attempt record a supervisor
    writes beside the manifest names the attempt's launch instant, and the
    node's declared budget turns that into the deadline — the same arithmetic
    the prompt's fence states, from the same record.
    """
    recorded = _FENCE_STATEMENT.search(text)
    if recorded is not None:
        return _instant(recorded.group(2))
    budget = str(getattr(node, "time_budget", "") or "")
    if not budget or manifest_path is None:
        return None
    try:
        marker = json.loads(
            (manifest_path.parent / "attempt.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(marker, Mapping):
        return None
    started = _instant(str(marker.get("attempt_started_at") or ""))
    if started is None:
        return None
    try:
        return started + parse_duration(budget)
    except CrewError:
        return None


def _time_fence_claim_findings(
    text: str,
    manifest: Mapping[str, Any],
    node: TaskNode | None,
    manifest_path: Path | None,
    *,
    now: float | None = None,
) -> list[str]:
    """A blocked manifest whose blocker blames a fence that had not yet expired.

    A worker that writes ``status: blocked`` citing the time fence ends its run
    on a claim about the clock, and a coordinator that takes the claim at its
    word redispatch or abandons work the worker was entitled to keep going
    with. The claim is checked against the attempt's own record: when the
    manifest was recorded before the deadline the attempt ran under, the fence
    had not expired and the blocker misstates its cause — a defect, reported
    rather than accepted as a blocker. A manifest that records no deadline, or
    one whose blocker makes no fence claim, is left alone: an unknown clock is
    not a defect.
    """
    status = str(manifest.get("status", "")).lower()
    if status not in ("blocked", "failed"):
        return []
    claim = "\n".join(str(entry) for entry in manifest.get("blockers") or ())
    if not _FENCE_EXPIRY.search(claim):
        return []
    deadline = _attempt_deadline_seconds(text, node, manifest_path)
    if deadline is None:
        return []
    recorded = _recorded_manifest_instant(
        manifest_path, now if now is not None else time.time()
    )
    if recorded >= deadline:
        return []
    return [
        (
            "the blocker cites an expired time fence, but the attempt's recorded "
            f"deadline {_utc_stamp(deadline)} had not passed when the manifest was "
            f"recorded at {_utc_stamp(recorded)}: a defect, not a blocker"
        )
    ]


# The subtree a plan's landing fragments live under. A fragment is one HTML
# document directly beneath it, and the composed record audits are keyed on the
# plan the fragment's own directory names.
_FRAGMENT_SUBTREE_PARTS = ("docs", "evidence", "fragments")


def _fragment_plan_of(changed: Any) -> str | None:
    """Return the plan whose fragment directory a changed path writes into.

    The match is on the path's own segments rather than a string prefix, so an
    absolute declaration and a repository-relative spelling of the same
    fragment both resolve. A path under ``docs/evidence/fragments`` that is not
    a fragment document answers ``None`` — a deeper path is not one of the
    documents the composition reads.
    """

    parts = _normalized_scope_path(changed).parts
    for index in range(len(parts) - 4):
        if tuple(parts[index : index + 3]) != _FRAGMENT_SUBTREE_PARTS:
            continue
        if len(parts) - index == 5 and parts[index + 4].endswith(".html"):
            return parts[index + 3]
        return None
    return None


# A fragment cites the logs behind its measurements by name, and a sentence
# beside such a citation can also name the revision it believes the log
# records. That second copy is what fails: the run directory's logs are
# rewritten in place by every rerun, so a revision frozen into the prose is
# contradicted by the artefact the same sentence points at, and the record can
# no longer be rechecked. Measured 2026-11-20 on this run: the merged-head
# sentence named main ``c422a8f5`` beside ``logs/merged-head.log``, whose header
# by then recorded ``46602c8f``, and the gate, the suite arms and an independent
# review all read past it because nothing resolved the citation. The log's own
# header is the authority for the pair, so a claim written in prose is compared
# against it here rather than trusted.
_FRAGMENT_CITED_LOG = re.compile(r"logs/[A-Za-z0-9_.\-]+\.log")

# The revision a fragment sentence asserts, behind the role it asserts. Only
# ``main`` and ``revision`` are read: those are the two roles a replay header
# records, so those are the only claims a cited log can be held against.
_FRAGMENT_REVISION_CLAIM = re.compile(
    r"\b(main|revision)\b[^0-9A-Za-z]{0,8}([0-9a-fA-F]{7,64})",
    re.IGNORECASE,
)

# The roles a capture header records, as ``# main: <sha>`` and
# ``# revision: <sha>``.
_FRAGMENT_LOG_HEADER = re.compile(
    r"^#\s*(main|revision)\s*:\s*([0-9a-fA-F]{7,64})\b",
    re.IGNORECASE | re.MULTILINE,
)

# A log captured into a fragment is a quotation, not a claim the fragment makes:
# the header block is copied whole, so its revision pair is the log's own and
# cannot contradict the file it was copied from. Judging it would refuse an
# honest quotation.
_QUOTED_LOG_BLOCK = re.compile(r"<pre\b[^>]*>.*?</pre\s*>", re.IGNORECASE | re.DOTALL)


def _fragment_prose_lines(text: str) -> list[str]:
    """A fragment's lines with quoted log blocks dropped and numbering kept."""
    stripped = _QUOTED_LOG_BLOCK.sub(
        lambda block: "\n" * block.group(0).count("\n"), text
    )
    return stripped.splitlines()


def _fragment_citation_findings(
    manifest: dict[str, Any],
    *,
    worktree: Path | None,
    manifest_path: Path | None,
) -> list[str]:
    """Judge a run's landing fragment against the logs it cites on the same line.

    A claim that a cited log records a revision is only as good as the log, and
    the log is the copy that moves: a rerun rewrites it, so the fragment keeps a
    pair nobody can recheck and a reader cannot tell a stale claim from a fresh
    one. The comparison is made only where a line does both — cites a log and
    names a revision — because a fragment that cites a log and says nothing
    about its header leaves the header to speak for itself, which is the shape
    this check wants.
    """
    if manifest_path is None:
        return []
    tree = Path.cwd() if worktree is None else Path(worktree)
    findings: list[str] = []
    for changed in manifest.get("changed_paths") or ():
        if _fragment_plan_of(changed) is None:
            continue
        fragment = _normalized_scope_path(changed)
        path = Path(fragment)
        if not path.is_absolute():
            path = tree / path
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for number, line in enumerate(_fragment_prose_lines(text), start=1):
            cited = _FRAGMENT_CITED_LOG.findall(line)
            claims = {
                (role.lower(), revision.lower())
                for role, revision in _FRAGMENT_REVISION_CLAIM.findall(line)
            }
            if not cited or not claims:
                continue
            for name in dict.fromkeys(cited):
                log_text, _ = _read_control_log(name, manifest_path=manifest_path)
                if log_text is None:
                    continue
                recorded = {
                    role.lower(): revision.lower()
                    for role, revision in _FRAGMENT_LOG_HEADER.findall(log_text)
                }
                for claimed_role, claimed in sorted(claims):
                    recorded_value = recorded.get(claimed_role)
                    if recorded_value is None:
                        continue
                    if _names_the_same_revision(claimed, recorded_value):
                        continue
                    findings.append(
                        f"fragment {fragment!s} line {number} names "
                        f"{claimed_role} {claimed} on the same line that cites "
                        f"{name!r}, whose header records {claimed_role} "
                        f"{recorded_value}: a revision written beside a cited "
                        "log is contradicted by that log as soon as it is "
                        "rewritten, so the sentence must leave the pair to the "
                        "log's own header"
                    )
    return findings


def _landing_record_beside(root: Path, plan: str) -> Path | None:
    """The landing record a plan's fragments compose into, when one exists.

    The archived spelling is canonical and the live one is accepted because
    fragments live beside either. ``None`` means the plan has no landed record
    yet, which is the state of nearly every plan: the record is synthesised
    once, at closure, and the caller audits the fragments on their own until
    then.
    """

    evidence = root / "docs" / "evidence"
    for candidate in (
        evidence / "archive" / f"{plan}-landed.html",
        evidence / f"{plan}-landed.html",
    ):
        if candidate.is_file():
            return candidate
    return None


def _composed_record_id_findings(
    changed_paths: Iterable[Any],
    *,
    worktree: Path | None,
    repository: Path | None,
) -> list[str]:
    """Report duplicate element ids the run's own changed fragments form.

    A collision is caught where it is written: composing a plan's record
    concatenates its fragments into one document, so two fragments that reuse
    an ``id`` leave every later anchor unreachable, and nothing else on the
    crew path reads that composition. The record is composed from the run's own
    worktree, where the changed fragment and its siblings both sit, and each
    duplicate is reported in the wording ``audit-doc`` gives, naming the
    fragments that carry it.

    A run that changes no fragment is not audited: a composed record the run
    did not touch is not its defect, and refusing it would make a collision
    already merged into every later run's way. A duplicate is reported only
    where one of its occurrences lies in a fragment the run changed, on the same
    reasoning: a collision carried entirely by the plan's older fragments was
    merged before this run and no run can clear it from inside its own write
    scope. A plan whose landing record does not exist yet is audited over its
    fragments instead, because the record is synthesised once, at closure:
    until then the fragments are the composition, and two of them that reuse an
    id collide with each other.
    """

    changed_fragments: dict[str, set[str]] = {}
    for path in changed_paths:
        plan = _fragment_plan_of(path)
        if plan is not None:
            changed_fragments.setdefault(plan, set()).add(
                _normalized_scope_path(path).name
            )
    if not changed_fragments:
        return []
    root = worktree if worktree is not None else repository
    if root is None:
        return []
    findings: list[str] = []
    tree = Path(root)
    for plan in sorted(changed_fragments):
        record = _landing_record_beside(tree, plan)
        plan_findings = (
            doccheck.audit_composed_record_ids(
                record, plan, changed_fragments=changed_fragments[plan]
            )
            if record is not None
            else doccheck.audit_fragment_ids(
                tree.joinpath(*_FRAGMENT_SUBTREE_PARTS, plan),
                changed_fragments=changed_fragments[plan],
            )
        )
        findings.extend(
            f"[{finding.code}] {finding.message}" for finding in plan_findings
        )
    return findings


def _run_was_armed_a_suite(manifest_path: Path | None) -> bool:
    """Whether the run that wrote this manifest was promised a suite pair.

    A manifest recording an arm as prose states no gate at all, so nothing in
    the file says whether the flight declared a suite command — which is why the
    check accepted the prose and the landing guard refused it. The run's own
    manifest directory names its run, and the live pointer for that run records
    the command dispatch resolved from the flight's declaration over this node's
    scope, so the declaration is reachable from the file the audit already
    reads. A resolution that is present is a command the worker was told to run
    and to record as an observation; a nil ``suite_command_resolved`` is a
    declaration this node's scope emptied, which owes no pair.

    Anything unreadable — no manifest path, no pointer, a pointer that is not
    JSON — answers ``False``: a check that cannot find the declaration must not
    invent one, because the manifest in hand may be a bare re-read of a file
    that was never dispatched.
    """
    if manifest_path is None:
        return False
    from reckon.crew.runs import read_pointer

    try:
        record = read_pointer(manifest_path.expanduser().parent.name)
    except (CrewError, OSError, ValueError):
        return False
    return bool(str(record.get("suite_command_resolved") or "").strip())


def _run_gate_reading(manifest_path: Path | None) -> tuple[str, str]:
    """The gate declaration and role read from the run's live pointer.

    A declaration states what the run's arms actually ran, so it stands in
    place of the manifest's ``tests`` line where the two disagree, and the role
    says whether the line describes a command at all: a review run records a
    stored record there rather than a command to replay. The run's manifest
    directory names its run, the same way the suite arming is reached from the
    file the audit reads. An unreadable pointer answers neither, and the
    manifest's own line is judged as written.
    """
    if manifest_path is None:
        return "", ""
    from reckon.crew.promotion_records import gate_declaration
    from reckon.crew.runs import read_pointer

    try:
        record = read_pointer(manifest_path.expanduser().parent.name)
    except (CrewError, OSError, ValueError):
        return "", ""
    return gate_declaration(record).get("command", ""), str(record.get("role") or "")


def audit_manifest(
    text: str,
    node: TaskNode | None = None,
    *,
    suite_armed: bool = False,
    worktree: Path | None = None,
    repository: Path | None = None,
    manifest_path: Path | None = None,
    project: str = "",
) -> dict[str, Any]:
    """Judge a delivered manifest: is it complete, and does it stay in scope?"""
    shape_findings: list[str] = []
    try:
        manifest = parse_manifest(text, shape_findings=shape_findings)
    except ManifestParseError as exc:
        # An unreadable manifest is a finding, not an exception: the audit is
        # itself a reader of the file and must survive a body no reader can
        # judge, reporting the refusal instead of escaping it to the caller.
        return {
            "manifest": {},
            "findings": [f"manifest could not be read: {exc}"],
            "ok": False,
        }
    findings: list[str] = list(shape_findings)
    retry_failures = manifest["retry_failures"]
    if not isinstance(retry_failures, list):
        findings.append("retry_failures must be a list of failure ids")
        retry_failures = []
    resolved_manifest_path = manifest_path
    if resolved_manifest_path is None and node is not None and node.manifest_path:
        resolved_manifest_path = Path(node.manifest_path).expanduser()
    if not suite_armed:
        # The flight's declaration is not in the manifest, so it is read from the
        # run that wrote it — see :func:`_run_was_armed_a_suite`. Without it a
        # pair written as prose is no pair at all, and the check passes a
        # manifest the landing guard will refuse once the worker has ended.
        suite_armed = _run_was_armed_a_suite(resolved_manifest_path)
    status = str(manifest.get("status", "")).lower()
    if status == "waiting":
        # A parked worker's declaration is judged by the fleet's own wait
        # reader — the one the classifier and the worker stop hook share — so
        # the audit cannot demand a status the other two accept. A declaration
        # the reader honours keeps its waiting state, and any unrelated finding
        # (a gate log naming no revision, an out-of-scope path) is reported
        # beside that state as an attachment rather than replacing it. A
        # declaration the reader refuses is refused here too, with the reader's
        # own error, so a malformed wait block never reads as an accepted state.
        refusal = _wait_declaration_refusal(manifest, resolved_manifest_path)
        if refusal:
            findings.append(refusal)
    elif status not in ("complete", "blocked", "failed"):
        findings.append(f"status {status!r} is not complete, blocked or failed")
    if status == "complete" and _role_owes_a_commit(node):
        # One predicate decides citation for both readers, so the field cannot
        # read as a citation at the gate and as no citation here — a count is
        # not a citation. Imported at the use because promotion imports this
        # module.
        from reckon.crew.promotion import _manifest_cites_a_commit

        role = "" if node is None else str(node.role or "").strip()
        if not _manifest_cites_a_commit(manifest, {"role": role}, text):
            findings.append("status is complete but no commit is recorded")
    if status == "complete" and not manifest.get("tests"):
        findings.append("status is complete but no test result is recorded")
    # Judged whatever the status and whether or not the run is armed: a
    # manifest that records its suite arms as an object keyed by arm normalises
    # to an observation whose fields are all empty, and promotion refuses it
    # hours later as an arm that declares no completion — past the point where
    # its author can restructure the record. crew check --manifest reads this finding
    # while the worker still holds a turn.
    for name in ("baseline_suite", "after_suite"):
        arm = suite_observation(manifest.get(name))
        if arm is not None:
            shape = _flat_suite_record_finding(name, arm)
            if shape:
                findings.append(shape)
    # The faults promotion refuses with its own words hours later, read here
    # while the worker still holds the turn that can repair them. The rules and
    # their reasons live in one module so the two readers cannot drift apart.
    # The run's own gate declaration stands in place of the recorded line, and a
    # review run's line describes a stored record rather than a command, so it
    # is left unjudged.
    declared_gate, run_role = _run_gate_reading(resolved_manifest_path)
    node_role = "" if node is None else str(node.role or "").strip()
    findings.extend(
        fault.reason
        for fault in manifest_faults.judged_faults(
            manifest,
            role=run_role or node_role,
            declared_gate_command=declared_gate,
        )
    )
    if status == "complete" and suite_armed:
        for name in ("baseline_suite", "after_suite"):
            observation = manifest.get(name)
            if observation is None:
                findings.append(f"status is complete but {name} is missing")
                continue
            if suite_observation(observation) is None:
                findings.append(f"{name} must be an inline JSON object")
                continue
            if not _is_flat_suite_record(observation):
                # Already refused above, while the shape was still its
                # author's to change; the field-level checks below describe
                # values a record keyed by arm never carried at its top level.
                continue
            findings.extend(
                f"{name}.{field} is missing"
                for field in ("revision", "command")
                if not observation[field]
            )
            if observation["exit_status"] is None:
                findings.append(f"{name}.exit_status is missing or not an integer")
            if observation["completed"] is not True:
                findings.append(
                    f"{name}.completed is not true; the suite result is absent"
                )
            if observation["failure_count"] is None:
                findings.append(
                    f"{name}.failure_count is missing or not a non-negative integer"
                )
            if observation["failure_ids"] is None:
                findings.append(f"{name}.failure_ids is missing or not a string list")
            elif observation["failure_count"] is not None and observation[
                "failure_count"
            ] != len(observation["failure_ids"]):
                findings.append(f"{name}.failure_count does not match failure_ids")
            if not observation["log_path"] and not observation["log_digest"]:
                findings.append(f"{name} needs log_path or log_digest")
        attribution = manifest.get("failure_attribution")
        if attribution is not None:
            if not isinstance(attribution, dict):
                findings.append("failure_attribution must be an inline JSON object")
            else:
                after_observation = manifest.get("after_suite")
                after_ids = (
                    set(after_observation.get("failure_ids") or ())
                    if isinstance(after_observation, dict)
                    else set()
                )
                overlap = review_module.failure_ids_match(
                    retry_failures, after_ids
                ).matched_base
                if overlap:
                    findings.append(
                        "retry_failures ids must differ from after_suite.failure_ids"
                    )
                findings.extend(
                    ledger.failure_attribution_missing_fields(
                        {
                            key: value
                            for key, value in attribution.items()
                            if key not in retry_failures
                        },
                        after_observation
                        if isinstance(after_observation, dict)
                        else None,
                    )
                )
    findings.extend(
        _control_log_findings(manifest, node, manifest_path=resolved_manifest_path)
    )
    findings.extend(
        _time_fence_claim_findings(text, manifest, node, resolved_manifest_path)
    )
    findings.extend(
        _gate_log_revision_findings(manifest, manifest_path=resolved_manifest_path)
    )
    findings.extend(_test_log_findings(manifest, manifest_path=resolved_manifest_path))
    findings.extend(
        _log_location_findings(manifest, manifest_path=resolved_manifest_path)
    )
    findings.extend(
        _plan_label_findings(manifest, worktree=worktree, repository=repository)
    )
    findings.extend(
        _png_twin_findings(manifest, worktree=worktree, repository=repository)
    )
    findings.extend(
        _figure_findings(manifest, node=node, worktree=worktree, repository=repository)
    )
    findings.extend(
        _fragment_reconciliation_findings(text, node=node, worktree=worktree)
    )
    findings.extend(
        _commit_citation_findings(manifest, worktree=worktree, repository=repository)
    )
    findings.extend(
        _fragment_citation_findings(
            manifest, worktree=worktree, manifest_path=resolved_manifest_path
        )
    )
    findings.extend(_unmarked_finding_severity_findings(node))
    findings.extend(_unresolved_revision_findings(node))
    findings.extend(_review_record_status_findings(node))
    if node is not None and manifest["changed_paths"]:
        findings.extend(
            _write_scope_findings(
                manifest["changed_paths"],
                tuple(node.write_paths or ()),
                worktree=worktree,
                repository=repository,
                project=project,
            )
        )
    findings.extend(
        _composed_record_id_findings(
            manifest["changed_paths"] or (),
            worktree=worktree,
            repository=repository,
        )
    )
    return {"manifest": manifest, "findings": findings, "ok": not findings}


def _write_scope_findings(
    changed_paths: Iterable[Any],
    declared: Iterable[str],
    *,
    worktree: Path | None,
    repository: Path | None,
    project: str = "",
) -> list[str]:
    """Report changed paths outside the write scope, naming a joined list as one.

    The guarded list fields are read entry by entry before this runs, so a
    ``changed_paths`` value whose entries are separated by spaces has already
    been split into those entries and each is read against the declared roots.
    This rule therefore guards the shape for any caller that hands it an item
    still holding internal whitespace: such an item lies outside every declared
    root, and a scope finding printing it among the strays would render the
    single joined item as the several paths it names, so when the item's own
    whitespace-separated parts each lie within the declared scope the audit
    names that reading in place of a scope finding for the item — the field, the
    single item it parsed and the comma rule — and its author rewrites the value
    rather than hunting a record the check is not comparing against. Every
    remaining stray path is quoted, so one path can never read as several.
    """
    declared = tuple(declared)
    separated: set[str] = set()
    stray: set[str] = set()
    for path in changed_paths:
        if path_within_declared_scope(
            path, declared, worktree=worktree, repository=repository
        ):
            continue
        item = str(path).strip()
        if not item:
            continue
        if _is_space_separated_scope_item(
            item, declared, worktree=worktree, repository=repository
        ):
            separated.add(item)
        elif _merge_unsafe(item, project=project, repository=repository):
            # A declared write path is a hint, so delivering a file beside the
            # declared one is not a scope defect: the worktree isolates the edit
            # and the merge reconciles it. Only the class git cannot reconcile
            # is reported here, which is the same set promotion refuses.
            stray.add(item)
    findings = [
        f"changed_paths reads {item!r} as a single item because list fields are "
        "split on commas, not spaces; its whitespace-separated parts each lie "
        "within the write scope, so the value is a space-separated list rather "
        "than one stray path — write the entries comma-separated or as a JSON "
        "array"
        for item in sorted(separated)
    ]
    if stray:
        findings.append(
            "changed paths outside the write scope: "
            + ", ".join(f'"{path}"' for path in sorted(stray))
        )
    return findings


def _merge_unsafe(path: str, *, project: str, repository: Path | None) -> bool:
    """Whether a changed path belongs to a class a merge cannot reconcile.

    Read through the module that decides the same question for a claim and a
    fence, so the write-time audit and promotion refuse one set of paths rather
    than two spellings of it. A path the repository cannot place — an absolute
    declaration written outside it — is reported, because nothing establishes
    that it shares.
    """
    from reckon.crew.runs import _shared_write_paths

    if repository is None:
        return True
    shared = _shared_write_paths(project, Path(repository).resolve())
    return bool(shared.exclusive_pattern(path))


def _is_space_separated_scope_item(
    item: str,
    declared: Iterable[str],
    *,
    worktree: Path | None,
    repository: Path | None,
) -> bool:
    """Whether a stray item is a space-separated list of declared paths.

    One item with internal whitespace is a joined list only when every part it
    would split into is itself within the declared scope: a genuine stray path
    and a joined item naming a path outside the scope both stay strays, so the
    finding never explains away a path the worker should not have touched.
    """
    parts = item.split()
    if len(parts) < 2:
        return False
    return all(
        path_within_declared_scope(
            part, declared, worktree=worktree, repository=repository
        )
        for part in parts
    )


def _normalized_scope_path(text: Any) -> PurePosixPath:
    """Return a repository-relative path without redundancy but with ``..`` intact."""
    return PurePosixPath(str(text).strip())


# The revision key the review store folds into a record's name: a record
# written where the head the review read is named sits beside the record a
# dispatch granted, as ``<stem>.at-<revision><suffix>``. Seven to 64 hex
# characters is the store's own spelling, so a neighbour that merely resembles
# a head-keyed record is not admitted by the declaration beside it.
_HEAD_KEYED_SUFFIX = re.compile(r"^\.at-[0-9A-Fa-f]{7,64}$")


def _head_keyed_beside(changed: PurePath, declared: PurePath) -> bool:
    """Whether ``changed`` is the head-keyed record written beside ``declared``.

    The two are one deliverable under two names — the record itself and the
    copy keyed by the revision the review read — so a dispatch that grants the
    record grants the copy the store reads back by its head. The names must
    share a directory and a stem, which is what keeps the rule from admitting a
    differently named neighbour.
    """
    if changed.parent != declared.parent or changed.suffix != declared.suffix:
        return False
    stem = declared.name[: -len(declared.suffix)] if declared.suffix else declared.name
    tail = changed.name[: -len(changed.suffix)] if declared.suffix else changed.name
    return tail.startswith(stem) and bool(
        _HEAD_KEYED_SUFFIX.fullmatch(tail[len(stem) :])
    )


def path_within_declared_scope(
    changed: Any,
    declared: Iterable[str],
    *,
    worktree: Path | None = None,
    repository: Path | None = None,
) -> bool:
    """Return whether a changed path is contained by a declared write root.

    Containment is the rule promotion applies when it audits a delivered run,
    and the write-time audit judges a manifest earlier on the same terms.
    Judging by exact membership instead would refuse a file under a directory
    dispatch granted, sending a worker to repair a manifest promotion would
    have accepted — a stricter contract at the earlier surface, which is the
    drift between the two checks this function exists to remove. A changed
    path is in scope when it equals a declared path or lies beneath one, so
    both a file declaration and a directory declaration are honoured.

    A declaration may be written absolutely, naming a directory or file by its
    path on disk. Comparing such a declaration literally would never match the
    repository-relative path a manifest records, so a scope dispatch granted
    absolutely would read as stray here and as in-scope at promotion. Each
    declaration is therefore resolved into a repository-relative root against
    the worktree and the repository before the comparison, which is the same
    mapping promotion applies. The worktree defaults to the working directory,
    which is where the write-time audit runs.

    A declaration naming a location outside the repository resolves to no
    repository-relative root. Dropping it would leave the declaration out of
    the comparison altogether, so the path it granted reads as stray here
    however plainly the dispatch named it — a review's store record is the real
    case, since its deliverable is stored beside the run it read rather than
    inside the repository. Such a declaration is compared as the absolute path
    it already is, by equality or containment, so the declaration still decides
    what it grants.
    """
    tree = Path.cwd() if worktree is None else Path(worktree)
    repo = tree if repository is None else Path(repository)
    declarations = tuple(str(item).strip() for item in declared)
    target = _normalized_scope_path(changed)
    for root in _declared_scope_roots(declarations, worktree=tree, repository=repo):
        if target == root or root in target.parents or _head_keyed_beside(target, root):
            return True
    return _within_an_absolute_declaration(changed, declarations)


def _within_an_absolute_declaration(changed: Any, declared: Iterable[str]) -> bool:
    """Judge a changed path against the declarations written as absolute paths.

    A relative changed path is judged against the repository mapping alone: an
    absolute declaration outside the repository describes a location no
    repository-relative path can name, so no comparison between the two says
    anything. An absolute changed path, by contrast, is the location itself,
    and is in scope when it is the declared path, lies beneath it, or is the
    head-keyed record written beside it.
    """
    candidate = Path(str(changed).strip()).expanduser()
    if not candidate.is_absolute():
        return False
    resolved = candidate.resolve()
    for declaration in declared:
        root = Path(declaration).expanduser()
        if not root.is_absolute():
            continue
        resolved_root = root.resolve()
        if (
            resolved == resolved_root
            or resolved.is_relative_to(resolved_root)
            or _head_keyed_beside(resolved, resolved_root)
        ):
            return True
    return False


def _declared_scope_roots(
    declared: Iterable[str], *, worktree: Path, repository: Path
) -> tuple[PurePosixPath, ...]:
    """Resolve declared write paths into repository-relative roots.

    Delegates to the mapping promotion already applies so both surfaces judge a
    declaration the same way rather than growing a second rule that can drift
    from it. The import is deferred because promotion imports this module.
    """
    from reckon.crew.promotion import _repository_scope_paths

    return tuple(
        PurePosixPath(root.as_posix())
        for root in _repository_scope_paths(
            declared, worktree=worktree, repository=repository
        )
    )


def report_log_paths_under_temp_root(
    manifest: dict[str, Any],
    *,
    name: str,
) -> list[dict[str, str]]:
    """Report the log paths a manifest cites that resolve under the temp root.

    A promoted run record cites a gate command, an exit status and a log
    path, and the log path is what a later reader opens to check the claim.
    The run directory persists with the run; the platform temporary directory
    is a small allocation cleared without notice. A citation resolving there
    can point at a file that no longer exists, and nothing then distinguishes
    it from a citation to a file that was never written. This check reports
    such citations, naming the manifest, the key and the offending path. It
    reports and returns; it never refuses, rewrites, relocates or touches
    anything, because a coordinator promoting a run whose logs are already
    written cannot make them durable, and refusing would strand the record.

    A path is under the root when its resolved form is contained by the
    resolved root, so a relative spelling or a path reaching the root through
    a symbolic link is caught rather than only a literal prefix. The root is
    what the running system reports as the temporary directory, read at call
    time rather than written as a literal. A cited path is judged by where it
    points rather than by whether it exists, because a missing durable path
    and a missing temporary path are different findings.
    """
    root = os.path.realpath(tempfile.gettempdir())
    findings: list[dict[str, str]] = []
    for key, path in _cited_log_paths(manifest):
        if _resolves_under(path, root):
            findings.append({"manifest": name, "key": key, "path": path})
    return findings


def _cited_log_paths(manifest: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield ``(manifest key, cited path)`` for every log a manifest cites."""
    for path in manifest.get("test_logs") or []:
        yield "test_logs", str(path)
    for key in ("baseline_suite", "after_suite"):
        observation = manifest.get(key)
        if isinstance(observation, dict):
            log_path = observation.get("log_path")
            if log_path:
                yield f"{key}.log_path", str(log_path)
    control = str(manifest.get("negative_control_log") or "").strip()
    if control.lower() not in _NONE_VALUES:
        yield "negative_control_log", control


def _resolves_under(path: str, root: str) -> bool:
    """Whether a path's resolved form is contained by the resolved root."""
    try:
        return os.path.commonpath((os.path.realpath(path), root)) == root
    except (OSError, ValueError):
        return False
