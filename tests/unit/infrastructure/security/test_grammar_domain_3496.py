"""``tests/eval/secret_grammar/domain.py`` (#3496 G1a) on rulings 7861873339
and 7862211589's pins, their realistic texts, the corpus, the pack's
runbooks, and ``grammar_bar diff``'s two groups and exit codes."""

from __future__ import annotations

import pathlib
import types

import pytest

from faultmaven.infrastructure.security import secret_patterns as sp
from faultmaven.infrastructure.security.secret_patterns import RedactionSpan
from tests.eval.secret_grammar import domain, grammar_bar
from tests.eval.secret_grammar.grammar_bar import Variant, _esc
from tests.unit.infrastructure.security import grammar_corpus as corpus

pytestmark = [pytest.mark.unit, pytest.mark.security]

SAN, P = sp.SANITIZER_PATTERNS, "S3cretPw9"


def _at(text: str, part: str) -> RedactionSpan:
    at = text.index(part)
    return RedactionSpan(at, at + len(part), "PASSWORD")


def _chars(text: str, part: str) -> set:
    at = text.rindex(part)
    return set(range(at, at + len(part)))


#: A value no reading tokenizes: #3486's two rows, the #3480 critique's two
#: loss rows, the ruling's (a) counterexample, and the doc's open-reading row.
OUT_VALUES = [
    """["mysql", "-u", '-pab, "mysqldump",'-pS3cret']""",
    """[mysql, '-u', "-pA9', mysql, "-pS3cret'] "x\"""",
    """["mysql", "-p3306", '-pab, "mysqldump",'-pS3cret']""",
    """[mysql, '-ptrue', "-pA9', mysql, "-pS3cret'] "x\"""",
    """mysql , "x , '-p mysqladmin,'-p ''' S3cret'""",
    'mysql -u root "unclosed -pS3cret',
]
#: #3487's rows, which main already fails in a replace shape: placed out.
OUT_REREAD = [
    '["mysqladmin", "-pS3 mysql, -p"]"',
    '["mysqladmin", "-u", "-pS3 mysql, -p"]"',
    """mysql mariadb\\",-u, -p" 'passwd=9'] -""",
]
IN_REREAD = [
    '["mysqladmin", "-pS3cretXYZ mysql, -p"]',
    "mysql -uroot -pS3cret db  # it's fine",
    "10.0.0.5password=hunter2",
]
# fmt: off
#: (text, value): in domain, and every lost value character is a loss, never
#: an over-read: a value with blanks, and one holding a tab (ruling's D).
IN_VALUES = [
    ('["mysql", "-p3306", "-pS3cret"]', "S3cret"),  # #3480
    ('["redis-cli", "-a", "x9Secret", "ping"]', "x9Secret"),  # #3490
    ("password: correct horse battery", "correct horse battery"),
    ("password: ['correct horse battery']", "correct horse battery"),  # #3260
    ("it's broken again:\n  mysql -uroot -pS3cretPw9 prod", P),
    ("password: |\n  correct horse\n  battery staple\n{{- end }}\n", "battery staple"),
    ("{{- if .Values.x }}\npassword: |\n  correct horse\n  battery staple\n", "battery"),
    ("a: 1\n---\nstringData:\n  password: S3cretPw9\n", P),
    ("args: [mysql, -pcorrect horse, db]", "horse"),
    ("mysql -uroot -p'correct horse' db", "horse"),
    ("command: mysql -uroot -p'correct horse' db", "horse"),
    ("{{- if .Values.x }}\nargs:\n  - mysql\n  - -ptab\there\n{{- end }}\n", "\there"),
]
#: The critique's realistic texts (7862099538), then the ruling's findings A,
#: B and C (7862211589); a bare string's secret is ``P``.
REALISTIC = [
    "mysql -uroot -pS3cretPw9 prod   # don't run on the replica",
    "it's broken again: mysql -uroot -pS3cretPw9 prod",
    "I can't log in. I ran `mysql -h db -u app -pS3cretPw9 shop` and got ERROR 1045",
    "$ PGPASSWORD=S3cretPw9 psql -h db -c 'select 1' # doesn't work",
    'mysql -uroot -pS3cretPw9 -e "select *\nfrom users"',
    "curl -u admin:S3cretPw9 https://x/api -d '{\"q\": \"it's\"}'",
    'echo "password=S3cretPw9" >> .env   # Bob\'s box',
    "kubectl exec db-0 -- sh -c \"mysql -uroot -p'S3cretPw9' -e 'show tables'\"",
    "docker run -e POSTGRES_PASSWORD=S3cretPw9 postgres # O'Reilly demo",
    "2026-12-19 10:01:02 ERROR Can't connect to MySQL server; tried mysql -uroot -pS3cretPw9",
    "ERROR 1045 (28000): Access denied for user 'root'@'db' (using password=S3cretPw9",
    'level=error msg="can\'t auth" password=S3cretPw9 host=db',
    'level=error msg="login failed for O\'Brien password=S3cretPw9 host=db',
    '{"level":"error","password":"S3cretPw9","msg":"connect failed","stack":"Traceback (most rec',  # pragma: allowlist secret
    '{"level":"error","msg":"user said: don\'t","password":"S3cretPw9"}\n{"level":"info","msg":"tr',  # pragma: allowlist secret
    'Dec 19 10:01:02 host app[123]: user\'s request failed, db_password="S3cretPw9"',  # pragma: allowlist secret
    'django.db.utils.OperationalError: FATAL: password authentication failed for user "app" ' "(dsn=postgres://app:S3cretPw9@db/x, it's wrong)",  # pragma: allowlist secret
    ("DB_PASSWORD=aB3'xY9zQ", "aB3'xY9zQ"),
    ('DB_PASSWORD=aB3"xY9zQ', 'aB3"xY9zQ'),
    "# Don't commit this\nDB_USER=app\nDB_PASSWORD=S3cretPw9\n",
    "DB_PASSWORD=S3cretPw9 # don't share",
    ("spring.datasource.password=aB3'xY9zQ", "aB3'xY9zQ"),
    ("spring.datasource.password=correct horse battery", "correct horse battery"),
    ("[client]\nuser = root\npassword = correct horse battery\n", "correct horse battery"),
    ("[client]\nuser = root\npassword = aB3'xY9zQ\n", "aB3'xY9zQ"),
    "; it's the prod db\n[database]\npassword = S3cretPw9\n",
    ("DB_PASSWORD=correct horse battery", "correct horse battery"),
    'db:\n  host: x\n  password: S3cretPw9\n  note: "unclosed\n',
    "db:\n  password: S3cretPw9\n\tport: 3306\n",
    "spec:\n  containers:\n  - name: db\n    args:\n    - sh\n    - -c\n    - |\n      # don't remove\n" '      mysql -uroot -pS3cretPw9 -e "select\n      1"\n{{- if .Values.x }}\n  x: 1\n{{- end }}\n',
    "apiVersion: v1\nkind: Secret\nstringData:\n  password: S3cretPw9\n---\napiVersion: v1\n" "kind: ConfigMap\ndata:\n  note: it's fine\n",
    ("password: *S3cretPw9'x", "*S3cretPw9'x"),
    "services:\n  db:\n    image: mysql\n    environment:\n      MYSQL_ROOT_PASSWORD: S3cretPw9\n" '    healthcheck:\n      test: ["CMD", "mysqladmin", "ping", "-pS3cretPw9"]\n' "    command: --init-connect='SET NAMES utf8\n",
    ("password: correct horse battery   # don't share\nuser: 'unclosed\n", "correct horse battery"),
    '{\n\t"db": {\n\t\t"password": "S3cretPw9"\n\t}\n}',  # pragma: allowlist secret
    '{"url": "postgres:\\/\\/app:S3cretPw9@db\\/x"}',
    '{"password": "S3cretPw9", "note": "it\'s",}',  # pragma: allowlist secret
    "{'password': 'S3cretPw9', 'note': \"it's\", 'ok': True, 'n': None}",  # pragma: allowlist secret
    "{'password': 'S3cretPw9', 'msg': 'don\\'t'}",  # pragma: allowlist secret
    ('<property name="password">correct horse battery</property>', "correct horse battery"),
    '<add key="note" value="it\'s"/><password>S3cretPw9</password>',
    "<!-- don't change --><password>S3cretPw9</password>",
    'password = "S3cretPw9" # it\'s the prod one',  # pragma: allowlist secret
    ("db_password = 'don\\'tTell9'", "don\\'tTell9"),  # pragma: allowlist secret
    'const password = "S3cretPw9"; // don\'t commit',  # pragma: allowlist secret
    'password = "S3cretPw9"  # TODO: don\'t hardcode',  # pragma: allowlist secret
    "conn = connect(host='db', password='S3cretPw9')  # can't use env here",
    ('String password = "S3cret\\"Pw9"; // user\'s', 'S3cret\\"Pw9'),  # pragma: allowlist secret
    "Hi, here's what I did:\n\n    mysql -uroot -pS3cretPw9 shop < dump.sql\n\nand it didn't work.",
    "Here's the command (mysql -uroot -pS3cretPw9 shop) and it doesn't work",
    "The password is S3cretPw9 and the user's name is app; password: S3cretPw9",
    ("> can't repro\n> token: S3cretPw9abcdef\n", "S3cretPw9abcdef"),
    "don't run mysql -uroot -p'S3cretPw9' prod",
    "I can't log in, ran mysql -uroot -p'S3cretPw9' db and got 1045",
    ("I can't log in, ran mysql -uroot -p'correct horse' db", "correct horse"),
    "2026-12-19 10:01:02 ERROR Can't connect to MySQL server on 'db' (111); cmd mysql -uroot -p'S3cretPw9'",
    '2026-12-19T10:01:02.123Z {"level":"error","password":"S3cretPw9","msg":"connect failed","sta',  # pragma: allowlist secret
    'app-7d9f-xk2 app {"level":"error","db_password":"S3cretPw9","msg":"connect fai',  # pragma: allowlist secret
    '  | {"password":"S3cretPw9","msg":"connect fai',  # pragma: allowlist secret
    'api-1  | {"password":"S3cretPw9","msg":"connect fai',  # pragma: allowlist secret
    "users' password is password=S3cretPw9",
    "ran it on the admins' host with mysql -h db -u app -pS3cretPw9 shop and got 1045",
    "[2026-12-19 10:01:02] INFO workers' config: password=S3cretPw9",
    "> the customers' env has DB_PASSWORD=S3cretPw9 set",
    "On the devs' machine I ran `mysql -uroot -pS3cretPw9`",
    "| devs' db | mysql -uroot -pS3cretPw9 |",
    "Chris' creds are app / S3cretPw9, password=S3cretPw9",
]
# fmt: on
#: The one realistic text still proven out: a quote opens before the value
#: under every reading (a measurement apostrophe).
STILL_OUT = "5' rack unit; redis-cli -a S3cretPw9 ping; password=S3cretPw9"


