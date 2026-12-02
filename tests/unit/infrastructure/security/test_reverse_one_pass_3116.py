"""``CaseRedactionContext.reverse`` is one pass over the reply (#3116 B5a).

``reverse`` runs on the event loop over the model's reply, against a registry
with no cap (every distinct value redacted over the case, kept 168 h). ``main``
ran one ``str.replace`` per registry entry, longest first: a reply of n
placeholders against n entries took 0.034 s, 0.87 s and 44 s at 1k, 8k and
64k. Now each ``<...>`` token is looked up once.
"""

from __future__ import annotations

import random

import pytest

from faultmaven.config.settings import ProtectionSettings
from faultmaven.infrastructure.security.case_redaction import (
    _REVERSE_TOKEN_RE,
    CaseRedactionContext,
)
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import SANITIZER_PATTERNS
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit]

#: Log lines the regex half of the sanitizer redacts.
_LOG_LINES = [
    "Connection from 192.168.1.100 accepted",
    "Failed login from 10.20.30.40 for alice@example.com",
    "upstream 172.16.0.50:8443 refused; retry bob@corp.example.org",
    "export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE",
    "password=hunter2-very-secret token=abcdef0123456789abcdef",
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
    "card 4111 1111 1111 1111 on file, ssn 078-05-1120",
]


def _main_reverse(reverse_map: dict[str, str], text: str) -> str:
    """``reverse``'s loop at fc3fa51f2, verbatim but for its names: the oracle
    (placeholders are keyed, #971, so the oracle is the code, not stored
    strings)."""
    sorted_placeholders = sorted(
        reverse_map.items(), key=lambda x: len(x[0]), reverse=True
    )
    result = text
    for placeholder, original in sorted_placeholders:
        result = result.replace(placeholder, original)
    return result


def _context() -> CaseRedactionContext:
    """A registry of keys the sanitizer minted from real log lines, every
    entity type's key, and pre-#971 narrow keys that prefix one another."""
    sanitizer = DataSanitizer()
    ctx = CaseRedactionContext("case-3116", sanitizer)
    for line in _LOG_LINES:
        ctx.sanitize(line)
    types = {p.entity_type for p in SANITIZER_PATTERNS} | set(_default_entities())
    for entity_type in sorted(types):
        value = f"value-of-{entity_type.lower()}"
        key = sanitizer._hashed_placeholder(entity_type, value)
        ctx._forward.setdefault(entity_type, {})[value] = key
    ctx._forward.setdefault("IP_ADDRESS", {}).update(
        {"10.0.0.1": "<IP_ADDRESS_1>", "10.0.0.3": "<IP_ADDRESS_10>"}
    )
    ctx._rebuild_reverse()
    return ctx


def _default_entities() -> list[str]:
    return list(ProtectionSettings.model_fields["entities_to_protect"].default)


def _replies(keys: list[str], count: int) -> list[str]:
    """Replies of keys, tokens that are not keys, broken and nested brackets."""
    rng = random.Random(3116)
    pieces = keys + [
        "<IP_ADDRESS_ffff>", "<b>", "<>", "<<", ">>", "<", ">", " ", "\n",
        "the host", "<IP_ADDRESS_1", "IP_ADDRESS_1>", "<EMAIL ADDRESS_ab>",
    ]  # fmt: skip
    return [
        "".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        for _ in range(count)
    ]


def test_reverse_answers_as_mains_loop_on_real_keys():
    ctx = _context()
    keys = list(ctx._reverse)
    assert len(keys) > len({p.entity_type for p in SANITIZER_PATTERNS})
    # No original holds a bracket, so main's loop chains nothing here.
    assert not any(set(v) & set("<>") for v in ctx._reverse.values())

    for reply in _replies(keys, 3000) + [f"<{k}>" for k in keys]:
        assert ctx.reverse(reply) == _main_reverse(ctx._reverse, reply), reply


def test_a_replaced_value_is_not_scanned_again():
    """``main`` replaced longest first, so an original holding another
    placeholder could be replaced in turn; one pass does not."""
    ctx = CaseRedactionContext("case-3116", DataSanitizer())
    ctx._forward = {"A": {"x <B_1> y": "<A_long_1>"}, "B": {"v": "<B_1>"}}
    ctx._rebuild_reverse()

    assert _main_reverse(ctx._reverse, "<A_long_1>") == "x v y"
    assert ctx.reverse("<A_long_1>") == "x <B_1> y"


def test_every_entity_type_mints_a_key_the_lookup_reads():
    """Every regex pattern's entity type and every default Presidio entity
    gives a placeholder the one-pass lookup matches whole."""
    sanitizer = DataSanitizer()
    types = {p.entity_type for p in SANITIZER_PATTERNS} | set(_default_entities())
    for entity_type in types:
        key = sanitizer._hashed_placeholder(entity_type, "10.1.2.3")
        assert _REVERSE_TOKEN_RE.fullmatch(key), key


@pytest.mark.performance
def test_reverse_is_linear_in_the_reply_and_the_registry_together():
    """A reply of n placeholders against a registry of n entries: ``main``
    scanned the reply once per entry."""
    sanitizer = DataSanitizer()

    def payload(n: int) -> tuple[CaseRedactionContext, str]:
        ctx = CaseRedactionContext("case-3116", sanitizer)
        values = [f"10.{i >> 16}.{(i >> 8) & 255}.{i & 255}" for i in range(n)]
        ctx._forward = {
            "IP_ADDRESS": {
                v: sanitizer._hashed_placeholder("IP_ADDRESS", v) for v in values
            }
        }
        ctx._rebuild_reverse()
        return ctx, " ".join(ctx._reverse)

    assert_linear_growth(
        lambda p: p[0].reverse(p[1]),
        payload,
        small=256,
        label="reverse of n placeholders against n registry entries",
    )
