"""The six mark styles the consumers write (plan 7 §2.3), and their atoms.

Each style maps ``(type, value)`` to the text written in a span's place. A
property is checked in every style, because a reader that treats one style's
mark as data (a key, a user name, the start of a value) breaks idempotency in
that style only.
"""

from __future__ import annotations

import hashlib
import re
from typing import Callable

MarkFn = Callable[[str, str], str]


def _placeholder(kind: str, value: str) -> str:
    # C1's shape: `<TYPE_hex16>` (the product keys an HMAC; any hash will do here).
    return f"<{kind}_{hashlib.sha256(value.encode()).hexdigest()[:16]}>"


def _dict_mark(kind: str, _value: str) -> str:
    # C1's dict-key marks and the extractor-era `[X_REDACTED]` family.
    word = (
        "PASSWORD"
        if "PASS" in kind
        else "TOKEN" if "TOKEN" in kind else "KEY" if "KEY" in kind else "SECRET"
    )
    return f"[{word}_REDACTED]"


STYLES: dict[str, MarkFn] = {
    "placeholder": _placeholder,  # C1 DataSanitizer
    "bare": lambda kind, value: "[REDACTED]",  # C5 config extractor
    "marker": lambda kind, value: f"[REDACTED:{kind.lower()}]",  # C3 preparation
    "title": lambda kind, value: f"[{kind.lower()}]",  # C2 case titles
    "dict": _dict_mark,  # C1 dict keys
    "log": lambda kind, value: "<redacted>",  # C7 log renderer
}

#: Every written mark of the six styles, as the consumers write them.
ATOM = re.compile(
    r"<[A-Z][A-Z0-9_]*_[0-9a-f]{16}>"
    r"|\[REDACTED(?::[a-z0-9_]+)?\]"
    r"|\[(?:PASSWORD|SECRET|TOKEN|KEY)_REDACTED\]"
    r"|\[[a-z][a-z0-9_]{1,31}\]"
    r"|<redacted>"
)


def atoms(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in ATOM.finditer(text)]


def apply(text: str, spans: list[tuple[int, int, str]], mark: MarkFn) -> str:
    """Write ``mark`` over each span, left to right; an overlapped span is
    skipped (an engine's own redact decides overlaps; this is the fallback)."""
    out: list[str] = []
    pos = 0
    for start, end, kind in sorted(spans):
        if start < pos:
            continue
        out += [text[pos:start], mark(kind, text[start:end])]
        pos = end
    return "".join(out) + text[pos:]
