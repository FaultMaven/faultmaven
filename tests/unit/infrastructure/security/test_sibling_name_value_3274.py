"""#3274: a secret written as a sibling name/value pair (``_pair_regions``,
``_pair_reads``) is read as ``<key>: <value>`` written directly is, in the
same set. The rows here are the specification ``case-scoped-pii-redaction.md``
points to; each named limit's rows are in ``LIMITS``, under its name."""

from __future__ import annotations

import json
import random
import re
import string

import pytest

from faultmaven.infrastructure.security import secret_patterns
from faultmaven.infrastructure.security.secret_patterns import (
    ARGUMENT_LIST_PATTERNS,
    SANITIZER_PATTERNS,
    SECRET_PATTERNS,
    RedactionSpan,
    find_redaction_spans,
    may_match,
    read_units,
    redact_spans,
)
from faultmaven.modules.knowledge.domain.services import runbook_validator
from tests.unit.infrastructure.security.grammar_corpus import failing_shapes

SETS = {"secret": SECRET_PATTERNS, "sanitizer": SANITIZER_PATTERNS}
GHP = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"  # assembled for the scanners
BASIC = "Basic " + "dXNlcjpwYXNzd29yZA=="


def _main(text: str, patterns, monkeypatch) -> list:
    """``text`` read with no pair read."""
    with monkeypatch.context() as patched:
        patched.setattr(secret_patterns, "_pair_regions", lambda *_: [])
        return find_redaction_spans(text, patterns)


def _read(text: str, patterns) -> list:
    return [
        (text[s.start : s.end], s.entity_type)
        for s in find_redaction_spans(text, patterns)
    ]


# --- the spellings: each with its ``value`` key token written as ``vk`` ------


def _spell(template: str, k: str, v: str, vk: str = "value") -> tuple:
    """The text, and where ``v`` starts in it."""
    head, tail = template.split("{v}")
    head = head.format(k=k, vk=vk)
    return head + v + tail.format(k=k, vk=vk), len(head)


SPELLINGS = {
    "yaml": "    env:\n    - name: {k}\n      {vk}: {v}\n    - name: LOG_LEVEL\n      value: d\n",
    "json": '{{"env": [{{"name": "{k}", "{vk}": {v}}}, {{"name": "X", "value": "y"}}]}}',
    "pretty": '{{\n  "name": "{k}",\n  "{vk}": {v}\n}}',
    "xml": '<property name="{k}" {vk}={v}/>',
    "flow": "- {{name: {k}, {vk}: {v}}}",
    "hcl": 'env {{\n  name  = "{k}"\n  {vk} = {v}\n}}',
    "repr": "[{{'name': '{k}', '{vk}': {v}, 'value_from': None}}]",
}
QUOTED = (
    "json",
    "pretty",
    "xml",
    "hcl",
    "repr",
)  # spellings whose value is a JSON string

# --- the rows ------------------------------------------------------------------

NEGATIVES = [
    "- name: DB_PASSWORD\n  valueFrom:\n    secretKeyRef:\n      name: db\n      key: password\n",
    '{"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"key": "password"}}}',
    "- name: LOG_LEVEL\n  value: debug\n",
    "- name: API_KEY\n  value: ${API_KEY}\n",
    '- name: DB_PASSWORD\n  value: ""\n',
    "kind: ConfigMap\nmetadata:\n  name: app-password-config\ndata:\n  value: plain-cm\n",
    "- name: password\n  value: true\n",
    "- name: web\n  value: nginx-web\n",
    "note: name: DB_PASSWORD, value: bare-1\n",  # an unquoted name opens no mapping
]

