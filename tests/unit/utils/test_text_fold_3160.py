"""``fold_text`` and the span mapping the KB excerpt cuts with (#3160).

The fold is NFC, lowercase, NFC: lowercasing can undo NFC (``J̌`` lowers to
``j`` + U+030C, whose NFC is ``ǰ``). ``folded_span_in`` maps a span of the
folded text back to the stored text in one pass over runs that fold
independently; the per-prefix binary search it replaced is kept here as the
oracle.
"""

from __future__ import annotations

import bisect
import random
import unicodedata

import pytest

from faultmaven.utils import text_fold
from faultmaven.utils.text_fold import fold_text, folded_span_in

pytestmark = pytest.mark.unit

PIECES = [
    *(unicodedata.normalize(f, "résumé 한국어 Å") for f in ("NFC", "NFD")),
    *"İ\u2126\u212a\u212bǰẗΣ\u037e ",
    *("J\u030c", "t\u0308", "ΟΔΟΣ ", "\u1100\u1161\u11a8", "\u11a8", "\u0b47\u0b3e"),
    *("e\u0301\u0302", "\u0301", "う\u3099", "=\u0338", "x" * 70, "Straße ﬁ"),
]


def _texts(count: int, length: int) -> list[str]:
    rng = random.Random(3160)
    return [
        "".join(rng.choice(PIECES) for _ in range(rng.randint(1, length)))
        for _ in range(count)
    ]


def _oracle(text: str, start: int, end: int) -> tuple[int, int]:
    def key(index: int) -> int:
        return len(fold_text(text[:index]))

    indices = range(len(text) + 1)
    return (
        bisect.bisect_left(indices, start, key=key),
        bisect.bisect_right(indices, end, key=key) - 1,
    )


@pytest.mark.parametrize("text", _texts(200, 30))
def test_the_fold_is_nfc_idempotent_and_form_blind(text):
    folded = fold_text(text)

    assert unicodedata.is_normalized("NFC", folded)
    assert fold_text(folded) == folded
    assert fold_text(unicodedata.normalize("NFD", text)) == folded
    assert fold_text(unicodedata.normalize("NFD", text).upper()) == fold_text(
        text.upper()
    )


def test_the_span_mapping_agrees_with_the_prefix_search():
    rng = random.Random(3159)
    for text in _texts(600, 80):
        folded_len = len(fold_text(text))
        for _ in range(4):
            start = rng.randint(0, folded_len)
            end = rng.randint(start, folded_len)
            assert folded_span_in(text, start, end) == _oracle(text, start, end), (
                text,
                start,
                end,
            )


@pytest.mark.parametrize(
    "text",
    [
        unicodedata.normalize("NFD", "é") * 20000 + " résumé",
        # Precomposed letters and kana are no composition's second (#3459).
        unicodedata.normalize("NFD", "my résumé ") + "é" * 40000,
        unicodedata.normalize("NFD", "my résumé ") + "ア" * 40000,
    ],
    ids=["nfd-run-before", "nfc-letters-after", "kana-after"],
)
def test_the_span_mapping_folds_each_character_a_bounded_number_of_times(
    monkeypatch, text
):
    start = fold_text(text).index("résumé")
    folded: list[int] = []

    def counting_fold(chunk: str) -> str:
        folded.append(len(chunk))
        return fold_text(chunk)

    monkeypatch.setattr(text_fold, "fold_text", counting_fold)

    assert folded_span_in(text, start, start + 6) == _oracle(text, start, start + 6)
    assert sum(folded) < 3 * len(text)
