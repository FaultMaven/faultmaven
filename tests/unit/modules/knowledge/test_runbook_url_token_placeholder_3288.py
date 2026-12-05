"""#3288: a credential URL's password is judged like a token's, after its
fixed prefix, so ``ghp_XXXX...`` in a URL is the placeholder it is outside one.

Each row records the verdict ``origin/main`` gave it. A password that is only
a prefix (``apikey``, ``sk-``) is judged whole and stays an error."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

pytestmark = pytest.mark.unit

_SED = "sed -E 's#(://[^:]+:)[^@]+@#\\1***@#' file\n"
_REAL_GHP = "ghp_" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7vW9xY1zA2b3C"


def _verdict(content: str) -> str:
    errors, warnings = find_security_hazards(content)
    return "error" if errors else ("warning" if warnings else "none")


def _escaped(url: str) -> str:
    return url.replace("/", "\\/")


_GHP = "https://u:ghp_" + "X" * 36 + "@github.com"
_GLPAT = "https://oauth2:glpat-" + "x" * 20 + "@gitlab.com/g/p.git"
_SK = "https://u:sk-" + "x" * 20 + "@h"
_SG = "smtp://apikey:SG." + "x" * 22 + "." + "y" * 43 + "@smtp.sendgrid.net"

#: main: error; now a warning.
NOW_A_WARNING = [
    _GHP,
    _GLPAT,
    _SK,
    _SG,
    "postgres://u:pk-xxxx@db",
    "https://u:rk_live_xxxxxxxx@h",
    f"https://u:{'ghp_' + 'X' * 36}@h\n{_SED}",  # a #3240 masking sed beside it
]

#: main: error; still an error.
STILL_AN_ERROR = [
    f"https://u:{_REAL_GHP}@github.com",
    "https://oauth2:glpat-" + "aB3dE5gH7jK9" + "mN1pQ3rS@gitlab.com/g/p.git",
    "https://u:hunter2@h",
    "https://u:ghp_" + "X1x2X3x4X5x6" + "X7x8X9x0X1x2X3x4X5x6X7x8@h",
    "https://u:apikey123@h",
    f"https://u:{_REAL_GHP}@h\n{_SED}",  # a real token beside a masking sed
    "https://u:sk-@h",  # prefix only: judged whole
    "https://u:apikey@h",
    "https://u:asia@h",
    "postgres://u:pk-@db",
    "https://u:sk-sk-xxxx@h",  # the prefix is stripped once
]

#: main: warning; unchanged.
UNCHANGED_WARNING = [
    "https://user:XXXXXXXX@host",
    "postgres://user:<password>@db",
    _escaped(_GHP),
    _escaped(_GLPAT),
    _escaped(_SG),
]

#: main: no finding; unchanged.
UNCHANGED_NONE = [_escaped(_SK)]


@pytest.mark.parametrize("content", NOW_A_WARNING)
def test_a_placeholder_token_in_a_url_is_a_warning(content):
    assert _verdict(content) == "warning"


@pytest.mark.parametrize("content", STILL_AN_ERROR)
def test_a_real_or_prefix_only_password_stays_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", UNCHANGED_WARNING)
def test_unchanged_warnings(content):
    assert _verdict(content) == "warning"


@pytest.mark.parametrize("content", UNCHANGED_NONE)
def test_unchanged_no_finding(content):
    assert _verdict(content) == "none"
