"""#3229, the remainder: a key a value run swallowed, written with JSON-escaped
quotes (``{"log":"db_password=abc,\\"password\\": \\"hunter2\\" ok"}``), is a
key only in the decoded text, so the raw view (``_swallowed``) never read it.

Each decoded level is now read by the same view (``_swallowed_decoded``), and
what it adds is mapped back to the raw text and merged once, after the
reading of ``9b3961a0`` (main's spans and the raw view's), never fed into a
round. Main's reading here is ``_swallowed(text, patterns, _find(text,
patterns, 0))``, the decoded pass off; the refactor that shares the view's
union and the decoded mapping is pinned span for span against that reading
as #3231 changed it (``test_the_reading_without_the_decoded_view_is_pinned``)."""

from __future__ import annotations

import hashlib
import json
import random

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.redaction import DataSanitizer
from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services.preparation import (
    redact_sensitive_content,
)
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes
from tests.unit.infrastructure.security.test_decoded_reading_3212 import _corpus
from tests.unit.infrastructure.security.test_swallowed_keys_3229 import _swallowing

pytestmark = [pytest.mark.unit, pytest.mark.security]

_SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
_SEEDS = (1, 2, 3)


@pytest.fixture(scope="module")
def sanitizer() -> DataSanitizer:
    return DataSanitizer()


def _covered(spans, text: str) -> set:
    """The positions ``spans`` cover, each span inside ``text``, in order,
    apart: a position set alone misses a span at -1 or past the end."""
    assert all(0 <= s.start < s.end <= len(text) for s in spans)
    assert all(a.end <= b.start for a, b in zip(spans, spans[1:]))
    return {i for s in spans for i in range(s.start, s.end)}


def _spans(text: str, patterns) -> list:
    """``find_redaction_spans``, each span inside ``text``, in order, apart."""
    spans = find_redaction_spans(text, patterns)
    assert all(0 <= s.start < s.end <= len(text) for s in spans)
    assert all(a.end <= b.start for a, b in zip(spans, spans[1:]))
    return spans


def _main(text: str, patterns) -> list:
    """The reading of ``9b3961a0``: this tree without the decoded view."""
    return secret_patterns._swallowed(
        text, patterns, secret_patterns._find(text, patterns, 0)
    )[0]


def _wrap(inner: str, depth: int) -> str:
    """``inner`` as a JSON log line's ``log`` value, ``depth`` levels deep."""
    for _ in range(depth - 1):
        inner = json.dumps({"msg": inner})
    return json.dumps({"log": inner})


# --- the escaped corpus: glued keys, JSON-encoded 1-4 deep --------------------

_KEYS = ["password", "db_password", "token", "secret", "api_key", "PGPASSWORD", "pwd",
         "failed_password", "password2", "old_password", "Authorization", "SECRET_KEY",
         "aws_secret_access_key", "İpassword", "密码password",
         "clientSecret"]  # fmt: skip
_SEPS = ["=", ": ", ":", " = ", '": ', "=>", " ", "= ", '="', ': "', '\\": \\"',
         '\\":\\"', "\\u0022: \\u0022", '\\\\\\": \\\\\\"']  # fmt: skip
_ATOMS = ["no", "yes", "true", "null", "0", "1234", "${X}", "<pw>", "{{", "way",
          "hunter2", "S3cret!", "***", "?", "n/a", "3306", "/home/app", ":pwd", "%s",
          "a", "x1", "abc", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
          "postgres://u:pw9x@db/x", "redis://:hunter2pw@cache:6379",
          "https://user:pw@h.example/x", "10.0.0.5",
          "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij", "AKIAIOSFODNN7EXAMPLE",
          "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "mysql", "-phunter2", '-p"', "-p",
          "[REDACTED:password]", "<PASSWORD_ab12cd34>", "Bearer",
          "Bearer abcdef0123456789abcdef", "a b", "İ", "密",
          "xoxb-1234-5678-abcdef"]  # fmt: skip
_GLUE = ["", " ", " ", '"', "'", ",", ",", ";", ";", "&", "|", ".", ")", "}", "]", "\n",
         '\\"', '\\"', "\\n", "\\t", "\\r", ": ", "=", "`", "{", "[", "(", "?", "/",
         "\\\\", "\\/", "\\u0022", "\\u000a", "%0A", '\\\\\\"', '","',
         '\\",\\"']  # fmt: skip
_PRE = ["", "", "", "mysql -u root ", '{"', "- ", "export ", "--", "10.0.0.5",
        '{"cmd": "', '{"log":"', 'sh -c "', '","b":"', '"}{"m":"', '\\"',
        'curl -H \\"Authorization: ']  # fmt: skip
_OPEN = ['{"log":"', '"', '{"a":"x","m":"', ' "', 'k="', "", '{"msg":"{\\"log\\":\\"']
_CLOSE = ['"}', '"', '",', '" ', "", '\\"}"}']


