"""report_md table rule: same verdicts as the quadratic original, in linear time."""

import re
import time
from itertools import product
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "productivity" / "microsoft-office" / "scripts"
_OLD_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def test_table_rule_matches_the_same_lines_without_stalling(monkeypatch):
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    from report_md import _TABLE_RULE

    lines = [
        "---", "|---|", "| :---: | ---: |", "--", "|--|--|", "--- |", "| ---", "| | --- |", "--- || ---",
        "|| --- |", "| --- ||", "", "|",
        *("".join(p) for n in range(7) for p in product((" ", "\t", "|", ":", "-", "---", "x"), repeat=n)),
    ]
    assert [line for line in lines if bool(_TABLE_RULE.match(line)) != bool(_OLD_TABLE_RULE.match(line))] == []

    # The quadratic pattern needs minutes on these inputs, so the generous bound stays decisive.
    started = time.perf_counter()
    for line in (" " * 200_000, "|" + " " * 200_000, "---" + " " * 200_000 + "x", "---|" + " " * 200_000 + "x"):
        assert not _TABLE_RULE.match(line)
    assert time.perf_counter() - started < 10