#: Each named limit: its text and the secret it leaves in clear.
LIMITS = {
    "value before name": [("- value: s3cr3t-vb\n  name: DB_PASSWORD\n", "s3cr3t-vb")],
    "a member between them": [
        ("- name: DB_PASSWORD\n  image: x\n  value: s3cr3t-mb\n", "s3cr3t-mb"),
        ('{"name": "DB_PASSWORD", "type": "s", "value": "s3cr3t-mbj"}', "s3cr3t-mbj"),
    ],
    "a wrapped continuation line": [
        (
            "    - name: DB_PASSWORD\n      value: tr0ub4dor&3 is\n        wrapped-tail\n",
            "wrapped-tail",
        )
    ],
    "a single-quoted value holding '', beyond its first blank": [
        ("- name: DB_PASSWORD\n  value: 'it''s a secret-sq'\n", "secret-sq")
    ],
    "diff-prefixed lines": [
        ("+    - name: DB_PASSWORD\n+      value: x9y8z7-diff\n", "x9y8z7-diff")
    ],
    "Name/Value and key/value spellings, a comma between = fields": [
        ("- Name: DB_PASSWORD\n  Value: s3cr3t-cap\n", "s3cr3t-cap"),
        ("- key: DB_PASSWORD\n  value: s3cr3t-key\n", "s3cr3t-key"),
        ('E(name="DB_PASSWORD", value="s3cr3t-kw")', "s3cr3t-kw"),
    ],
    "a pair inside an encoded string whose line breaks are escapes (#3471)": [
        (
            json.dumps(
                {"data": {"values.yaml": "env:\n- name: DB_PASSWORD\n  value: yj-8\n"}}
            ),
            "yj-8",
        )
    ],
    'deeper escape levels than \\"': [
        (
            "log: " + json.dumps(json.dumps('{"name": "API_KEY", "value": "deep-9"}')),
            "deep-9",
        )
    ],
}

