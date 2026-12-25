"""Stage B6 (the floors stage): the blind floors, the code judge, the forms
with no separator, and what the review of the whole finder found.

What each form reads, and the neighbour beside it that holds no secret, are
rows (``rows/review.jsonl``, ``b6-*``), and what each list entry decides is a
rule row (``rows/rules.jsonl``); here is what a row cannot say.
"""

from __future__ import annotations

import bisect
import random

import pytest

from faultmaven.infrastructure.security.secrets import (
    code,
    commands,
    engine,
    forms,
    lines,
    values,
)
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from faultmaven.infrastructure.security.secrets.keys import key_info
from tests.eval.redaction_acceptance import bounds, floors, rowset, score
from tests.eval.redaction_acceptance.engines import load
from tests.eval.redaction_acceptance.styles import STYLES, apply
from tests.wallclock import assert_linear_growth

pytestmark = pytest.mark.unit

OPAQUE = "Zk9vQ2xw7Rt4bN8sLp3m"  # pragma: allowlist secret


def _read(text: str) -> list[str]:
    return [text[s.start : s.end] for s in find_secrets(text)]


def test_the_committed_blind_rows_hold_their_floors():
    # Rates only: a blind row's text or id is never printed.
    rows = [r for r in rowset.load(("blind",)) if r.consumer == "grammar" and r.text]
    got = floors.check(rows, score.score(load("secrets"), rows))["blind"]
    assert got["holds"], got


@pytest.mark.parametrize(
    "row",
    [
        r
        for r in rowset.load(("review",))
        if r.id.startswith(("b6-form", "b6-ref", "b6-rev", "b6-rv2"))
    ],
    ids=lambda r: r.id,
)
def test_a_form_reads_the_same_on_a_second_pass(row):
    spans = [(s.start, s.end, s.type) for s in find_secrets(row.text)]
    for style in STYLES.values():
        once = apply(row.text, spans, style)
        again = [(s.start, s.end, s.type) for s in find_secrets(once)]
        assert apply(once, again, style) == once


_PEM = "-----BEGIN PRIVATE " + "KEY-----\nMIIB\n-----END PRIVATE " + "KEY-----"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f'secret="{_PEM}"C', id="a letter glued to a block's quote"),
        pytest.param(f"mysql {_PEM}-pS", id="a flag glued to a block"),
        pytest.param("password: |\n  a1\n  b2\n next: x", id="a half-indented line"),
        pytest.param(
            "172.20.3.4ALTER USER p PASSWORD'5'", id="SQL glued to an address"
        ),
    ],
)
def test_a_named_limit_of_the_second_pass(text):
    """Broken text a second pass reads more in (the review of the whole
    finder). No row and no local text is one. A case that starts to pass is
    fixed: take it out."""
    spans = [(s.start, s.end, s.type) for s in find_secrets(text)]
    assert find_secrets(apply(text, spans, STYLES["placeholder"]))


# ------------------------------------------------------------------ the forms
_DIRECTIVE_LINES = {
    "redis": "masterauth {}",
    "redis acl": "ACL SETUSER app reset on >{}",
    "device user": "username u secret 9 {}",
    "device enable": "enable password {}",
    "device neighbor": "neighbor core password 7 {}",
    "device server": "radius-server key {}",
    "snmp": "snmp-server community {} RO",
    "netrc": "default login u password {}",
    "pgpass": "*:5432:*:app:{}",
}


def test_every_directive_reads_its_value():
    assert _DIRECTIVE_LINES.keys() == forms.DIRECTIVES.keys()
    for line in _DIRECTIVE_LINES.values():
        assert _read(line.format("Hunter2x9")) == ["Hunter2x9"], line


@pytest.mark.parametrize("word", sorted(forms.SAID))
def test_a_sentence_says_each_word_s_value(word):
    was = forms.FOREIGN.get(word, "was").split("|")[0]
    assert _read(f"the {word} {was} {OPAQUE} then") == [OPAQUE]
    assert _read(f"the {word} {was} wrong then") == []


def test_what_a_sentence_quotes_is_no_name_and_no_sign():
    assert _read('the token "Zk9vQ2x" is bad') == ["Zk9vQ2x"]
    for quoted in ("reset", "X-Request-Id", "<", "prod/db-2", "a b=c 9"):
        assert _read(f'the token "{quoted}" is bad') == [], quoted


def test_a_key_is_a_secret_s_only_by_the_word_before_it():
    for word in ("the", "your", "encryption", "api", "signing"):
        assert _read(f"{word} key is {OPAQUE} now") == [OPAQUE], word
    for word in ("cache", "primary", "sort", "ok,", "mon"):
        assert _read(f"{word} key is {OPAQUE} now") == [], word


