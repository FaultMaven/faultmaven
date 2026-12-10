"""#3296 G2a: each shape pattern states where its credential lies in its span
(``RedactionPattern.prefix`` and ``parts``), and the runbook gate reads only
that. The gate holds no token prefix and no URL or AWS split of its own.

Mutation: drop a pattern's ``prefix`` and its placeholder below errors; give
one of a type's patterns ``parts`` its siblings lack and the set refuses to
load; read an unread URL span as holding no password and a real one warns."""

from __future__ import annotations

import re

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SECRET_PATTERNS,
    SHAPE_PARTS,
    TOKEN_PREFIX_RE,
    RedactionPattern,
    RedactionSpan,
    _parts_by_type,
)
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    _secret_portion,
    _shape_is_real,
    find_security_hazards,
)

pytestmark = pytest.mark.unit

R24 = "aB3dE5gH7jK9mN1pQ3rS5tU7"
R40 = R24 + "vW9xY1zA2b3CdE4f"

#: Each fixed-prefix pattern by its prefix: a placeholder its regex detects,
#: and a real value. K8S and api-hex values are hex, which holds no
#: placeholder a pattern detects.
PREFIXED = {
    r"gh[pousr]_|github_pat_": ("ghp_" + "X" * 36, "ghp_" + R40[:36]),
    r"xox[a-z]-|xapp-": ("xoxb-" + "x" * 12, "xoxb-" + R24),
    "glpat-": ("glpat-" + "x" * 20, "glpat-" + R24),
    r"[rs]k_(?:live|test)_|whsec_": ("sk_live_" + "x" * 24, "sk_live_" + R24),
    r"SG\.": (
        "SG." + "x" * 22 + "." + "y" * 43,
        "SG." + R24[:22] + "." + (R40 + R24)[:43],
    ),
    "sq0(?:atp|csp)-": ("sq0atp-" + "x" * 22, "sq0atp-" + R24),
    "sk-": ("sk-" + "x" * 40, "sk-" + R40),
    "pk-": ("pk-" + "x" * 40, "pk-" + R40),
    "AKIA|ASIA": ("AKIA" + "X" * 16, "AKIAQ3R7T2W9Y4U6P1M5"),
    "k8s[_-]?secret[_-]?": (None, "k8s_secret_" + "0123456789abcdef" * 2),
    "api[_-]?key[_-]?": (None, "apikey" + "0123456789abcdef" * 2),
}


def test_every_prefixed_pattern_is_listed_here():
    stated = {p.prefix for p in SECRET_PATTERNS if p.prefix}
    assert stated == set(PREFIXED)


def test_the_gate_reads_the_patterns_prefixes_and_nothing_else():
    """One reading, the grammar's: each pattern's prefix in set order."""
    prefixes = dict.fromkeys(p.prefix for p in SECRET_PATTERNS if p.prefix)
    assert TOKEN_PREFIX_RE.pattern == "|".join(prefixes)
    assert TOKEN_PREFIX_RE.flags & re.IGNORECASE


@pytest.mark.parametrize("prefix", sorted(PREFIXED))
def test_a_prefixed_patterns_placeholder_warns_and_its_real_value_errors(prefix):
    placeholder, real = PREFIXED[prefix]
    errors, _ = find_security_hazards(f"Set it to {real}")
    assert errors, real
    if placeholder is not None:
        errors, warnings = find_security_hazards(f"Set it to {placeholder}")
        assert not errors and warnings, placeholder


def _pattern(entity_type: str, parts: "str | None") -> RedactionPattern:
    return RedactionPattern(
        entity_type,
        re.compile("x"),
        parts=re.compile(parts, re.DOTALL) if parts else None,
    )


