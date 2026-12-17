"""The ONE fold the knowledge base's lexical comparisons apply to both sides.

Unicode spells ``é`` two canonically equivalent ways: one code point (NFC) or
``e`` and a combining acute (NFD). Lowercasing alone leaves them unequal, so an
NFC query missed the same word stored in NFD (#3160). Folding to NFC before
lowercasing makes the two compare equal; text already in NFC folds exactly as
``str.lower`` does. Compatibility forms (NFKC: ``ﬁ``, full-width letters) and
locale-specific casing are not folded.
"""

import unicodedata


def fold_text(text: str) -> str:
    """``text`` in NFC, lowercased: ``text.lower()`` for ASCII text."""
    if text.isascii():
        return text.lower()
    return unicodedata.normalize("NFC", text).lower()
