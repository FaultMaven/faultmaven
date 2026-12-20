"""Build the local tiers: stored, planted and turn (plan 7 §5.2; D5).

    python -m tests.eval.redaction_acceptance.local_tiers --out DIR \\
        [--evidence data/evidence] [--db data/faultmaven.db] [--seed 20261219]

‼ D5: these tiers hold real stored pastes, so they are written only to
``--out`` (a directory in no git work tree; the call refuses one inside
any) and never committed. Every source is opened read-only.

- ``stored``: every distinct stored paste as is. Truth is the real secrets the
  domain survey found (a k8s Secret's ``data`` value that decodes to a private
  key, ``secretId`` under a Secret's ``data``); every other span is a false
  positive until a hand check says otherwise.
- ``planted``: a stored paste with one credential written into a line of the
  target format in that format's own syntax, rows per format following the
  measured byte mix (``4-input-domain-profile.md`` table 2b). ``fmt`` names it.
- ``turn``: prose with no secret: user turns, case titles and descriptions,
  and the shipped runbooks; every span is an over-read.
"""

from __future__ import annotations

import argparse
import base64
import collections
import json
import os
import pathlib
import random
import re
import sqlite3
import string
import sys

from tests.eval.redaction_acceptance import rowset

_REPO = pathlib.Path(__file__).resolve().parents[3]
_ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
_ap.add_argument("--out", type=pathlib.Path, required=True)
_ap.add_argument("--evidence", type=pathlib.Path, default=_REPO / "data/evidence")
_ap.add_argument("--db", type=pathlib.Path, default=_REPO / "data/faultmaven.db")
_ap.add_argument(
    "--runbooks", type=pathlib.Path, default=_REPO / "resources/knowledge/pack/runbooks"
)
_ap.add_argument("--seed", default="20261219")
ARGS = _ap.parse_args() if __name__ == "__main__" else None
if ARGS is None:
    raise ImportError("local_tiers runs as a script only")
OUT = ARGS.out.resolve()
if any((d / ".git").exists() for d in (OUT, *OUT.parents)):
    sys.exit(f"refusing --out {OUT}: inside a git work tree (D5)")
EVIDENCE, DB, RUNBOOKS = ARGS.evidence, ARGS.db, ARGS.runbooks
rng = random.Random(int(ARGS.seed))

# ------------------------------------------------------------- sources
PASTES = []
_seen = set()
for p in sorted((EVIDENCE).rglob("*.txt")):
    try:
        t = p.read_text("utf-8")
    except UnicodeDecodeError:
        continue
    if t in _seen:
        continue
    _seen.add(t)
    PASTES.append((str(p.relative_to(EVIDENCE)), t))

# ------------------------------------------------------------- line classes (profile.py's)
TS = re.compile(
    r"^(?:\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}|\[?\d{2}:\d{2}:\d{2}|"
    r"[A-Z][a-z]{2} [ \d]\d \d{2}:\d{2}:\d{2}|[IWEF]\d{4} \d{2}:\d{2}|"
    r"\d{2}/[A-Z][a-z]{2}/\d{4}|\d{10}(?:\.\d+)?\s|\[\d+(?:\.\d+)?\]|\S+ - - \[)"
)
LEVEL = re.compile(
    r"\b(?:INFO|WARN(?:ING)?|ERROR|DEBUG|FATAL|TRACE|CRITICAL|level=\w+)\b"
)
LOGFMT = re.compile(r"(?:\b[\w.]+=(?:\"[^\"]*\"|\S+)\s+){2,}[\w.]+=")
LABEL = re.compile(r"^(\s*)([A-Z][\w .()/-]{0,40}):(\s+)(\S.*)$")
YAMLKV = re.compile(r"^(\s*)([a-z][\w.-]*): (\S.*)$")
ENVL = re.compile(r"^(\s*)(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)$")
PROMPT = re.compile(r"^(?:[\w.@-]+(?::[~\w/.-]*)?)?\$ ")


def is_json_obj(s):
    try:
        return isinstance(json.loads(s), dict)
    except ValueError:
        return False


