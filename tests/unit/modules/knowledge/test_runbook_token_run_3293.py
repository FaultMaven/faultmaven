"""#3293: a token is judged with the run glued after its span.

A token shape stops at ``$``, ``:``, ``%`` and the like, so a literal glued
after a placeholder-looking span (``Bearer ghp_xxxxxxxx$uperS3cret``) was
judged on its filler alone and warned; and a span that is only its prefix
(``Bearer github_pat_``) left an empty portion that read as no credential.
Now ``_token_is_placeholder`` reads the run glued after the span as pieces:
literals, ``:`` separators and references (``<…>`` but not ``</…>``,
``${…}``, ``{{ … }}``, ``[…]``, each at most 64 characters inside). The run
stops at a blank, a quote, a backtick, ``, ; ) ] } >``, ``& @ / \\ <``, any
character outside ASCII, a ``?`` that starts ``name=`` and a ``#`` before a
lowercase slug that ends the run. Every literal piece and every reference
must be a placeholder, with or without trailing ``.:!?*|``; a bare prefix
with nothing glued (``Bearer github_pat_``) is a secret; a run of 256
characters or more is a secret. An AWS secret key's value is read the same
way.

Stated costs, each a row with main's verdict: a tail starting ``@ / \\ &``, a
``</``, or a ``<`` that closes nothing within 64 characters is not judged; nor
is a query value (``?p=<literal>``), a lowercase slug after ``#``
(``#hunter2``) or a tail outside ASCII (``é<literal>``, ``:пароль123``); and
a placeholder with 256 or more glued characters is an error.

Each row records the verdict ``origin/main`` gave it. Real-shaped literals
are written in pieces."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

_X36 = "ghp_" + "x" * 36
_REAL_GHP = "ghp_" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7vW9xY1zA2b3C"
_REAL_KEY = "AbCdEf0123" + "456789GhIjKlMn"
_GLUED = "$uper" + "S3cret"
_PASS = "Pr0d" + "Passw0rd"
_AWS = "aws_secret_access_key=" + "x" * 40
_DISCORD = "https://discord.com/api/webhooks/" + "123456/" + "x" * 30


def _verdict(content: str) -> str:
    errors, warnings = find_security_hazards(content)
    return "error" if errors else ("warning" if warnings else "none")


#: main: warning; now an error. A literal glued after the span (case 1).
GLUED_LITERAL_NOW_AN_ERROR = [
    f"curl -u {_X36}:{_PASS} https://h",
    f"{_X36}:{_REAL_KEY}",
    f"Bearer ghp_xxxxxxxx{_GLUED}",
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
    # a literal piece beside a reference or a separator is judged on its own
    f"{_X36}<x>Pr0d",
    f"{_X36}:Pr0d",
    f"{_X36}<br>{_PASS}",
    f"{_X36}<a b>{_PASS}",
    f"{_X36}{{{{ x }}}}{_PASS}",
    f"{_X36}[0]{_PASS}",
    f"{_X36}[{_PASS}]",
    f"{_X36}:<x>:{_PASS}",
    f"{_X36}${{VAR:-hunter2}}",
    f"{_X36}:${{VAR:-hunter2}}",
    # a bare ``$NAME`` glued to filler is a literal, not a reference
    f"{_X36}$PASSWORD",
    # a reference holds at most 64 characters inside
    f"{_X36}${{{'a' * 65}}}",
    # no real tail hides behind a bare ``?`` or ``#``
    f"{_X36}?S3cret",
    f"{_X36}?{_PASS}",
    f"{_X36}#usagePr0d",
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

#: main: warning; now an error. A run of 256 characters or more is real.
LONG_RUN_NOW_AN_ERROR = [
    _X36 + ":" * 256,
    _X36 + "." * 300,
    _X36 + "<x>" * 85 + "<x>" + _PASS,
]

#: main: warning; now an error. An AWS secret key's value with its run.
AWS_GLUED_NOW_AN_ERROR = [
    _AWS + _PASS,
    _AWS + _GLUED,
    _AWS + ":" + _PASS,
    _AWS + "+" + _PASS,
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
    f"Bearer {_X36}.",
    "Authorization: Bearer ghp_YOUR_TOKEN_HERE.",
    "Authorization: Bearer sk_live_EXAMPLE_KEY...",
]

#: main: warning; unchanged.
STILL_A_WARNING = [
    _X36,
    f"{_X36} next",
    f"{_X36}, next",
    f'"{_X36}"',
    f"({_X36})",
    f"{_X36}.",
    f"{_X36}!",
    f"{_X36}?",
    f"[{_X36}](url)",
    f"The token {_X36}. Next",
    f"{_X36}...",
    f"**{_X36}**",
    f"{_X36}|",
    f"<code>{_X36}</code>",
    # a ``</…>`` closing tag ends the run, so a cell after it is not glued
    f"<td>{_X36}</td><td>desc</td>",
    f"Authorization: Bearer {_X36}",
    f"git clone https://{_X36}@github.com/org/repo.git",
    f"https://api.h/x?token={_X36}&page=2",
    '"{\\"t\\": \\"' + _X36 + '\\"}"',
    f"{_X36}:$PASSWORD",
    f"{_X36}:<password>",
    "Bearer github_pat_${TOKEN}",
    "Bearer github_pat_{{ token }}",
    # every piece a placeholder: references, and separators between them
    f"{_X36}<token>",
    f"{_X36}${{SUFFIX}}",
    f"{_X36}<br>",
    f"{_X36}{{{{x}}}}",
    f"{_X36}[redacted]",
    f"{_X36}${{VAR:?}}",
    f"{_X36}${{VAR:-}}",
    f"{_X36}:${{VAR:?}}",
    f"{_X36}:${{VAR:?must be set}}",
    "Bearer github_pat_${TOKEN:?set it}",
    # a closed ``<…>`` is a reference, as in ``Bearer <…>``
    f"{_X36}<{_PASS}>",
    # outside ASCII ends the run
    f"Bearer {_X36}…",
    f"“{_X36}”",
    f"{_X36}。",
    f"{_X36}，next",
    f"{_X36}）",
    f"{_X36}​",
    # a query string's ``name=`` and a fragment's slug end the run
    _DISCORD + "?wait=true",
    f"{_X36}?ref=main",
    f"{_X36}#section",
    f"{_X36}#step-2",
    f"https://h/{_X36}#usage",
    # under the bound
    _X36 + ":" * 255,
    _X36 + "<x>" * 80,
    # an AWS secret key's placeholder value
    _AWS,
    "aws_secret_access_key=" + "x" * 60,
    _AWS + ".",
    _AWS + '"',
    "aws_secret_access_key: '" + "x" * 40 + "'",
    _AWS + "<x>",
    # stated costs: a tail starting ``@ / \\ &``, or a ``<`` that closes
    # nothing within 64 characters, is not judged
    f"{_X36}@{_PASS}",
    f"{_X36}/{_PASS}",
    f"{_X36}&{_PASS}",
    f"{_X36}<{_PASS}",
    f"{_X36}\\{_PASS}",
    _AWS + "/" + _PASS,
    # stated costs: a query value, a lowercase slug, a tail outside ASCII
    f"{_X36}?p={_PASS}",
    f"{_X36}#hunter2",
    f"{_X36}é{_PASS}",
    f"{_X36}:пароль123",
    # #3293's remainder: a ``\\uXXXX``-escaped glue ends the run at ``\\``
    f"{_X36}\\u0024uperS3cret",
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


@pytest.mark.parametrize("content", LONG_RUN_NOW_AN_ERROR)
def test_a_run_at_the_bound_is_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", AWS_GLUED_NOW_AN_ERROR)
def test_an_aws_secret_key_is_judged_with_its_run(content):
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


# --- growth ----------------------------------------------------------------------

#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000
#: Units repeated to size: each holds a token, so every span reads its run.
#: An unbounded reference or a trailer stripped by a backtracking regex was
#: quadratic on the ``${`` and ``{{`` units (#3295 review R1, R2).
_GROWTH_UNITS = {
    "${": _X36 + "${",
    "{{": _X36 + "{{",
    "[": _X36 + "[",
    "<a ": _X36 + "<a ",
    ":": _X36 + ":",
    "-": _X36 + "-",
    "aws $": _AWS + "$",
}
#: One token followed by a run of each unit.
_GROWTH_RUNS = {"${": "${", ".": ".", ":": ":"}


@pytest.mark.performance
@pytest.mark.parametrize("unit", _GROWTH_UNITS.values(), ids=_GROWTH_UNITS.keys())
def test_tokens_glued_into_a_chain_grow_linearly(unit):
    top = _INPUT_BOUND // len(unit)
    assert_linear_growth(
        find_security_hazards,
        lambda count: unit * count,
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over a chain of {unit!r}",
    )


@pytest.mark.performance
@pytest.mark.parametrize("run", _GROWTH_RUNS.values(), ids=_GROWTH_RUNS.keys())
def test_one_token_before_a_long_run_grows_linearly(run):
    top = _INPUT_BOUND // len(run)
    assert_linear_growth(
        find_security_hazards,
        lambda count: _X36 + run * count,
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over one token and a run of {run!r}",
    )
