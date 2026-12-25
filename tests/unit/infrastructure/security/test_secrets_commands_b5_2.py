"""Stage B5's command reader, by property: a mark where a prompt, a schedule
or a log prefix holds one; lists written as JSON, YAML and prose; the first
word of a value; what a tool's own ``-p`` means; cuts inside a joined line."""

from __future__ import annotations

import itertools

import pytest

from faultmaven.infrastructure.security.secrets import engine, structure
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from tests.eval.redaction_acceptance.styles import STYLES, apply

pytestmark = [pytest.mark.unit, pytest.mark.security]


def _values(text: str) -> list[str]:
    return [text[s.start : s.end] for s in find_secrets(text)]


def _redacted(text: str, mark) -> str:
    return apply(text, [(s.start, s.end, s.type) for s in find_secrets(text)], mark)


#: What stands before a command, each with a place for an address or a mark.
_LEADS = (
    "user@{x}:~$ ",
    "[root@{x} ~]# ",
    "root@{x}:/srv# ",
    "{x}:6379> ",
    "{x}:6379[2]> ",
    "*/5 * * * * HOST={x} ",
    "Dec 22 10:00:00 {x} sh[12]: ",
    "2026-12-22T10:00:00Z {x} INFO cmd: ",
    "+ ",
    "$ ",
)
_COMMANDS = (
    ("mysql -uroot -phunter2abc", ["hunter2abc"]),
    ("redis-cli -a hunter2abc PING", ["hunter2abc"]),
    ("mysql -uroot -p$DB_PASS", []),
    ("mysql -uroot -p", []),
    ("tool --password hunter2abc run", ["hunter2abc"]),
    ("tool --password ${DB_PASS} run", []),
)


@pytest.mark.parametrize(
    "lead, command, want",
    [(lead, *command) for lead in _LEADS for command in _COMMANDS]
    # `AUTH` is a redis session's word, not a shell's.
    + [(lead, "AUTH hunter2abc", ["hunter2abc"]) for lead in _LEADS if "6379" in lead],
)
def test_a_lead_says_the_same_with_an_address_or_its_mark(lead, command, want):
    text = lead.format(x="10.1.2.3") + command
    secrets = [v for v in _values(text) if v != "10.1.2.3"]
    assert secrets == want
    for mark in STYLES.values():
        once = _redacted(text, mark)
        assert _values(once) == [], once
        held = lead.format(x=mark("IP_ADDRESS", "10.1.2.3")) + command
        assert _values(held) == want, held


@pytest.mark.parametrize(
    "words, want",
    [
        (["mysql", "-uroot", "-phunter2abc"], ["hunter2abc"]),
        (["redis-cli", "-a", "hunter2abc"], ["hunter2abc"]),
        (["curl", "-u", "bob:hunter2abc", "x.example"], ["hunter2abc"]),
        (["tool", "--password", "hunter2abc"], ["hunter2abc"]),
        (["tool", "--password=hunter2abc"], ["hunter2abc"]),
        (["mysql", "-uroot", "-p"], []),
        (["ssh", "-p", "2222", "db1"], []),
        (["docker", "run", "-p", "8080:80", "nginx"], []),
    ],
)
def test_a_list_reads_alike_however_it_is_written(words, want):
    quoted = ", ".join(f'"{w}"' for w in words)
    written = {
        "json": f'{{"args": [{quoted}]}}',
        "json, unclosed": f'{{"args": [{quoted}], "x": ',
        "flow yaml": f"args: [{quoted}]\n",
        "block yaml": "args:\n" + "".join(f"  - {w}\n" for w in words),
        "block, after an error": "a: }\n" + "".join(f"- {w}\n" for w in words),
        "prose": f"it ran [{quoted}] and failed",
        "a line": " ".join(words),
    }
    got = {how: _values(text) for how, text in written.items()}
    assert got == dict.fromkeys(written, want)


#: The first word of a value under a secret key, then more words.
_FIRST = ("hunter2abc", "$DB_PASS", "true", "required", "<PASSWORD_0123456789abcdef>")
_REST = ("", " mysql -uroot", " ./run.sh", " psql", " and more words")


