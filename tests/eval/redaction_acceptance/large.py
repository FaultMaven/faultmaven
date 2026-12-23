"""Large realistic texts, generated (plan 7 §5.3; what-did-not-work item 7).

Deterministic and synthetic, so nothing large is committed: ``kubectl get -o
yaml`` with ``last-applied-configuration``, Helm-values ConfigMaps, Argo CD
Applications, a pg_dump, an OpenAPI document, a many-section TOML file, an
address-dense access log, two JSON-lines logs, a CSV export, a base64 blob,
a table of addresses, coordinate pairs, a bracket-heavy log, short JSON lines
and a job runner's command trace, each from 10 KB to 1 MB. A text plants credentials
in its own syntax and may label values next to them that must stay clear, so
it is also a row (tier ``large``). None may reach an
engine's whole-call cap; ``timegate.py`` times the 1 MB ones.

    python -m tests.eval.redaction_acceptance.large --list
"""

from __future__ import annotations

import json
import random
import string
from typing import Callable, Iterator

from tests.eval.redaction_acceptance.rowset import Row

SIZES_KB = (10, 40, 160, 640, 1024)
_WORDS = (
    "orders payments ledger catalog search inventory gateway billing users sessions "
    "notify audit export import report worker scheduler cache metrics tracing"
).split()


_B64 = string.ascii_letters + string.digits + "+/"


