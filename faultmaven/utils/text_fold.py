"""The ONE fold the knowledge base's lexical comparisons apply to both sides.

Unicode spells ``é`` two canonically equivalent ways: one code point (NFC) or
``e`` and a combining acute (NFD). Lowercasing alone leaves them unequal, so an
NFC query missed the same word stored in NFD (#3160). The fold is NFC, then
lowercase, then NFC again, because lowercasing can undo NFC (``J̌`` lowers to
``j`` + U+030C, whose NFC is ``ǰ``). Its output is NFC, and canonically
equivalent texts fold equal up to case. Text whose lowercase is already NFC,
ASCII included, folds exactly as ``str.lower`` does. Compatibility forms (NFKC:
``ﬁ``, full-width letters) and locale-specific casing are not folded.

NFC sorts a run of non-starters (nonzero combining class) in quadratic time, so
a run of more than 30, the Stream-Safe Text Format's limit, passes through
unsorted, each character whose decomposition starts with a non-starter spelled
out (U+0344, U+0F73): there alone the output is not NFC, and the fold is not
NFC/NFD-blind.
"""

import bisect
import functools
import re
import unicodedata
from typing import Tuple


def fold_text(text: str) -> str:
    """``text`` lowercased and in NFC, but for its runs of more than 30
    non-starters: ``text.lower()`` for ASCII text."""
    if text.isascii():
        return text.lower()
    spelled, grows, gate = _runs()[:3]
    if any(char in text for char in grows):
        text = text.translate(spelled)
    if gate.search(text[::9]) and _long_runs(text, 27):
        text = text.translate(spelled)
        return _nfc(_nfc(text).lower())
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).lower())


@functools.cache
def _runs() -> tuple:
    """The characters whose decomposition starts with a non-starter, to spell
    out, and those of them that decompose to more than one (U+0F73 to two);
    the gate every run of 27 or more non-starters leaves in ``text[::9]`` (a
    shorter run stays within 30 through the fold); the row such a run leaves
    in ``text[::5]``; and two classes of non-starter. The exact one sre tests
    member by member. The other covers it in constant time: the BMP
    non-starters and two ranges over the astral ones, split so that the
    Mathematical Alphanumeric Symbols (U+1D400-U+1D7FF), letters, lie outside
    it. Letters inside the two ranges (Tangut, Adlam, cuneiform, ...) read as
    candidates, which only costs time (#3160's class D)."""
    marks, spelled = "", {}
    for char in map(chr, range(0x30000)):
        decomposed = unicodedata.normalize("NFD", char)
        marks += char if unicodedata.combining(char) else ""
        if decomposed != char and unicodedata.combining(decomposed[0]):
            spelled[ord(char)] = decomposed
    astral = [m for m in marks if m > "\uffff"]
    gap = max(
        range(1, len(astral)),
        key=lambda k: (
            ord(astral[k]) - ord(astral[k - 1]) if astral[k] > "\U0001d400" else 0
        ),
    )
    cover = re.escape("".join(m for m in marks if m <= "\uffff"))
    cover = rf"[{cover}{astral[0]}-{astral[gap - 1]}{astral[gap]}-{astral[-1]}]"
    exact = f"[{re.escape(marks)}]"
    return (
        spelled,
        "".join(chr(k) for k, v in spelled.items() if len(v) > 1),
        re.compile(cover + "{3}"),
        re.compile(cover + "{5,}"),
        *(
            re.compile(rf"(?<!{c}){c}{{{n},}}")
            for n in (27, 31)
            for c in (cover, exact)
        ),
    )


def _long_runs(text: str, least: int) -> list:
    """The spans of ``text``'s runs of ``least`` (27 or 31) or more non-starters.
    Such a run leaves ``least // 5`` sampled characters in a row, and only the
    text around such a row is searched: first by the covering class, then,
    inside what that isolates, by the exact one."""
    rows, *runs = _runs()[3:]
    wide, run = runs[:2] if least == 27 else runs[2:]
    return [
        found.span()
        for row in rows.finditer(text[::5])
        if row.end() - row.start() >= least // 5
        for candidate in wide.finditer(
            text, max(0, 5 * (row.start() - 1) + 1), 5 * row.end()
        )
        for found in run.finditer(text, *candidate.span())
    ]


def _nfc(text: str) -> str:
    """NFC of ``text`` but for its runs of more than 30 non-starters."""
    out, at = [], 0
    for start, end in _long_runs(text, 31):
        out += unicodedata.normalize("NFC", text[at:start]), text[start:end]
        at = end
    return "".join(out) + unicodedata.normalize("NFC", text[at:])


@functools.cache
def _blocks() -> "re.Pattern[str]":
    """Runs of at least 64 characters but the last, each ending before a
    character the fold never joins to what precedes it, so the fold's length is
    the sum of its runs'. A character joins when its decomposition, or that of
    its folded lowercase, starts with a mark of nonzero combining class or a
    canonical (untagged) composition second: the Hangul vowel and final jamo,
    some Indic vowel signs."""
    seconds = {chr(c) for c in [*range(0x1161, 0x1176), *range(0x11A8, 0x11C3)]}
    for char in map(chr, range(0x30000)):
        pair = re.fullmatch(r"(\w+) (\w+)", unicodedata.decomposition(char))
        if pair and unicodedata.normalize("NFC", char) == char:
            if not unicodedata.combining(second := chr(int(pair[2], 16))):
                seconds.add(second)

    def joins(text: str) -> bool:
        first = unicodedata.normalize("NFD", text)[:1]
        return first in seconds or unicodedata.combining(first) != 0

    joining = "".join(
        re.escape(char)
        for char in map(chr, range(0x80, 0x30000))
        if not 0xD800 <= ord(char) < 0xE000
        and (joins(char) or joins(unicodedata.normalize("NFC", char).lower()))
    )
    return re.compile(rf"(?s).{{64}}.*?(?=[^{joining}]|\Z)|.+")


def _offset_in(run: "re.Match[str]", folded_at: int, target: int, search) -> int:
    """Where in ``run``, whose text before folds to ``folded_at`` characters,
    the prefix length crosses ``target`` (``bisect_left`` or ``bisect_right``)."""
    piece = run.group()

    def key(k: int) -> int:
        return folded_at + len(fold_text(piece[:k]))

    if search is bisect.bisect_left and key(len(piece) - 1) < target:
        return run.end()  # the common case, decided by one fold of the run
    return run.start() + search(range(len(piece) + 1), target, key=key)


def folded_span_in(text: str, start: int, end: int) -> Tuple[int, int]:
    """The span of ``text`` that ``fold_text(text)[start:end]`` came from.

    Its start is the first offset whose prefix folds to at least ``start``
    characters, its end the LAST whose prefix folds to at most ``end``, which
    keeps the combining marks after the span's last base character. One pass
    folds the text run by run; only a run holding an end is searched by prefix,
    and a run is long only where the text repeats characters that join."""
    folded_at, span_start = 0, -1
    for run in _blocks().finditer(text):
        folded_end = folded_at + len(fold_text(run.group()))
        if span_start < 0 and folded_end >= start:
            span_start = _offset_in(run, folded_at, start, bisect.bisect_left)
        if folded_end > end:
            return span_start, _offset_in(run, folded_at, end, bisect.bisect_right) - 1
        folded_at = folded_end
    return span_start, len(text)
