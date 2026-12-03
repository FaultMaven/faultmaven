"""#3212: the secret grammar reads a JSON-escaped quote (one backslash, then
`"`: one nesting level) as a quote at the key and the value on every keyed
scope, so a JSON log holding JSON keeps no keyed secret in clear. A deeper
token reads as on main, the stated limit. The rules are the plan's on
the issue (A1-A7, B1-B4) and the review's properties (P1-P3); these tests
pin what they read. ``main`` is a63b67d11: its spans are captured in
``secret_spans_on_main_3212.json`` by running that commit's grammar, never
typed."""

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

#: (text, the spans read). The issue's leak at depth 1, compact and
#: indented, each secret alone with its quote tokens in clear. At depths 2
#: and 3 the text reads as on main, which reads none of them: the stated
#: limit.
POSITIVE = [
    *[
        (
            _nest({"password": "hunter2", "secretId": "abc-123"}, d),
            ["hunter2", "abc-123"] if d == 1 else [],
        )
        for d in (1, 2, 3)
    ],
    *[
        (
            _nest({"password": "correct horse battery", "user": "bob"}, d, indent=2),
            ["correct horse battery"] if d == 1 else [],
        )
        for d in (1, 2, 3)
    ],
    (
        _nest({"api_key": "k-1", "token": "t-2", "password2": "p 3"}, 1),
        ["k-1", "t-2", "p 3"],
    ),
    (r"db_password: \"hunter2\"", ["hunter2"]),
    # An escaped quote inside the value is part of it (P1).
    (_nest({"password": 'hun"ter2'}, 1), [r"hun\\\"ter2"]),
    (_nest({"password": 'no" way out'}, 1), [r"no\\\" way out"]),
    ('{"password": "no\\" way out", "user": "bob"}', ['no\\" way out']),
    ('PASSWORD="no\\" more"', ['no\\" more']),
    ('{"password": "no` way out"}', ["no` way out"]),
    (_nest({"Authorization": "Basic " + _B64}, 1), [_B64]),
    # After an escaped opening token an exemption ends only where the value
    # closes: a lone `\"`, then ``_ESCAPED_END``. A deeper token opens no
    # value: the run, as on main.
    ('{"log":"password=\\"no` way out\\" user=bob"}', ["no` way out"]),
    ('password: \\"no"\\nhunter2', ['\\"no"\\nhunter2']),
    (
        'password: \\\\\\"no\\"\\nhunter2 x\\\\\\"',
        ['\\\\\\"no\\"\\nhunter2'],
    ),
    # P3: an escaped value closes before the enclosing string's quote.
    ('{"msg":"login user=bob password=\\"correct horse\\""}', ["correct horse"]),
    # A closing token before `,` and the next member's token ends the value,
    # and so does one before the enclosing string's `"` and the next item.
    ('{"log":"password=\\"a b\\"","stream":"x"}', ["a b"]),
    (_nest({"password": "a b", "user": "bob"}, 1, **_COMPACT), ["a b"]),
    # A3: a nested scalar member ends at the next member, read on its own.
    (
        _nest({"token": True, "password": "correct horse"}, 1, **_COMPACT),
        ["correct horse"],
    ),
    # At depth 2, as main.
    (_nest({"token": None, "password": "a b"}, 2, **_COMPACT), []),
    # B2: a nested flat array member is one span, never exempt. Its stand-in
    # is no scalar, so the masked round reads on over the next member.
    (_nest({"token": [1, 2]}, 1, **_COMPACT), ["[1,2]"]),
    (
        _nest({"token": [1, 2], "password": "a b"}, 1, **_COMPACT),
        ['[1,2],\\"password\\":\\"a b\\"}"}'],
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
#: value, a count before a backtick or as a nested member.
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


#: The stated limits, read as pinned: past one backslash the token is no
#: quote; a value ending in a backslash at depth runs on (A1); a
#: backtick-wrapped value is no quoted one (A6); an escaped newline inside an
#: unquoted run is part of it (B1); a nested member value is read as main read
#: it (B2); a plain JSON member, and a bare quote's value before an escaped
#: control, read as on main (P1); an escaped value whose closing token is
#: glued to more text is a run to the blank, which swallows a key in it (P3),
#: and so is one, or a member's scalar, before a two-backslash control (one
#: level); a backtick-quoted
#: key is no key; the MySQL family reads as main (R1).
@pytest.mark.parametrize(
    "text,values",
    [
        ("password: " + BS * 8 + '"x y' + BS * 8 + '"', [BS * 8 + '"x']),
        (r"{\"password\": \"ends in slash\\\\\"}", [r"\"ends"]),
        ("password: `${DB_PASS}`", ["`${DB_PASS}`"]),
        (r"password: ${X}\nhunter2", [r"${X}\nhunter2"]),
        (r"password: ${X}\\nhunter2", [r"${X}\\nhunter2"]),
        ('{"token":{"a":[1]},"password":"x y"}', ['{"a":[1]},"password":"x y']),
        (
            '{"token":true,"password":"correct horse"}',
            ['true,"password":"correct horse'],
        ),
        (r'password: "x"\nfoo', [r'"x"\nfoo']),
        ('{"password": "my pass\\\\"}', ["my pass\\\\"]),
        (r"\"token\": \"a,token: b c\\\" d\"x", [r"\"a,token:"]),
        ('{"log":"password: \\"x\\"\\n`token`=hunter2"}', ["x"]),
        (r'{"cmd": "mysql -p\"3306 S3cret\" db"}', [r"\"3306 S3cret\""]),
        ('{"log":"printf \'password=\\"a b\\"\\\\nuser=bob\'"}', ['\\"a']),
        ('\\"password\\":true}\\\\n\\"', ['true}\\\\n\\"']),
    ],
)
def test_the_stated_limits_read_as_pinned(text, values):
    assert _values(text) == values


def test_the_mysql_family_is_mains():
    sources = [p.regex.pattern for p in SECRET_PATTERNS if p.then is not None]
    assert [f"{zlib.crc32(s.encode()):08x}" for s in sources] == _ON_MAIN["mysql"]


def _escaped_negatives() -> list:
    """Every negative line escaped once and twice, and held in a JSON string
    at depths 1 and 2."""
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


def _delimiters(text: str, patterns) -> set:
    """The quote tokens delimiting each value read: the token just before a
    span and the one just after it, and nothing else."""
    out = set()
    for span in find_redaction_spans(text, patterns):
        before = re.search(r'(?:\\"|["\'])\Z', text[: span.start])
        after = re.match(r'\\?"|\'', text[span.end :])
        if before:
            out.update(range(before.start(), span.start))
        if after:
            out.update(range(span.end, span.end + after.end()))
    return out


@pytest.mark.parametrize("name", ["secret", "sanitizer"])
def test_every_character_main_covered_is_still_covered(name):
    """A5 over the pinned texts: a positive text loses only the quote tokens
    delimiting a value, and no escaped negative line gains a character. An
    escaped negative line may lose one: it now reads as the line itself does,
    which ``test_secret_patterns_1980`` pins (ii)."""
    patterns = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}[name]
    positive = [t for t, _ in POSITIVE]
    texts = positive + _escaped_negatives()
    assert f"{zlib.crc32(chr(10).join(texts).encode()):08x}" == _ON_MAIN["corpus"]
    lost, gained = [], []
    for text in texts:
        spans = _ON_MAIN[name].get(f"{zlib.crc32(text.encode()):08x}", [])
        main = {i for a, b in spans for i in range(a, b)}
        new = _covered(text, patterns)
        if text in positive and (main - new) - _delimiters(text, patterns):
            lost.append(text)
        if new - main and text not in positive:
            gained.append(text)
    assert (lost, gained) == ([], [])


def test_a_second_pass_over_redacted_escaped_json_changes_nothing():
    texts = [t for t, _ in POSITIVE] + [t for t, _ in _dumps_texts()[:300]]
    for text in texts:
        once = redact_spans(
            text, SANITIZER_PATTERNS, lambda s, _v: f"<{s.entity_type}_ab12>"
        )
        assert redact_spans(once, SANITIZER_PATTERNS, lambda s, v: v + "!") == once


# --- the seeded fuzz differential (A5, B3, P1, P2) ----------------------------

#: The loss classes outside (i)-(iv), each named by the shape of its payload.
_ENDS_IN_A_BACKSLASH = "a value ending in a backslash beside a quote token"
_UNREAD_KEY = "a key in escaped single quotes or backticks, which no family reads"
_SWALLOWED = "a key inside the run of the value before it"
_BACKTICK_END = "an exempt word ending at a backtick"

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
_GLUED_SEEDS = range(1, 21)


def _glued_texts(seed: int, n: int = 1500, quotes: list = _QUOTES) -> list:
    """(text, payloads): each payload ``(start, end, class, key)``, the class
    its shape names, if any, and where its key starts."""
    rng, out = random.Random(seed), []
    for _ in range(n):
        text, payloads = "{" if rng.random() < 0.3 else "", []
        for _ in range(rng.randint(1, 3)):
            kq, vq, key = rng.choice(quotes), rng.choice(quotes), rng.choice(_KEYS)
            value = rng.choice(_SECRETS + _OTHERS)
            head = text + kq + key + kq + rng.choice(_SEPARATORS) + vq
            if key in _SECRET_KEYS and value in _SECRETS:
                named = _UNREAD_KEY if kq in (BS + "'", "`") else None
                named = _ENDS_IN_A_BACKSLASH if value.endswith(BS) else named
                at = len(text) + len(kq)
                payloads.append((len(head), len(head) + len(value), named, at))
            close = vq if rng.random() < 0.85 else ""
            text = head + value + close + rng.choice(_TAILS)
        out.append((text + "}" if text.startswith("{") else text, payloads))
    return out


def _written(secret: str) -> list:
    forms = [secret]
    for _ in range(4):
        forms.append(json.dumps(forms[-1])[1:-1])
    return forms + [repr(secret)[1:-1]]


def _found(text: str, secrets: dict) -> list:
    """Every written form of each secret in ``text``, with its class."""
    return [
        (m.start(), m.end(), named, None)
        for secret, named in sorted(secrets.items())
        for form in sorted(set(_written(secret)))
        for m in re.finditer(re.escape(form), text)
    ]


def _render(obj: dict, rng: random.Random) -> str:
    """``obj`` as JSON (default, compact or indented), a Python repr, logfmt
    (values quoted or bare), YAML-like lines or dotenv."""
    style = rng.randrange(6)
    if style == 0:
        return json.dumps(obj, **rng.choice([{}, _COMPACT, {"indent": 2}]))
    if style == 1:
        return repr(obj)
    if style == 2:
        return " ".join(f"{k}={json.dumps(v)}" for k, v in obj.items())
    if style == 3:
        return " ".join(f"{k}={v}" for k, v in obj.items())
    if style == 4:
        return "\n".join(f"{k}: {json.dumps(v)}" for k, v in obj.items())
    return "\n".join(f'{_snake(k).upper()}="{v}"' for k, v in obj.items())


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key)