#: Each positive, and what both sets read in it.
POSITIVES = [
    (
        "    env:\n    - name: DB_PASSWORD\n      value: fake-db-pass-02",
        [("fake-db-pass-02", "PASSWORD")],
    ),
    (
        '{"name": "API_KEY", "value": "fake-api-key-04"}',
        [("fake-api-key-04", "API_KEY")],
    ),
    (
        "env:\n- name: LOG_LEVEL\n  value: debug\n- name: DB_PASSWORD\n  value: pw-1\n"
        "- name: X-Api-Key\n  value: hdr-2\n- name: RABBITMQ_DEFAULT_PASS\n  value: rmq-3\n",
        [("pw-1", "PASSWORD"), ("hdr-2", "API_KEY"), ("rmq-3", "PASSWORD")],
    ),
    (
        "apiVersion: apps/v1\nkind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n"
        "      - env:\n        - name: GITHUB_TOKEN\n          value: " + GHP + "\n"
        "        - name: clientSecret\n          value: cs-4\n        image: app:1\n",
        [(GHP, "GITHUB_TOKEN"), ("cs-4", "SECRET")],
    ),
    ('{\n  "name": "API_KEY",\n  "value": "pretty-5"\n}', [("pretty-5", "API_KEY")]),
    (
        "log: " + json.dumps('{"name": "API_KEY", "value": "esc-6"}'),
        [("esc-6", "API_KEY")],
    ),
    ('<property name="DB_PASSWORD" value="xml-7"/>', [('"xml-7"/>', "PASSWORD")]),
    ("- {name: DB_PASSWORD, value: flow-8}", [("flow-8}", "PASSWORD")]),
    (
        "- name: TLS_PASSWORD\n  value: |-\n    line one\n    line two\n",
        [("line one\n    line two", "PASSWORD")],
    ),
    (
        '{"name": "Authorization", "value": "' + BASIC + '"}',
        [(BASIC[6:], "BASIC_AUTH")],
    ),
    (
        "httpHeaders:\n- name: Authorization\n  value: Bearer abc.def.ghi\n",
        [("abc.def.ghi", "BEARER_TOKEN")],
    ),
    (
        "- name: DB_PASSWORD\r\n  value: crlf-9\r\n- name: DB_PASSWORD\r  value: cr-10\r",
        [("crlf-9", "PASSWORD"), ("cr-10", "PASSWORD")],
    ),
    (  # a block ends by indentation alone; a pair in it adds nothing to it
        '- name: TLS_PASSWORD\n  value: |\n    line-one-secret\n    {"name": "x",'
        ' "value": "y"}\n    secret-line-3\n',
        [
            (
                'line-one-secret\n    {"name": "x", "value": "y"}\n    secret-line-3',
                "PASSWORD",
            )
        ],
    ),
    (  # a pair inside another's block is read where it stands
        "- name: LOG_LEVEL\n  value: |\n    - name: DB_PASSWORD\n      value: inner-9\n",
        [("inner-9", "PASSWORD")],
    ),
    (
        "- name: DB_PASSWORD # from vault\n\n  # set below\n  value: cmt-1\n",
        [("cmt-1", "PASSWORD")],
    ),
    ('{name: "DB_PASSWORD", value: "q-1"}', [("q-1", "PASSWORD")]),
    ("{ name: 'DB_PASSWORD', value: 'node-2' }", [("node-2", "PASSWORD")]),
    ("- {name: DB_PASSWORD,\n   value: flow-3}", [("flow-3}", "PASSWORD")]),
    ('<property name = "DB_PASSWORD" value = "xml-4"/>', [('"xml-4"/>', "PASSWORD")]),
    ('{"name": "API_KEY", "value":\n "abc123xyz"}', [("abc123xyz", "API_KEY")]),
    (
        "{'name': 'DB_PASSWORD', 'value': 'pyrepr-1', 'value_from': None}",
        [("pyrepr-1", "PASSWORD")],
    ),
    ('env {\n  name  = "DB_PASSWORD"\n  value = "hcl-5"\n}', [("hcl-5", "PASSWORD")]),
    # #3508: a serializer's plain multi-word value, block and flow, read whole.
    (
        "env:\n- name: MYSQL_ROOT_PASSWORD\n  value: correct horse battery\n"
        "- name: LOG_LEVEL\n  value: info\n",
        [("correct horse battery", "PASSWORD")],
    ),
    (
        "{env: [{name: MYSQL_ROOT_PASSWORD, value: correct horse battery},"
        " {name: LOG_LEVEL, value: info}]}",
        [("correct horse battery", "PASSWORD")],
    ),
]

#: #3472's rows: a value its set's reading takes up to its closing quote is
#: read past it on its line, and such a glued line may take a second pass.
#: Each is covered in the first pass; no parity is claimed of them.
GLUED = [
    '[{"name": "DB_PASSWORD", "value": "user=a password=x9"},'
    ' {"name": "LOG_LEVEL", "value": "debug"}]',
    '[{"name": "PASSWORD_LENGTH", "value": "postgres://u:pw@h/d mysql -pS3cret"},'
    'E(name="LOG_LEVEL", value="postgres://u:pw@h/d x"),{"name": "web", "value": null}]',
]

#: The plan's probe, each row ``<K>: <V>``; the last three are over-redaction
#: equal to the direct spelling, never special-cased.
PROBE = [row.split(": ", 1) for row in f"""DB_PASSWORD: fake-db-pass-02
API_KEY: "fake-api-key-04"
X-Api-Key: hdr-06
RABBITMQ_DEFAULT_PASS: rmq-08
clientSecret: cs-12
GITHUB_TOKEN: {GHP}
LOG_LEVEL: debug
API_KEY: ${{API_KEY}}
DB_PASSWORD: ""
PASSWORD_LENGTH: 12
password: true
SECRET_NAME: my-secret
PASSWORD_FILE: /run/secrets/pw
db_password_hint: ask ops
token_bucket_size: 100000
password_resets_total: 982341
password_encryption: scram-sha-256""".splitlines()]


