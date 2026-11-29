"""``deep_analysis``'s section search is linear under its keyword limit (#3116 B5a).

``LocalTier2Service._find_relevant_sections`` runs on the event loop over a
stored upload, with the model's query as its keywords. ``main`` tested every
keyword on every line and the query had no bound, so the cost was
lines x keywords: 2k lines and 2k keywords took 0.36 s, 16k and 16k 20.5 s.
Its keywords are now the first ``DEEP_ANALYSIS_MAX_KEYWORDS`` distinct ones in
query order, and each section's text is joined once.

``deep_analysis_sections_oracle_3116.json`` is what the method returned on
``_cases()`` with the product code of fc3fa51f2, before the change: written by
``python -m tests.unit.core.preprocessing.test_deep_analysis_sections_3116``.
"""

from __future__ import annotations

import json
import random
import zlib
from functools import cache
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from faultmaven.core.preprocessing.tier2 import local_service
from faultmaven.core.preprocessing.tier2.local_service import LocalTier2Service
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit]

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ORACLE = FIXTURES / "deep_analysis_sections_oracle_3116.json"

#: Words the lines and queries draw from: short ones a query drops, mixed
#: case, and words that are substrings of others.
_VOCAB = [
    "error", "ERROR", "timeout", "conn", "connection", "refused", "pod",
    "oom", "OOMKilled", "db", "at", "is", "latency", "p99", "retry",
    "retrying", "upstream", "nginx", "502", "disk", "full", "kernel",
    "panic", "tls", "handshake", "dns", "nxdomain", "cache", "miss", "lock",
    "deadlock", "gc", "pause", "heap", "thread", "blocked", "queue", "lag",
]  # fmt: skip


def _service(context_lines: int, max_excerpts: int) -> LocalTier2Service:
    return LocalTier2Service(
        llm_client=AsyncMock(),
        storage_service=AsyncMock(),
        context_lines=context_lines,
        max_excerpts=max_excerpts,
    )


def _line(rng: random.Random) -> str:
    """A line of 0 to 30 words, so windows differ in character length."""
    return " ".join(rng.choice(_VOCAB) for _ in range(rng.choice([0, 1, 3, 8, 30])))


@cache
def _cases() -> list[tuple[str, str, int, int]]:
    """``(content, query, context_lines, max_excerpts)``: every query names at
    most 32 distinct keywords, some more than 32 with repeats."""
    rng = random.Random(3116)
    cases = [
        ("", "error", 20, 5),
        ("error", "error", 20, 5),
        ("a\nb\nerror\n", "ERROR timeout", 20, 5),
        ("x\n" * 50 + "error\n" + "x\n" * 50, "error", 20, 5),
        ("error\n" + "x\n" * 41 + "error\n", "error", 20, 5),
        ("error\n" + "x\n" * 40 + "error\n", "error", 20, 5),
        ("error\n" * 300, "error " * 40, 20, 5),
    ]
    for _ in range(600):
        content = "\n".join(_line(rng) for _ in range(rng.randint(0, 400)))
        if rng.random() < 0.3:
            content += "\n"
        distinct = rng.sample(_VOCAB, rng.randint(1, min(32, len(_VOCAB))))
        words = distinct + [rng.choice(distinct) for _ in range(rng.randint(0, 20))]
        rng.shuffle(words)
        cases.append(
            (
                content,
                " ".join(words),
                rng.choice([0, 1, 3, 20]),
                rng.choice([0, 1, 2, 5]),
            )
        )
    return cases


def _record(content: str, query: str, context_lines: int, max_excerpts: int):
    sections = _service(context_lines, max_excerpts)._find_relevant_sections(
        content, query
    )
    return [
        [s["start"], s["end"], len(s["text"]), zlib.crc32(s["text"].encode())]
        for s in sections
    ]


def test_every_query_in_the_corpus_names_at_most_32_distinct_keywords():
    for _content, query, _c, _m in _cases():
        keywords = {kw.lower() for kw in query.split() if len(kw) > 2}
        assert len(keywords) <= local_service.DEEP_ANALYSIS_MAX_KEYWORDS == 32


def test_the_sections_are_those_main_returned():
    oracle = json.loads(ORACLE.read_text("utf-8"))
    cases = _cases()
    assert len(oracle) == len(cases)
    for index, (case, expected) in enumerate(zip(cases, oracle)):
        assert _record(*case) == expected, f"case {index}"


def test_keywords_past_the_first_32_distinct_are_ignored():
    """Repeats do not count against the limit; the 33rd distinct keyword in
    query order is not searched for."""
    content = "alpha\nbeta\n" + "\n".join(f"filler{i}" for i in range(100))
    padding = " ".join(f"none{i}" for i in range(31))
    service = _service(0, 5)

    assert service._find_relevant_sections(content, f"{padding} none0 alpha")
    assert service._find_relevant_sections(content, f"{padding} gamma beta") == []


@pytest.mark.performance
def test_the_search_is_linear_in_lines_and_keywords_together():
    """No line matches, so every keyword is tested on every line: ``main``
    grew with lines x keywords."""

    def payload(n: int) -> tuple[str, str]:
        content = "\n".join(f"line {i} ok" for i in range(n))
        return content, " ".join(f"zq{i}x" for i in range(n))

    service = _service(20, 5)
    assert_linear_growth(
        lambda p: service._find_relevant_sections(*p),
        payload,
        small=128,
        label="_find_relevant_sections over n lines and n distinct keywords",
    )


if __name__ == "__main__":
    ORACLE.parent.mkdir(exist_ok=True)
    ORACLE.write_text(
        json.dumps([_record(*case) for case in _cases()], separators=(",", ":")) + "\n",
        "utf-8",
    )
