"""``tests/eval/secret_grammar/domain.py`` (#3496 G1a) on its rulings' pins and
texts, the corpus, the pack, and ``grammar_bar diff``'s groups and exit codes."""

from __future__ import annotations

import functools
import pathlib
import re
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
    return RedactionSpan(text.index(part), text.index(part) + len(part), "PASSWORD")


def _chars(text: str, part: str) -> set:
    return set(range(text.rindex(part), text.rindex(part) + len(part)))


#: A ``-p`` word glued shut: #3486's rows, #3480's critique's, one look-alike.
OUT_VALUES = [
    """["mysql", "-u", '-pab, "mysqldump",'-pS3cret']""",
    """[mysql, '-u', "-pA9', mysql, "-pS3cret'] "x\"""",
    """["mysql", "-p3306", '-pab, "mysqldump",'-pS3cret']""",
    """[mysql, '-ptrue', "-pA9', mysql, "-pS3cret'] "x\"""",
    """["mysql", '-pOld, "x",'-pS3cretPw9']""",
]
#: A quote left open before the value, a cut line's shape: in domain.
LEFT_OPEN = [
    """mysql , "x , '-p mysqladmin,'-p ''' S3cret'""",
    'mysql -u root "unclosed -pS3cret',
    'api-1  | level=info bin=mysql args="-uroot -pS3cret -e sel',
    '[audit] comm="mysql" cmdline="-uroot -pS3cret shop',
    '{"binary": "mysql", "argv": "-uroot -pS3cret --host db --execute sel',
    'mysql -uroot -p"S3cret',
    "run mysqldump and tell 'em the flag is -pS3cret",
]
# fmt: off
#: #3487's rows, which main already fails in a replace shape: placed out.
OUT_REREAD = ['["mysqladmin", "-pS3 mysql, -p"]"', '["mysqladmin", "-u", "-pS3 mysql, -p"]"',
              """mysql mariadb\\",-u, -p" 'passwd=9'] -"""]
IN_REREAD = ['["mysqladmin", "-pS3cretXYZ mysql, -p"]', "mysql -uroot -pS3cret db  # it's fine",
             "10.0.0.5password=hunter2"]