class _Text:
    """A text under construction with its labelled spans."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.size = 0
        self.secrets: list[list[int]] = []
        self.clear: list[list[int]] = []

    def add(self, s: str) -> None:
        self.parts.append(s)
        self.size += len(s)

    def label(self, which: str, s: str) -> None:
        getattr(self, which).append([self.size, self.size + len(s)])
        self.add(s)

    def text(self) -> str:
        return "".join(self.parts)


def _secret(rng: random.Random, n: int = 20) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"  # pragma: allowlist secret
    return "".join(rng.choice(alphabet) for _ in range(n))


def _plant_every(size_kb: int) -> int:
    """About one planted credential per 40 KB, at least two per text."""
    return max(2, size_kb // 40)


def kubectl_get_yaml(size_kb: int, rng: random.Random) -> _Text:
    t = _Text()
    t.add("apiVersion: v1\nitems:\n")
    i = 0
    plants = _plant_every(size_kb)
    while t.size < size_kb * 1024:
        name = f"{rng.choice(_WORDS)}-{i}"
        env = [
            {"name": "LOG_LEVEL", "value": "info"},
            {"name": "DB_HOST", "value": f"{name}-db"},
        ]
        applied = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": "prod"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": name,
                                "image": f"registry.example.com/{name}:1.{i}",
                                "env": env,
                            }
                        ]
                    }
                }
            },
        }
        t.add(
            "- apiVersion: apps/v1\n  kind: Deployment\n  metadata:\n    annotations:\n"
        )
        t.add("      kubectl.kubernetes.io/last-applied-configuration: |\n        ")
        t.add(json.dumps(applied, separators=(",", ":")) + "\n")
        t.add(
            f'    name: {name}\n    namespace: prod\n    resourceVersion: "{rng.randrange(10**6, 10**7)}"\n'
        )
        t.add(
            f"    uid: {rng.randrange(16**8):08x}-1d2c-4b3a-9e8f-{rng.randrange(16**12):012x}\n"
        )
        t.add("  spec:\n    template:\n      spec:\n        containers:\n")
        t.add(
            f"        - name: {name}\n          image: registry.example.com/{name}:1.{i}\n          env:\n"
        )
        t.add(
            "          - name: LOG_LEVEL\n            value: info\n          - name: DB_HOST\n            value: "
        )
        t.label("clear", f"{name}-db")
        t.add("\n")
        if i % max(1, (size_kb * 1024 // 1400) // plants) == 0:
            t.add("          - name: DB_PASSWORD\n            value: ")
            t.label("secrets", _secret(rng))
            t.add("\n")
        t.add(
            "          - name: API_TOKEN\n            valueFrom:\n              secretKeyRef:\n                name: "
        )
        t.label("clear", f"{name}-api")
        t.add("\n                key: token\n")
        t.add("  status:\n    availableReplicas: 2\n    observedGeneration: 7\n")
        i += 1
    t.add('kind: List\nmetadata:\n  resourceVersion: ""\n')
    return t


def helm_values_configmap(size_kb: int, rng: random.Random) -> _Text:
    t = _Text()
    t.add(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: platform-values\n  namespace: prod\ndata:\n  values.yaml: |\n"
    )
    i = 0
    plants = _plant_every(size_kb)
    while t.size < size_kb * 1024:
        svc = f"{rng.choice(_WORDS)}{i}"
        t.add(
            f"    {svc}:\n      enabled: true\n      replicaCount: {rng.randrange(1, 6)}\n"
        )
        t.add(
            f'      image:\n        repository: registry.example.com/{svc}\n        tag: "2.{i}.0"\n'
        )
        t.add(
            "      resources:\n        limits:\n          cpu: 500m\n          memory: 512Mi\n"
        )
        # existingSecret's value is a ruling question (R2): left unlabelled
        t.add(f"      auth:\n        existingSecret: {svc}-credentials")
        t.add("\n        secretKeys:\n          adminPasswordKey: admin-password\n")
        if i % max(1, (size_kb * 1024 // 420) // plants) == 0:
            t.add("        password: ")
            t.label("secrets", _secret(rng))
            t.add("\n")
        t.add("      ingress:\n        host: ")
        t.label("clear", f"{svc}.example.com")
        t.add("\n        tls: true\n")
        i += 1
    return t


def argo_application(size_kb: int, rng: random.Random) -> _Text:
    t = _Text()
    i = 0
    plants = _plant_every(size_kb)
    while t.size < size_kb * 1024:
        app = f"{rng.choice(_WORDS)}-{i}"
        t.add(
            f"---\napiVersion: argoproj.io/v1alpha1\nkind: Application\nmetadata:\n  name: {app}\n  namespace: argocd\n"
        )
        t.add(
            "  annotations:\n    notifications.argoproj.io/subscribe.on-sync-failed.slack: deploys\n"
        )
        t.add(
            f"spec:\n  project: default\n  source:\n    repoURL: https://git.example.com/platform/{app}.git\n"
        )
        t.add(
            "    targetRevision: main\n    helm:\n      parameters:\n      - name: image.tag\n        value: "
        )
        t.label("clear", f"3.{i}.1")
        t.add(
            "\n      values: |\n        replicaCount: 2\n        service:\n          port: 8080\n"
        )
        if i % max(1, (size_kb * 1024 // 760) // plants) == 0:
            t.add("        redis:\n          auth:\n            password: ")
            t.label("secrets", _secret(rng))
            t.add("\n")
        t.add(
            f"  destination:\n    server: https://kubernetes.default.svc\n    namespace: {app}\n"
        )
        t.add(
            "  syncPolicy:\n    automated:\n      prune: true\n      selfHeal: true\n"
        )
        i += 1
    return t


def pg_dump(size_kb: int, rng: random.Random) -> _Text:
    t = _Text()
    t.add(
        "--\n-- PostgreSQL database dump\n--\n\nSET statement_timeout = 0;\nSET client_encoding = 'UTF8';\n\n"
    )
    t.add("CREATE ROLE app;\nALTER ROLE app WITH LOGIN PASSWORD '")
    t.label("secrets", _secret(rng))
    t.add(
        "';\n\nCREATE TABLE public.orders (\n    id bigint NOT NULL,\n    customer text,\n    total numeric(12,2),\n"
    )
    t.add(
        "    note text\n);\n\nCOPY public.orders (id, customer, total, note) FROM stdin;\n"
    )
    i = 0
    while t.size < size_kb * 1024 - 200:
        note = rng.choice(
            (
                "reset password link sent",
                "token refreshed",
                "set up recurring",
                "create invoice",
                "\\N",
            )
        )
        t.add(
            f"{i}\tcustomer-{rng.randrange(10**5)}\t{rng.randrange(10**4)}.{rng.randrange(100):02d}\t{note}\n"
        )
        i += 1
    t.add("\\.\n\nALTER USER report PASSWORD '")
    t.label("secrets", _secret(rng))
    t.add("';\n")
    return t


def openapi(size_kb: int, rng: random.Random) -> _Text:
    paths: dict = {}
    t = _Text()
    i = used = 0
    while used < size_kb * 1024 - 600:
        r = f"/v1/{rng.choice(_WORDS)}/{i}"
        paths[r] = {
            "post": {
                "summary": "Create a token for the session; set the password policy",
                "parameters": [
                    {
                        "name": "token_ttl",
                        "in": "query",
                        "schema": {"type": "integer", "example": 3600},
                    }
                ],
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "password": {"type": "string", "format": "password"}
                                },
                            },
                            "example": {
                                "password": "<password>",
                                "api_key": "${API_KEY}",
                            },
                        }
                    }
                },
                "security": [{"bearerAuth": []}],
            }
        }
        used += len(json.dumps({r: paths[r]}, indent=2)) + 2 * 12
        i += 1
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "Catalog", "version": "1.0"},
        "paths": paths,
    }
    body = json.dumps(doc, indent=2)
    t.add(body[:-2])
    t.add(',\n  "x-test-credentials": {\n    "client_secret": "')
    t.label("secrets", _secret(rng))
    t.add('",\n    "issuer": "')
    t.label("clear", "https://auth.example.com/oauth/token")
    t.add('"\n  }\n}\n')
    return t


def many_section_toml(size_kb: int, rng: random.Random) -> _Text:
    t = _Text()
    i = 0
    plants = _plant_every(size_kb)
    while t.size < size_kb * 1024:
        sec = f"{rng.choice(_WORDS)}_{i}"
        t.add(f'[{sec}]\nenabled = true\nhost = "')
        t.label("clear", f"{sec}.internal")
        t.add(
            f'"\nport = {rng.randrange(1024, 65535)}\ndescription = "Set up the {sec} job; create a token on start"\n'
        )
        t.add(f"token_ttl = {rng.randrange(60, 86400)}\nmax_tokens = 4096\n")
        if i % max(1, (size_kb * 1024 // 190) // plants) == 0:
            t.add('password = "')
            t.label("secrets", _secret(rng))
            t.add('"\n')
        t.add("\n")
        i += 1
    return t


def access_log(size_kb: int, rng: random.Random) -> _Text:
    """Address-dense: every line holds two IPs, the case the cap must keep stable."""
    t = _Text()
    i = 0
    plants = _plant_every(size_kb)
    while t.size < size_kb * 1024:
        ip = f"10.{rng.randrange(256)}.{rng.randrange(256)}.{rng.randrange(256)}"
        up = f"10.0.{rng.randrange(256)}.{rng.randrange(256)}:8080"
        path = f"/api/v1/{rng.choice(_WORDS)}/{rng.randrange(10**6)}"
        t.add(
            f'{ip} - - [19/Dec/2026:10:{i // 60 % 60:02d}:{i % 60:02d} +0000] "GET {path}'
        )
        if i % max(1, (size_kb * 1024 // 190) // plants) == 0:
            t.add("?access_token=")
            t.label("secrets", _secret(rng, 32))
        t.add(
            f' HTTP/1.1" 200 {rng.randrange(100, 9999)} "-" "curl/8.4.0" upstream={up} rt=0.0{rng.randrange(10, 99)}\n'
        )
        i += 1
    return t


def json_lines_log(size_kb: int, rng: random.Random) -> _Text:
    """A structured application log, one JSON object a line: messages hold
    escaped stack traces, quotes and Windows paths (each string a descent
    candidate), and some records carry a credential under a keyed field."""
    t = _Text()
    i = 0
    plants = _plant_every(size_kb)
    every = max(1, (size_kb * 1024 // 330) // plants)
    while t.size < size_kb * 1024:
        word = rng.choice(_WORDS)
        line = json.dumps(
            {
                "ts": f"2026-12-20T10:{i // 60 % 60:02d}:{i % 60:02d}Z",
                "level": rng.choice(("ERROR", "WARN", "INFO")),
                "logger": f"com.acme.{word}.Service",
                "msg": f"request {i} failed: java.lang.IllegalStateException: {word}"
                f"\n\tat com.acme.{word}.Service.run(Service.java:{rng.randrange(900)})"
                "\n\tat com.acme.Main.main(Main.java:12)",
                "ctx": {"user": f"u{i}", "path": "C:\\data\\in", "q": 'a="b"'},
            }
        )
        if i % every == 0:
            head, _ = line.rsplit("}}", 1)
            t.add(head + '}, "db_password": "')
            t.label("secrets", _secret(rng, 24))
            t.add('"}\n')
        else:
            t.add(line + "\n")
        i += 1
    return t


def json_lines_keyed(size_kb: int, rng: random.Random) -> _Text:
    """A JSON-lines audit log dense in trigger words: every record holds keys
    that name no secret but hold a word that could (`token_count`,
    `password_changed_at`), as an auth service's log does."""
    t = _Text()
    i, every = 0, max(1, (size_kb * 1024 // 260) // _plant_every(size_kb))
    while t.size < size_kb * 1024:
        line = json.dumps(
            {
                "ts": f"2026-12-20T10:{i // 60 % 60:02d}:{i % 60:02d}Z",
                "event": rng.choice(("login", "refresh", "logout")),
                "token_count": rng.randrange(9000),
                "password_changed_at": "2026-11-02",
                "secret_version": rng.randrange(40),
                "auth_method": rng.choice(("sso", "local")),
                "user": f"u{i}",
                "service": rng.choice(_WORDS),
            }
        )
        if i % every == 0:
            t.add(line[:-1] + ', "access_token": "')
            t.label("secrets", _secret(rng, 32))
            t.add('"}\n')
        else:
            t.add(line + "\n")
        i += 1
    return t


def csv_export(size_kb: int, rng: random.Random) -> _Text:
    """A metrics export: 20 integer columns a row, and `key=value` notes."""
    t = _Text()
    t.add(",".join(f"c{k}" for k in range(20)) + "\n")
    i, every = 0, max(1, (size_kb * 1024 // 100) // _plant_every(size_kb))
    while t.size < size_kb * 1024:
        t.add(",".join(str(rng.randrange(10_000)) for _ in range(20)))
        if i % every == 0:
            t.add(",password=")
            t.label("secrets", _secret(rng, 24))
        t.add("\n")
        i += 1
    return t


def base64_blob(size_kb: int, rng: random.Random) -> _Text:
    """MIME-wrapped base64 (an attachment, a certificate bundle), a keyed
    line every so often."""
    t = _Text()
    alphabet = _B64
    i, every = 0, max(1, (size_kb * 1024 // 77) // _plant_every(size_kb))
    while t.size < size_kb * 1024:
        t.add("".join(rng.choices(alphabet, k=76)) + "\n")
        if i % every == 0:
            t.add("\npassword: ")
            t.label("secrets", _secret(rng, 24))
            t.add("\n\n")
        i += 1
    return t


def address_table(size_kb: int, rng: random.Random) -> _Text:
    """Interface rows of a clock, a MAC and an IPv6 address: colons that
    separate no pair, a keyed line every so often."""
    t = _Text()

    def octets(n: int, width: int) -> str:
        return ":".join(f"{rng.getrandbits(4 * width):0{width}x}" for _ in range(n))

    i, every = 0, max(1, (size_kb * 1024 // 80) // _plant_every(size_kb))
    while t.size < size_kb * 1024:
        t.add(f"{i % 24:02d}:{i % 60:02d}:{i * 7 % 60:02d} eth{i % 9} ")
        t.add(f"{octets(6, 2)} {octets(8, 4)} up\n")
        if i % every == 0:
            t.add("password: ")
            t.label("secrets", _secret(rng, 24))
            t.add("\n")
        i += 1
    return t


def coordinate_pairs(size_kb: int, rng: random.Random) -> _Text:
    """A route's points, one short pair a line: the densest brackets a real
    document holds."""
    t = _Text()
    plants = _plant_every(size_kb)
    every = max(1, (size_kb * 1024 // 9) // plants)
    i = 0
    t.add('{"route": [\n')
    while t.size < size_kb * 1024:
        t.add(f"[{rng.randrange(10, 99)},{rng.randrange(10, 99)}],\n")
        i += 1
        if i % every == 0:
            t.add('{"api_key": "')
            t.label("secrets", _secret(rng, 24))
            t.add('"},\n')
    t.add("[0,0]]}\n")
    return t


def bracket_log(size_kb: int, rng: random.Random) -> _Text:
    """A log whose level, thread, component and fields are each bracketed."""
    t = _Text()
    plants = _plant_every(size_kb)
    every = max(1, (size_kb * 1024 // 95) // plants)
    i = 0
    while t.size < size_kb * 1024:
        t.add(
            f"[2026-12-22 10:{i // 60 % 60:02d}:{i % 60:02d}] [INFO] "
            f"[{rng.choice(_WORDS)}-{rng.randrange(64)}] [{rng.choice(_WORDS)}] [id "
        )
        t.label("clear", str(rng.randrange(10**5, 10**6)))
        t.add(f"] [{rng.randrange(900)} ms] done")
        if i % every == 0:
            t.add(" token=")
            t.label("secrets", _secret(rng, 32))
        t.add("\n")
        i += 1
    return t


def short_json_lines(size_kb: int, rng: random.Random) -> _Text:
    """Metric samples, one short JSON object a line."""
    t = _Text()
    plants = _plant_every(size_kb)
    every = max(1, (size_kb * 1024 // 14) // plants)
    i = 0
    while t.size < size_kb * 1024:
        t.add(f'{{"t":{i % 1000},"v":{rng.randrange(100)}}}\n')
        i += 1
        if i % every == 0:
            t.add('{"password":"')
            t.label("secrets", _secret(rng))
            t.add('"}\n')
    return t


def command_log(size_kb: int, rng: random.Random) -> _Text:
    """A job runner's trace: a command with a client in every line, a few of
    them given a password."""
    t = _Text()
    plants = _plant_every(size_kb)
    every = max(1, (size_kb * 1024 // 85) // plants)
    i = 0
    while t.size < size_kb * 1024:
        word = rng.choice(_WORDS)
        if i % every == 0:
            t.add(f"+ mysql -h db-{rng.randrange(20)} -u app -p")
            t.label("secrets", _secret(rng))
            t.add(f" {word}\n")
        t.add(
            rng.choice(
                (
                    f"+ mysqldump --single-transaction -h db-{rng.randrange(20)} {word} > /backup/{word}.sql\n",
                    f"+ redis-cli -h cache-{rng.randrange(20)} -p 6379 INFO {word}\n",
                    f"+ curl -sS -o /dev/null -w '%{{http_code}}' https://{word}.internal/healthz\n",
                    f"+ docker run --rm -p 8080:80 registry.internal/{word}:1.{rng.randrange(40)}\n",
                    f"+ psql -h db-{rng.randrange(20)} -U app -d {word} -c 'select 1'\n",
                )
            )
        )
        i += 1
    return t


GENERATORS: dict[str, Callable[[int, random.Random], _Text]] = {
    "kubectl-get-yaml": kubectl_get_yaml,
    "helm-values-configmap": helm_values_configmap,
    "argo-application": argo_application,
    "pg-dump": pg_dump,
    "openapi": openapi,
    "toml-sections": many_section_toml,
    "access-log": access_log,
    "json-lines-log": json_lines_log,
    "json-lines-keyed": json_lines_keyed,
    "csv-export": csv_export,
    "base64-blob": base64_blob,
    "address-table": address_table,
    "coordinate-pairs": coordinate_pairs,
    "bracket-log": bracket_log,
    "short-json-lines": short_json_lines,
    "command-log": command_log,
}


def rows(sizes_kb: tuple[int, ...] = SIZES_KB, seed: int = 20261220) -> Iterator[Row]:
    for name, gen in GENERATORS.items():
        for kb in sizes_kb:
            t = gen(kb, random.Random(f"{seed}-{name}-{kb}"))
            yield Row(
                id=f"L-{name}-{kb}k",
                tier="large",
                consumer="grammar",
                kind="leak",
                text=t.text(),
                secrets=t.secrets,
                clear=t.clear,
                extra=dict(fmt=name, size_kb=kb),
            )


if __name__ == "__main__":
    for row in rows():
        print(
            f"{row.id:<32} {len(row.text) / 1024:8.1f} KB  secrets={len(row.secrets)} clear={len(row.clear)}"
        )
