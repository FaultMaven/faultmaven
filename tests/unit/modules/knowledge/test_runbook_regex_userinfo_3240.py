"""#3240: a credential URL whose whole userinfo is a regex (a masking ``sed``,
a ``grep`` for connection strings) holds no credential: a warning, as a
placeholder is, never a block.

The reading is narrow. The password side must be made of regex atoms, one of
them not a backreference, with no literal; a class must be negated over
punctuation and ``\\w`` escapes only, or plain with a named set (a range
starting at ``a``, ``A``, ``0`` or ``1``, a ``\\w`` escape, a POSIX class) and
no two letters or digits outside a range. A letter or digit of any script is
never punctuation. A password that is itself written as such a regex
(``[a-z]+``) is read as one: that is the reading's limit. A real password in
a sed's replacement, raw or in any JSON spelling of ``/``, stays a block: the
regex URL's host swallows the replacement URL's ``scheme:``, and that URL,
read decoded, is judged in its place."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)
from tests.wallclock import assert_linear_growth

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]


def _body(line: str) -> str:
    return f"# Mask credentials\n\nRun:\n\n```bash\n{line}\n```\n"


MASKING = [
    r"sed -E 's|postgres://([^:]+):([^@]+)@|postgres://\1:***@|g' app.log",
    r"sed -E 's#redis://[a-z]+:[^@]+@#redis://***@#' app.log",
    # The escaped form #3237's decoded reading reaches.
    r"""sh -c "sed -E 's|postgres://([^:]+):([^@]+)@|postgres://\1:***@|g' """
    r"""app.log | grep \"ERROR\"" """,
    r"sed 's|postgres://\([^:]*\):\([^@]*\)@|postgres://\1:***@|' app.log",
    r"perl -pe 's{postgres://([^:]+):([^@]+)@}{postgres://$1:***@}g' app.log",
    r"sed -E 's|https://([^:]+):([^@]+)@|https://\1:***@|g' app.log",
    r"grep -E 'mongodb://.*:.*@' app.log",
    r"""grep -E "amqp://\S+:\S+@" app.log""",
    r"""re.sub(r'redis://:(.*)@', 'redis://:***@', line)""",
    # JSON-escaped replacements holding no password.
    r"""{"cmd": "sed 's|https://([^:]+):([^@]+)@|https:\/\/\\1:***@|g'"}""",
    r"""{"log": "{\"cmd\": \"sed 's|https://[^:]+:[^@]+@|https:\/\/***@|g'\"}"}""",
    r"""{"cmd": "sed 's|postgres://([^:]+):([^@]+)@|postgres:\/\/\\1:***@|g'"}""",
]


@pytest.mark.parametrize("line", MASKING)
def test_a_masking_regex_is_a_warning_never_a_block(line):
    errors, warnings = find_security_hazards(_body(line))
    assert errors == []
    assert warnings


#: A userinfo the regex reading admits, each as a URL of its own.
REGEX_USERINFO = [
    "([^:]+):([^@]+)",
    "[^:]+:[^@]+",
    "user:(.*)",
    ".+:.+",
    r"(\w+):(\w+)",
    r"\1:[^@]+",
    "[[:alnum:]]+:[^@]{1,}",
    "(?:[^:]+):(?:[^@]+)",
    "[A-Za-z0-9._-]+:[a-f0-9]{32,}",
]


@pytest.mark.parametrize("userinfo", REGEX_USERINFO)
def test_a_regex_userinfo_holds_no_credential(userinfo):
    errors, warnings = find_security_hazards(
        _body(f"grep -E 'postgres://{userinfo}@db' app.log")
    )
    assert errors == []
    assert warnings


#: A real password in the replacement, past the regex: still refused.
REPLACEMENTS = [
    r"sed -E 's|postgres://([^:]+):([^@]+)@|postgres://\1:hunter2@|g' app.log",
    r"sed -E 's|postgres://[^:]+:[^@]+@|postgres://admin:S3cretPw9@|g' app.log",
    r"sed -E 's|https://[^:]+:[^@]+@|https://admin:S3cretPw9@|g' app.log",
    r"sed -E 's|redis://[^:]+:[^@]+@|redis://:S3cretPw9@|g' app.log",
    # A chain: each regex swallows the next one's scheme; the last is read
    # as a detection of its own.
    "postgres://[^:]+:[^@]+@xpostgres://[^:]+:[^@]+@xpostgres://u:hunter2@db",
    # JSON-escaped replacements: judged on their decoded reading.
    r"""{"log": "{\"cmd\": \"sed 's|https://[^:]+:[^@]+@|https:\/\/admin:hunter2@|g'\"}"}""",
    r"""{"cmd": "sed 's|https://([^:]+):([^@]+)@|https:\/\/\\1:hunter2@|g'"}""",
]


@pytest.mark.parametrize("line", REPLACEMENTS)
def test_a_real_password_in_the_replacement_is_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: The replacement's ``//`` in JSON spellings, raw ``/`` among them, inside a
#: JSON string whose sed is quoted with ``\"``.
SLASHES = [
    "//",
    r"\/\/",
    r"\u002f\u002f",
    r"\u002F\u002F",
    r"/\u002F",
    r"\u002F/",
    r"\/\u002F",
    r"\u002F\/",
]