def test_a_table_is_read_under_its_rule_line_only():
    rows = "".join(f"n{i} | v\n" for i in range(300))
    assert _read(f"k | value\n--+--\n{rows}token | Zk9vQ2x\n") == ["Zk9vQ2x"]
    assert _read(f"k | owner\n--+--\n{rows}token | Zk9vQ2x\n") == []
    assert _read(f"k | v\n{rows}token | Zk9vQ2x\n") == []


def test_a_cookie_s_attributes_are_none_of_its_values():
    text = f"Set-Cookie: sid={OPAQUE}; Path={OPAQUE}; Domain={OPAQUE}"
    (span,) = find_secrets(text)
    assert text[: span.start] == "Set-Cookie: sid="


# ------------------------------------------------------------------ the values
def test_an_opaque_value_is_a_random_run():
    for yes in (OPAQUE, OPAQUE.lower(), f"sha-{OPAQUE}", "%2B" * 7 + OPAQUE[:14]):
        assert values.opaque(yes), yes
    for no in (
        "orders.created",
        "a" * 40,
        "1" * 40,
        "4c1f6d1e-0b7f-4a86-b8a6-5d4ff2f8a0c9",
        "/etc/kubernetes/pki/etcd/server/2026/x",
        OPAQUE[:19],
    ):
        assert not values.opaque(no), no


def test_a_token_with_url_signs_is_opaque_and_a_name_or_a_mark_is_not():
    assert values.opaque("kJ8sP2mQ9xLw4-TnB7vR3_cYz6HdF1gKe5-uA0oWiX2jN")
    assert not values.opaque("my-Long-kebab-Name2-of-a-thing-in-prod")
    assert not values.opaque("x <PASSWORD_63626c7d51c63d80> y")


@pytest.mark.parametrize(
    "said",
    "no such token here|not found in store|cannot read the file|could not read it"
    "|unable to read it|failed to read it|error reading the file|invalid for this call"
    "|expired an hour ago|missing from the call|must be set first|must have two parts"
    "|must not be empty|is required by us|was rejected by it|has expired since then"
    "|has been revoked by us|is being denied to all".split("|"),
)
def test_what_a_report_says_of_a_token_is_no_token(said):
    assert _read(f"token: {said}") == []


@pytest.mark.parametrize(
    "said", ["no place like home", "purple monkey dishwasher", "is this it then"]
)
def test_words_that_open_as_no_report_are_a_token(said):
    assert _read(f"token: {said}") == [said]


@pytest.mark.parametrize(
    "line,opens",
    [
        ("if not token:", True),
        ("elif check(password):", True),
        ("for token in tokens:", True),
        ("while not password and tries:", True),
        ("with the root password:", False),
        ("for the vpn password:", False),
        ("when prompted for password:", False),
    ],
)
def test_a_statement_opens_a_block_and_a_sentence_does_not(line, opens):
    assert lines.opens_block(line) is opens


@pytest.mark.parametrize(
    "text,value",
    [
        ("f(password=ab1)", "ab1"),
        ("x = f(password=ab1) + 1", "ab1"),
        ("f(password=a(b)c1)", "a(b)c1"),
        ("connect(u=u, password=ab1).cursor()", "ab1"),
        ("f(password=ab1)c)", "ab1)c)"),
        ("(password=ab1)", "ab1)"),
    ],
)
def test_a_calls_last_argument_ends_at_the_call(text, value):
    assert _read(text) == [value]


def test_a_basic_pair_is_base64_of_a_user_and_a_password():
    assert values.user_and_password("dXNlcjpwdw==")
    for no in ("dXNlcg==", "required", "not base64:", "/w=="):
        assert not values.user_and_password(no), no


def test_a_passphrase_is_no_message():
    token, password = key_info("token"), key_info("password")
    assert values.message("not found in the request", token)
    assert values.message("Error making a request", token)
    assert not values.message("correct horse battery", token)
    assert not values.message("not found in the request", password)


# --------------------------------------------------------------- the code judge
def _code(src: str, bare: bool = False):
    close, opened = {}, []
    for i, c in enumerate(src):
        if c in "([":
            opened.append(i)
        elif c in ")]" and opened:
            close[opened.pop()] = i + 1
    got = code.read(src, 0, len(src), close, code.Place("password", True, bare))
    return None if got is None else [src[a:b] for a, b in got[1]]


@pytest.mark.parametrize(
    "src,literals",
    [
        ('os.environ["DB_PASSWORD"]', []),
        ('cfg.get("k", "Zk9")', ["Zk9"]),
        ('await client.login("u", pw="Zk9")', ["u", "Zk9"]),
        ("60 * 60 * 2", []),
        ("settings.db.password", []),
        ('getattr(settings, "jwt_secret_key", "Zk9")', ["Zk9"]),
        ('jwt.encode(claims, algorithm="RS256")', []),
        ("os.environ.get(", []),
    ],
)
def test_code_gives_its_literals(src, literals):
    assert _code(src) == literals


