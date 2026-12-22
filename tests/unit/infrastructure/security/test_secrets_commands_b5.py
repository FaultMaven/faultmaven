"""The command reader (plan 7, stage B5): the words of a command line, an argv
list and a redis session, read in step with the line reader."""

import pytest

from faultmaven.infrastructure.security.secrets import clock, engine
from faultmaven.infrastructure.security.secrets.engine import find_secrets
from faultmaven.infrastructure.security.secrets.network import NETWORK
from tests.eval.redaction_acceptance import command_texts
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