@pytest.mark.parametrize("text", OUT_VALUES)
def test_a_value_no_reading_tokenizes_is_out(text):
    value = _chars(text, "S3cret")
    assert domain.out_of_domain(text, value) == value


def test_a_failure_main_already_shows_is_placed_line_wide():
    for text, out in [(t, True) for t in OUT_REREAD] + [(t, False) for t in IN_REREAD]:
        spans = sp.find_redaction_spans(text, SAN)
        assert spans and domain.rereading_out_of_domain(text, spans) is out, text


@pytest.mark.parametrize("text,value", IN_VALUES)
def test_an_in_domain_value_is_a_loss(text, value):
    spans = sp.find_redaction_spans(text, SAN) or [_at(text, value)]
    judged = domain.judge(text, spans, _chars(text, value))
    assert not judged.out and not judged.over_read
    assert judged.loss == _chars(text, value)


def test_a_bare_multi_word_value_is_in_domain_and_main_covers_its_first_word():
    text = "password: correct horse battery"
    read = [text[s.start : s.end] for s in sp.find_redaction_spans(text, SAN)]
    assert read == ["correct"] and domain.in_domain(text, range(10, len(text)))


def test_3488s_findings_are_over_reads():
    f1 = "mysql , '-p mysqladmin,'-p ''' S3cret'"
    spans = sp.find_redaction_spans(f1, SAN)
    assert [f1[s.start : s.end] for s in spans] == [" mysqladmin,'-p ''' S3cret"]
    judged = domain.judge(f1, spans, _chars(f1, " S3cret"))
    assert judged.over_read == _chars(f1, " S3cret") and not judged.loss | judged.out
    assert judged.proof == ("past \"'-p mysqladmin,'-p\" under shell",)
    assert domain.judge(f1, spans, _chars(f1, " mysqladmin,")).loss
    f2 = """["mysql", "-pab, mysql,'-pS3", "-u", "cret", -pX']"""
    wide = [_at(f2, """ab, mysql,'-pS3", "-u", "cret""")]  # a reading that ran on
    judged = domain.judge(f2, wide, _chars(f2, "cret"))
    assert judged.over_read == _chars(f2, "cret") and not judged.loss | judged.out
    assert domain.judge(f2, wide, _chars(f2, "-pS3")).loss == _chars(f2, "-pS3")