@pytest.mark.parametrize(
    "src",
    ["Summer(24)", "config.Winter2026", "hunter2", "Winter.Is(coming)now", "f(x)y"],
)
def test_what_only_looks_like_code_is_text(src):
    assert _code(src) is None


def test_code_is_read_to_a_depth():
    deep = "(" * (code.MAX_DEPTH + 1) + "a.b()" + ")" * (code.MAX_DEPTH + 1)
    assert _code(deep[1:-1]) == [] and _code(deep) is None


def test_the_gate_lets_every_code_value_through():
    # ``FIRST`` and ``MAYBE`` are asked before the judge: neither may refuse
    # what it knows.
    for r in rowset.load(("review",)):
        for src in r.text.split(" = ")[1:]:
            if _code(src.split("\n")[0]) is not None and src[0] not in "\"'`":
                assert src[0] in code.FIRST and code.MAYBE.match(src), src


# ------------------------------------------------------------- the review's finds
def _merged(held, spans, at):
    out: list[tuple[int, int]] = []
    for x, y in sorted([h for h in held if h[1] > at] + spans):
        if out and x <= out[-1][1]:
            out[-1] = out[-1][0], max(out[-1][1], y)
        else:
            out.append((x, y))
    return out


def test_held_spans_are_added_where_they_stand():
    class Lines:
        text, spans = " " * 64, ()

    rnd = random.Random(6)
    for _ in range(2000):
        shell = commands.Shell(Lines(), 0, 64, lambda *a: None)  # type: ignore[arg-type]
        want: list[tuple[int, int]] = []
        for _ in range(5):
            shell.frames[-1].at += rnd.choice((0, 0, rnd.randint(0, 12)))
            starts = [rnd.randint(0, 50) for _ in range(rnd.randint(0, 4))]
            spans = [(a, a + rnd.randint(1, 9)) for a in starts]
            want = _merged(want, spans, shell.frames[-1].at)
            shell.hold(spans)
            assert shell.held == want
            assert shell.held_starts == [x for x, _ in want]
        assert bisect.bisect(shell.held_starts, 64) == len(want)


B6_SHAPES = (
    "cmd-joined-flags cmd-joined-pairs cmd-glued-dashes code-calls"
    " code-closed-calls code-last-calls command-outputs directive-keys title-marks"
    " code-alternatives code-arguments mask-runs said-words said-from-to"
    " cookie-pairs table-rows table-rows-ruled netrc-lines piped-passwords"
    " setters queries messages"
).split()


@pytest.mark.parametrize("shape", B6_SHAPES)
def test_a_b6_shape_is_read_in_linear_time(shape):
    fn, small = bounds.PLAN7[shape]
    assert_linear_growth(find_secrets, fn, small=small, label=shape)


def _words(seed: int, of: list[str], most: int = 30) -> str:
    r = random.Random(seed)
    return "".join(r.choice(of) for _ in range(r.randint(1, most)))


def test_no_character_is_charged_more_than_the_bound():
    # ``_MOST`` lets a short text through unweighed, so it may never be low.
    signs = list(" \t\n$:'\"=,;|<>()[]{}&\\") + [*engine._DASHES, *engine._JOINS]
    of = signs + [*engine._COUNTED, *engine._TOKEN_WORDS]
    texts = [w * n for w in of for n in (1, 40)]
    texts += [_words(seed, of) for seed in range(3000)]
    for text in texts:
        charge = engine._weigh(text)
        assert charge <= engine._weigh(text, most=True)
        assert charge <= engine._MOST * len(text), text


#: One line of each directive and form, on its own: nothing else in the text
#: lets it be looked for.
ALONE = """
requirepass Zk9vQ2xw
masterauth Zk9vQ2xw
rootpw --plaintext Zk9vQ2xw
user app on >Zk9vQ2xw
acl setuser app on >Zk9vQ2xw
username admin password 0 Zk9vQ2xw
username admin privilege 15 secret 5 Zk9vQ2xw
enable secret 5 Zk9vQ2xw
enable password Zk9vQ2xw
neighbor 10.0.0.1 password 7 Zk9vQ2xw
tacacs-server key Zk9vQ2xw
radius-server key 7 Zk9vQ2xw
snmp-server community Zk9vQ2xw RO
machine db1 login app password Zk9vQ2xw
default login app password Zk9vQ2xw
db1:5432:app:app:Zk9vQ2xw
*:*:app:app:Zk9vQ2xw
ENV DB_PASSWORD Zk9vQ2xw
echo Zk9vQ2xw | docker login --password-stdin
keytool -list -storepass Zk9vQ2xw
keytool -list -keypass Zk9vQ2xw
cf.setPassword("Zk9vQ2xw")
the password is "Zk9vQ2xw"
Cookie: sid=Zk9vQ2xw7Rt4bN8sLp3m
""".strip().splitlines()


