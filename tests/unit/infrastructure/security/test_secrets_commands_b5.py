"""The command reader (plan 7, stage B5): the words of a command line, an argv
list and a redis session, read in step with the line reader."""

import random
import re

import pytest

from faultmaven.infrastructure.security.secrets import (
    clock,
    commands,
    engine,
    structure,
)
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from faultmaven.infrastructure.security.secrets.network import NETWORK
from tests.eval.redaction_acceptance import command_texts
from tests.eval.redaction_acceptance.styles import STYLES, apply
from tests.wallclock.growth import assert_linear_growth

pytestmark = pytest.mark.unit

_ADDRESSES = {shape.type for shape in NETWORK}


def _found(text: str) -> list[str]:
    return [
        text[s.start : s.end] for s in find_secrets(text) if s.type not in _ADDRESSES
    ]


@pytest.mark.parametrize(
    "text, want",
    [
        # a flag glued to its value, or the next word
        ("mysql -uroot -phunter2 db", ["hunter2"]),
        ("mysql -uroot -p db", []),  # `-p X` asks; X is the database
        ("/usr/bin/mysqldump -pS3cret9 db > out.sql", ["S3cret9"]),
        ("sshpass -p 'hunter 2' ssh ops@db1", ["hunter 2"]),
        ("redis-cli -h cache -a S3cretA9 ping", ["S3cretA9"]),
        ("curl -u admin:hunter2 https://x", ["hunter2"]),
        ("curl -sSu admin:hunter2 https://x", ["hunter2"]),
        ("curl -u admin https://x", []),
        ("curl -u KEY9abc: https://x", ["KEY9abc"]),  # YAML sees a mapping
        ("app --password x9Secret --verbose", ["x9Secret"]),
        # a positional secret
        ("rabbitmqctl add_user app hunter2", ["hunter2"]),
        ("vault login hvs9Xq2", ["hvs9Xq2"]),
        ("docker login -u bob -p hunter2 r.example.com", ["hunter2"]),
        # an owner's words, a port, a name
        ("ssh -p 2222 mysql", []),
        ("cp -p mysql /backup", []),
        ("docker run -p 8080:80 --name mysql app", []),
        # a reference (R10) and a written mark
        ('mysql -p"$MYSQL_PWD" db', []),
        ("mysql -p$(cat /run/secret) db", []),
        ("mysql -p[REDACTED] db", []),
        # several records
        ("mysql -uroot \\\n  -phunter2 db", ["hunter2"]),
        ("- mysql\n- -uroot\n- -phunter2", ["hunter2"]),
        ("a: }\n- mysql\n- -uroot\n- -phunter2", ["hunter2"]),  # broken above
        # argv lists
        ('["mysql", "-uroot", "-phunter2"]', ["hunter2"]),
        ('args: ["--password", "x9Secret"]', ["x9Secret"]),
        ('x ["--password", "x9Secret"', ["x9Secret"]),  # never closed
        # redis
        ("10.0.0.5:6379> AUTH hunter2", ["hunter2"]),
        ("cache-0.prod.svc:6379[2]> AUTH default hunter2", ["hunter2"]),
        ('1.1 [0 10.0.0.5:5] "AUTH" "hunter2"', ["hunter2"]),
        ("redis AUTH failed: WRONGPASS invalid username-password pair", []),
        ("AUTH password: x9", ["x9"]),  # the pair, not its key
        # a sentence about a flag
        ("the --password option is required", []),
        ("error: argument --password: expected one argument", []),
        ("error: argument -p/--password: expected one argument", []),
        ("app --password 'missing'", ["missing"]),  # quoted: a value
    ],
)
def test_a_command_s_secrets(text, want):
    assert _found(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: {}",
        "{{name: Authorization, value: {}}}",
        "- name: Authorization\n  value: {}\n",
        '{{"name": "Authorization", "value": "{}"}}',
        '<add key="Authorization" value="{}"/>',
        'curl -H "Authorization: {}" https://x',
    ],
)
@pytest.mark.parametrize(
    "scheme, secret",
    [
        ("Basic ", "dXNlcjpwYXNz"),
        ("Bearer ", "abc.def.ghi"),
        ("Token ", "abc123def456"),
        ("", "hunter2secret"),
    ],
)
def test_a_header_has_one_extent_in_every_syntax(text, scheme, secret):
    assert _found(text.format(scheme + secret)) == [secret]