def cls(line):
    s = line.strip()
    if not s:
        return "blank"
    if PROMPT.match(line):
        return "shell"
    if s[0] == "{" and s[-1] == "}" and is_json_obj(s):
        return "json-line"
    i = s.find("{")
    if i > 0 and s.endswith("}") and is_json_obj(s[i:]):
        return "log+json"
    if TS.match(s) or (LEVEL.search(s) and len(s) > 30):
        return "logfmt" if LOGFMT.search(s) else "log"
    if LOGFMT.search(s):
        return "logfmt"
    if ENVL.match(line):
        return "env"
    if (
        re.match(r"^\s*[-+]", line)
        and line[:1] in "+-"
        and not line.startswith(("---", "+++"))
    ):
        return "diff"
    if YAMLKV.match(line):
        return "yaml"
    if LABEL.match(line):
        return "label"
    return "other"


LINES = collections.defaultdict(list)  # class -> [(paste index, line start, line)]
for pi, (_, t) in enumerate(PASTES):
    pos = 0
    for ln in t.split("\n"):
        LINES[cls(ln)].append((pi, pos, ln))
        pos += len(ln) + 1

# ------------------------------------------------------------- values
WORDS = "correct horse battery staple orbit lemon violet tundra marble quiet ember falcon river".split()


def rnd(n, alphabet=string.ascii_letters + string.digits):
    return "".join(rng.choice(alphabet) for _ in range(n))


def v_password():
    kind = rng.choice(["alnum", "human", "phrase", "punct", "alnum"])
    if kind == "alnum":
        return rnd(16)
    if kind == "human":
        return (
            rng.choice(["Summer", "Winter", "Orders", "Admin"])
            + str(rng.randint(2019, 2026))
            + rng.choice("!#$%")
        )
    if kind == "phrase":
        return " ".join(rng.sample(WORDS, rng.randint(3, 4)))
    return rnd(5) + rng.choice("@:/#!&*") + rnd(4) + rng.choice("@!%") + rnd(3)


def v_token():
    kind = rng.choice(["ghp", "akia", "stripe", "jwt", "b64", "hex", "slack", "glpat"])
    if kind == "ghp":
        return "ghp_" + rnd(36)
    if kind == "akia":
        return "AKIA" + rnd(16, string.ascii_uppercase + string.digits)
    if kind == "stripe":
        return "sk_" + "live_" + rnd(24)
    if kind == "jwt":
        b = lambda n: rnd(n, string.ascii_letters + string.digits + "_-")
        return "eyJ" + b(30) + ".eyJ" + b(40) + "." + b(43)
    if kind == "slack":
        return "xoxb-" + rnd(12, string.digits) + "-" + rnd(24)
    if kind == "glpat":
        return "glpat-" + rnd(20)
    if kind == "hex":
        return rnd(40, "0123456789abcdef")
    return rnd(40, string.ascii_letters + string.digits + "+/")


PW_KEYS = [
    "password",
    "db_password",
    "DB_PASSWORD",
    "dbPassword",
    "REDIS_PASSWORD",
    "adminPassword",
    "POSTGRES_PASSWORD",
    "mysql_root_password",
    "passwd",
    "rabbitmq_pass",
    "MYSQL_PWD",
]
TOK_KEYS = [
    "token",
    "api_key",
    "API_KEY",
    "apiKey",
    "access_token",
    "auth_token",
    "client_secret",
    "clientSecret",
    "secret",
    "SECRET_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "GITHUB_TOKEN",
    "x-api-key",
]


def key_and_value():
    if rng.random() < 0.55:
        return rng.choice(PW_KEYS), v_password()
    return rng.choice(TOK_KEYS), v_token()


def yaml_scalar(v):
    if v[:1] in "!&*@`'\"{}[]%|>#?:-," or ": " in v or " #" in v or v != v.strip():
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"', 1
    return v, 0


# ------------------------------------------------------------- planting
class Skip(Exception):
    pass


