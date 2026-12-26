"""The KB search excerpt finds a phrase by words (#3161).

The excerpt anchors on the first place the query's words stand as consecutive
words, whatever joins them: the scorer's phrase wherever the document has it,
else the first place where only the last word continues (``timeouts``).
"""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services import knowledge_service as ks

pytestmark = pytest.mark.unit

R = ks._EXCERPT_RADIUS
QUERY = ["disk", "full"]
LEAD, TAIL = "x" * 300 + " ", " " + "y" * 300


def _cut(content: str, position: int, length: int = len("disk full")) -> str:
    """The excerpt around ``content[position : position + length]``."""
    end = position + length + R
    suffix = "..." if end < len(content) else ""
    return f"...{content[position - R : end].strip()}{suffix}"


def test_the_issues_row_is_cut_around_the_phrase():
    content = (
        "Notes: the xdisk fullness probe ran first. "
        + "y" * 300
        + " Then the disk full alert fired on the primary."
    )

    excerpt = ks._match_excerpt(QUERY, content)

    assert excerpt == _cut(content, content.index("disk full alert"))


@pytest.mark.parametrize("joined", ["Disk, full", "disk\nfull", "disk\n\n- **full**"])
def test_a_phrase_joined_by_other_characters_is_the_anchor(joined):
    # ``disk`` alone stands first, where a search by characters would fall back.
    content = "The disk is new. " + LEAD + joined + TAIL
    assert ks._contains_phrase(ks._tokenize(content), QUERY)

    assert ks._match_excerpt(QUERY, content) == _cut(content, content.index(joined))


def test_words_far_apart_keep_the_excerpts_limit():
    content = "The disk is new. " + LEAD + "DISK" + "-" * 5000 + "FULL" + TAIL

    excerpt = ks._match_excerpt(QUERY, content)

    assert excerpt == _cut(content, content.index("DISK"))
    assert len(excerpt) <= 2 * R + len("disk full") + len("......")


def test_a_phrase_whose_last_word_continues_is_the_anchor():
    phrase = "Connection timeouts surface in application logs"
    content = "Check the connection first. " + LEAD + phrase + TAIL
    content += " More connection timeouts" + TAIL  # not the first place

    excerpt = ks._match_excerpt(["connection", "timeout"], content)

    assert excerpt == _cut(content, content.index(phrase), len("connection timeout"))


def test_the_scorers_phrase_wins_over_an_earlier_continued_one():
    content = "The disk fullness probe. " + LEAD + "disk, full" + TAIL

    excerpt = ks._match_excerpt(QUERY, content)

    assert excerpt == _cut(content, content.index("disk, full"))


def test_a_phrase_only_inside_longer_words_is_no_anchor():
    inside = LEAD + "xdisk fullness" + TAIL

    # The first query token that is a word, else the head.
    content = inside + " full " + TAIL
    position = content.index(" full ") + 1
    assert ks._match_excerpt(QUERY, content) == _cut(content, position, len("full"))
    assert ks._match_excerpt(QUERY, inside) == f"{inside[: 2 * R]}..."


def test_the_offset_is_mapped_past_a_dotted_capital_i():
    content = "disk " + "İ" * 40 + LEAD + "disk, full" + TAIL

    excerpt = ks._match_excerpt(QUERY, content)

    assert excerpt == _cut(content, content.index("disk, full"))


def test_the_offset_is_mapped_in_a_body_not_in_nfc():
    stored = "e\u0301chec, disque"
    content = "e\u0301chec " + LEAD + stored + TAIL

    excerpt = ks._match_excerpt(ks._tokenize("échec disque"), content)

    # The stored ``é`` is one character longer than the folded one.
    assert excerpt == _cut(content, content.index(stored), len("échec disque") + 1)
