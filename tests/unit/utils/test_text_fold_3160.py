"""``fold_text`` and the span mapping the KB excerpt cuts with (#3160).

The fold is NFC, lowercase, NFC: lowercasing can undo NFC (``J̌`` lowers to
``j`` + U+030C, whose NFC is ``ǰ``). ``folded_span_in`` maps a span of the
folded text back to the stored text in one pass over runs that fold
independently; the per-prefix binary search it replaced is kept here as the
oracle. ``normalize`` sorts a run of non-starters in quadratic time, so the fold
hands it no run of more than 30 and passes a longer one through as it is.
"""

from __future__ import annotations

import bisect
import random
import re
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


NON_STARTERS = [chr(c) for c in range(0x110000) if unicodedata.combining(chr(c))]
# Characters whose decomposition starts with a non-starter (U+0F73, a starter,
# decomposes to two), counted as their decomposition.
SPELLED = {
    c: unicodedata.normalize("NFD", chr(c))
    for c in range(0x110000)
    if unicodedata.combining(unicodedata.normalize("NFD", chr(c))[0])
}
RUN = re.compile("[" + re.escape("".join(NON_STARTERS)) + "]+")
OUT_OF_ORDER = "\u0301\u0316"  # classes 230 then 220: NFC swaps them
LONG_RUNS = [
    "x" * edge + base + marks * count + " y"
    for edge in (0, 30, 62, 63, 64)
    for base in ("e", "İ", "\ufb2c")
    for marks, count in [("\u0301\u0316", 16), ("\u0316", 31), ("\u0316", 32)]
    + [("\u0301\u0316", 32), ("\u0316\u0301", 47), ("\u0344", 16), ("\u0f73", 16)]
]


def _longest_run(text: str) -> int:
    return max(map(len, RUN.findall(unicodedata.normalize("NFD", text))), default=0)


NEAR_THE_BOUND = [
    base + marks
    for base in ("x", "İ", "\ufb2c", "ǘ")
    for marks in (OUT_OF_ORDER * 13, OUT_OF_ORDER * 14, "\u0301" * 29, "\u0316" * 30)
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
        # Precomposed letters and katakana are no composition's second (#3160).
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


def test_no_non_starter_lies_past_plane_2():
    # The fold's tables scan planes 0-2.
    assert max(map(ord, NON_STARTERS)) < 0x30000


def test_thirty_non_starters_are_normalized_and_thirty_one_pass_through():
    thirty, thirty_one = "x" + OUT_OF_ORDER * 15, "x" + OUT_OF_ORDER * 15 + "\u0301"

    assert fold_text(thirty) == unicodedata.normalize("NFC", thirty) != thirty
    assert fold_text(thirty_one) == thirty_one


def test_normalize_is_handed_no_run_of_more_than_thirty(monkeypatch):
    normalize, longest = unicodedata.normalize, [0]
    fold_text("é")  # the tables, built before the spy

    def spy(form: str, text: str) -> str:
        runs = RUN.findall(text.translate(SPELLED))
        longest[0] = max([longest[0], *map(len, runs)])
        return normalize(form, text)

    monkeypatch.setattr(unicodedata, "normalize", spy)
    for text in [
        *_texts(200, 30),
        *LONG_RUNS,
        *NEAR_THE_BOUND,
        "a" + OUT_OF_ORDER * 32000,
    ]:
        fold_text(text)

    assert longest[0] <= 30


@pytest.mark.parametrize("text", LONG_RUNS)
def test_a_long_run_keeps_the_mapping_exact_and_additive(text):
    prefixes = [len(fold_text(text[:i])) for i in range(len(text) + 1)]
    runs = text_fold._blocks().finditer(text)

    assert prefixes == sorted(prefixes)
    assert prefixes[-1] == sum(len(fold_text(run.group())) for run in runs)
    for start in range(0, prefixes[-1] + 1, 5):
        for end in range(start, prefixes[-1] + 1, 7):
            expected = (
                bisect.bisect_left(prefixes, start),
                bisect.bisect_right(prefixes, end) - 1,
            )
            assert folded_span_in(text, start, end) == expected


@pytest.mark.parametrize(
    "text", ["aΣ" + "\u0316" * 31 + "a", "İ" + "\u0301" * 31, "İ" + "\u0301" * 30]
)
def test_text_whose_lowercase_is_nfc_folds_as_lower_past_the_bound(text):
    assert unicodedata.is_normalized("NFC", text.lower())
    assert fold_text(text) == text.lower()


@pytest.mark.parametrize(
    "text",
    [t for t in [*_texts(200, 30), *NEAR_THE_BOUND] if _longest_run(t) <= 30],
)
def test_text_whose_nfd_keeps_within_the_bound_folds_as_before(text):
    lowered = unicodedata.normalize("NFC", text).lower()
    assert fold_text(text) == unicodedata.normalize("NFC", lowered)