def splice(text, at, insert, secrets_in_insert, clear_in_insert=()):
    """Insert ``insert`` at ``at``; spans inside the insert are relative."""
    new = text[:at] + insert + text[at:]
    return (
        new,
        [[at + s, at + e] for s, e in secrets_in_insert],
        [[at + s, at + e] for s, e in clear_in_insert],
    )


def span_of(hay, needle, start=0):
    i = hay.index(needle, start)
    return [i, i + len(needle)]


TLS = re.compile(
    r'(?m)"?(?:tls\.key|ssh-privatekey|private[._-]?key)"?\s*:\s*"?(LS0t[A-Za-z0-9+/=]{40,})'
)
SECRET_ID = re.compile(r'(?m)^\s*"?secretId"?\s*:\s*"?([A-Za-z0-9+/=]{24,})"?\s*$')


def stored_truth(t):
    """The real secrets a stored paste holds (S-tier truth; R rows keep them)."""
    sec = []
    for m in TLS.finditer(t):
        try:
            dec = base64.b64decode(m.group(1) + "===")
        except Exception:
            continue
        if b"PRIVATE KEY" in dec[:60]:
            sec.append(m.span(1))
    for m in SECRET_ID.finditer(t):
        sec.append(m.span(1))
    return sec


def plant_log(text, ls, line):
    m = re.match(r"^(.*?\b(?:\]|\w)\s*:\s)", line) if len(line) > 20 else None
    prefix = (
        m.group(1) if m and len(m.group(1)) < 80 else line[: min(len(line), 30)] + " "
    )
    k, v = key_and_value()
    tmpl = rng.choice(
        [
            ("connecting to postgres://app:{V}@db-01.internal:5432/orders", "pw"),
            ("request headers: Authorization: Bearer {V}", "tok"),
            ("auth failed for user=svc password={V}", "pwnospace"),
            ("loaded credentials from env, {K}={V}", "kv"),
            ("redis AUTH {V} rejected: WRONGPASS", "pwnospace"),
        ]
    )
    msg, kind = tmpl
    if kind == "tok":
        v = v_token()
    elif kind in ("pw", "pwnospace"):
        v = rnd(14) if rng.random() < 0.5 else (rnd(6) + "!" + rnd(5))
    elif " " in v:
        v = v.replace(" ", "-")
    body = msg.replace("{K}", k)
    pre, post = body.split("{V}")
    ins = prefix + pre + v + post + "\n"
    s = len(prefix) + len(pre)
    return splice(
        text, ls, ins, [[s, s + len(v)]], [[len(prefix), len(prefix) + len(pre)]]
    )


def plant_logfmt(text, ls, line):
    k, v = key_and_value()
    k = k.lower().replace("-", "_")
    q = " " in v or rng.random() < 0.2
    val = '"' + v + '"' if q else v
    gaps = [m.start() for m in re.finditer(r" (?=[\w.]+=)", line)]
    if not gaps:
        raise Skip
    g = rng.choice(gaps)
    ins = " " + k + "=" + val
    s = 1 + len(k) + 1 + (1 if q else 0)
    new = text[: ls + g] + ins + text[ls + g :]
    return new, [[ls + g + s, ls + g + s + len(v)]], [[ls + g + 1, ls + g + 1 + len(k)]]


def plant_json(text, ls, line):
    i = line.find("{")
    if i < 0 or line[i + 1 : i + 2] == "}":
        raise Skip
    k, v = key_and_value()
    if rng.random() < 0.25:
        k2 = "Authorization"
        v = v_token()
        mem = '"headers":{"' + k2 + '":"Bearer ' + v + '"},'
        s = mem.index("Bearer ") + 7
        return splice(
            text, ls + i + 1, mem, [[s, s + len(v)]], [[1, 1 + len("headers")]]
        )
    mem = '"' + k + '":"' + v + '",'
    s = len(k) + 4
    return splice(text, ls + i + 1, mem, [[s, s + len(v)]], [[1, 1 + len(k)]])


