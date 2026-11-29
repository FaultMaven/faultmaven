"""The KB search keeps a word whole when it holds a combining mark or a joiner (#3157).

Python's ``\\w`` matches no combining mark (Mn, Mc, Me) and neither ZWNJ nor
ZWJ, so on ``main`` the full-text search's ``\\w+`` tokenizer cut Hindi, Tamil,
Thai, Persian, NFD and ``İ`` words into fragments: documents sharing only
letters with a query scored as partial matches, and the excerpt anchored on a
fragment. A word now continues through those characters; every other character
still separates words. Each test fails on ``main`` except the stated controls.
"""

from __future__ import annotations

import sys
import unicodedata

import pytest

from faultmaven.modules.knowledge.domain.services import knowledge_service as ks

pytestmark = pytest.mark.unit

R = ks._EXCERPT_RADIUS


@pytest.mark.parametrize(
    "text",
    [
        "हिन्दी समस्या",  # Hindi
        "தமிழ்",  # Tamil
        "สวัสดี ที่",  # Thai
        "İstanbul",  # lowers to i + U+0307
        unicodedata.normalize("NFD", "résumé"),
        "می‌خواهم",  # Persian, with ZWNJ
    ],
)
def test_each_word_of_the_issues_table_is_one_token(text):
    assert ks._tokenize(text) == text.lower().split()


@pytest.mark.parametrize(
    "text, tokens",
    [
        ("disk​full", ["disk", "full"]),  # ZWSP still separates
        ("disk‎", ["disk"]),  # LRM is not part of the word
    ],
)
def test_other_format_characters_still_separate_words(text, tokens):
    # Control: as on ``main``.
    assert ks._tokenize(text) == tokens


def test_the_issues_istanbul_excerpt_is_cut_around_the_match():
    content = (
        "Disk I/O saturation on the primary. "
        + "x" * 300
        + " The İstanbul region had an outage."
    )
    position = content.index("İstanbul")

    excerpt = ks._match_excerpt(ks._tokenize("İstanbul"), content)

    assert excerpt == f"...{content[position - R :].strip()}"


def test_a_hindi_phrase_scores_as_a_phrase():
    # Control: ``main``'s fragments of the phrase are consecutive too.
    query = ks._tokenize("हिन्दी समस्या")

    assert ks._score_field_match(query, "यह हिन्दी समस्या है") == 1.0


def test_a_hindi_document_sharing_only_letters_scores_zero():
    # On ``main``: 0.67, from the fragments ``ह`` and ``द``.
    query = ks._tokenize("हिन्दी")

    assert ks._score_field_match(query, "हम नदी देखते हैं") == 0.0


def test_the_token_position_is_that_of_a_whole_word():
    assert ks._token_position("x हिन्दीक हिन्दी", "हिन्दी") == 10
    assert ks._token_position("हिन्दीक", "हिन्दी") == -1


def test_a_word_after_a_byte_order_mark_is_found():
    # Control: a BOM is a format character that separates, as on ``main``.
    assert ks._token_position("﻿disk full", "disk") == 1


def _cut(content: str, position: int, length: int) -> str:
    """The excerpt around ``content[position : position + length]``."""
    start = position - R
    end = min(len(content), position + length + R)
    suffix = "..." if end < len(content) else ""
    return f"...{content[start:end].strip()}{suffix}"


def test_a_match_holding_u0307_after_expansions_is_cut_exactly():
    # The match is 16 characters in ``content.lower()`` and 15 in ``content``.
    content = "İ" * 40 + "x" * 200 + " İstanbul region " + "y" * 200

    excerpt = ks._match_excerpt(["i̇stanbul", "region"], content)

    assert excerpt == _cut(content, 241, len("İstanbul region"))


def test_a_match_ending_at_the_end_of_the_content_is_cut_exactly():
    content = "İ" * 40 + "x" * 200 + " İstanbul"

    excerpt = ks._match_excerpt(ks._tokenize("İstanbul"), content)

    assert excerpt == _cut(content, 241, len("İstanbul"))


def test_the_mark_constant_is_every_combining_mark_on_this_interpreter():
    marks = "".join(
        char
        for char in map(chr, range(sys.maxunicode + 1))
        if unicodedata.category(char).startswith("M")
    )

    assert ks._COMBINING_MARKS == marks
