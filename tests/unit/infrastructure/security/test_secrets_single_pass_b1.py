"""The single-pass secret finder, stage B1: marks, shapes, URL passwords,
network identifiers and the whole-call cap (plan 7 §2.2, §2.3, §3).

The acceptance rows gate the stage (``test_secrets_acceptance_gate_b1.py``); these
pin the rules each part states, with a positive control for each.
"""

from __future__ import annotations

import base64
import dataclasses
import random
import re

import pytest

from faultmaven.infrastructure.security.secrets import engine, keys, marks, structure
from faultmaven.infrastructure.security.secrets.engine import Span, find_secrets
from tests.eval.redaction_acceptance import large
from tests.eval.redaction_acceptance.styles import STYLES, apply
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

GHP = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret


_URL = "https://u:Pw9x@db.example.com/app"  # pragma: allowlist secret
_DSN = '{"dsn": "postgres://app:pw@db/app"}'  # pragma: allowlist secret


def _spans(text: str) -> list[tuple[str, str]]:
    return [(text[s.start : s.end], s.type) for s in find_secrets(text)]


# ------------------------------------------------------------------ marks
@pytest.mark.parametrize(
    "mark",
    [
        "<PASSWORD_0123456789abcdef>",
        "[REDACTED]",
        "[REDACTED:api_key]",
        "[PASSWORD_REDACTED]",
        "[password]",
        "[withheld]",
        "[email]",
        "<redacted>",
    ],
)
def test_every_written_style_is_one_atom(mark):
    assert marks.is_written(mark)
    assert marks.atoms(f"x {mark} y") == [(2, 2 + len(mark))]


@pytest.mark.parametrize("text", ["[hunter2]", "[info]", "<password>", "[Redacted]"])
def test_any_other_bracketed_word_is_text(text):
    assert not marks.is_written(text)


@pytest.mark.parametrize("style", sorted(STYLES))
def test_every_type_written_in_every_style_is_one_atom(style):
    types = {r.type for r in engine.READERS} | {"WITHHELD"}
    for kind in sorted(types):
        mark = STYLES[style](kind, "Pw9xQz")
        assert marks.is_written(mark), (kind, mark)


# ------------------------------------------------------------------ atoms
def test_a_shape_spanning_an_atom_is_dropped():
    # The marker style's `[REDACTED:aws_access_key]:[…]@` once read as
    # user:password (#3270's class); an atom is never part of a shape.
    text = "https://[REDACTED:aws_access_key]:[REDACTED:password]@db.example.com"
    assert find_secrets(text) == []
    plain = "https://ak:Pw9xQz@db.example.com"  # pragma: allowlist secret
    assert _spans(plain) == [("Pw9xQz", "CREDENTIAL_URL")]


_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"  # pragma: allowlist secret
    "MIIEowIBAAKCAQEAx1\n{middle}\n"
    "-----END RSA PRIVATE KEY-----"
)


def test_a_key_block_holding_an_atom_is_cut_around_it():
    # Ownership: a block whose neighbour was already written keeps every
    # other character covered, so a second pass reads the same block.
    text = _PEM.format(middle="[REDACTED]")
    covered = "".join(text[s.start : s.end] for s in find_secrets(text))
    assert "[REDACTED]" not in covered
    assert "MIIEowIBAAKCAQEAx1" in covered and "END RSA PRIVATE KEY" in covered
    assert len(find_secrets(_PEM.format(middle="b3BlbnNzaC1rZXk"))) == 1


@pytest.mark.parametrize(
    "text",
    [
        "\u017fk-" + "A1" * 16,  # long s: `re.IGNORECASE` reads it as `s`
        "-----BEGIN PR\u0130VATE KEY-----\nMIIE\n-----END PR\u0130VATE KEY-----",
        "Author\u0131zation: Basic dXNlcjpwYXNzd29yZA==",  # dotless i
    ],
)
def test_a_trigger_is_found_wherever_its_case_blind_shape_matches(text):
    assert find_secrets(text)


def test_a_trigger_inside_an_atom_opens_no_window():
    for mark in ("[api_key]", "[secret]", "[REDACTED:bearer_token]"):
        assert engine.steps(f"x {mark} y") == engine.steps("x  y")