def plant_label(text, ls, line):
    m = LABEL.match(line)
    ind = m.group(1)
    k, v = key_and_value()
    k = rng.choice([k, k.upper().replace("-", "_")])
    pad = m.group(3)
    ins = ind + k + ":" + pad + v + "\n"
    nl = text.find("\n", ls)
    at = len(text) if nl < 0 else nl + 1
    s = len(ind) + len(k) + 1 + len(pad)
    if nl < 0:
        ins = "\n" + ins
        s += 1
    return splice(
        text,
        at,
        ins,
        [[s, s + len(v)]],
        [[s - len(pad) - 1 - len(k), s - len(pad) - 1]],
    )


def plant_yaml(text, ls, line):
    m = YAMLKV.match(line)
    ind = m.group(1)
    nl = text.find("\n", ls)
    at = len(text) if nl < 0 else nl + 1
    lead = "" if nl >= 0 else "\n"
    mode = rng.choice(["sibling", "sibling", "envpair", "secretdoc"])
    k, v = key_and_value()
    if mode == "sibling":
        k = rng.choice([k.lower(), k])
        sv, qd = yaml_scalar(v)
        ins = lead + ind + k + ": " + sv + "\n"
        s = len(lead) + len(ind) + len(k) + 2 + qd
        return splice(
            text,
            at,
            ins,
            [[s, s + len(sv) - 2 * qd]],
            [[s - qd - 2 - len(k), s - qd - 2]],
        )
    if mode == "envpair":
        name = rng.choice(
            [
                "DB_PASSWORD",
                "API_KEY",
                "REDIS_PASSWORD",
                "STRIPE_SECRET_KEY",
                "JWT_SECRET",
            ]
        )
        sv, qd = yaml_scalar(v)
        if not qd and rng.random() < 0.4:
            sv, qd = '"' + v + '"', 1
        ins = lead + ind + "- name: " + name + "\n" + ind + "  value: " + sv + "\n"
        s = ins.index("value: ") + 7 + qd
        return splice(
            text,
            at,
            ins,
            [[s, s + len(v)]],
            [[ins.index(name), ins.index(name) + len(name)]],
        )
    # a Secret manifest appended as another command's output
    raw = (
        v
        if rng.random() < 0.5
        else (
            "-----BEGIN RSA PRIVATE "
            + "KEY-----\n"
            + rnd(64, string.ascii_letters + string.digits + "+/")
            + "\n-----END RSA PRIVATE "
            + "KEY-----\n"
        )
    )
    key = (
        "tls.key"
        if raw.startswith("-----")
        else rng.choice(["password", "api-key", "token", "DB_PASSWORD"])
    )
    b64 = base64.b64encode(raw.encode()).decode()
    if rng.random() < 0.3:
        doc = (
            '{"apiVersion":"v1","data":{"'
            + key
            + '":"'
            + b64
            + '","username":"YXBw"},"kind":"Secret","metadata":{"name":"app-creds"},"type":"Opaque"}\n'
        )
    else:
        doc = (
            "apiVersion: v1\ndata:\n  "
            + key
            + ": "
            + b64
            + "\n  username: YXBw\nkind: Secret\nmetadata:\n  name: app-creds\ntype: Opaque\n"
        )
    ins = (
        "\n$ kubectl get secret app-creds -o "
        + ("json" if doc[0] == "{" else "yaml")
        + "\n"
        + doc
    )
    s = ins.index(b64)
    t = len(text) if not text.endswith("\n") else len(text)
    return splice(
        text, t, ins, [[s, s + len(b64)]], [[ins.index("YXBw"), ins.index("YXBw") + 4]]
    )


