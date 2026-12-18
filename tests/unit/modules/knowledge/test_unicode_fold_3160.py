"""The full-text search and snippet match across NFC and NFD (#3160).

Unicode spells ``é`` as one code point (NFC) or as ``e`` and a combining acute
(NFD). Both lexical paths compared only lowercased text, so an NFC query missed
the same word stored in NFD and the reverse. Both sides now fold through
``fold_text``. Each test fails on ``main`` except the stated controls.
"""

from __future__ import annotations

import string
import unicodedata

import pytest

from faultmaven.modules.knowledge.domain.services import knowledge_service as ks
from faultmaven.utils.text_fold import fold_text
from tests.unit.modules.knowledge.test_lexical_search_contract_1288 import (
    _snippet_service,
)

pytestmark = pytest.mark.unit

R = ks._EXCERPT_RADIUS
NFC = unicodedata.normalize("NFC", "résumé")
NFD = unicodedata.normalize("NFD", "résumé")


@pytest.mark.parametrize(
    "text",
    [
        string.printable * 2,
        "PostgreSQL connection_timeout x509",
        unicodedata.normalize("NFC", "Ångström naïve Straße İstanbul Tiếng Việt"),
        "ПРИВЕТ Ελληνικά 한국어 ゔ",
    ],
)
def test_text_whose_lowercase_is_nfc_folds_as_lower(text):
    # Control: ``main``'s lowercasing, so its results are unchanged, and an NFC
    # ``İ`` body still takes the excerpt's #3154 walk.
    assert unicodedata.is_normalized("NFC", text.lower())
    assert fold_text(text) == text.lower()


@pytest.mark.parametrize(
    "query, content",
    [(NFC, NFD), (NFD, NFC), ("J\u030cOB", "ǰob"), ("ǰob", "J\u030cOB")],
)
def test_a_query_matches_the_other_form_as_it_matches_its_own(query, content):
    tokens = ks._tokenize(query)
    body = f"# Steps\nUpload the {content} file."

    score = ks._score_text_match(tokens, "Upload guide", body)

    assert score == ks._score_text_match(
        tokens, "Upload guide", f"Upload the {query} file."
    )
    assert score > 0


@pytest.mark.parametrize("query, stored", [(NFC, NFD), (f"the {NFC}", f"the {NFD}")])
def test_an_nfd_excerpt_is_cut_around_the_whole_stored_word(query, stored):
    content = "x" * 300 + f" the {NFD} here " + "y" * 300
    position, length = content.index(stored), len(stored)

    excerpt = ks._match_excerpt(ks._tokenize(query), content)

    # Cut in the stored text, around the match, with the final mark kept.
    assert excerpt == f"...{content[position - R : position + length + R].strip()}..."
    assert NFD in excerpt


def test_an_nfd_excerpt_before_an_expansion_keeps_its_offsets():
    # A non-NFC body with an ``İ`` before the match: both differences at once.
    content = "İ" * 40 + "x" * 200 + f" {NFD} " + "y" * 200
    position = content.index(NFD)

    excerpt = ks._match_excerpt([NFC], content)

    assert excerpt == f"...{content[position - R : position + len(NFD) + R].strip()}..."


SNIPPET_DOC = "\n".join(
    ["Intro.", "Preamble.", "More preamble.", f"Le {NFD} du disque.", "Suite.", "Fin."]
)


@pytest.mark.asyncio
async def test_the_snippet_window_matches_an_nfd_word():
    result = await _snippet_service(None, SNIPPET_DOC).get_relevant_snippet(
        "d", NFC, max_lines=3
    )

    assert (result["line_start"], result["line_end"]) == (4, 6)
    assert result["relevance_score"] == 1.0


@pytest.mark.asyncio
async def test_the_snippet_line_test_matches_an_nfd_word():
    # ``sumé`` shares no whole word with the document, so the window scoring
    # finds nothing and the line test anchors the snippet.
    query = unicodedata.normalize("NFC", "sumé")

    result = await _snippet_service(None, SNIPPET_DOC).get_relevant_snippet(
        "d", query, max_lines=3
    )

    assert (result["line_start"], result["line_end"]) == (3, 5)
    assert result["relevance_score"] == 1.0


@pytest.mark.parametrize("query", [NFC, NFD])
def test_a_document_holding_a_long_mark_run_still_matches_both_forms(query):
    # 40 non-starters pass through the fold as typed; the rest is folded. NFD
    # matching NFD is the control a whole-document fallback to lowercase fails.
    content = f"Upload the {NFD} file. Noise x" + "\u0301\u0316" * 20 + " end."

    score = ks._score_text_match(ks._tokenize(query), "Upload guide", content)

    assert score == ks._score_text_match(
        ks._tokenize(query), "Upload guide", f"Upload the {NFC} file."
    )
    assert score > 0
