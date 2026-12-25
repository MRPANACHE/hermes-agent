"""Markdown table delimiter patterns: same verdicts as the quadratic originals, in linear time."""

import re
import time
from itertools import product

from gateway.platforms.helpers import TABLE_SEPARATOR_RE
from plugins.platforms.telegram.rich_markdown import _RICH_TABLE_BLOCK_RE

# The patterns before the rewrite, kept as the reference for what is accepted.
_OLD_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*){1,}\|?\s*$")
_OLD_TABLE_BLOCK_RE = re.compile(
    r"(?:^[^\n]*\|[^\n]*\n"
    r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*"
    r"(?:\n[^\n]*\|[^\n]*)*)",
    re.MULTILINE,
)

_LINES = [
    "---|---", "|---|---|", "| :--- | ---: | :---: |", "  |\t-\t|\t-\t|  ", "-|-", "|-|-",
    "| --- |", "---", "|---", "---|", "| | --- |", "--- || ---", "|| --- | --- |", "| --- | --- ||",
    "| ::--- | --- |", "| - - | --- |", "| --- | --- | junk", "a | b", "", "   ", "|", "---|---\n",
    "---|---\r", "\u00a0|---|---|\u00a0", "\n|---|---|", "|---|\n---|",
    *("".join(p) for n in range(7) for p in product((" ", "\t", "|", ":", "-", "x"), repeat=n)),
]

_LONG = 200_000
_LONG_LINES = [
    " " * _LONG,
    "|" + " " * _LONG,
    "---|---" + " " * _LONG + "x",
    "---|---|" + " " * _LONG + "x",
]


def test_separator_accepts_the_same_lines_as_before():
    differing = [line for line in _LINES
                 if bool(TABLE_SEPARATOR_RE.match(line)) != bool(_OLD_SEPARATOR_RE.match(line))]

    assert differing == []


def test_rich_table_block_covers_the_same_spans_as_before():
    def spans(pattern, text):
        return [match.span() for match in pattern.finditer(text)]

    differing = [
        text
        for header in ("a|b", "|a|b|c|", "no pipe")
        for line in _LINES
        for text in (f"{header}\n{line}\n1|2\ntail",)
        if spans(_RICH_TABLE_BLOCK_RE, text) != spans(_OLD_TABLE_BLOCK_RE, text)
    ]

    assert differing == []


def test_long_lines_do_not_stall():
    # The quadratic patterns need minutes on these inputs, so the generous bound stays decisive.
    started = time.perf_counter()

    for line in _LONG_LINES:
        TABLE_SEPARATOR_RE.match(line)
        _RICH_TABLE_BLOCK_RE.search(f"a|b\n{line}")
    _RICH_TABLE_BLOCK_RE.search("|" * _LONG + "\nno delimiter")

    assert time.perf_counter() - started < 10
