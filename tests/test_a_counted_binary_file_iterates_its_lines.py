"""A binary file opened inside a read account iterates its lines as bytes.

An admission pass wraps every ``open`` so each read is charged to the store it
came from. The binary wrapper counted ``read`` and ``readline`` but inherited
line iteration from the text wrapper, which encodes each line to count it, so
iterating a file opened ``"rb"`` raised ``'bytes' object has no attribute
'encode'``. The review sweep iterates a dead run's stream that way, and the
error failed the pass's landing step on 3 December. The test iterates and reads
lines of a binary file inside an account and checks the bytes are charged.
"""

from __future__ import annotations

from pathlib import Path

from reckon import file_memo

CONTENT = b'{"type": "assistant"}\n{"type": "result"}\n'


def _account(tmp_path: Path):
    return file_memo.attributing([("stream", [str(tmp_path)])])


def test_iterating_a_binary_file_yields_bytes_and_charges_them(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    stream.write_bytes(CONTENT)

    with _account(tmp_path) as account, stream.open("rb") as handle:
        lines = list(handle)

    assert lines == CONTENT.splitlines(keepends=True)
    assert account.summary()["attributed_bytes"] == len(CONTENT)


def test_readlines_on_a_binary_file_charges_its_bytes(tmp_path: Path) -> None:
    stream = tmp_path / "stream.jsonl"
    stream.write_bytes(CONTENT)

    with _account(tmp_path) as account, open(stream, "rb") as handle:
        lines = handle.readlines()

    assert lines == CONTENT.splitlines(keepends=True)
    assert account.summary()["attributed_bytes"] == len(CONTENT)
