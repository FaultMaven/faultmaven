"""#3288: the URL rule strips one of ``_URL_TOKEN_PREFIX_RE``'s case-sensitive
provider prefixes from a credential URL's password and judges what follows
against the shapes' one vocabulary (``_is_placeholder``, #3296 G2b): a
placeholder warns, and anything glued to one errors. A bare prefix (``sk-``)
is judged whole. A token shape that fires inside the same URL is judged by
the token branch (#3293). The one ``<...>`` form is ``<[^<>]*>``: a ``<``
inside one is a secret's (#3296 G2b, decision 3).

Each row records the verdict ``origin/main`` gave it, and G2b's rows the
ruling that moved them."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

pytestmark = pytest.mark.unit

_SED = "sed -E 's|https://[^:]+:[^@]+@|https://***@|' f\n"
_REAL_GHP = "ghp_" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7vW9xY1zA2b3C"


def _verdict(content: str) -> str:
    errors, warnings = find_security_hazards(content)
    return "error" if errors else ("warning" if warnings else "none")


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
    _SED + "git clone -https://u:ghp_" + "X" * 36 + "@h",  # beside a masking sed
    "https://u:sk-proj-" + "x" * 20 + "@h",
    "https://u:sk-ant-xxxxxxxxxxxx@h",
    "https://u:sk-svcacct-xxxxxxxx@h",
    "https://u:github_pat_" + "x" * 20 + "@h",
    "https://u:sq0atp-" + "x" * 20 + "@h",
    "https://u:gho_" + "x" * 20 + "@h",
    "https://u:xoxp-" + "x" * 20 + "@h",
    "https://u:sk_test_" + "x" * 20 + "@h",
    "https://u:ghp_example@h",
    "https://u:ghp_xxxxxxxx==@h",
    # ``your-tokenSecret`` is one ``your-`` form of the vocabulary, as
    # ``https://u:your-tokenSecret@h`` reads (a warning)
    "https://u:ghp_your-tokenSecret@h",
    "https://u:xapp-1-<token>@h",
    "https://u:sk-ant-api03-...@h",
    "https://u:ghp_<token>@h",
    "https://u:ghp_your-token@h",
    "https://u:xoxb-xxxxxxxxxxxx@h",
    "https://u:whsec_xxxxxxxx@h",
    "https://u:\\u0067hp_" + "X" * 36 + "@h",
    '{"url": "https://u:ghp_' + "X" * 36 + '@github.com"}',
]

#: An error before #3296 G2b; a warning since: a listed provider prefix before
#: a whole vocabulary form, the all-letter ``$name`` included (Fable, under
#: the owner's delegation, #3296 comment 7579530409, decision 3 and change 8).
NOW_A_WARNING_G2B = [
    "https://u:pk-$PASS99@h",
    "https://u:sk-*@h",
    "https://u:ghp_$TOKEN@h",
    "https://u:sk-${X}@h",
    "https://u:ghp_$hunter@h",  # the all-letter $name
    "https://u:sk-[hunter2]@h",
    "https://u:sk-ChangeMe@h",
    "https://u:sk-{{token}}@h",
    # the x-oauth-basic user slot reads the same way (#3292)
    "https://ghp_$hunter:x-oauth-basic@github.com",
]

#: A warning before #3296 G2b; an error since: ``<[^<>]*>`` is the shapes' one
#: ``<...>`` form (decision 3 of the ruling above).
NOW_AN_ERROR_G2B = [
    "https://u:<a<b>@h",
    "postgres://app:<a<b>@db",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.<sig<x>",
]

#: main: error; still an error.
STILL_AN_ERROR = [
    f"https://u:{_REAL_GHP}@github.com",
    "https://oauth2:glpat-" + "aB3dE5gH7jK9" + "mN1pQ3rS@gitlab.com/g/p.git",
    "https://u:hunter2@h",
    "https://u:ghp_" + "X1x2X3x4X5x6" + "X7x8X9x0X1x2X3x4X5x6X7x8@h",
    "https://u:apikey123@h",
    _SED + f"git clone -https://u:{_REAL_GHP}@h",  # a real token beside a sed
    _SED + "git clone -https://u:Asia$unrise@h",
    "https://u:sk-@h",  # prefix only: judged whole
    "https://u:apikey@h",
    "https://u:asia@h",
    "postgres://u:pk-@db",
    "https://u:sk-sk-xxxx@h",  # the prefix is stripped once
    "https://u:sk-proj-" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7@h",
    "https://u:sk-ant-api03-" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7@h",
    "https://u:xapp-1-" + "A0123-456-" + "abcdef0123@h",
    f"https://u:\\u0067{_REAL_GHP[1:]}@h",
    f'{{"url": "https://u:{_REAL_GHP}@github.com"}}',
    # a token prefix before a $name read or a star run is a password
    "postgres://app:Asia$unrise@db:5432/app",
    "amqp://guest:apikey$ECRET@mq",
    "https://u:AKIA$SECRET@h",
    # a listed prefix before a vocabulary form glued to anything else
    "https://u:sk-***real@h",
    "https://u:ghp_$TOKEN-real@h",
    "https://u:pk-${TOKEN}real@h",
    "https://u:sk-${X:-hunter2}@h",
    "https://u:ghp_changeme1@h",
    "https://u:sk-$(hunter2)@h",
    # a prefix this rule does not read (keyed word, other case) is a password
    "https://u:apikeyxxxx@h",
    "https://u:GHP_XXXXXXXX@h",
    "https://u:sg.xxxx@h",
    "https://u:xapp-\u0663-xxxxxxxx@h",  # a Unicode digit is no provider's prefix
    "https://u:sk-ant-api\u0660\u0663-xxxxxxxx@h",
    # a remainder that is not wholly one vocabulary form is a password
    "https://u:ghp_xxxxxxxxhunter2@h",
    "https://u:sk-<token>Pr0dPass@h",
    "https://u:ghp_your-tokenS3cret@h",
    "https://u:sk-...hunter2@h",
    # a real body no token shape reads: only CREDENTIAL_URL fires
    "https://u:sk-proj-hunter2@h",
    _SED + "git clone -https://u:sk-proj-hunter2@h",
]

#: main: warning; unchanged.
UNCHANGED_WARNING = [
    "https://user:XXXXXXXX@host",
    "postgres://user:<password>@db",
    "https://u:$TOKEN@h",
    "https://u:${GH_TOKEN}@h",
]


@pytest.mark.parametrize("content", NOW_A_WARNING + NOW_A_WARNING_G2B)
def test_a_placeholder_token_is_a_warning(content):
    assert _verdict(content) == "warning"


@pytest.mark.parametrize("content", STILL_AN_ERROR)
def test_a_real_or_prefix_only_password_stays_an_error(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", NOW_AN_ERROR_G2B)
def test_a_lt_inside_the_lt_form_is_a_secret(content):
    assert _verdict(content) == "error"


@pytest.mark.parametrize("content", UNCHANGED_WARNING)
def test_unchanged_warnings(content):
    assert _verdict(content) == "warning"