@pytest.mark.parametrize("part", range(4))
def test_random_command_texts_are_read_once_in_every_style(part):
    bad = [
        f
        for seed in range(part * 150, part * 150 + 150)
        for f in command_texts.failures(seed)
    ]
    assert bad == []


@pytest.mark.parametrize(
    "seed",
    # Texts a build of this stage read differently on a second pass.
    [801802, 813139, 827371, 839468, 871576, 902246, 907569, 911428, 918627, 922784,
     926360, 933541, 934230, 955850, 958911, 971958, 992136, 1005946],
)  # fmt: skip
def test_the_random_texts_once_misread(seed):
    assert command_texts.failures(seed) == []


@pytest.mark.parametrize(
    "head, unit, tail, small",
    [
        ("", "PASSWORD=x ", "", 512),
        ("mysql ", "a \\\n", "-px9", 512),
        ("password: x, y: ", "[a, ", "", 256),
        ("", "[mysql,-pa]", "", 256),
        ("mysql ", "\\\\", "", 1024),
        ("mysql ", "; ", "", 1024),
        ("", '"AUTH" "x9" ', "", 256),
        ("a: }\n", "- mysql\n- -px9\n", "", 128),
    ],
)
def test_a_hostile_command_text_is_read_in_linear_time(head, unit, tail, small):
    assert_linear_growth(
        find_secrets,
        lambda n: head + unit * n + tail,
        small=small,
        label=f"{unit!r} repeated after {head!r}",
    )


class _Clock:
    """A clock that passes the deadline at its ``n``-th reading."""

    def __init__(self, n: int) -> None:
        self.left = n

    def monotonic(self) -> float:
        self.left -= 1
        return 0.0 if self.left > 0 else 2.0


_TEXT = "mysql -phunter2 db\n[REDACTED] kept: yes\n\npassword: x9y\n"


def test_past_the_deadline_every_record_is_withheld_around_its_marks(monkeypatch):
    monkeypatch.setattr(clock, "time", _Clock(1))
    got = engine.read(_TEXT, deadline=1.0)
    assert got.limit == "deadline"
    assert [_TEXT[s.start : s.end] for s in got.spans] == [
        "mysql -phunter2 db",
        "kept: yes",
        "password: x9y",
    ]
    assert {s.type for s in got.spans} == {"WITHHELD"}


def test_in_time_the_deadline_changes_nothing(monkeypatch):
    monkeypatch.setattr(clock, "time", _Clock(10**9))
    assert engine.read(_TEXT, deadline=1.0) == engine.read(_TEXT)
    assert engine.read(_TEXT).limit is None


def test_the_deadline_can_pass_at_any_reading_and_nothing_is_left_clear(monkeypatch):
    # Whichever reading it passes at, the call either finished or withheld:
    # never a part of the text read and the rest given back as clean.
    whole, limits = engine.read(_TEXT), set()
    for n in range(1, 200):
        monkeypatch.setattr(clock, "time", _Clock(n))
        got = engine.read(_TEXT, deadline=1.0)
        limits.add(got.limit)
        if got.limit is None:
            assert got == whole
        else:
            assert {s.type for s in got.spans} == {"WITHHELD"}
    assert limits == {"deadline", None}


def test_the_deadline_is_the_call_s_own():
    engine.read(_TEXT, deadline=0.0)
    assert engine.read(_TEXT).limit is None