@pytest.mark.parametrize("text", NEGATIVES)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_negative_reads_as_main_reads_it(text, name, monkeypatch):
    assert find_redaction_spans(text, SETS[name]) == _main(
        text, SETS[name], monkeypatch
    )


@pytest.mark.parametrize("limit", sorted(LIMITS))
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_named_limit_leaves_its_value_in_clear(limit, name):
    for text, clear in LIMITS[limit]:
        at = text.index(clear)
        spans = find_redaction_spans(text, SETS[name])
        assert not any(s.start < at + len(clear) and at < s.end for s in spans), text


@pytest.mark.parametrize("text, values", POSITIVES)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_pair_reads_its_value(text, values, name):
    assert _read(text, SETS[name]) == values
    assert failing_shapes(text, SETS[name], redact_spans) == []


@pytest.mark.parametrize("k, v", PROBE)
@pytest.mark.parametrize("name", sorted(SETS))
def test_the_kubectl_pair_reads_as_its_direct_spelling(k, v, name):
    """Written directly on a block mapping line, as the pair view writes it
    (a plain value read to its YAML end, #3508: `db_password_hint: ask ops`)."""
    pair, at = _spell(SPELLINGS["yaml"], k, v)
    head = f"- name: {k}\n  {k}: "
    read = [
        (a - at, b - at) for a, b in _spans(pair, SETS[name]) if at <= a < at + len(v)
    ]
    assert read == [
        (a - len(head), b - len(head)) for a, b in _spans(head + v, SETS[name])
    ]


@pytest.mark.parametrize("name", sorted(SETS))
def test_a_glued_pair_line_is_covered_past_its_value_3472(name):
    over, passes = GLUED
    assert _read(over, SETS[name])[0][0].startswith('"user=a password=x9"},')
    assert "mysql -pS3cret" in _read(passes, SETS[name])[0][0]
    assert failing_shapes(passes, SETS[name], redact_spans) != []


#: Pairs inside another pair's value or block, each ``{vN}`` a ``value``
#: token and its key: no pair removes or limits another.
NESTED = [
    (
        '- name: SECRET_REF\n  {v0}: \'{{"name":"API_KEY","{v1}":"abc123xyz"}}\'\n',
        ["SECRET_REF", "API_KEY"],
    ),
    (
        "- name: TOKEN_TTL\n  {v0}: |\n    - name: DB_PASSWORD\n      {v1}: inner-9\n",
        ["TOKEN_TTL", "DB_PASSWORD"],
    ),
    (
        "- name: PASSWORD_LENGTH\n  {v0}:\n    - name: DB_PASSWORD\n      {v1}: inner-9\n",
        ["PASSWORD_LENGTH", "DB_PASSWORD"],
    ),
    (
        "- name: DB_PASSWORD\n  {v0}: x\n    - name: API_KEY\n      {v1}: wrapped-y\n",
        ["DB_PASSWORD", "API_KEY"],
    ),
    (
        '- name: DB_PASSWORD\n  {v0}: x {{"name": "API_KEY", "{v1}": "y-secret"}}\n',
        ["DB_PASSWORD", "API_KEY"],
    ),
    (
        '- name: DB_PASSWORD\n  # {{"name": "API_KEY", "{v1}": "c-secret"}}\n  {v0}: x9\n',
        ["DB_PASSWORD", "API_KEY"],
    ),
]


def _literal_masks(template: str, tokens: list, patterns) -> tuple:
    """``template`` with ``tokens`` written in, and, for each literal piece
    of it, which of its characters the set covers."""
    text = template.format(**{f"v{i}": token for i, token in enumerate(tokens)})
    covered = _covered(text, patterns, 0, len(text))
    pieces, at = [], 0
    for literal, field, _, _ in string.Formatter().parse(template):
        pieces.append({i - at for i in covered if at <= i < at + len(literal)})
        at += len(literal) + (len(tokens[int(field[1:])]) if field else 0)
    return text, pieces


