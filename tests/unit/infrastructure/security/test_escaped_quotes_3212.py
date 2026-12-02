"""#3212: the secret grammar reads a JSON-escaped quote (1 to 7 backslashes,
then `"`) as a quote at the key and the value on every keyed scope, so a JSON
log holding JSON keeps no keyed secret in clear. The rules are the plan's on
the issue (A1-A7, B1-B4); these tests pin what they read. ``main`` is
a63b67d11: its spans are captured in ``secret_spans_on_main_3212.json`` by
running that commit's grammar, never typed, keyed by CRC-32."""

from __future__ import annotations

import json
import pathlib
import random
import re
import zlib

import pytest

from faultmaven.infrastructure.security.secret_patterns import (
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    find_redaction_spans,
    redact_spans,
)
from tests.unit.infrastructure.security.test_secret_patterns_1980 import (
    _JWT,
    _SK,
    NEGATIVE,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

BS = "\\"
_ON_MAIN = json.loads(
    pathlib.Path(__file__).with_name("secret_spans_on_main_3212.json").read_text()
)
_B64 = "dXNlcjpwYXNz" + "d29yZDEyMw=="
_AWS = "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEYAB"


def _values(text: str, patterns=SECRET_PATTERNS) -> list:
    return [text[s.start : s.end] for s in find_redaction_spans(text, patterns)]


def _covered(text: str, patterns=SANITIZER_PATTERNS) -> set:
    return {
        i for s in find_redaction_spans(text, patterns) for i in range(s.start, s.end)
    }


def _nest(obj, depth: int, **dumps) -> str:
    """``obj`` as JSON, then held as a string ``depth`` times, as a container
    log writes a JSON line."""
    text = json.dumps(obj, **dumps)
    for _ in range(depth):
        text = json.dumps({"log": text})
    return text


_COMPACT = {"separators": (",", ":")}

#: (text, the spans read). The issue's leak at depths 1-3, compact and
#: indented, each secret alone with its quote tokens in clear.
POSITIVE = [
    *[
        (
            _nest({"password": "hunter2", "secretId": "abc-123"}, d),
            ["hunter2", "abc-123"],
        )
        for d in (1, 2, 3)
    ],
    *[
        (
            _nest({"password": "correct horse battery", "user": "bob"}, d, indent=2),
            ["correct horse battery"],
        )
        for d in (1, 2, 3)
    ],
    (
        _nest({"api_key": "k-1", "token": "t-2", "password2": "p 3"}, 1),
        ["k-1", "t-2", "p 3"],
    ),
    (r"db_password: \"hunter2\"", ["hunter2"]),
    # An escaped quote inside the value is part of it.
    (_nest({"password": 'hun"ter2'}, 1), [r"hun\\\"ter2"]),
    (_nest({"Authorization": "Basic " + _B64}, 1), [_B64]),
    # A3: a scalar member ends at the next member, which is read on its own
    # (main read `true,"password":"correct` and left ` horse` in clear).
    ('{"token":true,"password":"correct horse"}', ["correct horse"]),
    (_nest({"token": None, "password": "a b"}, 2, **_COMPACT), ["a b"]),
    # B2: a flat array member is one span, never exempt. Its stand-in is no
    # member value, so the masked round reads on over the next member, as main
    # read it in its first round.
    ('{"token":[1,2]}', ["[1,2]"]),
    ('{"token":[1,2],"password":"a b"}', ['[1,2],"password":"a b"}']),
    (
        _nest({"refresh_token": ["x y"], "msg": "token: hunter2"}, 1),
        [r"[\"x y\"]", 'hunter2\\"}"}'],
    ),
]


@pytest.mark.parametrize("text,values", POSITIVE)
def test_an_escaped_quote_is_a_quote_at_the_key_and_the_value(text, values):
    assert _values(text) == values


def test_an_escaped_aws_secret_key_is_read():
    text = _nest({"aws_secret_access_key": _AWS}, 1)
    assert set(range(text.index(_AWS), text.index(_AWS) + len(_AWS))) <= _covered(text)


#: Values the whole-value exemptions now cover (#3212's first table): a
#: placeholder or reference between escaped quotes, a status word, an empty
#: value, a count before a backtick or as a member.
@pytest.mark.parametrize(
    "text",
    [
        r"db_password: \"<DB_PASS>\"",
        r"db_password: \"${DB_PASS}\"",
        r"{\"password\": null}",
        r"{\"user\": \"bob\", \"password\": \"\"}",
        r"{\"token_type\": \"Bearer\"}",
        "the `failed_password: 0` counter",
        _nest({"failed_password": 0, "token": None, "secret": True}, 1, **_COMPACT),
    ],
)
def test_a_value_an_exemption_covers_is_not_redacted(text):
    assert _values(text) == []


#: The stated limits, read as pinned: past 7 backslashes the token is no
#: quote (R2); a value ending in a backslash at depth runs on (A1); a
#: backtick-wrapped value is no quoted one (A6); an escaped newline inside an
#: unquoted run is part of it (B1); a nested member value is read as main read
#: it (B2); a bare quote's backslash escapes as before (A1); the MySQL family
#: reads as main (R1).
@pytest.mark.parametrize(
    "text,values",
    [
        ("password: " + BS * 8 + '"x y' + BS * 8 + '"', [BS * 8 + '"x']),
        (r"{\"password\": \"ends in slash\\\\\"}", [r"\"ends"]),
        ("password: `${DB_PASS}`", ["`${DB_PASS}`"]),
        (r"password: ${X}\nhunter2", [r"${X}\nhunter2"]),
        (r"password: ${X}\\nhunter2", [r"${X}\\nhunter2"]),
        ('{"token":{"a":[1]},"password":"x y"}', ['{"a":[1]},"password":"x y']),
        ('{"password": "my pass\\\\"}', ["my pass\\\\"]),
        (r'{"cmd": "mysql -p\"3306 S3cret\" db"}', [r"\"3306 S3cret\""]),
    ],
)
def test_the_stated_limits_read_as_pinned(text, values):
    assert _values(text) == values


def test_the_mysql_family_is_mains():
    sources = [p.regex.pattern for p in SECRET_PATTERNS if p.then is not None]
    assert [f"{zlib.crc32(s.encode()):08x}" for s in sources] == _ON_MAIN["mysql"]


def _corpus() -> list:
    """This module's texts, and every negative line escaped once and twice
    and held in a JSON string at depths 1 and 2."""
    return [t for t, _ in POSITIVE] + _escaped_negatives()


def _escaped_negatives() -> list:
    return [
        form
        for line in NEGATIVE
        for form in (
            json.dumps(line)[1:-1],
            json.dumps(json.dumps(line))[1:-1],
            json.dumps({"log": line}),
            json.dumps({"log": json.dumps({"msg": line})}),
        )
    ]


#: Texts where a character main covered is no longer covered, other than a
#: quote token around a value (A5 i), each for its reason.
_NOW_EXEMPT = {
    '{"token":true,"password":"correct horse"}': "A3: `true` is a status word (ii)",
    '{"token":[1,2]}': "B2: the member ends at its closing bracket",
}
_TOKEN = re.compile(r'(?<!\\)\\{1,7}"|["\']')


@pytest.mark.parametrize("name", ["secret", "sanitizer"])
def test_every_character_main_covered_is_still_covered(name):
    """A5 over the corpus: a positive text loses only quote tokens and its
    stated exemption, and no escaped negative line gains a character. An
    escaped negative line may lose one: it now reads as the line itself does,
    which ``test_secret_patterns_1980`` pins (ii)."""
    patterns = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}[name]
    texts = _corpus()
    assert f"{zlib.crc32(chr(10).join(texts).encode()):08x}" == _ON_MAIN["corpus"]
    on_main = _ON_MAIN[name]
    lost, gained = [], []
    for text in texts:
        main = {
            i
            for a, b in on_main.get(f"{zlib.crc32(text.encode()):08x}", [])
            for i in range(a, b)
        }
        new = _covered(text, patterns)
        tokens = {i for m in _TOKEN.finditer(text) for i in range(m.start(), m.end())}
        if text in dict(POSITIVE) and (main - new) - tokens and text not in _NOW_EXEMPT:
            lost.append(text)
        if new - main and text not in dict(POSITIVE):
            gained.append(text)
    assert (lost, gained) == ([], [])