def test_a_type_states_one_parts_reading_or_the_set_refuses():
    """A span known only by its type (a merged span's head) is read by its
    type's one reading, so a type cannot state two, or one on some patterns
    only: a span of one would be read by the other's (Fable, #3296 comment
    7579530409, change 1)."""
    assert _parts_by_type([_pattern("A", "(?P<portion>.*)"), _pattern("B", None)]) == {
        "A": re.compile("(?P<portion>.*)", re.DOTALL)
    }
    with pytest.raises(ValueError):
        _parts_by_type([_pattern("A", "(?P<portion>.*)"), _pattern("A", None)])
    with pytest.raises(ValueError):
        _parts_by_type(
            [_pattern("A", "(?P<portion>.*)"), _pattern("A", "(?P<portion>x)")]
        )
    assert set(SHAPE_PARTS) == {"DATABASE_URL", "CREDENTIAL_URL", "AWS_SECRET_KEY"}


@pytest.mark.parametrize(
    "entity_type, parts",
    [
        ("FOO", "(?P<key>[^=]*)=(?P<secret>.*)"),
        ("FOO", "(?P<user>.*):(?P<password>.*)"),
        ("FOO_URL", "(?P<portion>.*)"),
        ("FOO_URL", "(?P<user>.*)"),
        ("FOO_URL", None),
    ],
)
def test_a_parts_reading_the_gate_does_not_read_is_refused(entity_type, parts):
    """The gate reads a URL's ``user`` and ``password`` and another type's
    ``portion``; any other group would be a crash at judging, not at load."""
    with pytest.raises(ValueError):
        _parts_by_type([_pattern(entity_type, parts)])


def test_a_reading_that_leaves_its_group_unset_is_judged_whole():
    """An optional ``portion`` (or ``user``) that took no part in the match
    is a span not read, never "no credential"."""
    parts = re.compile(r"key=(?P<portion>\d+)?.*", re.DOTALL)
    content = "key=hunter2secret"
    span = RedactionSpan(0, len(content), "FOO")
    assert _secret_portion("FOO", parts, content, span) == content
    assert _shape_is_real("FOO", parts, content, span)
    url = re.compile(r"(?:.*?//)?(?:(?P<user>\w+))?(?::(?P<password>.*))?@", re.DOTALL)
    content = "https://:hunter2@"
    span = RedactionSpan(0, len(content), "CREDENTIAL_URL")
    assert _secret_portion("CREDENTIAL_URL", url, content, span) == content


def test_a_span_its_parts_do_not_read_is_judged_whole():
    """Refusal, never "no credential" (change 2): a URL span holding no `@`."""
    content = "https://u:hunter2"
    span = RedactionSpan(0, len(content), "CREDENTIAL_URL")
    parts = SHAPE_PARTS["CREDENTIAL_URL"]
    assert parts.fullmatch(content) is None
    assert _secret_portion("CREDENTIAL_URL", parts, content, span) == content
    assert _shape_is_real("CREDENTIAL_URL", parts, content, span)


@pytest.mark.parametrize(
    "text, entity_type, portion",
    [
        ("postgres://app:Pr0dPass@db:5432/app", "DATABASE_URL", "Pr0dPass"),
        ("postgres://a@b:p@h:5432/db", "DATABASE_URL", "p"),
        ("postgres://app@db", "DATABASE_URL", ""),
        ("https://u:p@ss@h/x", "CREDENTIAL_URL", "p@ss"),
        ('{"u": "https:\\/\\/u:hunter2@h"}', "CREDENTIAL_URL", "hunter2"),
        ("aws_secret_access_key = '" + R40 + "'", "AWS_SECRET_KEY", R40),
        ('AWS_SECRET_ACCESS_KEY: "' + R40 + '"', "AWS_SECRET_KEY", R40),
    ],
)
def test_a_url_or_aws_portion_is_what_its_pattern_states(text, entity_type, portion):
    """Each detection of ``entity_type``'s patterns stating ``parts``, judged
    by its own pattern: every one reads ``portion``, and one is there."""
    seen = []
    for pattern in SECRET_PATTERNS:
        if pattern.entity_type != entity_type or pattern.parts is None:
            continue
        for match in pattern.regex.finditer(text):
            start, end = match.span(pattern.span_group)
            span = RedactionSpan(start, end, pattern.entity_type)
            seen.append(_secret_portion(entity_type, pattern.parts, text, span))
    assert seen and set(seen) == {portion}