def test_a_call_cut_by_the_cap_says_so():
    assert engine.read(_TEXT, cap=engine.steps(_TEXT) // 2).limit == "cap"


#: Text no YAML or JSON reader takes: the lines after it are the line reader's.
_BROKEN = "{: broken\n"


@pytest.mark.parametrize(
    "text, want",
    [
        # What stands before a flag that names a secret: any mark or break.
        ("app \\\n-password x9Secret\n", ["x9Secret"]),
        ("x $(-password x9Secret ) y", ["x9Secret"]),
        # A client's line is a command's only when that client's own flag or
        # subcommand is on it: an argument list has them on other lines.
        (_BROKEN + "- mysqladmin\n- ping\n- -phunter2\n", ["hunter2"]),
        (_BROKEN + "- vault\n- login\n- hvs9Xq2\n", ["hvs9Xq2"]),
        (_BROKEN + "- docker\n- login\n- -p\n- hunter2\n", ["hunter2"]),
        (_BROKEN + '  "vault",\n  "login",\n  "hvs9Xq2",\n', ["hvs9Xq2"]),
        (_BROKEN + "- a\n- login\n- hunter2\n", []),
        ("vault \\\n  login hvs9Xq2\n", ["hvs9Xq2"]),
        ("mysql -h 10.0.0.5 -phunter2 db", ["hunter2"]),
        # `htpasswd` counts its words from the first, its flags anywhere.
        ("htpasswd f -b bob hunter2", ["hunter2"]),
        # Words with nothing to them are passed, never what follows them.
        ("mysql one two three four -phunter2 five six", ["hunter2"]),
        ('sh -c "one two three" "mysql one two -phunter2"', ["hunter2"]),
        ("vault kv get one two password=x9Secret three", ["x9Secret"]),
    ],
)
def test_a_line_is_read_as_a_command_wherever_its_secret_stands(text, want):
    assert _found(text) == want


def test_a_line_naming_a_client_it_gives_nothing_makes_no_command(monkeypatch):
    # `vault` is a namespace in most logs, `curl` a probe: reading every word
    # of such a line took most of the time of a paste.
    def refuse(*_):
        raise AssertionError("read as a command")

    monkeypatch.setattr(commands.Shell, "__init__", refuse)
    for text in (
        '{"ns": "vault", "msg": "token renewed"}\nvault-0 auth/x/login: token ok\n',
        "curl -fsS -o /dev/null https://10.0.0.5/healthz && echo key\n",
        "mysql server has gone away; key buffer 8\n",
    ):
        find_secrets(text)


@pytest.mark.parametrize(
    "text, want",
    [
        ("vault login hvs9xQ2aa", ["hvs9xQ2aa"]),
        ("vault login -no-print hvs9xQ2aa", ["hvs9xQ2aa"]),
        ("vault -namespace team1 login hvs9xQ2aa", ["hvs9xQ2aa"]),
        ("vault \\\n  login \\\n  hvs9xQ2aa", ["hvs9xQ2aa"]),
        ("- vault\n- login\n- hvs9xQ2aa", ["hvs9xQ2aa"]),
        ("docker --config /x login -u a -p 9x22", ["9x22"]),
        ("vault server refused login for user bob", []),
        ("ns=vault pod vault failed to login at node3", []),
        ("docker login refused at node3", []),
    ],
)
def test_a_login_gives_a_secret_only_as_its_client_s_subcommand(text, want):
    assert [text[s.start : s.end] for s in find_secrets(text)] == want


def test_a_list_dead_after_its_lead_is_what_the_scan_makes_of_it(monkeypatch):
    # The shortcut must give what scanning the list and standing values in do.
    rng = random.Random(5)
    parts = ['"token":', "[1,", "[", "]", "password=x9q", ' "a",', "\\", "{", "}"]
    parts += ['"api_key": "k9x"', "\n", " ", "1,", "x", "[REDACTED]", "<", "'", "[x"]
    texts = ["".join(rng.choices(parts, k=rng.randint(2, 14))) for _ in range(3000)]
    got = [find_secrets(t) for t in texts]
    monkeypatch.setattr(structure, "_DEAD_LIST", re.compile(r"(?!)"))
    assert [find_secrets(t) for t in texts] == got


def test_a_text_with_no_word_to_read_is_not_searched_for_structure(monkeypatch):
    def refuse(*_, **__):
        raise AssertionError("searched")

    monkeypatch.setattr(structure.Regions, "read", refuse)
    text = "image: docker.io/library/nginx:1.25\nhost: 10.0.0.5\n"
    assert [s.type for s in find_secrets(text)] == ["IP_ADDRESS"]


_JOINED = [
    ("mysqldump -h db", "-pZx81Qq77vB app"),
    ("curl -s", "-u bob:Zx81Qq77vB host/path"),
    ("redis-cli -h r", "-a Zx81Qq77vB ping"),
    ("ldapsearch -x", "-w Zx81Qq77vB"),
    ("mongo db", "-p Zx81Qq77vB"),
    ("sshpass", "-p Zx81Qq77vB ssh h"),
    ("smbclient //h/s", "-U bob%Zx81Qq77vB"),
    ("rabbitmqctl", "add_user bob Zx81Qq77vB"),
    ("htpasswd", "-b f bob Zx81Qq77vB"),
    ("docker login -u bob", "-p Zx81Qq77vB"),
    ("vault", "login Zx81Qq77vB"),
]


@pytest.mark.parametrize("client, gives", _JOINED)
@pytest.mark.parametrize("lead", ["", "command: ", "- run: ", "a:\n  b:\n    cmd: "])
def test_a_client_and_its_flag_may_stand_on_two_joined_lines(lead, client, gives):
    # The secret holds no word of the key rule, which would have the scalar
    # read in full whatever its lines are asked.
    assert _found(f"{lead}{client} \\\n      {gives}\n") == ["Zx81Qq77vB"]


def test_a_pair_that_can_yield_nothing_is_what_the_walk_makes_of_it(monkeypatch):
    rng = random.Random(6)
    keys_ = ["a", "kind", "name", "value", "data", "password", "msg", "secrets", "x y"]
    parts = ["Secret", "Zx81Qq77vB", "curl -u bob:Zx81Qq77vB h", "token", "user=a b"]
    parts += ["{b: c}", "[a, 1]", '"\\u0070assword=x9"', "password", "[REDACTED]"]
    texts = []
    for _ in range(2000):
        n = rng.randint(1, 5)
        lines = [f"{rng.choice(keys_)}: {rng.choice(parts)}" for _ in range(n)]
        texts.append("\n".join("  " * rng.randint(0, 1) + x for x in lines))
    got = [find_secrets(t) for t in texts]
    monkeypatch.setattr(structure.Regions, "_yields", lambda *_: True)
    assert [find_secrets(t) for t in texts] == got


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\n# mysql -h db \\\n#   -pZx81Qq77vB\nb: 2\n",
        "a:\n  # curl -s \\\n  #   -u bob:Zx81Qq77vB \\\n  #   host/path\n  b: 2\n",
        "a: 1 # vault \\\n# login Zx81Qq77vB\n",
        "a: 1\n# mysql -h db \\\n#   -pZx81Qq77vB",
    ],
)
def test_a_command_commented_out_over_lines_is_read_in_a_yaml_region(text):
    assert _found(text) == ["Zx81Qq77vB"]