SHELL_T = [
    ("mysql -h db-01 -u app -p{V} -e 'show processlist'", "glued"),
    ("mysqldump -uroot -p{V} orders > /tmp/orders.sql", "glued"),
    ("curl -s -u admin:{V} https://grafana.internal/api/health", "nospace"),
    ("PGPASSWORD={V} psql -h db-01 -U app -c 'select 1'", "nospace"),
    ("redis-cli -h cache-01 -a {V} ping", "nospace"),
    ("export {K}={V}", "kv"),
    ("docker login -u deploy -p {V} registry.internal", "nospace"),
    (
        "kubectl create secret generic app --from-literal=password={V} --dry-run=client -o yaml",
        "nospace",
    ),
    ('curl -H "Authorization: Bearer {T}" https://api.internal/v1/status', "tok"),
    ("helm upgrade app ./chart --set db.password={V}", "nospace"),
    ("mysql --user=app --password={V} -h db-01", "nospace"),
    ("docker run -e DB_PASSWORD={V} app:1.4", "nospace"),
    ("sshpass -p {V} ssh ops@bastion uptime", "nospace"),
    ("vault login {T}", "tok"),
]


def plant_shell(text, ls, line):
    tmpl, kind = rng.choice(SHELL_T)
    k, v = key_and_value()
    if kind == "tok":
        v = v_token()
    elif kind in ("glued", "nospace"):
        v = rnd(14) if rng.random() < 0.6 else rnd(5) + rng.choice("!%^") + rnd(6)
    elif kind == "kv":
        if " " in v:
            v = v.replace(" ", "_")
        k = k.upper().replace("-", "_")
    body = tmpl.replace("{K}", k).replace("{T}", "{V}")
    pre, post = body.split("{V}")
    prompt = PROMPT.match(line).group(0)
    ins = prompt + pre + v + post + "\n"
    s = len(prompt) + len(pre)
    return splice(text, ls, ins, [[s, s + len(v)]])


def plant_env(text, ls, line):
    k, v = key_and_value()
    k = k.upper().replace("-", "_")
    q = " " in v or rng.random() < 0.25
    val = ('"' + v + '"') if q else v
    m = ENVL.match(line)
    ins = m.group(1) + k + "=" + val + "\n"
    s = len(m.group(1)) + len(k) + 1 + (1 if q else 0)
    return splice(
        text, ls, ins, [[s, s + len(v)]], [[len(m.group(1)), len(m.group(1)) + len(k)]]
    )


def plant_ini(text, ls, line):
    k, v = key_and_value()
    if rng.random() < 0.5:
        k = k.upper().replace("-", "_")
        ins = 'Environment="' + k + "=" + v.replace(" ", "_") + '"\n'
        v = v.replace(" ", "_")
        s = len('Environment="') + len(k) + 1
    else:
        k = k.lower()
        ins = k + " = " + v + "\n"
        s = len(k) + 3
    return splice(text, ls, ins, [[s, s + len(v)]])


def plant_diff(text, ls, line):
    k, v = key_and_value()
    v2 = v_password()
    sv, qd = yaml_scalar(v)
    sv2, qd2 = yaml_scalar(v2)
    ins = "-  " + k + ": " + sv2 + "\n+  " + k + ": " + sv + "\n"
    s2 = 3 + len(k) + 2 + qd2
    s1 = ins.index("\n") + 1 + 3 + len(k) + 2 + qd
    return splice(text, ls, ins, [[s2, s2 + len(v2)], [s1, s1 + len(v)]])


def plant_other(text, ls, line):
    v = v_token()
    tmpl = rng.choice(
        [
            "Using registry token {V}",
            "export token was {V} (rotated)",
            "credential: {V}",
            "{V}",
        ]
    )
    pre, post = tmpl.split("{V}")
    ins = pre + v + post + "\n"
    return splice(text, ls, ins, [[len(pre), len(pre) + len(v)]])


def plant_prose(text, ls, line):
    v = v_password().replace(" ", "")
    tmpl = rng.choice(
        [
            "I reset the db password to {V} this morning but it still fails",
            "the admin login is admin / {V} on the staging box",
            "we rotated it, the new one is {V}",
        ]
    )
    pre, post = tmpl.split("{V}")
    ins = pre + v + post + "\n"
    return splice(text, ls, ins, [[len(pre), len(pre) + len(v)]])