#: P1's corpus: a secret that starts with what an exemption reads whole (a
#: status word, a reference, a mask, a count, a path, a k8s ref), then a
#: quote, a backtick or punctuation, then more, under a secret key.
_SHAPES = ["no", "true", "null", "${X}", "<a>", "?", "$1", "****", "1234", "/x",
           "ns/nm", "expired", "hun"]  # fmt: skip
_OTHER_VALUES = ["bob", True, None, 3, "a b", [1, 2]]


def _plain_texts(n: int = 2000) -> list:
    rng, out = random.Random(3212), []
    keys = ["password", "db_password", "token", "secret", "api_key", "pwd",
            "client_secret", "failed_password"]  # fmt: skip
    marks = ['"', "'", "`", ",", ".", "}", ";", "", BS + "n", " ", BS]
    for _ in range(n):
        obj, secrets = {}, {}
        for _ in range(rng.randint(1, 3)):
            if rng.random() < 0.6:
                mark = rng.choice(marks)
                value = (
                    rng.choice(_SHAPES) + mark + rng.choice([" way", "ter2", "", "!z"])
                )
                obj[rng.choice(keys)] = value
                secrets[value] = _BACKTICK_END if mark == "`" else None
            else:
                obj[rng.choice(["user", "msg", "n"])] = rng.choice(_OTHER_VALUES)
        secrets = {v: c for v, c in secrets.items() if v in obj.values()}
        text = _render(obj, rng)
        out.append((text, _found(text, secrets)))
    return out