@pytest.mark.parametrize("template, keys", NESTED)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_pair_inside_another_is_read_where_it_stands(template, keys, name):
    text, got = _literal_masks(template, ["value"] * len(keys), SETS[name])
    assert got == _literal_masks(template, keys, SETS[name])[1]
    assert any(got) and failing_shapes(text, SETS[name], redact_spans) == []


def _spans(text: str, patterns) -> list:
    return [(s.start, s.end) for s in find_redaction_spans(text, patterns)]


def _covered(text: str, patterns, at: int, width: int) -> set:
    return {
        i - at
        for s in find_redaction_spans(text, patterns)
        for i in range(max(s.start, at), min(s.end, at + width))
    }


_KEYS = "DB_PASSWORD API_KEY X-Api-Key GITHUB_TOKEN clientSecret Authorization".split()
_VALUES = [
    "hunter2",
    "10.0.0.5",
    "10.0.0.5,",
    "https://h.example/x,",
    GHP,
    GHP + ",",
    BASIC,
    "Bearer abc.def",
    "a b",
    "${X}",
    "<PASSWORD_ab12>",
    "[REDACTED]",
    "mysql -pS3cret",
    "password=x9",
    "postgres://u:pw@h/d",
    "/run/secrets/pw",
    "-----BEGIN RSA PRIVATE KEY-----",
]


@pytest.mark.parametrize("spelling", sorted(SPELLINGS))
@pytest.mark.parametrize("name", sorted(SETS))
def test_each_value_is_covered_as_it_is_read_in_place_under_its_key(spelling, name):
    """Parity on coverage: the characters covered in a pair's value are those
    covered when its ``value`` token is written as its key. Where that direct
    spelling is not idempotent itself (a provider token and a closer inside
    its quotes), the pair covers what it covers and what its second pass
    would, and is idempotent."""
    faults, unsettled = [], 0
    for k in _KEYS:
        for v in _VALUES:
            v = json.dumps(v) if spelling in QUOTED else v
            pair, at = _spell(SPELLINGS[spelling], k, v)
            direct, at_direct = _spell(SPELLINGS[spelling], k, v, vk=k)
            width = pair.find("\n", at) % (len(pair) + 1) - at  # to its line's end
            got = _covered(pair, SETS[name], at, width)
            wanted = _covered(direct, SETS[name], at_direct, width)
            settled = not failing_shapes(direct, SETS[name], redact_spans)
            unsettled += not settled
            if got != wanted if settled else not got > wanted:
                faults.append(pair)
            if failing_shapes(pair, SETS[name], redact_spans):
                faults.append(("idempotent", pair))
    assert faults == [] and unsettled <= len(_KEYS), faults[:3]


@pytest.mark.parametrize(
    "value, typed",
    [
        ("10.0.0.5,", "IP_ADDRESS"),
        ("https://h.example/x,", "API_KEY"),
        (GHP + ",", "GITHUB_TOKEN"),
    ],
)
def test_a_pair_read_stands_whole_where_a_raw_span_starts_with_it(value, typed):
    """The raw reading reads the address, URL or token in place, from the same
    character; the join keeps the pair's read whole, typed as the raw span."""
    text = '{"name": "API_KEY", "value": "%s"}' % value
    for patterns in SETS.values():
        assert _read(text, patterns)[-1][0] == value
        assert failing_shapes(text, patterns, redact_spans) == []
    assert _read(text, SANITIZER_PATTERNS) == [(value, typed)]


def test_a_list_read_stands_whole_where_a_raw_span_starts_with_it():
    """The join the list reading (#3180) shares: on the base it dropped
    ``10.0.0.5,`` for the raw address, and a second pass read the comma."""
    text = "- mysql\n- -p10.0.0.5,\n"
    for patterns in SETS.values():
        assert _read(text, patterns)[0][0] == "10.0.0.5,"
        assert failing_shapes(text, patterns, redact_spans) == []