def _escaped(seed: int, n: int = 500) -> list:
    """Keys glued after values (``_swallowing``'s shape), JSON-encoded one to
    four levels deep, a fifth with ``\\u`` escapes, side by side in literals."""
    rng, out = random.Random(f"3229-escaped-{seed}"), []

    def inner() -> str:
        parts = []
        for _ in range(rng.randint(1, 4)):
            parts.append(rng.choice(_PRE) + rng.choice(_KEYS) + rng.choice(_SEPS))
            for _ in range(rng.randint(1, 5)):
                parts.append(rng.choice(_GLUE) + rng.choice(_ATOMS))
            parts.append(rng.choice(_GLUE) + rng.choice(_GLUE))
        return "".join(parts)

    def encoded(text: str, depth: int) -> str:
        for _ in range(depth):
            text = json.dumps(text, ensure_ascii=rng.random() < 0.2)[1:-1]
        return text

    for _ in range(n):
        if rng.random() < 0.15:
            out.append(inner())
            continue
        parts = []
        for _ in range(rng.randint(1, 3)):
            depth = rng.choice([1, 1, 1, 2, 2, 3, 4])
            body = encoded(inner(), depth)
            if rng.random() < 0.2:
                body = encoded(inner(), depth - 1) + rng.choice(_GLUE) + body
            parts.append(rng.choice(_OPEN) + body + rng.choice(_CLOSE))
        out.append(rng.choice(["", "", "", " ", "\n", ",", '","']).join(parts))
    return out


def _texts(seed: int) -> list:
    return _escaped(seed) + _corpus(seed)[::4] + _swallowing(seed, 150)


# --- the refactor: without the decoded view, 9b3961a0's reading -------------

#: SHA-256 of every span (start, end, type) of ``_main`` and of
#: ``_decoded_candidates(text, patterns, 0)`` over ``_texts(1)``, captured by
#: running the module, never typed: ``9b3961a0``'s reading as #3231 changed
#: it, a quoted value no longer exempt by its first word: run both ways, 18
#: of the 1,000 texts read differently and none loses a character. #3272's
#: judge moves 121 more (run both ways): each character no longer covered is
#: a delimiter, or a value now judged whole as exempt (`null` or `$1` before
#: a backtick or closing punctuation, `[1, 2]` under a count-guarded key, a
#: mark). A
#: candidate's rank, after every pattern (``len(patterns)``), is left out: an
#: added pattern moves it (#3174). #3291's glued scheme retypes one text's
#: span (`?.https://user:pw@h…`, PASSWORD to CREDENTIAL_URL), every character
#: still covered. #3303 ends a URL span at the userinfo's last ``@``, the host
#: in clear (run both ways): 171 texts read differently, 11 gaining
#: characters. Each character no longer covered is a host (110 texts), what
#: main's host run read past the host (50), a query after a slashless host
#: (L2, 2), or a delimiter or key that run had swept into a keyed run (8). In
#: one of those 8, a ``failed_password`` value main read only in a masked
#: round after that run is no longer read; neither grammar reads it without
#: the URL before it. #3272's opened string and JSON member literal read 57
#: texts differently (run both ways), 46 gaining characters. In 11 a
#: character is no longer covered: a delimiter (6 texts), or what main's run
#: read past a string's close, the next member's key or a word before it (5).
#: #3508's YAML plain extent reads 3 texts differently (run both ways), each
#: gaining characters and none losing one.
_WITHOUT_THE_DECODED_VIEW = {
    "secret": (
        "0872d777fd638796b0db260ff031180e5476dc64ba717d1938c2ca900b8bdbd2",
        "44f6313196843c6f11328a1eed7981bd7bb4838dce27f2b070763f9ac1b579a1",
    ),
    "sanitizer": (
        "cb8ebaa7a3f988c45b06a9c8bd83629eb0fb1d87242affd738210d80507332b4",
        "fbc6965678033d9dfce7ea9a01328ba8bd2d17ebf7719e8f14dd029d2c879111",
    ),
}


def _digest(rows) -> str:
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_reading_without_the_decoded_view_is_pinned(name):
    """``_swallowed`` and ``_decoded_candidates`` share their union and their
    mapping with the decoded view; this pins their reading as #3231 and
    #3272 changed it. #3231's texts read differently from ``9b3961a0``'s all
    gain characters (both readings run, in #3280's review); #3272's are
    counted above."""
    patterns, texts = _SETS[name], _texts(1)
    spans = [
        [(s.start, s.end, s.entity_type) for s in _main(t, patterns)] for t in texts
    ]
    read = [secret_patterns._decoded_candidates(t, patterns, 0) for t in texts]
    assert {c[2] for found in read for c in found} == {len(patterns)}
    candidates = [[c[:2] + c[3:] for c in found] for found in read]
    assert (_digest(spans), _digest(candidates)) == _WITHOUT_THE_DECODED_VIEW[name]


