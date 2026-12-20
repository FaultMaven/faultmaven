"""Written marks: what a redaction pass writes in a value's place (plan 7
§2.3, rule 1).

A written mark is an ATOM: one opaque token to every reader. No reader reads
inside it, a shape that starts, ends, lies inside or spans one is dropped,
and the step counter charges it nothing. That is what makes a second pass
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