def test_a_span_touching_a_value_is_clipped_to_it(monkeypatch):
    """A view's span from the key word to the end of the text is read as the
    value characters it touches, the key and the next line never."""
    text, real = (
        '{"name": "API_KEY", "value": "abc"}, x\nnext: line',
        find_redaction_spans,
    )

    def forcing(view, patterns, twice=None):
        if "API_KEY:" not in view.replace('"', ""):
            return real(view, patterns, twice)
        return [RedactionSpan(view.index("API_KEY", 12), len(view), "API_KEY")]

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", forcing)
    assert _read(text, SECRET_PATTERNS) == [('"abc"}, x', "API_KEY")]


@pytest.mark.parametrize("grant", [True, False])
@pytest.mark.parametrize("listed", ["", "- mysql,'x\n- -pS3cret\n"])
def test_the_pair_read_asks_the_callers_twice_once(grant, listed, monkeypatch):
    """The pair view's reading takes the caller's ``twice``, shared with the
    list view's (which asks first where the text holds one): one ask a call,
    and a refusal is None."""
    text, real = (
        listed + "- name: DB_PASSWORD\n  value: hunter2\n",
        find_redaction_spans,
    )

    def asking(view, patterns, twice=None):
        if "DB_PASSWORD: hunter2" in view and twice is not None and not twice():
            return None
        return real(view, patterns, twice)

    monkeypatch.setattr(secret_patterns, "find_redaction_spans", asking)
    asked: list = []
    spans = real(text, SECRET_PATTERNS, lambda: asked.append(1) or grant)
    assert asked == [1]
    assert (
        spans is None
        if not grant
        else "hunter2" in [text[s.start : s.end] for s in spans]
    )


def _fuzzed(seed: str, count: int) -> list:
    rng, words = random.Random(seed), _VALUES + [
        "İ",
        "{",
        "}",
        '"',
        "'",
        "|-",
        "name: x",
        "\\n",
    ]
    keys = _KEYS + [
        "LOG_LEVEL",
        "web",
        "10.0.0.5",
        "İd_token",
        "sk-" + "a" * 32 + "-token",
    ]
    texts = []
    for _ in range(count):
        v = rng.choice(["", " "]).join(rng.choices(words, k=rng.randint(1, 3)))
        spelling = rng.choice(sorted(SPELLINGS))
        texts.append(
            _spell(
                SPELLINGS[spelling],
                rng.choice(keys),
                json.dumps(v) if spelling in QUOTED else v,
            )[0]
        )
        texts.append("log: " + json.dumps(texts[-1]))
        parts = [  # a line of pairs of mixed spellings, compact or not
            rng.choice(_MIXED).format(
                k=rng.choice(keys),
                v=rng.choice(
                    [json.dumps(v), json.dumps(v), repr(v), v, "3600", "null"]
                ),
            )
            for _ in range(rng.randint(1, 3))
        ]
        texts.append("[" + rng.choice([",", ", "]).join(parts) + "]")
    return texts


_MIXED = [
    '{{"name":"{k}","value":{v}}}',
    '{{"name": "{k}", "value": {v}}}',
    "{{name: {k}, value: {v}}}",
    "{{'name': '{k}', 'value': {v}}}",
    '<p name="{k}" value={v}/>',
    '{{ name: "{k}", value: {v} }}',
    'E(name="{k}", value={v})',
]


_SINGLE = next(
    s for s in runbook_validator._EACH_SHAPE if s[0].entity_type == "BASIC_AUTH"
)
_GATED_SETS = (
    *SETS.values(),
    runbook_validator._SHAPE_PATTERNS,
    _SINGLE,
    ARGUMENT_LIST_PATTERNS,
)


def _unsettled(text: str, patterns) -> bool:
    """Not idempotent, where its direct spelling (the pair view) is: #3472's
    glued line (``GLUED``); the fuzz draws none, and excuses none."""
    view = secret_patterns._pair_view(text, text, secret_patterns._pair_regions(text))
    return bool(failing_shapes(text, patterns, redact_spans)) and not failing_shapes(
        view[0], patterns, redact_spans
    )