def test_a_comment_is_joined_to_no_line_that_is_none():
    assert _found("a: 1 # a path \\\npassword: Zx81Qq77vB\n") == ["Zx81Qq77vB"]


@pytest.mark.parametrize("region", ["", "a: 1\n"])
@pytest.mark.parametrize("sign", ["# ", "#", "#   ", "// "])
@pytest.mark.parametrize(
    "command",
    [
        "sshpass -p \\\n Zx81Qq77vB ssh h",
        "docker login -u bob -p \\\n Zx81Qq77vB reg.io",
        "redis-cli -a \\\n Zx81Qq77vB ping",
        "mysql --password \\\n Zx81Qq77vB",
        "vault login \\\n Zx81Qq77vB",
        "vault \\\n login Zx81Qq77vB",
        "curl -s \\\n -u \\\n bob:Zx81Qq77vB https://h",
    ],
)
def test_a_joined_comment_s_sign_is_no_word_of_the_command(command, sign, region):
    if region and sign == "// ":
        pytest.skip("no comment of YAML's")
    text = region + "\n".join(sign + line for line in command.split("\n")) + "\n"
    assert _found(text) == _found(command) == ["Zx81Qq77vB"]


def test_a_sign_that_opens_no_comment_stays_a_word():
    # The first record is no comment: a shell reads this `#` as one, not we.
    assert _found("sshpass -p \\\n#x81Qq77vB ssh h") == ["#x81Qq77vB"]


@pytest.mark.parametrize("region", ["", "a: 1\n"])
@pytest.mark.parametrize(
    "note",
    [
        "# foo \\\n# AUTH Zx81Qq77vB",
        "# AUTH Zx81Qq77vB \\\n#   then SET k v",
        "# AUTH \\\n#   Zx81Qq77vB",
    ],
)
def test_an_auth_beside_a_joined_comment_is_read(note, region):
    assert _found(f"{region}{note}\nb: 2\n") == ["Zx81Qq77vB"]