def test_an_atom_glued_to_a_token_leaves_the_token_read():
    text = f"[REDACTED]{GHP}"
    assert _spans(text) == [(GHP, "GITHUB_TOKEN")]


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize(
    "text",
    [
        f"token {GHP} and {_URL} from 10.1.2.3",
        _PEM.format(middle="b3BlbnNzaC1rZXk"),
        "postgres://app:fake-pw58'@db:5432/shop",
    ],
)
def test_a_second_pass_changes_nothing(style, text):
    mark = STYLES[style]
    once = apply(text, [(s.start, s.end, s.type) for s in find_secrets(text)], mark)
    twice = apply(once, [(s.start, s.end, s.type) for s in find_secrets(once)], mark)
    assert once == twice and once != text


# ------------------------------------------------------------------ urls
@pytest.mark.parametrize(
    "text, covered",
    [
        # The span is the password: the scheme, the user and the host stay
        # visible (B5). A user that is itself a key is covered with it, and
        # so is a userinfo with no password.
        ("https://u:ab/cd@h", "ab/cd"),
        ("see https://0f3a9c:X@acme.example.com/x", "X"),
        ("https://0f3a9c0f3a9c0f3a:X@acme.example.com/x", "0f3a9c0f3a9c0f3a:X"),
        ("https://svc-payments-prod-eu-1:Pw9@h", "Pw9"),
        ("redis://:hunter2@cache:6379", "hunter2"),
        ("redis://hunter2@cache:6379", "hunter2"),
        (_DSN, "pw"),
        ("postgres://u:p@ss/w0rd@h", "p@ss/w0rd"),
        ("postgres://app:fake-pw58'@db:5432/shop", "fake-pw58'"),
        ('{"u":"https:\\/\\/u:Pr0dPassw0rd@h"}', "Pr0dPassw0rd"),
    ],
)
def test_a_url_s_password_is_read(text, covered):
    assert [t for t, _ in _spans(text)] == [covered]


@pytest.mark.parametrize(
    "text",
    [
        "http://localhost:3000/@vite",
        "https://a1b2c3d4@o0.ingest.example.io/1",
        "https://example.com/a?next=x@y.com",
        "git@github.com:org/repo.git",
    ],
)
def test_a_url_with_no_password_has_no_span(text):
    assert find_secrets(text) == []


def test_the_scheme_names_the_type():
    mysql = "mysql://u:Pw9x@db.example.com"  # pragma: allowlist secret
    amqp = "amqp+ssl://u:Pw9x@mq.example.com"  # pragma: allowlist secret
    assert _spans(mysql)[0][1] == _spans(amqp)[0][1] == "DATABASE_URL"
    ftp = "ftp://u:Pw9x@files.example.com"  # pragma: allowlist secret
    assert _spans(ftp)[0][1] == "CREDENTIAL_URL"


# ------------------------------------------------------------------ shapes
_TELEGRAM = (
    "5123456789:AA" + "emNy9TLICzlHcujWNhbDhiYVnlvLrxfWf"  # pragma: allowlist secret
)
_DISCORD = (
    "M"
    + "nQvWys81vp7hB1dx8PpD5KH.K_hEAS.pTyGJMuHbEL31IeL2HPcHyGcFRl"  # pragma: allowlist secret
)
_MAILCHIMP = "7bc4612476c0efecf6c2f708dfc3832c" + "-us12"  # pragma: allowlist secret
_GOOGLE = "AI" + "zaSyD4f9Qk2mR7tW1xZ8cV3bN6hJ0pL5sE2uY"  # pragma: allowlist secret
_HUGGING = "hf" + "_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"  # pragma: allowlist secret


@pytest.mark.parametrize("token", [_TELEGRAM, _DISCORD, _MAILCHIMP, _GOOGLE, _HUGGING])
def test_the_vendor_shapes_read_their_token_in_any_context(token):
    for text in (
        f"st={token}",
        f'{{"cfg": "{token}"}}',
        f"X={token} # rotated",
        f"Authorization: Bearer {token}",
    ):
        assert [t for t, _ in _spans(text)] == [token], text


@pytest.mark.parametrize(
    "text",
    [
        "build 20261220:AAB finished",  # too short for a bot token
        "sha 7bc4612476c0efecf6c2f708dfc3832c-usage",  # not a data centre
        "MyServiceName.v1beta.ListRequests",  # dotted name, wrong widths
    ],
)
def test_the_vendor_shapes_spare_their_lookalikes(text):
    assert find_secrets(text) == []