@pytest.mark.parametrize("key", ["PASSWORD=", "export DB_PASSWORD=", "password: "])
@pytest.mark.parametrize("first, rest", itertools.product(_FIRST, _REST))
def test_a_first_word_is_read_once(key, first, rest):
    text = key + first + rest
    if first == "hunter2abc":
        assert any(v.startswith(first) for v in _values(text))
        if key.endswith("=") and rest and "more" not in rest:
            assert _values(text) == [first]
    for mark in STYLES.values():
        once = _redacted(text, mark)
        assert _redacted(once, mark) == once


@pytest.mark.parametrize(
    "text",
    [
        "ls -p /srv/data",
        "cp -p a.conf b.conf",
        "nmap -p 22,80,443 10.example",
        "ssh -p 2222 admin@db1",
        "kubectl logs -p web-7d9f",
        "docker run -p 8080:80 nginx",
        "podman run -p 127.0.0.1:5432:5432/tcp pg".replace("127.0.0.1:", ""),
        "mkdir -p /var/lib/app",
        "tool --ask-password now",
        "tool --password-stdin < f",
        "tool --no-password db",
    ],
)
def test_a_flag_that_is_no_password_is_left(text):
    assert _values(text) == []


@pytest.mark.parametrize("mark", STYLES.values(), ids=STYLES)
def test_a_cap_that_cuts_a_joined_line_leaves_nothing_clear(mark):
    text = "x = 1\nmysql -h db \\\n  -uroot \\\n  -phunter2abc \\\n  shop\ny = 2\n"
    whole = engine.steps(text)
    for cap in range(1, whole + 1, 7):
        spans = [(s.start, s.end, s.type) for s in find_secrets(text, cap)]
        once = apply(text, spans, mark)
        assert "hunter2abc" not in once, cap
        again = [(s.start, s.end, s.type) for s in find_secrets(once, cap)]
        assert apply(once, again, mark) == once, cap


@pytest.mark.parametrize(
    "numbers", ["1, 2, 3", "12", "-1.5, 2e3", "1,2,3,4,5,6,7,8", "0.1 , 0.2"]
)
@pytest.mark.parametrize(
    "around", ['{{"password": [{n}]}}', '{{"tokens": [{n}], "a": 1}}', '{{"x": [{n}]}}']
)
def test_a_list_of_numbers_reads_as_its_items_do(numbers, around, monkeypatch):
    text = around.format(n=numbers)
    short = _values(text)
    never = structure.re.compile(r"(?!)")
    monkeypatch.setattr(structure, "_NUMBERS", never)
    assert _values(text) == short


#: What the finder asks once of a line or a text, and no more of each value:
#: each text is one a wrong answer reads otherwise.
ASKED_ONCE = {
    "a closing square bracket": ("[x, token: x7Qp][", ["x7Qp"]),
    "a closing brace": ("{x: 1, token: x7Qp}{", ["x7Qp"]),
    "a comment": ("password=9Xq2z$   #:;)", ["9Xq2z$"]),
    "a string that opens before the key": ("\t'curl',\n\t'api_key='", []),
    "a line that ends in opening brackets": ("PASS={", []),
    "a key with a separator in it": ("DB_PASS=9Xq2z$:", ["9Xq2z$"]),
    "a command of words no blank parts": (
        "(password=x7Qpfoo<kubectl",
        ["x7Qpfoo<kubectl"],
    ),
    "a key right after a line that holds one": (
        "TOKEN=x7Qp$\nTOKEN=hv9Zq2time",
        ["x7Qp$", "hv9Zq2time"],
    ),
    "a client's name": ('{"entrypoint": "mysqldump {z} -phunter2"}', ["hunter2"]),
    "a trigger word under a region": ('{"token": 1}', ["1"]),
    "a mapping below a bracket that opens nothing": (
        "x [y\n{kind: Secret, data: {a: aHY5WnEy}}\n",
        ["aHY5WnEy"],
    ),
    "a list whose items are on the lines below": (
        'x[[\n "a",\n"b"\n]: \n o"ApiKey: 9Xq2z"',
        ["9Xq2z"],
    ),
    "a list below a bracket that opens nothing": (
        "log [abc x\n[abc,\n {name: api_key,\n value: x7Qp}]\n",
        ["x7Qp"],
    ),
}


