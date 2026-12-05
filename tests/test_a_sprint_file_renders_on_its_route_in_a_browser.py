"""A served project whose sprint file exists paints its sprint in the browser.

The sprint surface builds "No sprint." only when the sprint id in the route
matches no sprint in the state the page loaded. This gate drives the whole
client chain for one fixture project whose sprint exists only as a file under
``docs/sprints/<id>.html``: the server discovers it, the page's state loader
puts it in ``window.STATE``, and the authored sprint view paints it rather than
the placeholder.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.spa_browser_harness import installed_browser_or_skip, served_spa

ROOT = Path(__file__).resolve().parents[1]

PROJECT = "sample"
SPRINT = "delivery"
THEME = "Probe theme"

_SURFACE = "r-sprint-surface"
_PLACEHOLDER = "No sprint."


def _sprint_document(project: str, sprint: str) -> str:
    state = {
        "type": "sprint",
        "id": sprint,
        "status": "active",
        "theme": THEME,
        "items": [],
        "version": 1,
    }
    return (
        "<!doctype html><html><head>"
        f'<meta name="docs-project" content="{project}">'
        '<meta name="reckon-type" content="sprint">'
        f'<meta name="reckon-id" content="{sprint}">'
        '<meta name="reckon-version" content="1">'
        f"<title>{sprint}</title></head><body>"
        f'<main class="reckon-resource" data-type="sprint" data-id="{sprint}">'
        '<ol data-reckon="sprint-items"></ol>'
        '<script type="application/json" id="reckon-resource-state">'
        f"{json.dumps(state)}</script>"
        "</main></body></html>"
    )


def _fixture_docs(tmp_path: Path, *, with_sprint_file: bool = True) -> Path:
    """A project whose sprint store is one file on disk.

    The distributed marker and an empty resource list make the sprint
    directory the only source of a sprint row, so the row the page renders can
    only arrive by the scan of the sprint file.
    """
    docs = tmp_path / "docs"
    (docs / ".reckon").mkdir(parents=True)
    (docs / "sprints").mkdir()
    (docs / "index.html").symlink_to(ROOT / "docs" / "index.html")
    (docs / ".reckon" / "project-state-migration.json").write_text(
        json.dumps(
            {
                "format": "distributed",
                "status": "complete",
                "project": PROJECT,
                "resources": [],
            }
        ),
        encoding="utf-8",
    )
    if with_sprint_file:
        (docs / "sprints" / f"{SPRINT}.html").write_text(
            _sprint_document(PROJECT, SPRINT), encoding="utf-8"
        )
    return docs


_SCAN = f"""(() => {{
  const text = document.body.innerText || "";
  return {{
    hasSurface: Boolean(document.querySelector(".{_SURFACE}")),
    stateSprints: (window.STATE && window.STATE.sprints || []).map(s => s.id),
    hasTheme: text.includes({json.dumps(THEME)}),
    placeholder: text.includes({json.dumps(_PLACEHOLDER)}),
  }};
}})()"""

# The sprint rows arrive with the derived block, after the index paints the
# route's rows. The page settles once that promise resolves, so a route whose
# sprint file exists is read after the rows land rather than at first paint.
_SETTLE = """
(() => {
  window.__derivedSettled = false;
  const watch = () => {
    const promise = window.STATE_DERIVED_READY;
    if (promise && typeof promise.then === "function" && !window.__derivedHooked) {
      window.__derivedHooked = true;
      promise.then(() => { window.__derivedSettled = true; });
    }
    setTimeout(watch, 25);
  };
  watch();
})()
"""


def _render_sprint_route(tmp_path: Path, *, with_sprint_file: bool = True) -> dict:
    docs = _fixture_docs(tmp_path, with_sprint_file=with_sprint_file)
    browser = installed_browser_or_skip()

    with served_spa(
        tmp_path,
        browser,
        docs=docs,
        project=PROJECT,
        route=f"#sprint/{SPRINT}",
    ) as context:
        ready = (
            "window.__derivedSettled === true && "
            f"Boolean(document.querySelector('.{_SURFACE}, .r-page'))"
        )
        observation = context.run_probe(
            _SCAN, ready_expression=ready, preload_expression=_SETTLE
        )
    assert isinstance(observation, dict)
    return observation


def test_a_sprint_file_renders_on_its_sprint_route(tmp_path: Path) -> None:
    observation = _render_sprint_route(tmp_path)
    assert observation["stateSprints"] == [SPRINT], observation
    assert observation["hasSurface"], observation
    assert not observation["placeholder"], observation
    assert observation["hasTheme"], observation


def test_a_route_naming_an_absent_sprint_renders_the_placeholder(
    tmp_path: Path,
) -> None:
    observation = _render_sprint_route(tmp_path, with_sprint_file=False)
    assert not observation["hasSurface"], observation
    assert observation["placeholder"], observation