def _spaced(line: str) -> list[str]:
    # A value that holds a trigger: the line is read however it is spaced.
    line = line.replace("Zk9vQ2xw", "Zk9passQ2xw")
    ways = [line.replace(" ", blank) for blank in ("\t", "  ", " \t", "\t ")]
    ways += [w.upper() for w in ways if "ENV" not in w and "set" not in w]
    return [line, *ways, f"\t{line}", f"{line}\r\n", f"x\n{line}\ny"]


@pytest.mark.parametrize("line", ALONE)
def test_a_form_alone_in_a_text_is_read(line):
    assert any("Zk9vQ2xw" in got for got in _read(line)), line


@pytest.mark.parametrize(
    "text",
    [
        "connect to db:5432:password=Zk9vQ2xw",
        "localhost:5432:password:Zk9vQ2xw",
        "app:*:password=Zk9vQ2xw",
        "size on >password=Zk9vQ2xw",
    ],
)
def test_a_forms_word_hides_no_key_after_it(text):
    # The word was taken for the key's trigger, and the key was not looked at.
    assert "Zk9vQ2xw" in _read(text)


@pytest.mark.parametrize(
    "text",
    [
        "name  value\n-- --\n token  Zk9vQ2xw\nd:",
        "name|password\n--+--\n token|Zk9vQ2xw\nd:",
        "g: >\n  name\t\tvalue\n  -- --\n  pass\n token\t\tZk9vQ2xw",
        "machine\n\tpassword \tZk9vQ2xw\n\tn:",
        's:\t"machine\\n\tlogin\tb\\n\tpassword \tZk9vQ2xw\\nd:"',
        'a: "name \\tvalue\\n-- --\\n token \\tZk9vQ2xw\\nd:"',
        "token \tZk9vQ2xw\na \tvalue\n-- --\ntoken \tZk9vQ2xw",
        "machine\n login b\npassword Zk9vQ2xw:",
        'a: "machine\\n password Zk9vQ2xw\\ne:"',
    ],
)
def test_a_line_read_without_the_lines_above_it_is_read_again_under_them(text):
    # A part of the text is read on its own first, and its lines are kept.
    assert _read(text)[-1].rstrip(":") == "Zk9vQ2xw"


@pytest.mark.parametrize("name", ["str", "bytes", "bool", "SecretStr"])
def test_one_word_after_a_bare_key_may_be_a_type(name):
    assert _read(f"def f(password: {name}, x: int):") == []
    assert _read(f"def f(password: {name}9, x: int):") != []


def test_a_form_word_beside_a_pair_changes_nothing():
    pair = f"x=1 &sig[]={OPAQUE}"
    assert _read(pair) == _read(f"cookie {pair}") == []
    # In a cookie the value is the cookie's.
    text = f"?cookie=&sig[]={OPAQUE}"
    assert [(text[s.start : s.end], s.type) for s in find_secrets(text)] == [
        (OPAQUE, "TOKEN")
    ]


def test_a_text_is_searched_only_for_what_stands_in_it(monkeypatch):
    """What a text cannot hold is asked once and never of its lines: with every
    question answered "it may", each text reads the same."""
    texts = [
        r.text
        for r in rowset.load(("review", "issue", "corpus"))
        if r.consumer == "grammar" and r.text and len(r.text) < 4000
    ]
    of = [*forms.SAID, *forms.TRIGGERS, *lines._HINT.words, " ", "\t", "  ", "\n"]
    of += ["username u ", "enable ", "ENV K ", " | ", "****", "xxxxxxxx", " = ", ": "]
    of += [OPAQUE, f'"{OPAQUE}"', "Hunter2pass", " is ", " to ", "set(", "-----\n"]
    texts += [_words(seed, of) for seed in range(1500)]
    texts += [w for line in ALONE for w in _spaced(line)]
    read = [find_secrets(t) for t in texts]
    assert sum(map(bool, read)) > 500

    asked = forms.Standing.__init__

    def every(self, low, here=None):
        asked(self, low, here)
        self.said = list(forms.SAID)
        self.words = self.opens = self.netrc = self.any = True
        self.ruled = 0

    monkeypatch.setattr(forms.Standing, "__init__", every)
    monkeypatch.setattr(lines._Hint, "standing", lambda self, low, here: self.words)
    monkeypatch.setattr(lines.Lines, "_masked", True)
    monkeypatch.setattr(engine._Pass, "_asked", lambda self: engine._ASKED)
    monkeypatch.setattr(
        engine, "_standing", lambda low, among: {w for w in among if w in low}
    )
    for text, spans in zip(texts, read):
        assert find_secrets(text) == spans, text
