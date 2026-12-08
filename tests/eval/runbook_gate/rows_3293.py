"""The gate rows of the closed PR #3295 (branch ``fix/3293-token-run``), kept
as data for the direction fuzz (#3296 G1): ``direction_fuzz`` records the
verdict ``main``'s gate gives each one and refuses a move. The list names are
the directions #3293 intends, not what the gate does: #3293 is not fixed.
Real-shaped literals are written in pieces."""

# fmt: off
_X36 = "ghp_" + "x" * 36
_REAL_GHP = "ghp_" + "aB3dE5gH7jK9" + "mN1pQ3rS5tU7vW9xY1zA2b3C"
_REAL_KEY = "AbCdEf0123" + "456789GhIjKlMn"
_GLUED = "$uper" + "S3cret"
_PASS = "Pr0d" + "Passw0rd"
_AWS = "aws_secret_access_key=" + "x" * 40
_DISCORD = "https://discord.com/api/webhooks/" + "123456/" + "x" * 30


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

# fmt: on

ROWS = {
    name: rows
    for name, rows in (
        ("GLUED_LITERAL_NOW_AN_ERROR", GLUED_LITERAL_NOW_AN_ERROR),
        ("BARE_PREFIX_NOW_AN_ERROR", BARE_PREFIX_NOW_AN_ERROR),
        ("LONG_RUN_NOW_AN_ERROR", LONG_RUN_NOW_AN_ERROR),
        ("AWS_GLUED_NOW_AN_ERROR", AWS_GLUED_NOW_AN_ERROR),
        ("PLACEHOLDER_COST_NOW_AN_ERROR", PLACEHOLDER_COST_NOW_AN_ERROR),
        ("NOW_A_WARNING", NOW_A_WARNING),
        ("STILL_A_WARNING", STILL_A_WARNING),
        ("STILL_NO_FINDING", STILL_NO_FINDING),
        ("STILL_AN_ERROR", STILL_AN_ERROR),
    )
}
