"""``deep_analysis``'s section search is linear under its keyword limit (#3116 B5a).

``LocalTier2Service._find_relevant_sections`` runs on the event loop over a
stored upload, with the model's query as its keywords. ``main`` tested every
keyword on every line and the query had no bound, so the cost was
lines x keywords: 2k lines and 2k keywords took 0.36 s, 16k and 16k 20.5 s.
Its keywords are now the distinct ones in query order while they number at
most ``DEEP_ANALYSIS_MAX_KEYWORDS`` and hold at most
``DEEP_ANALYSIS_MAX_KEYWORD_CHARS`` characters, since each line's test grows
with their length too; each section's text is joined once.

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
    "İstanbul", "istanbul", "İP", "ünïcode",
]  # fmt: skip


def _keywords(query: str) -> list[str]:
    """The query's distinct words as the search lowercases them."""
    return list(dict.fromkeys(kw.lower() for kw in query.split() if len(kw) > 2))


def _service(context_lines: int, max_excerpts: int) -> LocalTier2Service:
    return LocalTier2Service(
        llm_client=AsyncMock(),
        storage_service=AsyncMock(),
        context_lines=context_lines,
        max_excerpts=max_excerpts,
    )


def _line(rng: random.Random) -> str:
    """A line of 0 to 30 words, so windows differ in character length, now
    and then one of up to 3,000 words."""
    words = 3000 if rng.random() < 0.002 else rng.choice([0, 1, 3, 8, 30])
    return " ".join(rng.choice(_VOCAB) for _ in range(rng.randint(words // 2, words)))


@cache
def _cases() -> list[tuple[str, str, int, int]]:
    """``(content, query, context_lines, max_excerpts)``: every query names at
    most 32 distinct keywords of at most 128 characters in all, some with
    repeats; CRLF line ends, ``İ`` (two characters lowercased) and long lines
    among them."""
    rng = random.Random(3116)
    cases = [
        ("", "error", 20, 5),
        ("error", "error", 20, 5),
        ("a\nb\nerror\n", "ERROR timeout", 20, 5),
        ("x\n" * 50 + "error\n" + "x\n" * 50, "error", 20, 5),
        ("error\n" + "x\n" * 41 + "error\n", "error", 20, 5),
        ("error\n" + "x\n" * 40 + "error\n", "error", 20, 5),
        ("error\n" * 300, "error " * 40, 20, 5),
        ("ok\r\n" * 30 + "error here\r\n" + "ok\r\n" * 30, "error", 20, 5),
        ("İSTANBUL node down\nok\n" * 3, "istanbul", 1, 5),
        ("İSTANBUL node down\nok\n" * 3, "İstanbul", 1, 5),
        ("a" * 20_000 + "\n" + "error " * 3_000 + "\nb\n" * 5, "error", 2, 5),
    ]
    for _ in range(600):
        newline = "\r\n" if rng.random() < 0.2 else "\n"
        content = newline.join(_line(rng) for _ in range(rng.randint(0, 400)))
        if rng.random() < 0.3:
            content += newline
        distinct = rng.sample(_VOCAB, rng.randint(1, min(32, len(_VOCAB))))
        while sum(map(len, _keywords(" ".join(distinct)))) > 128:
            distinct.pop()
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


def test_every_query_in_the_corpus_is_within_both_keyword_limits():
    assert local_service.DEEP_ANALYSIS_MAX_KEYWORDS == 32
    assert local_service.DEEP_ANALYSIS_MAX_KEYWORD_CHARS == 128
    for _content, query, _c, _m in _cases():
        keywords = _keywords(query)
        assert len(keywords) <= 32
        assert sum(map(len, keywords)) <= 128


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
    padding = " ".join(f"n{i:02d}" for i in range(31))
    service = _service(0, 5)

    assert service._find_relevant_sections(content, f"{padding} n00 alpha")
    assert service._find_relevant_sections(content, f"{padding} gam beta") == []


def test_keywords_past_128_characters_are_ignored():
    """Words are taken while their characters total at most 128: the first
    that would pass it, and every word after it, is not searched for."""
    content = "alpha\nbeta\n" + "\n".join(f"filler{i}" for i in range(100))
    service = _service(0, 5)

    assert service._find_relevant_sections(content, f"{'q' * 60} {'r' * 63} alpha")
    assert (
        service._find_relevant_sections(content, f"{'q' * 60} {'r' * 64} alpha") == []
    )
    assert service._find_relevant_sections(content, f"{'q' * 129} alpha") == []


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


@pytest.mark.performance
def test_the_search_is_linear_in_lines_and_keyword_length_together():
    """Keywords that grow with n, each a near miss on every 2,400-character
    line (under 2,500, where the substring search costs line x keyword):
    ``main`` and the count limit alone grew with lines x length. The first
    keyword, 121 characters, is the only one within 128, so the search costs
    the same per line at every size. The window stops at 512, below the
    lines' length."""

    def payload(n: int) -> tuple[str, str]:
        keyword = "a" * (n - 2) + "ba"
        growing = " ".join(keyword + "a" * i for i in range(31))
        return "\n".join(["a" * 2400] * n), "a" * 119 + "ba " + growing

    service = _service(20, 5)
    assert_linear_growth(
        lambda p: service._find_relevant_sections(*p),
        payload,
        small=8,
        max_escalations=0,
        undecided_repeats=2,
        label="_find_relevant_sections over n lines and keywords of length n",
    )


if __name__ == "__main__":
    ORACLE.parent.mkdir(exist_ok=True)
    ORACLE.write_text(
        json.dumps([_record(*case) for case in _cases()], separators=(",", ":")) + "\n",
        "utf-8",
    )