# --- P1: never less than 9b3961a0, its types standing -----------------------


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_every_character_9b3961a0_covers_stays_covered(name, seed):
    """And a span holding one of its spans keeps that span's type. The
    decoded view fed into the raw view's round loses characters here; fed
    into main's decoded rounds, it changes main's reading, which the refactor
    pin above catches."""
    patterns = _SETS[name]
    lost, retyped, added = [], [], 0
    for text in _texts(seed):
        main, new = _main(text, patterns), _spans(text, patterns)
        if _covered(main, text) - _covered(new, text):
            lost.append(text)
        added += bool(_covered(new, text) - _covered(main, text))
        for span in new:
            held = [m for m in main if span.start <= m.start and m.end <= span.end]
            if held and held[0].entity_type != span.entity_type:
                retyped.append(text)
    assert lost == []
    assert retyped == []
    assert added >= 5  # the decoded view reads something in each corpus


#: A decoded view span joining two of 9b3961a0's spans (a password, then a
#: bearer token): typed against ``_find``'s spans it took the token's type.
_BRIDGE = 'password:\\passwd: \\\\\\"Bearer 456789ab\\\\\\"'


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_span_holding_a_9b3961a0_span_keeps_its_type(name):
    patterns = _SETS[name]
    main, new = _main(_BRIDGE, patterns), _spans(_BRIDGE, patterns)
    assert _covered(main, _BRIDGE) < _covered(new, _BRIDGE)
    assert [(s.end - s.start, s.entity_type) for s in new] == [
        (len("\\passwd:"), "PASSWORD"),
        (len('\\\\\\"Bearer 456789ab'), "PASSWORD"),  # the first it holds
    ]


#: A text that starts inside a literal: a decoded view span starting at 0
#: once took ``-1`` (``-0`` read as an end), and the whole text stayed in clear.
#: The raw view now reads the blank between the escaped quotes itself
#: (#3272), so both views end at 65.
_AT_ZERO = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij.passwd=passwd:\\" \\"'


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_span_at_the_texts_start_stays_inside_it(name):
    patterns = _SETS[name]
    main, new = _main(_AT_ZERO, patterns), _spans(_AT_ZERO, patterns)
    assert [(s.start, s.end) for s in main] == [(0, 65)]
    assert [(s.start, s.end, s.entity_type) for s in new] == [(0, 65, "JWT_TOKEN")]


# --- P2: the remainder is read ----------------------------------------------

_SWALLOWED = 'db_password=abc,"password": "hunter2" ok'

READ = [
    *(_wrap(_SWALLOWED, depth) for depth in (1, 2, 3, 4)),
    _wrap('token=x1;"token": "hunter2"', 2),
    '{"log":"db_password=abc,\\"pass\\u0077ord\\": \\"hunter2\\" ok"}',  # \u-built
    _wrap('db_password=密,"password": "hunter2" ok', 1),  # CJK
    _wrap('db_password=İ,"password": "hunter2" ok', 1),  # İ
    _wrap('password=a,"password": "hunter2"', 1),  # short values
    _wrap('password=a,token=b;"password": "hunter2" ok', 1),  # a chain
    # Two literals: the view reads the second, after a span that runs to the
    # first's end, and maps nothing across ``_BETWEEN``.
    json.dumps({"a": 'password=x"y', "b": _SWALLOWED}),
    # A glued key starting a value whose own value is quoted: the second view
    # reads it (#3311).
    _wrap('db_password=abc.password": "hunter2" ok', 1),
    _wrap('db_password=abc_password": "hunter2" ok', 2),
]


@pytest.mark.parametrize("text", READ)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_swallowed_key_in_an_escaped_literal_is_read(name, text):
    patterns = _SETS[name]
    main, new = _main(text, patterns), _spans(text, patterns)
    secret = text.rindex("hunter2")
    assert not any(s.start <= secret < s.end for s in main)  # 9b3961a0 left it
    assert any(s.start <= secret < s.end for s in new)
    # Only literal bodies are added: no quote that opens or closes one.
    assert all(
        text[i] != '"' or text[i - 1] == "\\"
        for i in _covered(new, text) - _covered(main, text)
    )


@pytest.mark.parametrize(
    "text",
    [
        _SWALLOWED,  # the raw twin: the raw view reads it
        "db_password=abc,password: hunter2 ok",
        _wrap('{"password": "hunter2"}', 2),  # one key: the decoded reading
    ],
)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_text_the_decoded_view_adds_nothing_to_reads_as_9b3961a0(name, text):
    patterns = _SETS[name]
    assert _spans(text, patterns) == _main(text, patterns)