@pytest.mark.parametrize("row", REALISTIC + [STILL_OUT])
def test_realistic_text_is_in_domain(row):
    text, secret = row if isinstance(row, tuple) else (row, P)
    assert domain.in_domain(text, _chars(text, secret)) is (text != STILL_OUT)


#: Corpus texts with a covered or marked character proven out (still absolute).
CORPUS_OUT = {
    "password_old='apassword=\"b' c d\"",  # a floor text
    "'cause it fails: mysql -uroot -pFakeRootPw57",  # #3496's rows
    "connecting to postgres://app:fake-pw58'@db:5432/shop fails",
}


def test_every_corpus_text_is_in_domain_or_listed_by_name():
    marks = {r.text: r.secrets for r in corpus.ROWS}
    out = set()
    for text in corpus.corpus_texts():
        region = corpus.occurrences(text, marks.get(text, ()))
        for patterns in (sp.SECRET_PATTERNS, SAN):
            region |= corpus.covered(sp.find_redaction_spans(text, patterns))
        if not domain.in_domain(text, region):
            out.add(text)
    assert out == CORPUS_OUT


def test_every_pack_runbook_span_is_in_domain():
    root = grammar_bar.REPO / "resources/knowledge/pack/runbooks"
    out, spans = [], 0
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        found = sp.find_redaction_spans(text, sp.SECRET_PATTERNS)
        spans += len(found)
        if not domain.in_domain(text, corpus.covered(found)):
            out.append(str(path.relative_to(root)))
    assert spans >= 10 and out == []


