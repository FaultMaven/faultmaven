"""The KB search excerpt is cut around the match in the content (#3154).

``_match_excerpt`` finds the match in ``content.lower()``, where ``İ`` (U+0130)
lowers to two characters (``i`` + U+0307), and on ``main`` sliced ``content``
with that offset: every ``İ`` before the match moved the excerpt one character
past it, and enough of them gave ``'...'``. The offset is now mapped back into
``content`` from ``content``'s own characters. Each test but the last fails on
``main``.
"""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services import knowledge_service as ks
from tests.unit.modules.knowledge.test_fulltext_search_linear_3116 import (
    _main_match_excerpt,
)

pytestmark = pytest.mark.unit

R = ks._EXCERPT_RADIUS


def _cut(content: str, position: int, length: int) -> str:
    """The excerpt around ``content[position : position + length]``, with both
    ellipses: every case below has more than the radius on either side."""
    assert R < position and position + length + R < len(content)
    return f"...{content[position - R : position + length + R].strip()}..."


def test_the_issues_row_holds_the_match():
    excerpt = ks._match_excerpt(["disk"], "İ" * 300 + " disk full")

    assert "disk full" in excerpt


@pytest.mark.parametrize("tokens", [["disk"], ["disk", "full"]])
def test_a_shifted_match_is_cut_at_its_own_offset(tokens):
    content = "İ" * 40 + "x" * 200 + " disk full " + "y" * 200
    position = 40 + 200 + 1

    excerpt = ks._match_excerpt(tokens, content)

    assert excerpt == _cut(content, position, len(" ".join(tokens)))


def test_a_literal_dotted_i_before_the_match_is_not_an_expansion():
    # ``i`` + U+0307 written out lowers to itself: only the ``İ`` lengthen.
    content = "i̇" * 30 + "İ" * 30 + "x" * 200 + " disk " + "y" * 200
    position = 60 + 30 + 200 + 1

    excerpt = ks._match_excerpt(["disk"], content)

    assert excerpt == _cut(content, position, len("disk"))


def test_a_match_ending_on_an_expansion_is_cut_at_its_own_offset():
    # The phrase ``x i̇`` ends on ``İ``'s two-character lowercase ``i`` + U+0307,
    # one character of ``content`` (#3157: the mark joins its word).
    content = "İ" * 50 + "a" * 200 + " x İ " + "z" * 200
    position = 50 + 200 + 1

    excerpt = ks._match_excerpt(ks._tokenize("x İ"), content)

    assert content[position : position + 3] == "x İ"
    assert excerpt == _cut(content, position, len("x İ"))


def test_an_expansion_after_the_match_leaves_mains_excerpt():
    content = "x" * 200 + " disk " + "y" * 200 + "İ" * 50

    excerpt = ks._match_excerpt(["disk"], content)

    assert excerpt == _main_match_excerpt(["disk"], content)
    assert excerpt == _cut(content, 201, len("disk"))