@pytest.mark.parametrize("scheme", ["https", "redis", "postgres"])
@pytest.mark.parametrize("slashes", SLASHES)
@pytest.mark.parametrize(
    "replacement, real",
    [
        ("admin:hunter2@", True),
        ("\\\\1:hunter2@", True),
        ("\\\\1:***@", False),
        ("***@", False),
    ],
)
def test_an_escaped_replacement_is_judged_decoded(scheme, slashes, replacement, real):
    line = (
        f'{{"cmd": "sed \\"s|{scheme}://[^:]+:[^@]+@|{scheme}:{slashes}'
        f'{replacement}|g\\""}}'
    )
    errors, warnings = find_security_hazards(_body(line))
    assert (bool(errors), bool(warnings)) == (real, not real)


#: Passwords that look like a regex but are not one under the reading: a
#: literal on the password side, a bracketed word (hyphenated or negated, in
#: any script), a range of mixed kinds or out of order, or only
#: backreferences.
LOOK_ALIKES = [
    "app:p@ss(w0rd)",
    "app:[hunter2]x",
    "app:S3cr3t!(x)",
    "app:a.b+c",
    "app:Pa$$[w0rd]+",
    "app:[hunter2]+",
    "app:(secret)+",
    "app:.*x",
    "us[er:pa]ss",
    "app:[^@]+hunter2",
    "app:[hunter-2]+",
    "app:[super-secret]+",
    "app:[my-pass]{2,}",
    "app:[^hunter2]+",
    "app:[z-a]+",
    "app:[a-Z]+",
    r"app:\1",
    r"app:\1\2",
    "app:[^пароль]+",
    "app:[^密码]+",
    r"app:[^\п\а]+",
    "app:[a-zпароль]+",
    "app:[0-9密码]+",
    "app:[^κωδικός]+",
    "app:[a-zçé]+",
]


@pytest.mark.parametrize("scheme", ["postgres", "redis", "https"])
@pytest.mark.parametrize("userinfo", LOOK_ALIKES)
def test_a_password_look_alike_is_refused(scheme, userinfo):
    errors, _warnings = find_security_hazards(
        _body(f"export URL={scheme}://{userinfo}@db/x")
    )
    assert errors


def test_a_password_of_backreferences_alone_is_refused():
    errors, _warnings = find_security_hazards(_body(r"export URL=redis://:\1\2@db"))
    assert errors


#: Stated limits: these masking forms are still refused, as before #3240.
#: The first's URL runs on through the replacement (``\1:***@``), so its
#: userinfo is no regex; the second's ``\K`` and lookahead are no regex
#: atoms. A runbook writes them another way.
LIMITS = [
    r"sed -E 's|(postgres://[^:]+):[^@]+@|\1:***@|g' app.log",
    r"grep -oP 'mysql://\w+:\K[^@]+(?=@)' app.log",
]


@pytest.mark.parametrize("line", LIMITS)
def test_the_stated_limits_are_still_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: The gate's input bound, in characters (``runbook_gate``).
_INPUT_BOUND = 100_000
#: Hostile userinfos: a run of atoms that fails at its end, on either side; a
#: class left open; a chain of swallowed schemes, raw and escaped; regex URLs
#: followed by ``//`` with and without a separator after. A grammar whose
#: alternatives overlap (``[^a-z]`` read as both negated and ranged) is
#: exponential in the first row, one that retries an open class from each of
#: its characters is quadratic in the open-class rows, and a re-read window
#: that misses a spelling of the separator is quadratic in the ``\u002f`` row.
_GROWTH_UNITS = [
    ("postgres://u:", "[^a-z]+", "!@db/x"),
    ("postgres://u:", "[^:]+", "!@db/x"),
    ("postgres://", "[^:]+", "!:x+@db/x"),
    ("https://u:", "([^@]+)", "!@db/x"),
    ("postgres://u:", "[a-zA-Z0-9a-fA-F0-7]+", "!@db/x"),
    ("postgres://u:", "\\1", "@db/x"),
    ("postgres://u:[", "a-", "@db/x"),
    ("postgres://u:[", "a-a", "+@db/x"),
    ("postgres://u:[^", ":", "@db/x"),
    ("", "postgres://[^:]+:[^@]+@x", ""),
    ('{"c": "', "https://[^:]+:[^@]+@xhttps:\\/\\/[^:]+:[^@]+@x", '"}'),
    ("", "https://[^:]+:[^@]+@x//", ""),
    ('{"c": "\\"', "https:\\u002f\\u002f[^:]+:[^@]+@x//", '\\""}'),
    ("https://[^:]+:[^@]+@x//", "a", ""),
    ('{"c": "\\"https://[^:]+:[^@]+@x//', "a", '\\""}'),
]


@pytest.mark.performance  # a real-timing growth check (#2090)
@pytest.mark.parametrize("head, unit, tail", _GROWTH_UNITS)
def test_judging_a_regex_userinfo_grows_linearly(head, unit, tail):
    top = _INPUT_BOUND // len(unit)
    assert_linear_growth(
        find_security_hazards,
        lambda count: _body(f"{head}{unit * count}{tail}"),
        small=top // 64,
        max_escalations=0,
        undecided_repeats=2,
        label=f"find_security_hazards over a userinfo run of {unit!r}",
    )