def test_a_second_pass_over_redacted_escaped_json_changes_nothing():
    texts = [t for t, _ in POSITIVE] + [t for t, _ in _dumps_texts()[:300]]
    for text in texts:
        once = redact_spans(
            text, SANITIZER_PATTERNS, lambda s, _v: f"<{s.entity_type}_ab12>"
        )
        assert redact_spans(once, SANITIZER_PATTERNS, lambda s, v: v + "!") == once


# --- the seeded fuzz differential (A5, B3) -----------------------------------

#: The design critique's glued generator (`fuzz.py`): keys, key and value
#: quotes, separators, values and tails glued 1 to 3 at a time. A payload is
#: a secret value under a secret key.
_KEYS = ["password", "db_password", "failed_password", "token", "api_key", "secretId",
         "password2", "pwd", "secret", "Authorization", "user", "token_type"]  # fmt: skip
_SECRET_KEYS = set(_KEYS) - {"Authorization", "user", "token_type"}
_QUOTES = ['"', "'", BS + '"', BS + "'", BS * 3 + '"', BS * 2 + '"', "`", ""]
_SEPARATORS = [": ", ":", "=", " = ", " => ", ":\n    ", ": |\n    "]
_SECRETS = ["hunter2", "a b", "hun" + BS * 3 + '"ter2', "C:" + BS + "x" + BS, "x" + BS,
            "a`b", _SK, _JWT]  # fmt: skip
