"""The single-pass secret finder, stage B1: marks, shapes, URL passwords,
network identifiers and the whole-call cap (plan 7 §2.2, §2.3, §3).

The acceptance rows gate the stage (``test_secrets_acceptance_gate_b1.py``); these
pin the rules each part states, with a positive control for each.
"""

from __future__ import annotations

import pytest

from faultmaven.infrastructure.security.secrets import engine, marks
from faultmaven.infrastructure.security.secrets.engine import Span, find_secrets
from tests.eval.redaction_acceptance import large
from tests.eval.redaction_acceptance.styles import STYLES, apply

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
    assert _spans(plain) == [(plain[:18], "CREDENTIAL_URL")]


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
        # The span is the scheme, separator and userinfo (main's extent), so
        # a key written as the user is covered too; the host stays visible.
        ("https://u:ab/cd@h", "https://u:ab/cd@"),
        ("see https://0f3a9c:X@acme.example.com/x", "https://0f3a9c:X@"),
        ("redis://:hunter2@cache:6379", "redis://:hunter2@"),
        (_DSN, _DSN[9:27]),
        ("postgres://u:p@ss/w0rd@h", "postgres://u:p@ss/w0rd@"),
        ("postgres://app:fake-pw58'@db:5432/shop", "postgres://app:fake-pw58'@"),
        ('{"u":"https:\\/\\/u:Pr0dPassw0rd@h"}', "https:\\/\\/u:Pr0dPassw0rd@"),
    ],
)
def test_a_url_userinfo_is_read_with_its_scheme(text, covered):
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
    spans = find_secrets(text, cap=engine.TRIGGER_STEPS * 13)  # line 1 fits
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


def test_steps_grow_linearly_and_count_the_work():
    assert engine.steps(_log(400)) == 4 * engine.steps(_log(100))
    assert engine.steps("abc") == 3 * engine.TRIGGER_STEPS
    # A window charges its atom-free characters once more per shape.
    assert engine.steps(f"t {GHP}") > len(f"t {GHP}") * engine.TRIGGER_STEPS


def test_the_cap_is_four_times_the_largest_realistic_text():
    assert engine.CAP == 4 * max(engine.steps(r.text) for r in large.rows())


def test_a_realistic_megabyte_does_not_reach_the_cap():
    biggest = max((r.text for r in large.rows()), key=len)
    assert len(biggest) >= 1_000_000
    assert not engine.reached_cap(biggest)
    assert engine.reached_cap(biggest * 5)
