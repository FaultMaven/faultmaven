"""Network identifiers (plan 7 §3, NW): internal IPv4 addresses and MAC
addresses. Not credentials: the sanitizer redacts them too, and a grammar
row does not score them. Copied from the old grammar
(``secret_patterns.NETWORK_ADDRESS_PATTERNS``), which keeps its own until
stage E.
"""

from __future__ import annotations

import re

from faultmaven.infrastructure.security.secrets.shapes import Shape

NETWORK: tuple[Shape, ...] = (
    # Internal ranges, all four octets. The bounds refuse an adjacent digit
    # and a longer dotted run, but accept a full stop after the address
    # (`refused from 192.168.1.10.`) and a glued word (`10.1.2.3_backup`).
    Shape(
        "IP_ADDRESS",
        re.compile(
            r"(?<!\d)(?<!\d\.)"
            r"(?:10\.\d{1,3}|172\.(?:1[6-9]|2[0-9]|3[01])|192\.168)"
            r"\.\d{1,3}\.\d{1,3}(?!\d)(?!\.\d)"
        ),
        ("10.", "172.", "192.168"),
    ),
    # MAC addresses, except six dash-joined pairs of decimal digits: a
    # timestamp or a release id (`24-01-02-03-04-05`).
    Shape(
        "MAC_ADDRESS",
        re.compile(
            r"[0-9A-F]{2}(?:[:-][0-9A-F]{2}){5}"
            r"(?<![0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2})",
            re.IGNORECASE,
        ),
        # Its five separators, over the lower-cased text: a timestamp has two.
        re.compile(r"[:-](?:[0-9a-f]{2}[:-]){4}"),
    ),
)