#: (text, value): in domain, every lost value character a loss, never an over-read.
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
    ("mysql '-pOldPw1 and then '-pS3cretPw9'", P),  # a look-alike main reads whole
    ('["mysql", \'-pOld, "x",\'-pNew\',password=S3cretPw9', P),  # another reader's
    ('["mysql", \'-pOld, "x",\'-pNew\'&&PGPASSWORD=S3cretPw9 psql', P),
    ('["mysql", \'-pOld, "x",\'-pNew\',token=ghp_abcdefghijklmnopqrstuvwxyz0123456789]', 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'),  # pragma: allowlist secret
    ("mysql '-pOld'\\''Pw1' '-pS3cretPw9' db", P),
    ("mysql '-pit's -p'S3cretPw9'", P),
    ('mysqldump -uroot -p\'Old\'\\\'\'Pw1\', "x", \'-pS3cretPw9\' shop', P),
    ("mysql '-pOld'\\''Pw1' -h 'db '-pS3cretPw9", P),  # a -p flag inside a word
    ("mysql -p'Old'\\''Pw1' db; mysql -uroot MYSQL_PWD='S3cretPw9'", P),  # a key word  # pragma: allowlist secret
    ('mysqldump -uroot -p\'Old\'\\\'\'Pw1\', "x", --password \'S3cretPw9\' shop', P),
    ("['mysql', -p'Old'\\''Pw1' token: S3cretPw9zz]", "S3cretPw9zz"),
    ("mysql -p'Old'\\''Pw1' db; --db-password 'S3cretPw9'", P),  # any value main reads
    ("mysql -p'Old'\\''Pw1' db; x {\\\"password\\\": \\\"S3cretPw9\\\"} 'y", P),
    ("mysql -p'Old'\\''Pw1' db; echo 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'", "ghp_abcdefghijklmnopqrstuvwxyz0123456789"),  # pragma: allowlist secret
    ("mysqldump -uroot '-pOldPw1'&&--password 'S3cretPw9' shop", P),  # a control operator
    ('mysql -p\\"Old Pw1\\"\\t-p\\"S3cretPw9\\" -e sel', P),  # an escaped blank
    ("mysql '-pOld,password=S3cretPw9' db", P),  # in the -p word: never past it
    ("[mysql, -p3306\\ttoken: S3cretPw9zz]", "S3cretPw9zz"),  # an escaped blank ends it
]
#: The critique's texts (7862099538), then ruling 7862211589's A-C; a bare one's is P.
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
#: PR #3497's review (7862912691) and ruling (7863554347), all in domain.
REVIEW = [
    "5' rack unit; redis-cli -a S3cretPw9 ping; password=S3cretPw9",
    "msg='can't connect' password=S3cretPw9 host=db",
    "I got the 'can't connect' error so I ran mysql -uroot -pS3cretPw9 prod",
    "tell 'em to run mysql -uroot -pS3cretPw9 prod",
    "back in the '90s we ran mysql -uroot -pS3cretPw9 prod",
    "I logged in as the admins', then ran mysql -h db -u app -pS3cretPw9 shop",
    'a 27" monitor; then mysql -uroot -pS3cretPw9 prod',
    "2026-12-19 WARN user=bob' login failed password=S3cretPw9",
    'psql -c "select 1\nfrom t" password=S3cretPw9\ntell \'em it is fixed',
    'mysql -uroot -pS3cretPw9" && echo done',
    "mysql -uroot -pS3cretPw9'",
    "\x1b[33mWARN\x1b[0m: tell 'em to rotate, password=S3cretPw9",
    'cmd="mysql -uroot -pS3cretPw9',
    "echo 'backup starting; mysqldump -uroot -pS3cretPw9 > x.sql",
    "tell 'em: mysql -uroot '-pS3cretPw9'",
    "mysql -uroot -e \"use mysql; update user set x='y'\" '-pS3cretPw9'",
    "['mysql', '-e', 'select \\'x\\'', '-pS3cretPw9']",
    "subprocess.run(['mysql', '-h', cfg['db']['host'], '-pS3cretPw9'])  # can't",
    'mysql "x password=S3cretPw9',  # a keyed value is never the class
    "mysql 5' rack '-pOld, '-pS3cretPw9",  # an inch mark under one reading only
    """["mysql", '-pOld, "x",'-pNew'] password=S3cretPw9""",
    """["mysql", '-pOld, "x",'-pNew',redis-cli,-a,S3cretPw9]""",
    "The error was 'can't resolve host' and password=S3cretPw9 was set",
    '$ mysql -e "select 1\n> from t" --password=S3cretPw9 db\n$ git commit -m \'wip',
    '  mysql -uroot -pS3cretPw9"',
    ('mysql -u root \\"unclosed -pS3cret', 'S3cret'),
    'time=2026-12-19T10:01:02Z level=info bin=mysql args="-uroot -pS3cretPw9 -e select 1 from du',  # cut lines
    'exec: mysql argv="-h db -uroot -pS3cretPw9 --batch --exec',
    '2026-12-19 10:01:02 audit: comm="mysql" cmdline="-uroot -pS3cretPw9 shop',
    '2026-12-19T10:01:02Z INFO exec bin=mysql args="-uroot -pS3cretPw9 --exec sel',
    '{"binary":"mysql","argv":"-uroot -pS3cretPw9 -e select 1 from dual wh',
    'app-7d9f app {"exe": "/usr/bin/mysql", "cmdline": "-uroot -pS3cretPw9 --host db --exec',
    'level=info msg="running mysql" args="-uroot -pS3cretPw9 -e select',
    'level=info msg="running mysql with -uroot -pS3cretPw9 against db-prod-3 in eu-we',
    'Dec 19 10:01:02 host app[123]: spawn mysql argv="-uroot -pS3cretPw9 --batch',
    'time=2026-12-19T10:01:02Z level=info bin=mysql args="-uroot -pS3cretPw9 -e select 1"',
    '{"binary":"mysql","argv":"-uroot -pS3cretPw9 -e select 1"}',
    'mysql says "Access denied when I pass -pS3cretPw9',
    'mysql -uroot -h "db -pS3cretPw9',
    "mysql -uroot -h 'db -pS3cretPw9",
    "mysql 'cause -pS3cretPw9",
    "I ran mysqldump but tell 'em the '-pS3cretPw9' flag is wrong",  # look-alikes: no -p word opened it
    "try mysql and tell 'em to use '-pS3cretPw9'",
    "mysql in the '90s took '-pS3cretPw9'",
    "mysql -uroot 'til it breaks '-pS3cretPw9'",
    "argv=[tell 'em, mysql, '-pS3cretPw9']",
    'mysql said "no, then I added "-pS3cretPw9"',
    "mysql use '-u root and '-pS3cretPw9'",
    'mysql -h "db -u root "-pS3cretPw9"',
    "mysqladmin '-pOldPw1 status; mysql -uroot '-pS3cretPw9'",
]
EXPRESSIONS = ["mysql -uroot -p$(cat /run/pw)S3cretPw9 db", "mysql -uroot -p{{ .Values.prefix }}S3cretPw9 db",
               "mysqldump -uroot -p$(vault kv get -field=pw secret/db)S3cretPw9 shop"]  # a -p word's expression