def _dumps_texts(n: int = 1500) -> list:
    """Realistic output: a rendered object held 1 to 3 times in a JSON log
    line, a JSON string or a logfmt field. A secret is held only under a
    secret key, and a payload is every written form of one."""
    rng, out = random.Random(3212), []
    secrets = ["hunter2", "correct horse battery", 'hun"ter2', "C:\\x\\y", "a`b", _SK]
    keys = ["password", "token", "api_key", "secretId", "client_secret", "user", "msg"]
    for _ in range(n):
        obj = {}
        for key in rng.choices(keys, k=3):
            pool = _OTHER_VALUES + ([] if key in ("user", "msg") else secrets)
            obj[key] = rng.choice(pool)
        text = _render(obj, rng)
        for _ in range(rng.randint(1, 3)):
            wrap = rng.randrange(3)
            if wrap == 0:
                text = json.dumps({"log": text, "stream": "stdout"})
            else:
                text = ("ts=1 msg=" if wrap == 1 else "") + json.dumps(text)
        held = {v: None for v in obj.values() if v in secrets}
        out.append((text, _found(text, held)))
    return out


def _losses(texts: list, captured: dict) -> list:
    """(index, class) of each payload main covered a character of that is now
    in clear, unless main's reading of the unescaped analog leaves EVERY such
    character in clear too (iv). The analog writes each one-level `\\"` as
    `"` and each one-level `\\n`, `\\t` and `\\r` as the control it encodes.
    A payload of no named shape whose key is now inside a span is
    ``_SWALLOWED``. ``captured`` holds, per text index with one, per payload:
    `-` (main covered none), else a hex mask of the characters main covered,
    then `!` and a hex mask of those the analog's reading leaves in clear."""
    found = []
    for key, row in captured.items():
        text, payloads = texts[int(key)]
        new = _covered(text)
        for (start, end, named, at), mark in zip(payloads, row.split(",")):
            if mark == "-":
                continue
            mask, clear = (int(m, 16) for m in (mark + "!0").split("!")[:2])
            lost = [i for i in range(end - start) if mask >> i & 1]
            if any(start + i not in new and not clear >> i & 1 for i in lost):
                swallowed = named is None and at in new
                found.append((int(key), _SWALLOWED if swallowed else named))
    return found