@pytest.mark.parametrize("sign", ["#", "##", "//", "  #"])
@pytest.mark.parametrize(
    "command",
    ["mysql -pZx81Qq77vB", "redis-cli -a Zx81Qq77vB ping", "vault login Zx81Qq77vB"],
)
def test_a_comment_s_sign_is_no_part_of_the_client_s_word(sign, command):
    assert _found(sign + command) == ["Zx81Qq77vB"]


@pytest.mark.parametrize(
    "text", ["#mysql password reset by bob", "#vault login failed", "#curl -u bob h"]
)
def test_a_glued_comment_that_gives_nothing_is_left(text):
    assert _found(text) == []


@pytest.mark.parametrize("shape", ["10.1.2.3", "aa:bb:cc:dd:ee:ff"])
@pytest.mark.parametrize(
    "command",
    [
        "docker {}login -u bob -p Zx81Qq77vB reg.io",
        "{}mysql -pZx81Qq77vB app",
        "{}AUTH Zx81Qq77vB",
        "run {}vault login Zx81Qq77vB",
    ],
)
def test_a_client_s_word_written_on_to_a_shape_is_read_at_once(shape, command):
    # The next pass sees the shape as a mark, and the word after it alone.
    assert "Zx81Qq77vB" in _found(command.format(shape))


def test_a_flag_after_a_second_value_in_its_word_ends_at_the_blank():
    text = '" -token=o apikey:"\\"" -secret=c\tb\\\n"'
    assert _found(text) == ["o", '\\"', "c"]


@pytest.mark.parametrize(
    "text, small",
    [
        (lambda n: "secret: \\\n<add password=-->" * n, 128),
        (
            lambda n: 'value="x"/>value={"name":"DB_PASSWORD","value":"v"},'
            "name=token !w2 WHERE &token=$t$ " * n,
            32,
        ),
        (lambda n: '$t$\t\\"' + "````````password=!t )" * n, 64),
        (lambda n: "{a:b}," + "]" * n, 4096),
    ],
    ids=["joined-records", "quotes-in-values", "values-in-one-word", "closers-alone"],
)
def test_a_text_once_read_again_for_each_value_is_linear(text, small):
    assert_linear_growth(find_secrets, text, small=small, label="the finder")


def test_vault_s_login_after_an_address_is_read_across_joined_lines():
    text = "vault \\\n 10.0.0.5 login Zx81Qq77vB"
    assert _found(text) == ["Zx81Qq77vB"]


def test_a_value_is_no_word_an_argument_parser_said():
    # `argument --password: expected one argument` gives nothing; a value that
    # is that word is a mark on the next pass, and hides nothing after it.
    assert _found("password=argument password:hunter2x") == ["argument", "hunter2x"]
    assert _found("error: argument --password: expected one argument") == []


_PEM = "-----BEGIN PRIVATE " + "KEY-----\nMIIE\n-----END PRIVATE " + "KEY-----"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('"\tpasswd="h""', id="doubled quote"),
        pytest.param('"sudo \\"pass= \\")\\""', id="escaped quote never opened"),
        pytest.param(f'pw:"{_PEM}"d', id="text glued to a key block's quote"),
        pytest.param(f" {_PEM}\n  i\nn:\napiKey:\n  h", id="broken YAML past a block"),
        pytest.param("token:>\rghp_a1e5F6g7H8i9J0k1L2m3", id="lone return past `>`"),
        pytest.param("mysql $( -passwd d)", id="a flag the client has not"),
    ],
)
def test_a_named_limit_of_the_second_pass(text):
    """What is left of 201,000 random command texts (378, 0.19%): broken text
    a second pass reads more in. No row and no local text is one. A case that
    starts to pass is fixed: take it out."""
    once = apply(
        text,
        [(s.start, s.end, s.type) for s in find_secrets(text)],
        STYLES["placeholder"],
    )
    assert find_secrets(once)


@pytest.mark.parametrize("lead", ["", "key: ", "key: |\n  ", "keys:\n- ", "note:\n"])
@pytest.mark.parametrize(
    "after", ["password:\n  {}\n", "password: {}\n", "\npassword:\n- {}\n"]
)
def test_a_key_past_a_whole_key_block_is_read_at_once(lead, after):
    text = lead + _PEM + "\n" + after.format("Zx81Qq77vB")
    assert "Zx81Qq77vB" in _found(text)