# --- grammar_bar diff: two groups, exit codes unchanged --------------------------

_OUT = 'mysql -u root "unclosed -pS3cret'
_IN, _IDEM = "mysql -uroot -pS3cretPw9 db", "x=1"


def _grammar(lose: dict, failing=()) -> types.SimpleNamespace:
    """This grammar, losing ``lose[text]``, and failing on ``failing``."""

    def spans(text, patterns):
        kept = corpus.covered(sp.find_redaction_spans(text, patterns))
        kept -= _chars(text, lose[text]) if text in lose else set()
        return [RedactionSpan(i, i + 1, "SECRET") for i in sorted(kept)]

    def redact(text, patterns, replace):
        once = sp.redact_spans(text, patterns, replace)
        return once + "." if any(t in text for t in failing) else once

    return types.SimpleNamespace(
        SECRET_PATTERNS=sp.SECRET_PATTERNS,
        SANITIZER_PATTERNS=SAN,
        find_redaction_spans=spans,
        redact_spans=redact,
        ref="stand-in",
    )


def _diff(monkeypatch, head, corpus_texts, labelled=()) -> int:
    grammars = {"base": _grammar({}), "head": head}
    monkeypatch.setattr(grammar_bar, "load", grammars.__getitem__)
    monkeypatch.setattr(grammar_bar.corpus, "corpus_texts", lambda: corpus_texts)
    fuzzed = [Variant(_esc(t, d), t, d) for t, d in ((_OUT, 0), (_OUT, 1), (_IN, 0))]
    fuzzed.append(Variant(_IDEM, _IDEM, 0))
    monkeypatch.setattr(grammar_bar, "fuzz", lambda seed: {"commands": fuzzed})
    monkeypatch.setattr(grammar_bar, "words", lambda seed: list(labelled))
    return grammar_bar.diff("base", "head", [], [12], (1,) if labelled else ())


def test_diff_prints_two_groups_and_exits_0_on_fuzz_findings(monkeypatch, capsys):
    """An out-of-domain loss (raw and escaped), an in-domain loss and a new
    idempotency failure on the fuzz: printed, the run exits 0."""
    lose = {_OUT: "S3cret", _esc(_OUT, 1): "S3cret", _IN: P}
    assert _diff(monkeypatch, _grammar(lose, failing=[_IDEM]), ["db=1"]) == 0
    out = capsys.readouterr().out
    assert "in domain: 1 lost, 0 over-read, 1 newly failing" in out
    assert f"      loss: {_IN!r} (lost {P!r})" in out
    assert "newly failing a replace shape against --base, blocks the PR:" in out
    assert f"        {_IDEM!r} (bare, marker, placeholder)" in out
    assert "out of domain (the class): 2 lost" in out
    assert f"      out: {_OUT!r} (out 'S3cret'; no reading names a token" in out
    assert f"      out: {_esc(_OUT, 1)!r} (out 'S3cret'; no reading" in out


def test_diff_still_exits_1_on_a_corpus_loss(monkeypatch, capsys):
    assert _diff(monkeypatch, _grammar({_IN: P}), [_IN]) == 1
    assert f"    lost: {_IN!r}" in capsys.readouterr().out


def test_diff_still_exits_1_on_a_words_loss(monkeypatch):
    item = grammar_bar._labelled([("k", "DB_PASS"), ("s", "="), ("v", "hunter2")])
    head = _grammar({item.text: "hunter2"})
    assert _diff(monkeypatch, head, [_IN], [item]) == 1
    assert _diff(monkeypatch, _grammar({}), [_IN], [item]) == 0
