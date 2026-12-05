"""#3293: a token is judged with the run glued after its span.

A token shape stops at ``$``, ``:``, ``%`` and the like, so a literal glued
after a placeholder-looking span (``ghp_xxxxxxxx$uperS3cret``) was judged on
its filler alone and warned; and a span that is only its prefix
(``Bearer github_pat_``) left an empty portion that read as no credential.
Now the portion runs on through ``_TOKEN_RUN_RE`` (to a blank, a quote, a
backtick, ``, ; ) ] } >``, ``&``, ``@``, ``/``, ``\\`` or ``<``; a ``<…>``,
``${…}`` or ``{{ … }}`` runs through), is a placeholder with or without
trailing ``.:!?*|``, each ``:`` part of a glued run on its own, and a bare
prefix is a secret. Stated cost: a tail starting ``@ / \\ & <`` is not judged,
as on main.

Each row records the verdict ``origin/main`` gave it. Real-shaped literals
are written in pieces."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

pytestmark = pytest.mark.unit

_X36 = "ghp_" + "x" * 36
_REAL_GHP = "ghp_" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7vW9xY1zA2b3C"
_REAL_KEY = "AbCdEf0123" + "456789GhIjKlMn"
_GLUED = "$uper" + "S3cret"
_PASS = "Pr0d" + "Passw0rd"


def _verdict(content: str) -> str:
    errors, warnings = find_security_hazards(content)
    return "error" if errors else ("warning" if warnings else "none")


#: main: warning; now an error. A literal glued after the span (case 1).
GLUED_LITERAL_NOW_AN_ERROR = [
    f"curl -u {_X36}:{_PASS} https://h",
    f"{_X36}:{_REAL_KEY}",
    f"Authorization: Bearer ghp_xxxxxxxx{_GLUED}",
    f"token: {_X36}:{_PASS}",
    f"export KEY={_X36}{_GLUED}",
    f"export KEY={_X36}:{_PASS}",
    f'{{"k": "{_X36}{_GLUED}"}}',
    f'{{"k": "{_X36}:{_PASS}"}}',
    f"{_X36}%{_PASS}",
    f"{_X36}#{_PASS}",
    # main already errors on the URL form of the same credential
    f"curl -u {_X36}:x-oauth-basic https://api.github.com",
]

#: main: warning; now an error. A span that is only its prefix (case 2).
BARE_PREFIX_NOW_AN_ERROR = [
    f"Authorization: Bearer github_pat_{_GLUED}",
    f'curl -H "Authorization: Bearer github_pat_{_GLUED}" https://h',
    f'export AUTH="Bearer github_pat_{_GLUED}"',
    f'{{"Authorization": "Bearer github_pat_{_GLUED}"}}',
    f"token: Bearer github_pat_{_GLUED}",
    "Bearer github_pat_",
    "Bearer sk_live_",
    "Bearer api_key_",
]

#: main: warning; now an error. Placeholders the run rule costs (stated in
#: the PR): a glued tail that is not itself a placeholder.
PLACEHOLDER_COST_NOW_AN_ERROR = [
    "Bearer sk_live_****=",
    "Bearer github_pat_...!",
    "Bearer rk_test_...?",
    "AKIA" + "X" * 16 + ":foo",
]

#: main: error; now a warning. A placeholder whose span took a sentence's
#: trailing ``.``, judged without it.
NOW_A_WARNING = [
    f"Authorization: Bearer {_X36}.",
    "Authorization: Bearer ghp_YOUR_TOKEN_HERE.",
    "Authorization: Bearer sk_live_EXAMPLE_KEY...",
]

#: main: warning; unchanged. The run ends before prose, markup, a query
#: string, a URL's host, a JSON escape or a placeholder; a ``:`` part that is
#: a placeholder is one; a tail starting ``@ / \\ & <`` is not judged.
STILL_A_WARNING = [
    _X36,
    f"{_X36} next",
    f"{_X36}, next",
    f'"{_X36}"',
    f"({_X36})",
    f"{_X36}.",
    f"The token {_X36}. Next",
    f"{_X36}...",
    f"**{_X36}**",
    f"{_X36}|",
    f"<code>{_X36}</code>",
    f"Authorization: Bearer {_X36}",
    f"git clone https://{_X36}@github.com/org/repo.git",
    f"https://api.h/x?token={_X36}&page=2",
    '"{\\"t\\": \\"' + _X36 + '\\"}"',
    f"{_X36}:$PASSWORD",
    f"{_X36}:<password>",
    "Bearer github_pat_${TOKEN}",
    "Bearer github_pat_{{ token }}",
    f"{_X36}@{_PASS}",
    f"{_X36}/{_PASS}",
    f"{_X36}&{_PASS}",
    f"{_X36}<{_PASS}",
    f"{_X36}\\{_PASS}",
]

#: main: no finding; unchanged.
STILL_NO_FINDING = [
    "Bearer <token>",
    "Bearer ghp_<token>",
    "curl -u <user>:<token> https://h",
    # the bearer shape reads a ``$``-led value as a variable (stated, #3293)
    f"Authorization: Bearer {_GLUED}",
]

#: main: error; unchanged.
STILL_AN_ERROR = [
    _REAL_GHP,
    f"{_REAL_GHP}.",
    f"**{_REAL_GHP}**",
    f"Authorization: Bearer {_REAL_GHP}",
    f"curl -u {_REAL_GHP}:x-oauth-basic https://h",
    f"export KEY={_REAL_GHP}",
    f'{{"k": "{_REAL_GHP}"}}',
    f"token: {_REAL_GHP}",
    f"https://u:{_REAL_GHP}@github.com",
]


@pytest.mark.parametrize("content", GLUED_LITERAL_NOW_AN_ERROR)
def test_a_literal_glued_after_a_token_is_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", BARE_PREFIX_NOW_AN_ERROR)
def test_a_bare_prefix_is_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", PLACEHOLDER_COST_NOW_AN_ERROR)
def test_a_glued_non_placeholder_tail_is_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", NOW_A_WARNING)
def test_trailing_punctuation_does_not_make_a_placeholder_real(content):
    assert _verdict(content) == "warning"


@pytest.mark.parametrize("content", STILL_A_WARNING)
def test_unchanged_warnings(content):
    assert _verdict(content) == "warning"


@pytest.mark.parametrize("content", STILL_NO_FINDING)
def test_unchanged_no_finding(content):
    assert _verdict(content) == "none"


@pytest.mark.parametrize("content", STILL_AN_ERROR)
def test_real_tokens_stay_errors(content):
    assert _verdict(content) == "error"