def _by_class(losses: list, seed=None) -> dict:
    out: dict = {}
    for index, named in losses:
        out.setdefault(named, []).append(index if seed is None else (seed, index))
    return out


def test_realistic_nested_output_loses_nothing_main_covered():
    """B3: compact and indented `json.dumps`, repr and logfmt at depth 1 to 3."""
    assert _losses(_dumps_texts(), _ON_MAIN["dumps"]) == []


def test_realistic_nested_output_reads_payloads_main_left_in_clear():
    """B3, positively: the payloads redacted whole here that main left at
    least partly in clear."""
    gained = 0
    for index, (text, payloads) in enumerate(_dumps_texts()):
        new = _covered(text)
        row = _ON_MAIN["dumps"].get(str(index), ",".join("-" * len(payloads)))
        for (start, end, _, _), mark in zip(payloads, row.split(",")):
            mask = int(mark.partition("!")[0].replace("-", "0"), 16)
            whole = mask == (1 << end - start) - 1
            gained += not whole and set(range(start, end)) <= new
    assert gained == 109


def test_plain_text_loses_no_character_main_covered():
    """P1: a text with no backslash before a quote and no backtick keeps every
    character main covered but the quote tokens delimiting a value; with a
    backtick, a payload is lost only to the backtick rule."""
    texts = _plain_texts()
    strict = []
    for key, spans in _ON_MAIN["plain"].items():
        text = texts[int(key)][0]
        if re.search(r"\\[\"']|`", text):
            continue
        main = {i for a, b in spans for i in range(a, b)}
        if main - _covered(text) - _delimiters(text, SANITIZER_PATTERNS):
            strict.append(text)
    assert strict == []
    assert _by_class(_losses(texts, _ON_MAIN["plain_payloads"])) == _PLAIN_CLASSES


#: The losses outside (iv), by class, with their texts (seed and index).
#: A value ending in a backslash loses that backslash, or the value, to the
#: quote token after it (A1). A key in `\'` or backticks is read by no family
#: (reading a backtick key added four times the swallow losses it removed),
#: and a key can be swallowed by the run of the value before it: here each
#: such loss is (iv). The backtick rule: `expired`` is a status word.
_GLUED_CLASSES = {_ENDS_IN_A_BACKSLASH: [(14, 593)]}
_PLAIN_CLASSES = {
    _BACKTICK_END: [133, 267, 541, 692, 748, 749, 980, 1012, 1089, 1093, 1134,
                    1205, 1427, 1581, 1668, 1668, 1844, 1875, 1995]  # fmt: skip
}