_OTHERS = ["${DB_PASS}", "<DB_PASS>", "null", "0", "520", "12345", "false", "",
           "10.0.0.5", "Bearer abc123def456ghi789", "?", "********", "<PASSWORD_ab12>",
           "[REDACTED:password]"]  # fmt: skip
_TAILS = ["", " ", ",", ", ", "}", '}"}', BS + "n", "\n", ".", "`", "` then", ";", ")",
          BS + '"', '"', BS + "n  ", " x", "10.0.0.5", ",{"]  # fmt: skip


def _glued_texts(n: int = 12000) -> list:
    """(text, payloads): each payload ``(start, end, key quote)``."""
    rng, out = random.Random(3212), []
    for _ in range(n):
        text, payloads = "{" if rng.random() < 0.3 else "", []
        for _ in range(rng.randint(1, 3)):
            kq, vq, key = rng.choice(_QUOTES), rng.choice(_QUOTES), rng.choice(_KEYS)
            value = rng.choice(_SECRETS + _OTHERS)
            head = text + kq + key + kq + rng.choice(_SEPARATORS) + vq
            if key in _SECRET_KEYS and value in _SECRETS:
                payloads.append((len(head), len(head) + len(value), kq))
            close = vq if rng.random() < 0.85 else ""
            text = head + value + close + rng.choice(_TAILS)
        out.append((text + "}" if text.startswith("{") else text, payloads))
    return out


def _dumps_texts(n: int = 1500) -> list:
    """Realistic output: objects of secret and other members, nested values
    included, written compact or indented, then held in a JSON string at
    depth 1 to 3. A secret is held only under a secret key, as in the glued
    generator (main covered one under `user` only by a run crossing members,
    #3229), and a payload is every written form of one."""
    rng, out = random.Random(3212), []
    secrets = ["hunter2", "correct horse battery", 'hun"ter2', "C:\\x\\y", "a`b", _SK]
    others = [None, True, 0, 123456, 1.5, "", "${DB_PASS}", "bob", "token: hunter2",
              [1, "a"], {"x": "y z"}, "line one\nline two"]  # fmt: skip
    keys = ["password", "token", "api_key", "secretId", "client_secret", "user", "msg"]
    for _ in range(n):
        obj = {}
        for key in rng.choices(keys, k=3):
            obj[key] = rng.choice(others + ([] if key in ("user", "msg") else secrets))
        text = json.dumps(obj, **rng.choice([{}, {"indent": 2}, _COMPACT]))
        for _ in range(rng.randint(1, 3)):
            text = (
                json.dumps({"log": text})
                if rng.random() < 0.7
                else "ts=1 msg=" + json.dumps(text)
            )
        forms = {f for s in secrets + ["hunter2"] for f in _written(s)}
        out.append((text, [(m.start(), m.end(), "") for f in sorted(forms)
                           for m in re.finditer(re.escape(f), text)]))  # fmt: skip
    return out


