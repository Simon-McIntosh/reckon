"""Assert the landing path reads revision blobs through its one owner.

The promotion scope once carried its own revision-blob read beside
``merge._blob_id``: two readers of the same capability. Deleting the copy
leaves both call sites resolving to the owner's function, so the module's
``_blob_id`` *is* the object ``reckon.crew.merge`` defines. A tree that puts
the copy back fails this check — the module then defines its own reader and
imports no ``_blob_id`` at all.

Run with the repository on the module path:

    PYTHONPATH=. .venv/bin/python <this file>

Exit 0 when the landing path shares the owner's reader, 1 otherwise.
"""

from __future__ import annotations

import sys

from reckon.crew import merge, promotion_scope


def failures() -> list[str]:
    problems: list[str] = []
    if hasattr(promotion_scope, "_revision_blob"):
        problems.append("promotion_scope defines its own _revision_blob reader")
    reader = getattr(promotion_scope, "_blob_id", None)
    if reader is None:
        problems.append("promotion_scope imports no _blob_id")
    elif reader is not merge._blob_id:
        problems.append("promotion_scope._blob_id is not the merge owner's function")
    return problems


def main() -> int:
    problems = failures()
    for problem in problems:
        print(f"FAIL: {problem}")
    if problems:
        print("the landing path does not share the owner's revision-blob reader")
        return 1
    print("the landing path reads revision blobs through merge._blob_id")
    return 0


if __name__ == "__main__":
    sys.exit(main())