# fmt: on


@pytest.mark.parametrize("text", OUT_VALUES + LEFT_OPEN)
def test_only_a_p_word_glued_shut_is_out(text):
    value = _chars(text, "S3cret")
    for spans in ([], sp.find_redaction_spans(text, SAN)):
        out = domain.out_of_domain(text, value, spans)
        assert out == (value if text in OUT_VALUES else set()), text


def test_a_failure_main_already_shows_is_placed_line_wide():
    for text, out in [(t, True) for t in OUT_REREAD] + [(t, False) for t in IN_REREAD]:
        spans = sp.find_redaction_spans(text, SAN)
        assert spans and domain.rereading_out_of_domain(text, spans) is out, text


@pytest.mark.parametrize("text,value", IN_VALUES)
def test_an_in_domain_value_is_a_loss(text, value):
    spans = sp.find_redaction_spans(text, SAN) or [_at(text, value)]
    judged = domain.judge(text, spans, _chars(text, value))
    assert judged[:3] == (_chars(text, value), set(), set())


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
    f3 = f1.replace("S3cret", "10.0.0.5")  # an address only the sanitizer's set reads
    spans, ip = sp.find_redaction_spans(f3, sp.SECRET_PATTERNS), _chars(f3, "10.0.0.5")
    for patterns, kind in ((sp.SECRET_PATTERNS, "over-read"), (SAN, "loss")):
        read = functools.partial(sp.find_redaction_spans, patterns=patterns)
        assert grammar_bar._placed(Variant(f3, f3, 0), spans, ip, read)[0] == kind


@pytest.mark.parametrize("row", REALISTIC + REVIEW)
def test_realistic_text_is_in_domain(row):
    text, secret = row if isinstance(row, tuple) else (row, P)
    for spans in ([], sp.find_redaction_spans(text, SAN)):
        assert domain.in_domain(text, _chars(text, secret), spans), text


@pytest.mark.parametrize("text", EXPRESSIONS)
def test_a_shell_word_runs_to_its_expressions_end(text):
    spans = sp.find_redaction_spans(text, SAN)
    judged = domain.judge(text, spans, corpus.covered(spans))
    assert judged.loss == _chars(text, text[text.index("-p") + 2 : text.rindex(" ")])
    assert not judged.over_read


def test_the_rows_out_are_the_rows_the_first_head_put_out():
    """Out is ``OUT_VALUES`` alone."""
    rows = [r[0] if isinstance(r, tuple) else r for r in IN_VALUES + REALISTIC + REVIEW]
    out = set()
    for text in rows + LEFT_OPEN + OUT_VALUES:
        spans = sp.find_redaction_spans(text, SAN)
        region = corpus.covered(spans) | corpus.occurrences(text, ["S3cret"])
        out |= {text} if domain.out_of_domain(text, region, spans) else set()
    assert out == set(OUT_VALUES)