def _written(secret: str) -> list:
    forms = [secret]
    for _ in range(4):
        forms.append(json.dumps(forms[-1])[1:-1])
    return forms


def _losses(texts: list, captured: str) -> list:
    """(index, key quote, whether main's analog left it in clear) of each
    payload main covered a character of that is now in clear. ``captured``
    holds, per text, per payload: `-` (main covered none), else a hex mask of
    the characters main covered, `!` after it when main's reading of the
    unescaped analog (each escaped `"` token written `"`) leaves it in clear."""
    rows = captured.split("|")
    assert len(rows) == len(texts)
    found = []
    for index, ((text, payloads), row) in enumerate(zip(texts, rows)):
        new = _covered(text)
        for (start, end, kq), mark in zip(payloads, row.split(",") if row else []):
            if mark == "-":
                continue
            mask = int(mark.rstrip("!"), 16)
            if any(mask >> i & 1 and start + i not in new for i in range(end - start)):
                found.append((index, kq, mark.endswith("!")))
    return found


def test_realistic_json_loses_nothing_main_covered():
    """B3: compact and indented `json.dumps` at depth 1 to 3, zero losses."""
    assert _losses(_dumps_texts(), _ON_MAIN["dumps"]) == []


#: B3: every glued loss outside (iv), by class, with its text. Each loses
#: only what is named; all are glued, none is `json.dumps` output.
_GLUED_CLASSES = {
    # A1's limit: the payload's last `\` reads as part of the escaped quote
    # token after it, so that one character is in clear.
    "a value ending in a backslash beside a quote token": [
        '{\\\\"Authorization\\\\":\n    [REDACTED:password]10.0.0.5"secretId": |\n'
        "    x\\\n'secret':\n    \\\"x\\\"}",
        '\\\\"db_password\\\\":\n    \\\\"a b\\\\"}db_password = \\\\"C:\\x\\\\"',
        '\\"api_key\\":\\\\\\"12345\\\\\\"` then\\\\\\"failed_password\\\\\\" = '
        '\\\\\\"hun\\\\\\"ter2\\\\\\""password:\n    \\"x\\"',
    ],
    # A1 reads no `\'`; main reached the key only by the run of the value
    # before it, which a backtick now ends (`********` is a mask).
    "a key in escaped single quotes": [
        "'password2' = '********` then\\'api_key\\'='C:\\x\\'}"
    ],
    # An escaped quote opening a value that never closes is read as an
    # unquoted run, which ends at the space after the next key and swallows
    # it; main read no escaped key and reached that key.
    "an escaped value that never closes, swallowing the next key": [
        '\\"token\\" => \\"${DB_PASS},{token: "a`b",\\\'pwd\\\':\n    `<PASSWORD_ab12> x'
    ],
}


def test_the_glued_fuzz_loses_only_the_named_classes():
    """B3: every loss is (iv), a payload main's own reading of the unescaped
    analog also leaves in clear, or a text of a class named above."""
    texts = _glued_texts()
    named = {text: name for name, listed in _GLUED_CLASSES.items() for text in listed}
    found: dict = {}
    for text in sorted(
        {
            texts[i][0]
            for i, _kq, analog in _losses(texts, _ON_MAIN["glued"])
            if not analog
        }
    ):
        found.setdefault(named.get(text, "unnamed"), []).append(text)
    assert {n: len(v) for n, v in found.items()} == {
        n: len(v) for n, v in _GLUED_CLASSES.items()
    }
    assert found == {name: sorted(listed) for name, listed in _GLUED_CLASSES.items()}
