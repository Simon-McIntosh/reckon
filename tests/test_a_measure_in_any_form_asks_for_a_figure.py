"""A measure stated as a count or in words still asks for a figure.

The evidence rule composes its figure sentence from the node's own done-when. A
done-when states a measure in more than one form: a number carrying a measure
(30 percent), a count of anything ("120 sequential calls to 3 batched ones"), or
a word of proportion or comparison ("halves the runtime"). Reading only the
first form tells a node whose done-when plainly states a count or a proportion
that it states no measure, and withholds the figure the rule asks for.

The second defect is in the location the rule names: a brief-carried prompt
placed the figure under the plan-wide topic in its location sentence while its
manifest template still said the plan directory, so one prompt could name two
directories for one figure. Every composed prompt now names exactly one figure
directory, the same in its location sentence and its manifest template, for both
the plan carrier and the brief carrier.

The expected clauses are written out here rather than imported from the
composer's patterns or constants: an assertion that compares a constant with
itself cannot tell whether the prompt asks the worker for a figure.
"""

from __future__ import annotations

import re

import pytest

from reckon.crew.node import TaskNode
from reckon.crew.prompts import compose_prompt

# The clauses by their own wording, collapsed to a single line so a manual line
# break in the composer cannot hide whether a clause is present.
ANNOUNCED = (
    "Your done-when states a measure, so draw the figure that shows it — or an "
    "animation where the result is a sequence in time — wherever the result is "
    "one a figure shows more clearly than prose, and name it on the manifest's "
    "`figures:` line."
)
WITHHELD = "Your done-when states no measure, so this node has no figure to draw."

# A count with no unit names a measured quantity: fewer calls, fewer operations.
COUNTED_DONE_WHEN = "reduces 120 sequential calls to 3 batched ones"
# A word of proportion compares the result against a baseline.
PROPORTION_DONE_WHEN = "halves the runtime"
# A number carrying a unit, the form the rule already read.
PERCENT_DONE_WHEN = "cuts the gate's runtime by 30 percent"
# A rename states no measure, so it is still asked for no figure.
RENAME_DONE_WHEN = "renames the helper without changing its behaviour"

MEASURE_FORM_DONE_WHENS = [COUNTED_DONE_WHEN, PROPORTION_DONE_WHEN, PERCENT_DONE_WHEN]

BRIEF_TEXT = "Report what you found for the next reader."

# Every mention of a figure directory in a composed prompt. The match stops at
# whitespace or the punctuation that follows a path in prose, so the period
# closing the manifest line is not read as part of the directory.
FIGURE_DIRECTORY_PATTERN = re.compile(r"docs/figures/[^\s;,.)]+")


def _flat(text: str) -> str:
    """Collapse manual line-wrapping so a phrase is found wherever the
    composer happened to break the line."""
    return " ".join(text.split())


def _compose(done_when: str, *, brief: bool = False) -> str:
    brief_only = brief
    return compose_prompt(
        node=TaskNode(
            id="measure-node",
            goal="ask for a figure when the done-when states a measure",
            plan="" if brief_only else "plan-a",
            section="" if brief_only else "s11",
            role="implement",
            done_when=done_when,
            write_paths=["reckon/crew/prompts.py"],
            time_budget="20m",
        ),
        project="proj",
        worktree="/repo/worktrees/measure-node",
        working_directory="/repo/worktrees/measure-node",
        manifest_path="/state/runs/measure-node/manifest.md",
        time_budget="20m",
        needs_help_after_failures=2,
        can_write_worktree=True,
        brief=BRIEF_TEXT if brief_only else "",
    )


@pytest.mark.parametrize(
    "done_when",
    MEASURE_FORM_DONE_WHENS,
    ids=["counted", "proportion", "percent"],
)
def test_a_measure_in_any_form_asks_for_the_figure(done_when: str) -> None:
    flat = _flat(_compose(done_when))

    assert ANNOUNCED in flat
    assert WITHHELD not in flat


def test_a_count_stated_in_words_never_reads_as_no_measure() -> None:
    flat = _flat(_compose(COUNTED_DONE_WHEN))

    assert ANNOUNCED in flat
    assert WITHHELD not in flat


@pytest.mark.parametrize("brief", [False, True], ids=["plan", "brief"])
def test_a_rename_only_done_when_is_asked_for_no_figure(brief: bool) -> None:
    flat = _flat(_compose(RENAME_DONE_WHEN, brief=brief))

    assert WITHHELD in flat
    assert ANNOUNCED not in flat


@pytest.mark.parametrize("brief", [False, True], ids=["plan", "brief"])
def test_one_prompt_names_one_figure_directory(brief: bool) -> None:
    flat = _flat(_compose(PERCENT_DONE_WHEN, brief=brief))

    directories = set(FIGURE_DIRECTORY_PATTERN.findall(flat))
    assert directories, flat
    assert len(directories) == 1, directories