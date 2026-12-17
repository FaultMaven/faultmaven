"""The ONE fold the knowledge base's lexical comparisons apply to both sides.

Unicode spells ``é`` two canonically equivalent ways: one code point (NFC) or
``e`` and a combining acute (NFD). Lowercasing alone leaves them unequal, so an
NFC query missed the same word stored in NFD (#3160). The fold is NFC, then
lowercase, then NFC again, because lowercasing can undo NFC (``J̌`` lowers to
``j`` + U+030C, whose NFC is ``ǰ``). Its output is NFC, and canonically
equivalent texts fold equal up to case. Text whose lowercase is already NFC,
ASCII included, folds exactly as ``str.lower`` does. Compatibility forms (NFKC:
``ﬁ``, full-width letters) and locale-specific casing are not folded.
"""

import bisect
import functools
import re
import unicodedata
from typing import Tuple


def fold_text(text: str) -> str:
    """``text`` lowercased and in NFC: ``text.lower()`` for ASCII text."""
    if text.isascii():
        return text.lower()
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).lower())


@functools.cache
def _blocks() -> "re.Pattern[str]":
    """Runs of at least 64 characters but the last, each ending before a
    character the fold never joins to what precedes it, so the fold's length is
    the sum of its runs'. A character joins when its decomposition, or that of
    its folded lowercase, starts with a combining mark or a canonical (untagged)
    composition second: the Hangul vowel and final jamo, some Indic vowel signs."""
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


def _offset_in(piece: str, folded_at: int, target: int, search) -> int:
    """Where in ``piece``, whose text before folds to ``folded_at`` characters,
    the prefix length crosses ``target`` (``bisect_left`` or ``bisect_right``)."""

    def key(k: int) -> int:
        return folded_at + len(fold_text(piece[:k]))

    if search is bisect.bisect_left and key(len(piece) - 1) < target:
        return len(piece)  # the common case, decided by one fold of the run
    return search(range(len(piece) + 1), target, key=key)


def folded_span_in(text: str, start: int, end: int) -> Tuple[int, int]:
    """The span of ``text`` that ``fold_text(text)[start:end]`` came from.

    Its start is the first offset whose prefix folds to at least ``start``
    characters, its end the LAST whose prefix folds to at most ``end``, which
    keeps the combining marks after the span's last base character. One pass
    folds the text run by run; only a run holding an end is searched by prefix,
    and a run is long only where the text repeats combining marks or Hangul
    vowel and final jamo."""
    folded_at, span_start = 0, -1
    for run in _blocks().finditer(text):
        piece = run.group()
        folded_end = folded_at + len(fold_text(piece))
        if span_start < 0 and folded_end >= start:
            span_start = run.start() + _offset_in(
                piece, folded_at, start, bisect.bisect_left
            )
        if folded_end > end:
            at = _offset_in(piece, folded_at, end, bisect.bisect_right)
            return span_start, run.start() + at - 1
        folded_at = folded_end
    return span_start, len(text)
