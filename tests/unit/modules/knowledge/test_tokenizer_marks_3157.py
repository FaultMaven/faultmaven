"""The KB search keeps a word whole when it holds a combining mark (#3157).

Python's ``\\w`` matches no combining mark, so on ``main`` the full-text
search's ``\\w+`` tokenizer cut Hindi, Tamil, NFD and ``İ`` words into
fragments: documents sharing only letters with a query scored as partial
matches, and the excerpt anchored on a fragment. A word now continues through
the Mn and Mc marks after a word character. Every other character separates
words as on ``main``: Me marks, ZWNJ/ZWJ, variation selectors, and the marks of
the unspaced scripts (Line_Break=SA), which ``main`` does not segment either.
Each test fails on ``main`` except the stated controls.
"""

from __future__ import annotations

import re
import string
import sys
import unicodedata

import pytest

from faultmaven.modules.knowledge.domain.services import knowledge_service as ks

pytestmark = pytest.mark.unit

R = ks._EXCERPT_RADIUS


def _main_tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


@pytest.mark.parametrize(
    "text",
    [
        "हिन्दी समस्या",  # Hindi
        "தமிழ்",  # Tamil
        "İstanbul",  # lowers to i + U+0307
        unicodedata.normalize("NFD", "résumé"),
    ],
)
def test_each_word_of_the_issues_table_is_one_token(text):
    assert ks._tokenize(text) == text.lower().split()


@pytest.mark.parametrize(
    "text",
    [
        "می‌خواهم و نمی‍دانم",  # Persian, ZWNJ and ZWJ
        "ดิสก์เต็มบนเซิร์ฟเวอร์",  # Thai, unspaced
        "ດິສກ໌ເຕັມ",  # Lao
        "ថាសពេញ",  # Khmer
        "ဒစ်ပြည့်နေသည်",  # Myanmar
        "Step 1️⃣ ✔️ #️⃣ disk‎full disk​full",  # VS16, keycap, LRM, ZWSP
    ],
)
def test_joiners_selectors_and_unspaced_scripts_tokenize_as_on_main(text):
    # Control: as on ``main``.
    assert ks._tokenize(text) == _main_tokens(text)


def test_ascii_text_tokenizes_as_on_main():
    # Control: ``main``'s own pattern.
    text = string.printable * 3 + " PostgreSQL connection_timeout x509 "

    assert ks._tokenize(text) == _main_tokens(text)


@pytest.mark.parametrize(
    "query, field",
    [
        ("می خواهم", "می‌خواهم"),  # spelling variants of one word
        ("می‌خواهم", "می خواهم"),
    ],
)
def test_persian_spelling_variants_score_as_on_main(query, field):
    # Control: 1.0 on ``main``.
    assert ks._score_field_match(ks._tokenize(query), field) == 1.0


def test_an_unspaced_thai_query_scores_as_on_main():
    # Control: 2/3 on ``main``, from the fragments ``เซ``, ``ร`` and ``ฟเวอร``.
    query = ks._tokenize("เซิร์ฟเวอร์")

    assert ks._score_field_match(query, "ดิสก์เต็มบนเซิร์ฟเวอร์") == 2 / 3


def test_a_keycap_digit_scores_as_on_main():
    # Control: 1.0 on ``main``.
    assert ks._score_field_match(ks._tokenize("1"), "Step 1️⃣") == 1.0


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
    # On ``main``: 2/3, from the fragments ``ह`` and ``द``.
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


# ``disk fulĺ`` in NFD: ``full`` + U+0301, one word that is not ``full``.
_NFD_JOINED = unicodedata.normalize("NFD", " disk fulĺ ")


def test_a_phrase_a_mark_joins_to_a_word_is_no_phrase_to_either():
    content = "x" * 200 + _NFD_JOINED + "y" * 200
    query = ks._tokenize("disk full")

    assert ks._score_field_match(query, content) == 0.5
    assert ks._match_excerpt(query, content) == _cut(content, 201, len("disk"))


def test_the_excerpt_anchors_where_the_scorer_finds_the_phrase():
    content = "x" * 200 + _NFD_JOINED + "y" * 200 + " disk, full " + "z" * 200
    position = content.index("disk, full")
    query = ks._tokenize("disk full")

    assert ks._score_field_match(query, content) == 1.0
    assert ks._match_excerpt(query, content) == _cut(content, position, 10)


def test_a_match_holding_u0307_after_expansions_is_cut_exactly():
    # The match is 16 characters in ``content.lower()`` and 15 in ``content``.
    content = "İ" * 40 + "x" * 200 + " İstanbul region " + "y" * 200

    excerpt = ks._match_excerpt(["i̇stanbul", "region"], content)

    assert excerpt == _cut(content, 241, len("İstanbul region"))


def test_a_match_ending_at_the_end_of_the_content_is_cut_exactly():
    content = "İ" * 40 + "x" * 200 + " İstanbul"

    excerpt = ks._match_excerpt(ks._tokenize("İstanbul"), content)

    assert excerpt == _cut(content, 241, len("İstanbul"))


def test_the_word_marks_are_every_mn_and_mc_mark_outside_the_named_blocks():
    marks = "".join(
        char
        for char in map(chr, range(sys.maxunicode + 1))
        if unicodedata.category(char) in ("Mn", "Mc")
        and not any(low <= ord(char) <= high for low, high in ks._NOT_WORD_MARK_BLOCKS)
    )

    assert ks._WORD_MARKS == marks