@pytest.mark.parametrize("text, held", ASKED_ONCE.values(), ids=ASKED_ONCE)
def test_what_is_asked_once_of_a_line_is_right_for_each_value(text, held):
    assert [text[s.start : s.end] for s in find_secrets(text)] == held


#: One JSON line each, broken by a quote in a URL's password: the value is
#: stood in and the rest of the line is read (rule 3a).
BROKEN_LINES = {
    "a command after it": (
        '{"d": "postgres://u:p"s@h/db", "e": "mysql -pX9q"}',
        ['p"s', "X9q"],
    ),
    "a key after it": (
        '{"d": "postgres://u:p"s@h/db", "password": "a, b"}',
        ['p"s', "a, b"],
    ),
    "a second broken one after it": (
        '{"d": "http://u:p"s@h", "e": "http://u:q"r@h", "token": "x7Qp"}',
        ['p"s', 'q"r', "x7Qp"],
    ),
    # Two YAML refuses, whatever is stood in.
    "a tab before it": (
        '\t{"d": "postgres://u:p"s@h/db", "e": "mysql -pX9q"}',
        ['p"s', "X9q"],
    ),
    "a brace after the quote": (
        '{"log": ["https://u:p"}@h/", 1], "e": "mysql -pX9q"}',
        ['p"}', "X9q"],
    ),
    "a key past the document": (
        '{"d": "http://u:p"s@h"} token: x7Qp',
        ['p"s', "x7Qp"],
    ),
    # No document: its strings are read as a line's.
    "a sign past the document": (
        '{"d":"redis://:p"s@h","e":"mysql -pX9q"};',
        ['p"s', "X9q"],
    ),
}


@pytest.mark.parametrize("text, held", BROKEN_LINES.values(), ids=BROKEN_LINES)
def test_a_json_line_a_secret_broke_is_read_past_it(text, held):
    assert _values(text) == held


#: What a shorter way to an answer has to leave as it was.
SHORTER = {
    "a shape where a parse failed, a pair after it": (
        '{k: "redis://:"x7Qp@h","value":hv9Zq2,"name":password}',
        ['"x7Qp', "hv9Zq2"],
    ),
    "a key before the place a parse failed": (
        "password: [x7Qp\n hv9Zq2",
        ["[x7Qp", "hv9Zq2"],
    ),
    "a client's name, then its flag": ('"mysql",\n"-pX9q",\n', ["X9q"]),
    "a client's name alone, twice": ('"mysql",\n[\n"mysql",\n"-pX9q",\n', ["X9q"]),
    "a word joined to a command": ("mysql --password \\\ndocker\n", ["docker"]),
    "a client's name joined to a flag": ('mysql -p\\\n"mysql"', ["mysql"]),
    "a list's words": ("password: [12, null, 9Xq2z, x7Qp]", ["12", "9Xq2z", "x7Qp"]),
    "a list's word after a property": ("password: [ !6x7Qp a]", ["!6x7Qp a"]),
    "a list's word that joins a line": ("token: [\\\n ,]\n", []),
    "a list's counts": ("input_token: [4096, 8192]", []),
    "a list of names": ("secrets: [abc, regcred]", []),
    # Read with the line below it, where its quote closes, not on its own.
    "a line where a parse failed": (
        "} ' secret={: token:}[\n- '",
        ["{", "token:", "}["],
    ),
}


@pytest.mark.parametrize("text, held", SHORTER.values(), ids=SHORTER)
def test_a_shorter_way_gives_the_same_values(text, held):
    assert _values(text) == held


