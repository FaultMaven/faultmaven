"""#3240: a credential URL whose whole userinfo is a regex (a masking ``sed``,
a ``grep`` for connection strings) holds no credential: a warning, as a
placeholder is, never a block. The password side must be wholly regex atoms,
so a real password holding a bracket, a parenthesis or punctuation stays a
block, and so does a real password in a sed's replacement, which the regex
URL's host swallows the scheme of."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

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
    r"\1:\2",
    "[[:alnum:]]+:[^@]{1,}",
    "(?:[^:]+):(?:[^@]+)",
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
]


@pytest.mark.parametrize("line", REPLACEMENTS)
def test_a_real_password_in_the_replacement_is_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors


#: Passwords that look like a regex: a literal anywhere on the password side,
#: or a bracketed word, keeps them credentials.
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
]


@pytest.mark.parametrize("scheme", ["postgres", "https"])
@pytest.mark.parametrize("userinfo", LOOK_ALIKES)
def test_a_password_look_alike_is_refused(scheme, userinfo):
    errors, _warnings = find_security_hazards(
        _body(f"export URL={scheme}://{userinfo}@db/x")
    )
    assert errors


#: Stated limits: these masking forms are still refused. The first's URL runs
#: on through the replacement (``\1:***@``), so its userinfo is not a regex;
#: the second's ``\K`` and lookahead are no regex atoms. A runbook writes them
#: another way.
LIMITS = [
    r"sed -E 's|(postgres://[^:]+):[^@]+@|\1:***@|g' app.log",
    r"grep -oP 'mysql://\w+:\K[^@]+(?=@)' app.log",
]


@pytest.mark.parametrize("line", LIMITS)
def test_the_stated_limits_are_still_refused(line):
    errors, _warnings = find_security_hazards(_body(line))
    assert errors