def test_pairs_are_idempotent_only_add_and_read_gated_as_ungated(monkeypatch):
    """Over single pairs, and lines of pairs of mixed spellings, compact or
    not; idempotent where the direct spelling is (main's own is not always)."""
    faults, read = [], 0
    for text in _fuzzed("3274-pairs", 250) + [text for text, _ in POSITIVES]:
        for patterns in _GATED_SETS:
            spans, main = find_redaction_spans(text, patterns), _main(
                text, patterns, monkeypatch
            )
            with monkeypatch.context() as patched:
                patched.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
                ungated = find_redaction_spans(text, patterns)
            read += spans != main
            if (
                ungated != spans
                or (spans and not may_match(text, patterns))
                or not all(
                    any(s.start <= m.start and m.end <= s.end for s in spans)
                    for m in main
                )
                or (len(patterns) > 9 and _unsettled(text, patterns))
            ):
                faults.append(text)
    assert faults == [] and read > 100, faults[:3]


def test_read_units_charges_the_pair_view_twice(monkeypatch):
    """The charge ``read_units``' docstring states for the pairs: their view,
    counted as a text is, for the raw and the masked reading, at the text's
    nesting levels."""
    texts = [text for text, _ in POSITIVES]
    charged = 0
    for text in texts:
        view, marks = secret_patterns._pair_view(
            text, text, secret_patterns._pair_regions(text)
        )
        pairs = (
            2 * len(view) * (3 if secret_patterns._may_swallow(view) else 1)
            if marks
            else 0
        )
        base = len(text) * (3 if secret_patterns._may_swallow(text) else 1)
        with monkeypatch.context() as patched:
            patched.setattr(secret_patterns, "_pair_regions", lambda *_: [])
            without = read_units(text)
        assert read_units(text) * base == without * (base + pairs), text
        charged += pairs > 0 and '\\"' in text
    assert charged > 0


def _nest(depth: int, value: str, tail: str = "") -> str:
    """``depth`` YAML pairs, each a level deeper, untriggered names mixed in."""
    keys = ("DB_PASSWORD", "LOG_LEVEL", "API_KEY", "web")
    return (
        "".join(
            f"{' ' * i}name: {keys[i % 4]}\n{' ' * i}value: {value}\n"
            for i in range(depth)
        )
        + tail
    )


#: Nested blocks, nested plain values, a blank tail, and siblings in a block.
_DEEP = {
    "nested-blocks": lambda d: _nest(d, "|", " " * d + "x\n"),
    "nested-plain": lambda d: _nest(d, "x"),
    "blank-tail": lambda d: _nest(d, "|", "\n" * (4 * d)),
    "siblings": lambda d: "name: DB_PASSWORD\nvalue: |\n"
    + "".join(
        f" name: {('API_KEY', 'web')[i % 2]}\n value: |\n  x\n" for i in range(d)
    ),
}


class _Counting:
    def __init__(self, pattern):
        self.pattern, self.calls = pattern, 0

    def match(self, *args):
        self.calls += 1
        return self.pattern.match(*args)


@pytest.mark.parametrize("shape", sorted(_DEEP))
def test_finding_block_ends_reads_each_line_at_most_once(shape, monkeypatch):
    """However deep the nesting, ``_pair_regions`` reads each line at most
    once to find where the blocks end (a re-read block costs depth x lines)."""
    text = _DEEP[shape](200)
    counting = _Counting(secret_patterns._LINE_AFTER)
    monkeypatch.setattr(secret_patterns, "_LINE_AFTER", counting)
    assert secret_patterns._pair_regions(text)
    assert counting.calls <= text.count("\n") + 1