def test_the_glued_fuzz_loses_only_the_named_classes():
    """B3 over 20 seeds: every loss is (iv) or of a class named above."""
    found: dict = {}
    for seed in _GLUED_SEEDS:
        texts = _glued_texts(seed)
        losses = _losses(texts, _ON_MAIN["glued"][str(seed)])
        for named, where in _by_class(losses, seed).items():
            found.setdefault(named, []).extend(where)
    assert {k: len(v) for k, v in found.items()} == {
        k: len(v) for k, v in _GLUED_CLASSES.items()
    }
    assert found == _GLUED_CLASSES


# --- depth 2 and deeper read as on main: the stated limit ---------------------

#: Escaped tokens of 2 to 15 backslashes before `"` or `'`, with bare quotes
#: and none. A text holding a lone `\"` or `\'`, or a backtick (the backtick
#: rule is its own difference), is left out, so each escaped token in a text
#: kept is 2 backslashes or more.
_DEEP_QUOTES = [BS * k + q for k in (2, 3, 4, 7, 8, 15) for q in "\"'"] + ['"', "'", ""]
_DEEP_SEEDS = range(1, 6)


def _deep_texts(seed: int) -> list:
    texts = (text for text, _ in _glued_texts(seed, 5000, _DEEP_QUOTES))
    return [t for t in texts if not re.search(r"(?<!\\)\\[\"']|`", t)]


def _digest(texts: list, patterns) -> str:
    rows = [
        [t, [[s.start, s.end] for s in find_redaction_spans(t, patterns)]]
        for t in texts
    ]
    return f"{zlib.crc32(json.dumps(rows).encode()):08x}"


def test_depth_two_and_deeper_read_as_on_main():
    """Per token: a text whose escaped tokens are all 2 backslashes or more
    has main's spans, on both pattern sets: 16,076 of 25,000 glued texts."""
    for seed in _DEEP_SEEDS:
        texts = _deep_texts(seed)
        assert [len(texts), _digest(texts, SECRET_PATTERNS),
                _digest(texts, SANITIZER_PATTERNS)] == _ON_MAIN["deep"][str(seed)]  # fmt: skip


def test_a_lone_escaped_quote_ends_an_exemption_at_two_wraps():
    """The stated difference at two wraps: the enclosing string's `\\"` is a
    one-level token, so it ends a whole-value exemption (`password=null\\",`
    is exempt), where main reads `null\\",` as a run."""
    text = _nest({"log": "password=null", "stream": "stdout"}, 1)
    main = [text[a:b] for a, b in _ON_MAIN["two_wraps"]]
    assert (main, _values(text, SANITIZER_PATTERNS)) == (['null\\",'], [])


#: An escaped value with a quote glued to its closing token (#3212 review):
#: the closing token ends it before the enclosing string's own `"` only
#: where that `"` ends a quoted value as ``_QUOTED_END`` reads it (closing
#: punctuation, then a blank, the end or the next item), and before closing
#: punctuation then the next item. Each text here keeps covered every
#: character main covers.
GLUED_TO_THE_CLOSE = [
    json.dumps({"log": "export DB_PASSWORD=\"Abc\"'S3cr3t!x'"}),
    json.dumps({"log": 'password="Abc""S3cr3t!x"'}),
    json.dumps(
        {"cell_type": "code", "source": ['db_password = """Tr1ple-S3cret"""\n']}
    ),
    json.dumps({"log": "PGPASSWORD=\"${PREFIX}\"'S3cr3t!'"}),
    json.dumps({"log": "password=\"null\"'hunter2'"}),
    'password=\\"${X}\\""Zz9pw',
    'echo "PGPASSWORD=\\"Abc\\"",S3cr3t!x"',
    'password=\\"null\\"",S3cr3t!x',
    'password=\\"\\"",S3cr3t!x',
    'password=\\"Abc\\""}S3cr3t!x',
    'password=\\"Abc\\"")S3cr3t!x',
    'password=\\"Abc\\"";S3cr3t!x',
    'password=\\"Abc\\""],S3cr3t!x',
]


@pytest.mark.parametrize("index", range(len(GLUED_TO_THE_CLOSE)))
def test_a_quote_glued_to_an_escaped_close_never_ends_the_value_early(index):
    text = GLUED_TO_THE_CLOSE[index]
    main = {i for a, b in _ON_MAIN["glued_to_the_close"][index] for i in range(a, b)}
    assert main and main <= _covered(text)