#: Glued shut past a bare brace, which ends the list's walk on main and since
#: #3480 alike, so the grammar reads `S3cret` in each.
_BRACED_OUT = [
    """[mysql, -p${PW}, "-pA9', mysql, "-pS3cret'] "x\"""",
    """[mysql, -p${PW}, '-pab, "mysqldump",'-pS3cret']""",
]


def test_an_escaped_double_quote_row_is_a_loss_with_no_out_proof(monkeypatch):
    source = _BRACED_OUT[0]
    v = Variant(_esc(source, 1), source, 1)  # \" opens no string
    spans = sp.find_redaction_spans(v.text, SAN)
    lost = corpus.covered(spans) & _chars(v.text, "S3cret")
    kind, line = grammar_bar._placed(v, spans, lost)
    assert kind == "loss" and "no reading" not in line  # the safe direction
    monkeypatch.setattr(domain, "out_of_domain", lambda t, c, s=(): set(c))
    assert grammar_bar._placed(v, spans, lost)[0] == "out"  # on its source alone


def test_every_corpus_text_is_in_domain():
    marks = {r.text: r.secrets for r in corpus.ROWS}
    for text in corpus.corpus_texts():
        region = corpus.occurrences(text, marks.get(text, ()))
        for patterns in (sp.SECRET_PATTERNS, SAN):
            spans = sp.find_redaction_spans(text, patterns)
            assert domain.in_domain(text, region | corpus.covered(spans), spans), text


def test_every_pack_runbook_span_is_in_domain():
    root = grammar_bar.REPO / "resources/knowledge/pack/runbooks"
    out, spans = [], 0
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        found = sp.find_redaction_spans(text, sp.SECRET_PATTERNS)
        spans += len(found)
        if not domain.in_domain(text, corpus.covered(found), found):
            out.append(str(path.relative_to(root)))
    assert spans >= 10 and out == []


# --- grammar_bar diff: two groups, exit codes unchanged --------------------------

_OUT = _BRACED_OUT[1]
_IN, _IDEM = "mysql -uroot -pS3cretPw9 db", "x=1"


def _grammar(lose: dict, failing=()) -> types.SimpleNamespace:
    """This grammar, losing ``lose[text]``, and failing on ``failing``."""

    def spans(text, patterns):
        kept = corpus.covered(sp.find_redaction_spans(text, patterns))
        kept -= _chars(text, lose[text]) if text in lose else set()
        runs = re.finditer(r"1+", "".join("01"[i in kept] for i in range(len(text))))
        return [RedactionSpan(*m.span(), "SECRET") for m in runs]  # a value whole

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
    """Out-of-domain losses, an in-domain loss, a new idempotency failure: exit 0."""
    lose = {_OUT: "S3cret", _esc(_OUT, 1): "S3cret", _IN: P}
    assert _diff(monkeypatch, _grammar(lose, failing=[_IDEM]), ["db=1"]) == 0
    out = capsys.readouterr().out
    assert "in domain: 1 lost, 0 over-read, 1 newly failing" in out
    assert f"      loss: {_IN!r} (lost {P!r})" in out
    assert "newly failing a replace shape against --base, blocks the PR:" in out
    assert f"        {_IDEM!r} (bare, marker, placeholder)" in out
    assert "out of domain (the class): 2 lost" in out
    assert f"      out: {_OUT!r} (out 'S3cret'; no reading names a token, and" in out
    assert f"      out: {_esc(_OUT, 1)!r} (out 'S3cret'; no reading" in out


def test_diff_still_exits_1_on_a_corpus_loss(monkeypatch, capsys):
    assert _diff(monkeypatch, _grammar({_IN: P}), [_IN]) == 1
    assert f"    lost: {_IN!r}" in capsys.readouterr().out


def test_diff_still_exits_1_on_a_words_loss(monkeypatch):
    item = grammar_bar._labelled([("k", "DB_PASS"), ("s", "="), ("v", "hunter2")])
    head = _grammar({item.text: "hunter2"})
    assert _diff(monkeypatch, head, [_IN], [item]) == 1
    assert _diff(monkeypatch, _grammar({}), [_IN], [item]) == 0