# ------------------------------------------------------------------ cap
def _log(lines: int) -> str:
    return "".join(
        f"2026-12-20T10:00:00Z api request id={i:05d} ok\n" for i in range(lines)
    )


def test_past_the_cap_each_record_is_withheld_whole():
    text = "  first line\nsecond line\n\n  third line  \n[REDACTED]\n"
    line = engine.steps("  first line\n")
    spans = find_secrets(text, cap=line)  # line 1 fits
    assert spans == [Span(13, 24, "WITHHELD"), Span(28, 38, "WITHHELD")]


def test_the_record_that_would_pass_the_cap_is_withheld():
    text = f"key {GHP}\nnext\n"
    whole = engine.steps(text)
    assert find_secrets(text, cap=whole - 1)[-1] == Span(
        len(text) - 5, len(text) - 1, "WITHHELD"
    )
    assert find_secrets(text, cap=whole) == find_secrets(text)


@pytest.mark.parametrize("style", sorted(STYLES))
def test_capped_output_is_stable(style):
    text = f"key {GHP}\n" + _log(30) + f"again {GHP} from 10.0.0.5\n"
    whole = engine.steps(text)
    mark = STYLES[style]
    for cap in (64, 1024, whole // 4, whole // 2, 3 * whole // 4):
        once = apply(
            text, [(s.start, s.end, s.type) for s in find_secrets(text, cap=cap)], mark
        )
        again = find_secrets(once, cap=cap)
        assert apply(once, [(s.start, s.end, s.type) for s in again], mark) == once


def test_an_atom_is_charged_nothing():
    mark = "<GITHUB_TOKEN_0123456789abcdef>"
    assert engine.steps(f"a {mark} b") == engine.steps("a  b")


def test_a_call_is_charged_for_its_text_alone():
    assert engine.steps(_log(400)) == 4 * engine.steps(_log(100))
    # Known before a reader runs, so it is the same whatever a parser does.
    assert engine.steps("abc") == 3 * engine.CHAR_WEIGHT
    assert engine.steps('a: [b, {"token": 1}]\n<') == (
        22 * engine.CHAR_WEIGHT
        + engine.LINE_WEIGHT
        + engine.ANGLE_WEIGHT
        + 2 * engine.CLOSER_WEIGHT
        + engine.COMMA_WEIGHT
        + 2 * engine.QUOTE_WEIGHT
        + 3 * engine.WORD_WEIGHT
        + 2 * engine.COLON_WEIGHT
        + 2 * engine.BRACKET_WEIGHT
        + engine.TRIGGER_WEIGHT
    )


def test_a_mark_over_any_stretch_only_lowers_the_charge():
    # Rule 5 by construction: a mark parts the text, it never joins it (a
    # `to` and a `ken` around one are no trigger).
    text = 'a: [b, {"token": 1}]\npassword: x, api_key=[y]\n'
    whole = engine.steps(text)
    for a in range(len(text)):
        for b in range(a + 1, len(text) + 1):
            assert engine.steps(text[:a] + "[REDACTED]" + text[b:]) < whole
    assert engine.steps("to[REDACTED]ken") == 5 * engine.CHAR_WEIGHT


def test_the_cap_is_three_times_the_largest_realistic_text():
    assert engine.CAP == 3 * max(engine.steps(r.text) for r in large.rows())


def test_a_realistic_megabyte_does_not_reach_the_cap():
    costliest = max((r.text for r in large.rows()), key=engine.steps)
    assert len(costliest) >= 1_000_000
    assert not engine.reached_cap(costliest)
    assert engine.reached_cap(costliest * 5)


@pytest.mark.parametrize("fmt", sorted(large.GENERATORS))
def test_two_realistic_megabytes_in_one_call_do_not_reach_the_cap(fmt):
    (row,) = (r for r in large.rows((2048,)) if r.extra["fmt"] == fmt)
    assert len(row.text) >= 2_000_000
    assert not engine.reached_cap(row.text)


# ------------------------------------------------------------------ readers
_B64 = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"  # pragma: allowlist secret


def _fill(n: int) -> str:
    return (_B64 * 8)[:n]


#: One exemplar per reader, in the engine's priority order: knocking the
#: reader out must change what the engine writes for it.
_ID = "11111111-2222-3333-4444-555555555555"
_EXEMPLARS = (
    _PEM.format(middle="b3BlbnNzaC1rZXk"),
    "-----BEGIN " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEAx1\nAAAAB3NzaC1yc2E\n",
    "postgres://app:" + "pw@db",
    "https://u:" + "Pw9x@db.example.com",
    GHP,
    "xo" + "xb-123456789012-" + _fill(12),
    "gl" + "pat-" + _fill(20),
    "sk" + "_live_" + _fill(24),
    "SG." + _fill(22) + "." + _fill(43),
    "sq0" + "atp-" + _fill(22),
    "see AccountKey=" + _fill(86) + "== here",  # the key rule reads to the end
    "https://hooks.slack.com/services/T0AB/B0CD/" + _fill(12),
    f"https://h.webhook.office.com/webhookb2/{_ID}@{_ID}/IncomingWebhook/" + "0a" * 16,
    base64.b64encode(b"-----BEGIN " + b"PRIVATE KEY-----\nMIIB").decode(),
    "https://discord.com/api/webhooks/123456/" + _fill(24),
    "sk-" + _fill(32),
    "pk-" + _fill(32),
    _GOOGLE,
    _HUGGING,
    "AK" + "Cp" + _fill(69),
    "dc" + "kr_pat_" + _fill(27),
    "see ENC(" + _fill(32) + ") here",
    _TELEGRAM,
    _DISCORD,
    _MAILCHIMP,
    "AK" + "IA" + "Q7RXZ2M4N6P8T3VW",
    "aws_secret_access_key = " + _fill(40),
    "eyJhbGciOiJIUzI1NiJ9."
    + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    + _fill(27),  # pragma: allowlist secret
    "Authorization: Bearer " + "abc123def456",  # pragma: allowlist secret
    "Authorization: Basic " + "dXNlcjpwYXNzd29yZA==",  # pragma: allowlist secret
    "Authorization: " + "abc123def456",
    "k8s_secret_" + "0a" * 16,
    "apikey" + "0a" * 16,
    "10.1.2.3",
    "00:1A:2B:3C:4D:5E",
)


def test_every_reader_has_an_exemplar():
    assert len(_EXEMPLARS) == len(engine.READERS)


@pytest.mark.parametrize("index", range(len(_EXEMPLARS)))
def test_every_reader_is_load_bearing_for_its_exemplar(index, monkeypatch):
    text = _EXEMPLARS[index]
    before = find_secrets(text)
    assert before, text
    never = re.compile(r"(?!)(?P<secret>x)")
    readers = list(engine.READERS)
    readers[index] = dataclasses.replace(readers[index], regex=never)
    monkeypatch.setattr(engine, "READERS", tuple(readers))
    assert find_secrets(text) != before, engine.READERS[index].type


# ------------------------------------------------------------------ behaviour
def test_a_value_after_blank_lines_is_read():
    value = _fill(40)
    text = "aws_secret_access_key =\n\n  " + value + "\n"
    assert value in [t for t, _ in _spans(text)]


def test_overlapping_spans_are_written_as_one():
    text = "k8s_secret_" + "0a" * 16 + "-00:1A:2B:3C:4D:5E"
    spans = find_secrets(text)
    assert spans[0].start == 0 and spans[0].end >= text.index(":4D") + 3


@pytest.mark.parametrize("mark", ["[REDACTED]", "[api_key]", "<redacted>"])
def test_every_run_of_a_line_is_read(mark):
    other = "gh" + "p_" + _fill(36)
    text = f"{mark} {GHP} {mark} {other} {mark}"
    assert [t for t, _ in _spans(text)] == [GHP, other]


def test_no_reader_sees_a_withheld_record(monkeypatch):
    # The withheld tail is marks to every reader from the start.
    seen = []
    real = engine._Pass.__init__

    def spy(self, text, atoms, *args, **kwargs):
        seen.append((text, atoms))
        real(self, text, atoms, *args, **kwargs)

    monkeypatch.setattr(engine._Pass, "__init__", spy)
    text = "plain\n" + "password: x9\n" * 3
    find_secrets(text, cap=engine.steps("plain\n"))
    assert [atoms for _, atoms in seen] == [[(6, 18), (19, 31), (32, 44)]]


def test_a_trigger_after_one_inside_a_mark_still_opens_a_window():
    key = "apikey" + "0a" * 16
    assert _spans(f"[REDACTED:api_key] {key}") == [(key, "API_KEY")]


@pytest.mark.parametrize(
    "text, value, kind",
    [
        ("from 10.20.30.40: refused", "10.20.30.40", "IP_ADDRESS"),
        ("peer 192.168.1.10.", "192.168.1.10", "IP_ADDRESS"),
        ("hw 00:1a:2B:3c:4D:5e up", "00:1a:2B:3c:4D:5e", "MAC_ADDRESS"),
        ("eth0 00-1A-2B-3C-4D-5E", "00-1A-2B-3C-4D-5E", "MAC_ADDRESS"),
    ],
)
def test_a_network_identifier_is_read_exactly(text, value, kind):
    assert _spans(text) == [(value, kind)]


@pytest.mark.parametrize(
    "text",
    ["build 24-01-02-03-04-05", "v10.1.2.3.4", "8.8.8.8", "110.1.2.3"],
)
def test_a_network_lookalike_is_not_read(text):
    assert find_secrets(text) == []


def test_a_key_block_starting_on_another_blocks_end_line_is_read_whole():
    # F2: the second block's header line stops the truncated reader, so only
    # the whole-block reader covers its body.
    first = _PEM.format(middle="b3BlbnNzaC1rZXk")
    second = _PEM.format(middle="X-Custom: 1\nMIIEowSECRETSECRETSECRETx1")
    text = first + second
    covered = {i for s in find_secrets(text) for i in range(s.start, s.end)}
    body = text.index("MIIEowSECRET")
    assert set(range(body, body + 25)) <= covered


@pytest.mark.parametrize("style", sorted(STYLES))
def test_a_chain_of_glued_shapes_is_read_whole_on_the_first_pass(style):
    # Each shape is read only once its left neighbour is a span: the IP's
    # `(?<!\d\.)` sees the token's last digit until the token is written.
    token = "gh" + "p_" + _fill(35) + "9"
    text = "AK" + "IA" + "Q7RXZ2M4N6P8T3VW" + token + ".10.1.2.3"
    spans = find_secrets(text)
    assert [s.type for s in spans] == ["AWS_ACCESS_KEY", "GITHUB_TOKEN", "IP_ADDRESS"]
    mark = STYLES[style]
    once = apply(text, [(s.start, s.end, s.type) for s in spans], mark)
    assert (
        find_secrets(once) == []
        or apply(once, [(s.start, s.end, s.type) for s in find_secrets(once)], mark)
        == once
    )


def _whsec_chain(links: int) -> str:
    # Each link is read only once the link after it is written (#3174's
    # round chain): `[+/](?!whsec_)` sees the next link until it is a mark.
    return ("whsec" + "_" + "a" * 19 + "/") * links + "whsec" + "_" + "a" * 20


def test_a_chain_that_settles_within_the_rounds_is_read_link_by_link():
    text = _whsec_chain(engine.SETTLE_ROUNDS - 1)
    assert [s.type for s in find_secrets(text)] == ["API_KEY"] * engine.SETTLE_ROUNDS


@pytest.mark.parametrize("style", sorted(STYLES))
def test_a_chain_that_does_not_settle_withholds_its_record(style):
    text = "before\n" + _whsec_chain(engine.SETTLE_ROUNDS) + "\nafter\n"
    spans = find_secrets(text)
    line = text.index("whsec")
    assert spans == [Span(line, text.index("\nafter"), "WITHHELD")]
    mark = STYLES[style]
    once = apply(text, [(s.start, s.end, s.type) for s in spans], mark)
    assert find_secrets(once) == []


def test_settling_a_long_chain_costs_linear_steps():
    small, large_ = engine.steps(_whsec_chain(256)), engine.steps(_whsec_chain(1024))
    assert large_ < 4 * small * 1.5


def test_a_record_whose_own_windows_pass_the_cap_is_withheld():
    text = f"plain words\nkey {GHP}\n"
    whole = engine.steps(text)
    assert find_secrets(text, cap=whole) == find_secrets(text)
    assert find_secrets(text, cap=whole - 1) == [
        Span(text.index("key"), len(text) - 1, "WITHHELD")
    ]


@pytest.mark.parametrize(
    "tail, value",
    [
        (
            " " + "-----BEGIN " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEAx1\n-----END "
            "PRIVATE KEY-----\n",
            "MIIEowIBAAKCAQEAx1",
        ),
        (" aws_secret_access_key =\n" + _fill(40) + "\n", _fill(40)),
    ],
)
def test_an_unsettled_record_keeps_the_spans_reaching_past_it(tail, value):
    text = _whsec_chain(12) + tail
    covered = {i for s in find_secrets(text) for i in range(s.start, s.end)}
    at = text.index(value)
    assert set(range(at, at + len(value))) <= covered


def test_the_trigger_search_is_linear_in_hits():
    # A hit per run, each run between marks: one set insert per hit.
    assert_linear_growth(
        find_secrets,
        lambda n: "[ip]10." * n,
        small=512,
        label="trigger hits between marks",
    )


def test_a_crlf_text_is_read_as_its_lf_twin():
    # H8: the readers see one line-end grammar; offsets are the text's own.
    for text in (
        "password:\n  Hunter2xQ9\n",
        'client_secret:\n  "Qz9Lm22kd81x"\n',
        "password:\n  - Hunter2xQ9\n  - Second9xQ\n",
        "password: |\n  Hunter2xQ9\n  two9Xq\nx: 1\n",
        'password: "Hunt\\\n  er2xQ9"\nx: 1\n',
        "a \\\n  password=Hunter2xQ9 \\\n  -v\n",
        _PEM.format(middle="b3BlbnNzaC1rZXk"),
        "kind: Secret\nstringData:\n  dsn: Zx81kd92LqPm77\n",
    ):
        want = [text[s.start : s.end] for s in find_secrets(text)]
        crlf = text.replace("\n", "\r\n")
        got = [crlf[s.start : s.end] for s in find_secrets(crlf)]
        assert want and [g.replace("\r\n", "\n") for g in got] == want


def test_withheld_lines_are_trimmed_to_their_content():
    text = "lead 10.1.2.3\n  \t x y \t\n\n \n\tz\r\n"
    cap = engine.steps("lead 10.1.2.3\n")
    assert find_secrets(text, cap=cap) == [
        Span(5, 13, "IP_ADDRESS"),
        Span(text.index("x"), text.index("y") + 1, "WITHHELD"),
        Span(text.index("z"), text.index("z") + 1, "WITHHELD"),
    ]


# ------------------------------------------------------------------ the cut (B5)
def _cut_by_records(text: str, atoms: list, cap: int) -> int:
    charge = 0
    for a, b in engine._records(text):
        charge += sum(engine._weigh(text[x:y]) for x, y in marks.runs(atoms, a, b))
        if charge > cap:
            return a
    return len(text)


def test_the_cut_is_the_record_the_charge_passes_the_cap_in():
    pieces = ["\n", "\n\n", " \t\n", "\r\n", "password: x", "k: v\n", "[1,2]", "{"]
    pieces += ["[REDACTED]", "<PASSWORD_0123456789abcdef>", "\0", "token=ab", "x"]
    for seed in range(600):
        r = random.Random(seed)
        text = "".join(r.choice(pieces) for _ in range(r.randrange(1, 40)))
        atoms, whole = marks.atoms(text), engine.steps(text)
        for cap in {0, max(whole - 1, 0), whole, whole // 2, whole // 3}:
            want = _cut_by_records(text, atoms, cap)
            assert engine._withheld_from(text, atoms, cap) == want, (text, cap)


def test_the_cut_weighs_few_stretches(monkeypatch):
    # Weighing every record took 19 s on 4 MB of blank lines.
    calls, real = [], engine._weigh
    monkeypatch.setattr(
        engine, "_weigh", lambda t, **how: calls.append(len(t)) or real(t, **how)
    )
    text = "\n" * 200_000 + "[{" * 100
    cap = engine.steps("\n" * 200_000) + 50 * engine.BRACKET_WEIGHT
    assert engine._withheld_from(text, [], cap) == 200_000
    assert len(calls) < 40 and sum(calls) < 5 * len(text)


@pytest.mark.parametrize("opener, closer", ["[]", "{}"])
@pytest.mark.parametrize("gap", ["", " ", "\n", "\r\n"])
@pytest.mark.parametrize("depth", [32, 33, 34, 70])
def test_openers_past_the_depth_bound_hide_nothing(opener, closer, gap, depth):
    # The secret after the run is read whether or not its starts are skipped.
    text = gap.join(opener * depth) + gap + '"password": "q8w9x"' + closer * depth
    at = text.index("q8w9x")
    covered = {k for s in find_secrets(text) for k in range(s.start, s.end)}
    assert set(range(at, at + 5)) <= covered