def plant_sql(text, ls, line):
    v = rnd(12)
    tmpl = rng.choice(
        [
            "ALTER USER app WITH PASSWORD '{V}';",
            "CREATE USER 'ro'@'%' IDENTIFIED BY '{V}';",
            "mysql> SET PASSWORD FOR 'app'@'%' = '{V}';",
        ]
    )
    pre, post = tmpl.split("{V}")
    ins = pre + v + post + "\n"
    return splice(text, ls, ins, [[len(pre), len(pre) + len(v)]])


# format -> (measured byte share %, line class to plant at, planter)
MIX = {
    "log": (20.9, "log", plant_log),
    "logfmt": (14.9, "logfmt", plant_logfmt),
    "label": (11.7, "label", plant_label),
    "yaml": (8.8, "yaml", plant_yaml),
    "shell": (7.6, "shell", plant_shell),
    "log+json": (5.7, "log+json", plant_json),
    "json-line": (5.3, "json-line", plant_json),
    "other": (4.1 + 2.1, "other", plant_other),
    "diff": (3.0, "diff", plant_diff),
    "prose": (3.0 + 1.9, "other", plant_prose),
    "env": (1.5 + 1.2, "env", plant_env),
    "ini": (1.4, "env", plant_ini),
    "sql": (0.1, "other", plant_sql),
}
TOTAL_R = 900
MIN_R = 25

rows = []


def add(id_, tier, fmt, text, secrets=(), clear=(), idem_only=False, note=""):
    rows.append(
        dict(
            id=id_,
            tier=tier,
            fmt=fmt,
            text=text,
            secrets=[list(x) for x in secrets],
            clear=[list(x) for x in clear],
            idem_only=idem_only,
            note=note,
        )
    )


for fmt, (share, lc, planter) in MIX.items():
    n = max(MIN_R, round(TOTAL_R * share / 100))
    pool = LINES[lc]
    made = tries = 0
    while made < n and tries < n * 50:
        tries += 1
        pi, ls, line = rng.choice(pool)
        text = PASTES[pi][1]
        try:
            new, sec, clr = planter(text, ls, line)
        except Skip:
            continue
        for s, e in sec:
            assert 0 <= s < e <= len(new), (fmt, s, e)
        own = [
            list(x)
            for x in stored_truth(new)
            if not any(x[0] < e and s < x[1] for s, e in clr)
        ]
        add(f"R-{fmt}-{made}", "R", fmt, new, [*sec, *own], clr, note=PASTES[pi][0])
        made += 1

# ------------------------------------------------------------- S: stored pastes as is
for path, t in PASTES:
    add(f"S-{path}", "S", "stored", t, stored_truth(t))

# ------------------------------------------------------------- P: prose and runbooks
db = sqlite3.connect("file:" + str(DB) + "?mode=ro", uri=True)
seen = set()
for mid, content in db.execute(
    "select message_id, content from case_messages where role='user'"
):
    if content and content not in seen:
        seen.add(content)
        add(f"P-turn-{mid}", "P", "user-turn", content)
for cid, title, desc in db.execute("select case_id, title, description from cases"):
    for part, t in (("title", title), ("description", desc)):
        if t and t not in seen:
            seen.add(t)
            add(f"P-case-{cid}-{part}", "P", "case-text", t)
for p in sorted((RUNBOOKS).rglob("*.md")):
    add(f"P-runbook-{p.relative_to(RUNBOOKS)}", "P", "runbook", p.read_text("utf-8"))


_TIER = {"R": "planted", "S": "stored", "P": "turn"}
OUT.mkdir(parents=True, exist_ok=True)
by: dict[str, list] = collections.defaultdict(list)
for r in rows:
    tier = _TIER[r["tier"]]
    by[tier].append(
        rowset.Row(
            id=r["id"],
            tier=tier,
            consumer="grammar",
            kind="leak" if r["secrets"] else "overread",
            text=r["text"],
            secrets=r["secrets"],
            clear=r["clear"],
            extra=dict(fmt=r["fmt"], source=r["note"]),
        )
    )
for tier, rs in by.items():
    errors = rowset.validate(rs)
    if errors:
        sys.exit(f"{tier}: {errors[:3]}")
    rowset.write(OUT / f"{tier}.jsonl", rs)
    print(tier, len(rs))