@pytest.mark.parametrize("item", ['"{}",', "'{}',", "- {}", '- "{}"'])
@pytest.mark.parametrize("client", ["mysql", "/usr/bin/mysql"])
def test_a_line_inside_one_list_starts_another(item, client):
    # The same line, inside a list with no secret first: it was kept as one
    # that gives nothing, and the list it starts was not read.
    lists = ["curl", client, "-e"], [client, "-px7Qp"]
    text = "\nother\n".join("\n".join(map(item.format, words)) for words in lists)
    assert _values(text) == ["x7Qp"]


@pytest.mark.parametrize("slashes", range(1, 9))
def test_a_run_of_backslashes_decodes_pair_by_pair(slashes):
    raw = "a" + "\\" * slashes + "nb"
    pairs, odd = divmod(slashes, 2)
    text = "a" + "\\" * pairs + ("\nb" if odd else "nb")
    # Each character's place: the `a`, a pair each, then the `n` and the `b`.
    places = [0, *range(1, 2 * pairs + 1, 2), 2 * pairs + 1, len(raw) - 1]
    assert structure.decode(raw) == (text, places + [len(raw)])


@pytest.mark.parametrize(
    "text, want",
    [
        # What follows the operator is a part of the value and may be a client.
        ("mysql -pQz7;redis-cli -a B9q foo", ["Qz7;redis-cli", "B9q"]),
        ("mysql -pQz7;ls -pfoo", ["Qz7;ls", "foo"]),
        ("redis-cli -a a9&b7; ls", ["a9&b7"]),
        ("(mysql -pab9;ls) x", ["ab9;ls"]),
        ('bash -c "mysql -pab9&&cd /tmp"', ["ab9&&cd"]),
        # A quote or a blank says where the value ends.
        ('mysql -p"ab9"&&cd /tmp', ["ab9"]),
        ("mysql -pab9 && cd /tmp", ["ab9"]),
        ("mysql -pab9;", ["ab9"]),
        # A tag and a pair are their own.
        ("<code>mysql -pab9</code>", ["ab9"]),
        ("app --dsn Server=a;Password=b9x;Database=orders", ["b9x"]),
    ],
)
def test_an_operator_glued_inside_a_value(text, want):
    assert _values(text) == want


def redacted(text: str) -> str:
    found = [(s.start, s.end, s.type) for s in find_secrets(text)]
    return apply(text, found, STYLES["placeholder"])


#: What a script, a log or a prompt glues before a command.
_GLUED_BEFORE = [
    'os.system(f"', 'cmd = r"', "cmd = b'", 's"', "%q(", "print(", "x=$(", '"$(',
    "for d in $(", "root@h:~#", "[pid 12]", "[web1][db]", "foo\\n", '{"cmd":"',
    "```", "\u201c", "x)", "1)", "*", "~",
]  # fmt: skip


@pytest.mark.parametrize("before", _GLUED_BEFORE)
@pytest.mark.parametrize(
    "after",
    ["", " db", ' {db} > /tmp/x")', " \\\n  | grep x)", " <<EOF\nselect 1;\nEOF"],
)
def test_a_client_is_read_whatever_sign_is_glued_before_it(before, after):
    """Ordinary scripts, which main hid and the first wiring did not."""
    text = f"{before}mysql -uroot -pTwo2Pq22{after}"
    assert "Two2Pq22" not in redacted(text)


@pytest.mark.parametrize(
    "text",
    [
        "root@mysql -pTwo2",
        "--name=mysql -pTwo2",
        "mysql-client -pTwo2",
        "a.mysql -pTwo2",
    ],
)
def test_a_name_that_is_a_part_of_a_word_is_no_client(text):
    assert find_secrets(text) == []


@pytest.mark.parametrize(
    "before",
    ["[pid 12]", "[web1][db]", '"[web1]', "env[0]", "prod]", "x=1 [a b]"],
)
def test_a_key_after_a_label_is_read(before):
    assert "Two2Pq22" not in redacted(f"{before}password=Two2Pq22")


def test_a_comma_list_with_blanks_names_a_client():
    assert "Two2Pq22" not in redacted("args: mysql, -uroot, -pTwo2Pq22, db")
