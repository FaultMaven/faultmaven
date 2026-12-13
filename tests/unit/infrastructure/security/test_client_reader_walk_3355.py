"""#3355: the client reader's walk memo (``_reads_on``, ``_walk_memo`` in
``secret_patterns.py``) only skips attempts the reader fails, so every span
is the reader's own. Off (main's drivers), as shipped, and forced on for every
text, the drivers find the same spans. The cost it removes is pinned by the
``client-redirect-*`` shapes in ``test_secret_patterns_1980.py``.
"""

from __future__ import annotations

import json

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
)
from tests.eval.secret_grammar.grammar_bar import fuzz

pytestmark = [pytest.mark.unit, pytest.mark.security]

#: The client reader's rows from #3355's issue, rulings and reviews.
_ROWS = [
    'mysql -u root "unclosed -pS3cret',
    """mysql "-p'no way out' -pOther db""",
    "{\"log\":\"command: ['mysqldump' , '-u' , '-p`mysql -p<x>`' , "
    "'-p$(mysql -p$(cat mysql))' , '$(mysql -pQ@t^MeuJv9)x)' , '-p$(cat /x)' , "
    "'-pQW6vW9']\"}",
    "[mysql, -p$(mysql -p'QC0'), -p$(cat mysql), -pX]",
    'mysql -e "token: x" " -pS3cret',
    'mysql "PASSWORD=x" " -phunter2',
    "mysql -e 'token: x' ' -pS3cret",
    'mysql -e "x" " -pS3cret',
    "mysql -p3306 -pS3cret",
    "mysql -p[REDACTED] -pS3cret db",
    "mysql -pX$(echo 'a)b') -p'Q r'",
    'mysqldump -u root mysql"<x.sql" -p"Q r" db " -pA',
    'mysqldump -u root mysql"<x.sql" -p"Q r" db',
    "mysql -p$(cat /x)S3cret db",
    'mysql "-p "-p -p$(cat /x)S3cret -p"Q \\\nr"',
    "mysql -p$(cat\\\n/x)S3cret db",
    '"a mysql"<x x mysql"<x "-p ) -p"Q r" $(mysql',
    'mysql -u PASSWORD="q r" "-p "-p \\\nsecret\\": -pno! \\\r\n-pno! '
    '-p"$(cat /x)" <dump.sql',
    'mysql "-p \\\r\n-p"$(cat /x)" -p\\\\\\"correct x"',
    """x mysql"<x mysql">out -pZ] x" -p'no way' password=y mysql">out "-p""",
    '[mysql, -u, "root, -pS3cret]',
    "[mysql, -p$(echo S3cret[REDACTED])]",
    'mysqldump mysqldump "a b" ) -u x mysql"<x | "-p -p"Q r"',
]


def _escaped(text: str, depth: int) -> str:
    for _ in range(depth):
        text = json.dumps(text)[1:-1]
    return text


def _texts() -> list:
    """The rows at JSON depths 0-2 and generated command lines (the bar's
    ``commands`` and ``continued``, which hold those depths too), each also
    behind an `İ`: it lower-cases to two characters, so no trigger index is
    built and the reader is scanned over the whole text (``_finditer``)."""
    families = fuzz(3355, 600)
    texts = [_escaped(row, depth) for row in _ROWS for depth in range(3)]
    texts += families["commands"] + families["continued"]
    return texts + ["İ " + text for text in texts]


_TEXTS = _texts()
_MEMO = secret_patterns._walk_memo


@pytest.mark.parametrize("name", ["secret", "sanitizer"])
def test_the_walk_memo_changes_no_span(monkeypatch, name):
    """Spans and types, the memo off (``_walk_memo`` gives None), as shipped
    (on where a hit is a start ``_N`` does not stop at), and forced on for
    every text: identical on every text. The sample holds such starts, and
    the reader reads values in it."""
    patterns = SECRET_PATTERNS if name == "secret" else SANITIZER_PATTERNS

    def spans() -> list:
        return [
            [(s.start, s.end, s.entity_type) for s in find_redaction_spans(t, patterns)]
            for t in _TEXTS
        ]

    shipped = spans()
    monkeypatch.setattr(secret_patterns, "_walk_memo", lambda *args: None)
    off = spans()
    monkeypatch.setattr(
        secret_patterns,
        "_walk_memo",
        lambda pattern, text, hits=None: _MEMO(pattern, text),
    )
    forced = spans()
    differ = [t for t, a, b, c in zip(_TEXTS, off, shipped, forced) if not a == b == c]
    assert differ == [], differ[:3]
    unstopped = [t for t in _TEXTS if secret_patterns._UNSTOPPED_RE.search(t)]
    assert len(unstopped) > 500, len(unstopped)
    assert sum(any(s[2] == "PASSWORD" for s in spans) for spans in off) > 500
