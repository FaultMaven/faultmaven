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
import itertools
import operator
import re

#: The words a case title's scrub writes for a value it cut that is not a
#: credential type.
TITLE_MARKS = ("email", "phone", "ip", "url", "path")

#: Every type a mark can carry: each type this package gives a span, each
#: type the old grammar gave one (text it redacted is still stored), and the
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


class AtomIndex:
    """The atoms of a text, indexed so a range's atom-free character count
    and whether it holds an atom cost a lookup, not a walk."""

    __slots__ = ("atoms", "starts", "ends", "sums")

    def __init__(self, atoms: list[tuple[int, int]]) -> None:
        self.atoms = atoms
        self.starts = [a for a, _ in atoms]
        self.ends = [b for _, b in atoms]
        self.sums = list(
            itertools.accumulate(map(operator.sub, self.ends, self.starts), initial=0)
        )

    def _between(self, start: int, end: int) -> tuple[int, int]:
        """The indices ``[lo, hi)`` of the atoms meeting ``[start, end)``."""
        return bisect.bisect_right(self.ends, start), bisect.bisect_left(
            self.starts, end
        )

    def free(self, start: int, end: int) -> int:
        """The characters of ``[start, end)`` outside every atom."""
        if not self.atoms:
            return end - start
        lo, hi = self._between(start, end)
        if lo >= hi:
            return end - start
        held = self.sums[hi] - self.sums[lo]
        held -= max(0, start - self.starts[lo]) + max(0, self.ends[hi - 1] - end)
        return end - start - held

    def holds(self, start: int, end: int) -> bool:
        """Whether an atom meets ``[start, end)``."""
        if not self.atoms:
            return False
        lo, hi = self._between(start, end)
        return lo < hi


def stand_in(text: str, atoms: list[tuple[int, int]]) -> str:
    """``text`` with each atom shown as a run of ``1`` of its length: a JSON
    number, a YAML plain scalar and a shell word, so text holding a mark
    parses as the text before it held one (plan 7 §2.2, step 1)."""
    if not atoms:
        return text
    parts, at = [], 0
    for a, b in atoms:
        parts += [text[at:a], "1" * (b - a)]
        at = b
    parts.append(text[at:])
    return "".join(parts)