@pytest.mark.parametrize(
    "text",
    [
        # A literal holding no ``\\"`` is never decoded, as on 9b3961a0: a key
        # quoted only by ``\\u0022`` stays in clear.
        '{"log":"db_password=abc,\\u0022password\\u0022: \\u0022hunter2\\u0022 ok"}',
    ],
)
@pytest.mark.parametrize("name", sorted(_SETS))
def test_the_stated_limits_read_as_9b3961a0(name, text):
    patterns = _SETS[name]
    assert _spans(text, patterns) == _main(text, patterns)


# --- P3: a second pass changes nothing ---------------------------------------

#: A decoded view span (the blank) glued to one of 9b3961a0's spans joined
#: it. The raw view now reads the blank itself, between escaped quotes
#: (#3272): two touching spans, as ``_merge`` keeps them, which the decoded
#: view leaves as they are, and a second pass changes nothing.
_BS = "\\" * 15
_TOUCHING = "PASSWORD" + _BS + '":?password: ' + _BS + '" ' + _BS + '"' + "\\" * 3 + '"'


def test_a_second_pass_changes_nothing_on_either_replace_shape(sanitizer):
    """The sanitizer's keyed ``<TYPE_digest>`` (``redaction.py``) and the
    knowledge marker ``[REDACTED:type]`` (``preparation.py``)."""
    changed = []
    for text in [*_escaped(1), *READ, _TOUCHING, _AT_ZERO]:
        _spans(text, SECRET_PATTERNS), _spans(text, SANITIZER_PATTERNS)
        for path in (
            lambda x: sanitizer.apply_regex_redaction(x, {}),
            lambda x: redact_sensitive_content(x)[0],
        ):
            once = path(text)
            if path(once) != once:
                changed.append(text)
    assert changed == []


@pytest.mark.parametrize("name", sorted(_SETS))
def test_a_span_touching_a_9b3961a0_span_reads_as_the_raw_view(name):
    patterns = _SETS[name]
    main, new = _main(_TOUCHING, patterns), _spans(_TOUCHING, patterns)
    assert new == main
    assert _TOUCHING[new[-1].start : new[-1].end] == " " == _TOUCHING[52]
    assert new[-2].end == new[-1].start
    assert failing_shapes(_TOUCHING, patterns, redact_spans) == []


# --- P4: cost ----------------------------------------------------------------


def _reads(text: str, monkeypatch, read=None) -> list:
    calls, original = [], secret_patterns._read

    def counted(*args):
        calls.append(len(args[0]))
        return original(*args)

    monkeypatch.setattr(secret_patterns, "_read", counted)
    (read or find_redaction_spans)(text, SANITIZER_PATTERNS)
    monkeypatch.setattr(secret_patterns, "_read", original)
    return calls


@pytest.mark.parametrize(
    "text",
    [
        _wrap('{"password": "hunter2"}', 1),  # a one-key JSON log line
        _wrap('{"password": "hunter2", "user": "bob"}', 3),
        _wrap("password=hunter2 a,b,c", 2),
        # ``\\u`` escapes, one to four levels deep: each level is still opened.
        *(
            _wrap('{"password": "h\u00e9", "user": "r\u00e9mi"}', d)
            for d in (1, 2, 3, 4)
        ),
    ],
)
def test_a_text_with_one_decoded_key_takes_no_extra_read(text, monkeypatch):
    assert _reads(text, monkeypatch) == _reads(text, monkeypatch, _main)


@pytest.mark.parametrize("depth", [1, 2, 3, 4])
def test_the_extra_reads_are_bounded_by_depth(depth, monkeypatch):
    """At each level the view takes, one ``_find`` of that level (which reads
    it and each level below it once) and one view read: d(d+3)/2 extra reads
    at depth d, at most 14 (``_DECODED_LEVELS``), not growing with length."""
    for inner in (_SWALLOWED, _SWALLOWED * 40):
        text = _wrap(inner, depth)
        extra = len(_reads(text, monkeypatch)) - len(_reads(text, monkeypatch, _main))
        assert extra == depth * (depth + 3) // 2


def test_decoding_kept_keeps_an_open_cache(monkeypatch):
    """The runbook gate reads one body by each shape inside one
    ``decoding_kept``: a second reading there decodes nothing again, the
    view's own levels included."""
    text, decoded = _wrap(_SWALLOWED, 3), []
    decoding = secret_patterns._decoding
    monkeypatch.setattr(
        secret_patterns, "_decoding", lambda t: decoded.append(t) or decoding(t)
    )
    with secret_patterns.decoding_kept():
        find_redaction_spans(text, SECRET_PATTERNS)
        assert len(decoded) >= 3  # each level once
        decoded.clear()
        find_redaction_spans(text, SECRET_PATTERNS)
        assert decoded == []
