"""Written marks: what a redaction pass writes in a value's place (plan 7
§2.3, rule 1).

A written mark is an ATOM: one opaque token to every reader. No reader reads
inside it, a shape that starts, ends, lies inside or spans one is dropped,
and a call is charged nothing for it. That is what makes a second pass
over a first pass's output change nothing.

The six styles the consumers write, case-sensitive, as written:

- ``<TYPE_digest>``: the sanitizer's placeholder (``DataSanitizer``);
- ``[REDACTED]`` and ``[REDACTED:type]``: the config extractor and the
  preparation path;
- ``[TYPE_REDACTED]``: the sanitizer's dict keys;
- ``[type]``: a case title's scrub, for a closed set of words only
  (``TITLE_WORDS``). Any other bracketed word is text, so
  ``password: [hunter2]`` is a secret;
- ``<redacted>``: the log renderer.
"""

from __future__ import annotations

import bisect
import re
from typing import Optional

#: The words a case title's scrub writes for a value it cut that is not a
#: credential type.
TITLE_MARKS = ("email", "phone", "ip", "url", "path")

#: Every type a mark can carry: each type this package gives a span, each
#: type an earlier version gave one (text it redacted is still stored), and the
#: default PII entity list (``Settings.entities_to_protect``).
TYPES = (
    "API_KEY",
    "AWS_ACCESS_KEY",
    "AWS_SECRET_KEY",
    "BASIC_AUTH",
    "BEARER_TOKEN",
    "CREDENTIAL_URL",
    "DATABASE_URL",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "IP_ADDRESS",
    "JWT_TOKEN",
    "K8S_SECRET",
    "MAC_ADDRESS",
    "PASSWORD",
    "PRIVATE_KEY",
    "SECRET",
    "SLACK_TOKEN",
    "TOKEN",
    "WITHHELD",
    "CREDIT_CARD",
    "CRYPTO",
    "EMAIL_ADDRESS",
    "IBAN_CODE",
    "PHONE_NUMBER",
    "MEDICAL_LICENSE",
    "US_BANK_NUMBER",
    "US_DRIVER_LICENSE",
    "US_ITIN",
    "US_PASSPORT",
    "US_SSN",
)

#: The bracketed words a title's scrub writes: ``TITLE_MARKS`` and every
#: type lower-cased.
TITLE_WORDS = TITLE_MARKS + tuple(t.lower() for t in TYPES)

WRITTEN_RE = re.compile(
    r"<[A-Z][A-Z0-9_]*_[0-9a-f]+>"
    r"|\[(?:REDACTED(?::[a-z][a-z0-9_]*)?|[A-Z][A-Z0-9_]*_REDACTED"
    rf"|(?:{'|'.join(TITLE_WORDS)}))\]"
    r"|<redacted>"
)


def atoms(text: str) -> list[tuple[int, int]]:
    """Every written mark in ``text``, in order, as ``(start, end)``."""
    return [m.span() for m in WRITTEN_RE.finditer(text)]


def is_written(value: str) -> bool:
    """Whether ``value``, whole, is one written mark."""
    return WRITTEN_RE.fullmatch(value) is not None


def runs(atoms: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    """The atom-free runs of ``[start, end)``, in order, given every atom of
    the text (``atoms``)."""
    out, at = [], start
    i = max(bisect.bisect_right(atoms, (start, start)) - 1, 0)
    while i < len(atoms) and atoms[i][0] < end:
        a, b = atoms[i]
        if b > at:
            if a > at:
                out.append((at, a))
            at = max(at, b)
        i += 1
    if at < end:
        out.append((at, end))
    return out


def minus(runs, cover) -> list[tuple[int, int]]:
    """The parts of the sorted, disjoint ``runs`` that ``cover`` (sorted, disjoint) leaves."""
    out, i = [], 0
    for a, b in runs:
        while i < len(cover) and cover[i][1] <= a:
            i += 1
        j, at = i, a
        while j < len(cover) and cover[j][0] < b:
            if cover[j][0] > at:
                out.append((at, cover[j][0]))
            at = max(at, cover[j][1])
            j += 1
        if at < b:
            out.append((at, b))
    return out


class AtomIndex:
    """The atoms of a text, indexed so whether a range holds an atom costs a
    lookup, not a walk."""

    __slots__ = ("atoms", "starts", "ends")

    def __init__(self, atoms: list[tuple[int, int]]) -> None:
        self.atoms = atoms
        self.starts = [a for a, _ in atoms]
        self.ends = [b for _, b in atoms]

    def _between(self, start: int, end: int) -> tuple[int, int]:
        """The indices ``[lo, hi)`` of the atoms meeting ``[start, end)``."""
        return bisect.bisect_right(self.ends, start), bisect.bisect_left(
            self.starts, end
        )

    def holds(self, start: int, end: int) -> bool:
        """Whether an atom meets ``[start, end)``."""
        if not self.atoms:
            return False
        lo, hi = self._between(start, end)
        return lo < hi


def stand_in(
    text: str,
    atoms: list[tuple[int, int]],
    a: int = 0,
    b: Optional[int] = None,
    fill: str = "1",
) -> str:
    """``text[a:b]`` with each atom (sorted by start) shown as a run of ``1``
    of its length: a JSON number, a YAML plain scalar and a shell word, so
    text holding a mark parses as the text before it held one (plan 7 §2.2,
    step 1). ``fill``: another character to show it by."""
    b = len(text) if b is None else b
    if not atoms:
        return text[a:b]
    parts, at = [], a
    for x, y in atoms:
        x, y = max(x, at), min(y, b)
        if x < y:
            parts += [text[at:x], fill * (y - x)]
            at = y
    parts.append(text[at:b])
    return "".join(parts)