_DEEP_JSON = (
    '- name: {k}\n  value: |\n    {{"name": "API_KEY", "value": |\n'
    "      secret-deep-1\n      secret-deep-2\n"
)
_ESCAPED = (
    '- name: {k}\n  value: |\n    log: "{{\\"env\\": [{{\\"name\\": \\"API_KEY\\",'
    ' \\"value\\": \\"10.0.0.5,\\"}}]}}"'
)
_DEEP_READ = [("secret-deep-1\n      secret-deep-2", "API_KEY")]

#: #3474: what a pair's reading covers outside its own value is kept where it
#: lies in another gated pair's value or block, so it can depend on that
#: pair's name. Each row's reading, by set.
ENCLOSED = [
    (_DEEP_JSON.format(k="LOG_LEVEL"), {"secret": [], "sanitizer": []}),
    (_DEEP_JSON.format(k="TOKEN_TTL"), {"secret": _DEEP_READ, "sanitizer": _DEEP_READ}),
    (
        _ESCAPED.format(k="TOKEN_TTL"),
        {
            "secret": [("10.0.0.5,", "API_KEY")],
            "sanitizer": [(_ESCAPED.format(k="").split("|\n")[1], "IP_ADDRESS")],
        },
    ),
    (
        _ESCAPED.format(k="LOG_LEVEL"),
        {
            "secret": [("10.0.0.5,", "API_KEY")],
            "sanitizer": [('\\"10.0.0.5,\\"}]}"', "IP_ADDRESS")],
        },
    ),
    (  # a later attribution by position would leave the second line clear
        '- name: DB_PASSWORD\n  value: | # {"name": "TOKEN_TTL", "value":\n'
        "    line-one-secret\n    line-two-secret",
        {name: [("line-one-secret\n    line-two-secret", "PASSWORD")] for name in SETS},
    ),
]


@pytest.mark.parametrize("text, reads", ENCLOSED)
@pytest.mark.parametrize("name", sorted(SETS))
def test_a_read_outside_its_value_is_kept_in_an_enclosing_value_3474(text, reads, name):
    assert _read(text, SETS[name]) == reads[name]
    assert failing_shapes(text, SETS[name], redact_spans) == []


def test_gated_coverage_is_within_ungated_on_nested_texts(monkeypatch):
    """The gate can narrow what an enclosing value keeps (#3474), never widen
    it."""
    texts = [text for text, _ in ENCLOSED] + [
        template.format(**{f"v{i}": "value" for i in range(len(keys))})
        for template, keys in NESTED
    ]
    texts += [build(6) for build in _DEEP.values()]
    for text in texts:
        for patterns in SETS.values():
            gated = _covered(text, patterns, 0, len(text))
            with monkeypatch.context() as patched:
                patched.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
                assert gated <= _covered(text, patterns, 0, len(text)), text


#: A pair after another on one line, the line a JSON string's escaped list.
_SIBLING = json.dumps(
    json.dumps(
        [{"name": "LOG_LEVEL", "value": "x"}, {"name": "API_KEY", "value": "10.0.0.5,"}]
    )
)


def test_a_later_sibling_on_a_line_is_inside_the_limit_3474(monkeypatch):
    """A later pair on a line lies inside the earlier pair's value, which runs
    to the line's end, so there gated can read less than ungated (#3474);
    its own value is covered either way."""
    gated = _read(_SIBLING, SANITIZER_PATTERNS)
    with monkeypatch.context() as patched:
        patched.setattr(secret_patterns, "_PAIR_GATE", re.compile(""))
        ungated = _read(_SIBLING, SANITIZER_PATTERNS)

    assert gated == [(_SIBLING[_SIBLING.index('\\"10.0.0.5,') :], "IP_ADDRESS")]
    assert ungated == [(_SIBLING[_SIBLING.index('\\"x\\"') :], "IP_ADDRESS")]
    assert failing_shapes(_SIBLING, SANITIZER_PATTERNS, redact_spans) == []
