"""``fold_text`` and the span mapping the KB excerpt cuts with (#3160).

The fold is NFC, lowercase, NFC: lowercasing can undo NFC (``J̌`` lowers to
``j`` + U+030C, whose NFC is ``ǰ``). ``folded_span_in`` maps a span of the
folded text back to the stored text in one pass over runs that fold
independently; the per-prefix binary search it replaced is kept here as the
oracle. ``normalize`` sorts a run of non-starters in quadratic time, so the fold
hands it no run of more than 30 and passes a longer one through unsorted, its
characters whose decomposition starts with a non-starter spelled out.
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
EXACT = re.escape("".join(NON_STARTERS))  # the exact class, as the fold spells it
RUN = re.compile("[" + EXACT + "]+")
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
ASTRAL_OUT_OF_ORDER = "\U0001e944\U0001e8d0"  # classes 230 then 220, astral
# Math letters and emoji lie outside the cover's ranges; Tangut, Adlam letters
# and musical symbols lie inside them.
NEIGHBOURS = ["\U0001d431", "\U0001f7e9", "\U00017000", "\U0001e922", "\U0001d100"]
MARK_RUNS = [
    (marks * 40)[:count]
    for marks in (ASTRAL_OUT_OF_ORDER, OUT_OF_ORDER + ASTRAL_OUT_OF_ORDER)
    for count in range(26, 41)
]
ADJACENT_RUNS = [
    text
    for marks in MARK_RUNS
    for neighbour in NEIGHBOURS
    for width in (1, 8)
    for text in (neighbour * width + marks, "x" + marks + neighbour * width)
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


def test_a_run_past_the_bound_passes_through_spelled_out():
    # U+0340 decomposes to U+0300 alone.
    assert fold_text("x" + "\u0340" * 31) == "x" + "\u0300" * 31


def test_the_cover_holds_no_math_letter_or_emoji():
    # Every code point of the Mathematical Alphanumeric Symbols and of
    # U+1F000-U+1FAFF (mahjong tiles to the emoji), each 40 times over.
    text = "".join(
        chr(code) * 40 for code in [*range(0x1D400, 0x1D800), *range(0x1F000, 0x1FB00)]
    )
    covers = [
        pattern
        for pattern in text_fold._runs()
        if isinstance(pattern, re.Pattern) and EXACT not in pattern.pattern
    ]

    assert len(covers) == 4
    for pattern in covers:
        assert pattern.search("x" + "\U0001d165\U0001e944" * 20)
        assert pattern.search(text) is None, pattern.pattern[-40:]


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
        *("x" + marks for marks in MARK_RUNS),
        *ADJACENT_RUNS,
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
    [
        t
        for t in [
            *_texts(200, 30),
            *NEAR_THE_BOUND,
            "x\U00017000" + OUT_OF_ORDER * 15,
            "x" + OUT_OF_ORDER * 15 + "\U0001e922",
        ]
        if _longest_run(t) <= 30
    ],
)
def test_text_whose_nfd_keeps_within_the_bound_folds_as_before(text):
    lowered = unicodedata.normalize("NFC", text).lower()
    assert fold_text(text) == unicodedata.normalize("NFC", lowered)


# The cost matrix's word lists (the PR body's generator).
FRENCH = (
    "Le système a redémarré après l'échec de la tâche planifiée ; vérifiez le"
    " journal d'événements où l'erreur a été signalée à l'équipe côté serveur,"
    " puis relancez le nœud défaillant dès que la requête sera terminée"
)
ARABIC = (
    "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ الْحَمْدُ لِلَّهِ رَبِّ الْعَالَمِينَ مَالِكِ"
    " يَوْمِ الدِّينِ إِيَّاكَ نَعْبُدُ وَإِيَّاكَ نَسْتَعِينُ اهْدِنَا الصِّرَاطَ"
    " الْمُسْتَقِيمَ صِرَاطَ الَّذِينَ أَنْعَمْتَ عَلَيْهِمْ"
)
HEBREW = (
    "בְּרֵאשִׁית בָּרָא אֱלֹהִים אֵת הַשָּׁמַיִם וְאֵת הָאָרֶץ וְהָאָרֶץ הָיְתָה תֹהוּ"
    " וָבֹהוּ וְחֹשֶׁךְ עַל־פְּנֵי תְהוֹם וְרוּחַ אֱלֹהִים מְרַחֶפֶת עַל־פְּנֵי הַמָּיִם"
)
VIETNAMESE = (
    "Tiếng Việt là ngôn ngữ của người Việt và là ngôn ngữ chính thức tại Việt"
    " Nam trong hệ thống tài liệu kỹ thuật được lưu trữ để tra cứu những sự cố"
    " đã xảy ra"
)
SIZE = 20_000


def _words(words: list[str], seed: int, size: int = SIZE) -> str:
    rng, out, length = random.Random(seed), [], 0
    while length < size:
        out.append(rng.choice(words))
        length += len(out[-1]) + 1
    return " ".join(out)


def _middle(text: str, piece: str) -> str:
    return text[: len(text) // 2] + " " + piece + " " + text[len(text) // 2 :]


def _adlam_word(rng: random.Random) -> str:
    # Letters U+1E922-U+1E943, a quarter of them followed by a mark.
    return "".join(
        chr(rng.randrange(0x1E922, 0x1E944))
        + (chr(rng.randrange(0x1E944, 0x1E94B)) if rng.random() < 0.25 else "")
        for _ in range(rng.randrange(2, 9))
    )


def _counted_rows(seed: int) -> dict[str, str]:
    cjk, sprinkle, adlam = (random.Random(seed + k) for k in range(3))
    french = unicodedata.normalize("NFC", _words(FRENCH.split(), seed))
    math = ["\U0001d431", "\U0001d453(\U0001d465)", "\U0001d538", "\U0001d7d9"]
    words = french.split(" ")
    return {
        "emoji bar": _middle(french, "\U0001f7e9" * 90),
        "CJK Ext-B": "。".join(
            "".join(
                chr(cjk.randrange(0x20000, 0x2A6DF))
                for _ in range(cjk.randrange(8, 30))
            )
            for _ in range(SIZE // 20)
        ),
        "math run": _middle(french, "\U0001d431\U0001d432\U0001d433\U0001d41a" * 10),
        "math every 25 words": " ".join(
            word + (" " + sprinkle.choice(math) if k % 25 == 24 else "")
            for k, word in enumerate(words)
        ),
        "Arabic NFC": unicodedata.normalize("NFC", _words(ARABIC.split(), seed)),
        "Hebrew NFC": unicodedata.normalize("NFC", _words(HEBREW.split(), seed)),
        "Vietnamese NFD": unicodedata.normalize(
            "NFD", _words(VIETNAMESE.split(), seed)
        ),
        "Tangut run": _middle(french, "".join(map(chr, range(0x17000, 0x17028)))),
        "Adlam words": " ".join(_adlam_word(adlam) for _ in range(SIZE // 6)),
    }


class _Counted:
    """A compiled pattern whose search, finditer and split calls are noted."""

    def __init__(self, pattern: re.Pattern[str], calls: list) -> None:
        self.pattern, self.calls = pattern, calls
        self.cover = EXACT not in pattern.pattern

    def _note(self, text: str, pos: int = 0, endpos: int | None = None) -> None:
        end = len(text) if endpos is None else min(endpos, len(text))
        bounded = pos > 0 or endpos is not None
        self.calls.append((self.cover, end - pos, bounded))

    def search(self, text, *bounds):
        self._note(text, *bounds)
        return self.pattern.search(text, *bounds)

    def finditer(self, text, *bounds):
        self._note(text, *bounds)
        return self.pattern.finditer(text, *bounds)

    def split(self, text, *args):
        self._note(text)
        return self.pattern.split(text, *args)


def _count(monkeypatch, text: str) -> tuple[int, int, int]:
    """The pattern calls folding ``text`` makes, the calls among them that
    search the whole text, and the characters the covering class's windows
    span."""
    calls: list = []
    runs = tuple(
        _Counted(x, calls) if isinstance(x, re.Pattern) else x
        for x in text_fold._runs()
    )
    with monkeypatch.context() as patched:
        patched.setattr(text_fold, "_runs", lambda: runs)
        fold_text(text)
    whole = sum(span >= len(text) for _, span, _ in calls)
    windows = sum(span for cover, span, bounded in calls if cover and bounded)
    return len(calls), whole, windows


# The most pattern calls each row takes over seeds 0-999, the call-count bound.
# Seed 0, the test's: 1 on each ordinary row, 18 (Arabic), 11 (Hebrew), 16
# (Vietnamese NFD), 4 (Tangut run) and 323 (Adlam words).
MOST_CALLS = {
    "emoji bar": 1,
    "CJK Ext-B": 1,
    "math run": 1,
    "math every 25 words": 1,
    "Arabic NFC": 37,
    "Hebrew NFC": 19,
    "Vietnamese NFD": 26,
    "Tangut run": 4,
    "Adlam words": 349,
}
DENSE = {"Arabic NFC", "Hebrew NFC", "Vietnamese NFD"}
CLASS_D = {"Tangut run", "Adlam words"}


@pytest.mark.parametrize("row", list(MOST_CALLS))
def test_the_run_search_never_searches_the_whole_text(monkeypatch, row):
    """Counted, not timed: the calls on the patterns ``_runs()`` returns.

    A call searches the whole text when what it searches, ``endpos - pos`` or
    else the string, is as long as the text: a ``[::k]`` sample never is. The
    window characters are what the covering class's bounded calls span. No row
    searches the whole text. Ordinary text with astral characters makes one
    call and searches no window; dense-mark text within the bound searches
    windows of at most a tenth of it. Class D (#3160's letters inside the
    cover's ranges) is not bounded to no window: at seed 0 the Tangut run
    searches 44 characters, the Adlam words 19,147 of 24,427.

    On ``d395aadd3``'s search (PR #3459) this fails on Arabic, the emoji bar,
    Ext-B, the math run and both class D rows, which there take a whole-text
    split; Hebrew, Vietnamese NFD and the math letters every 25 words take none
    there.
    """
    text = _counted_rows(0)[row]

    calls, whole, windows = _count(monkeypatch, text)

    assert whole == 0
    assert calls <= MOST_CALLS[row]
    if row in DENSE:
        assert windows <= len(text) // 10
    elif row not in CLASS_D:
        assert windows == 0
