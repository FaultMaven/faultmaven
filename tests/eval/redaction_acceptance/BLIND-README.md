# Blind redaction evaluation set

An independent set of pastes an on-call engineer might share with a
troubleshooting assistant, labelled by hand-written rules for what is a
credential (must be hidden) and what must stay visible. It was written without
looking at any redactor, its tests, or its earlier evaluation data, and no
redactor or secret scanner was run while building it.

## Build

    python3 gen/build.py     # writes blind.jsonl (seeded, byte-identical on every run)
    python3 validate.py      # checks the labels and prints the counts

Stdlib only, Python 3.11. Seed `20261220`; every scenario gets its own
`random.Random("<seed>:<slug>")`, so editing one scenario leaves the others alone.

- `gen/scenarios.py`: 66 incident scenarios (stack, service, namespace, database,
  broker, cloud, 4-5 scenario-specific log messages, and which paste kinds fit).
- `gen/logs.py`: log pastes (plain by language, JSON lines, logfmt, syslog/journalctl,
  `kubectl logs`/CRI/docker json-file, stack traces, access logs, CI logs).
- `gen/configs.py`: `.env`, env dumps, app YAML, Kubernetes Secret/Deployment/events,
  Helm, compose, JSON, INI-family, TOML, `.properties`, XML, nginx/HAProxy/Apache,
  Terraform, docker inspect/config, kubeconfig.
- `gen/misc.py`: curl/HTTP, SQL sessions, shell commands, code, prose, cloud CLIs,
  Alertmanager, Vault, PEM, git.
- `gen/common.py`: the label markup, token generators, scenario context.

Builders write text with inline markers (secret / clear / ambiguous) that the
renderer strips into labels. Escaping (JSON, YAML, shell) is applied before a
value is wrapped, so each label is the value as it appears in the text. Each
scenario gets 9-11 pastes, about half of them log-shaped. In each scenario about
42% of the log pastes and 60% of the other pastes are positive.

## Counts

659 rows from 66 scenarios: 338 positive, 321 negative. 400 secret labels,
1037 clear labels, and 12 ambiguous labels. Rows run from 1 to 58 lines, with a
median of 10.

| fmt | rows | pos | neg |
|---|---:|---:|---:|
| log-plain | 96 | 52 | 44 |
| log-json | 72 | 28 | 44 |
| k8s | 47 | 31 | 16 |
| log-k8s | 46 | 22 | 24 |
| yaml | 45 | 23 | 22 |
| shell | 40 | 22 | 18 |
| prose | 38 | 19 | 19 |
| log-syslog | 36 | 17 | 19 |
| env | 35 | 19 | 16 |
| logfmt | 30 | 9 | 21 |
| log-trace | 25 | 7 | 18 |
| http | 21 | 14 | 7 |
| json | 21 | 15 | 6 |
| log-access | 20 | 9 | 11 |
| ci-log | 15 | 7 | 8 |
| ini | 12 | 10 | 2 |
| properties | 10 | 7 | 3 |
| sql | 9 | 5 | 4 |
| pem | 9 | 5 | 4 |
| code-python | 9 | 4 | 5 |
| hcl | 6 | 4 | 2 |
| code-node | 6 | 2 | 4 |
| conf | 5 | 3 | 2 |
| xml | 3 | 1 | 2 |
| code-go | 2 | 2 | 0 |
| code-java | 1 | 1 | 0 |

Logs (the `log-*`, `logfmt` and `ci-log` tags) make up 52% of the rows. The
key=value and label:value kinds (env, ini, properties, logfmt) make up 13%.

## Judgment calls (by class)

- **Secret = the value only.** The label never includes the key name or quotes. For a URL with
  userinfo it is the password. For a Slack webhook it is the final path segment
  (the `T…` and `B…` ids are identifiers). For `Authorization: Basic` it is the base64 blob. For
  a cookie it is the cookie value. For a PEM key it is the whole block, BEGIN to END, with
  any YAML indentation inside it.
- **Base64-encoded secrets are secrets.** This covers Kubernetes Secret `data:` values,
  `.dockerconfigjson`, docker `auth`, `client-key-data` and `tls.key`. In the same Secret,
  the base64 of a username or host is labelled clear.
- **AWS access key ids (AKIA/ASIA) are ambiguous.** They identify a credential but do not
  grant access on their own. The secret access key and the session token are secrets.
- **Password hashes are ambiguous** (bcrypt in an HAProxy userlist).
- **Placeholder-ish defaults are ambiguous** (`changeme`, a compose `localdev` password).
- **Short-lived credentials are still secrets.** This covers OAuth access and refresh tokens,
  Kubernetes service-account JWTs, presigned-URL signatures, `gcloud print-access-token`
  output, and Vault dynamic database passwords.
- **Not secrets** (negatives, often labelled clear when the engineer needs them):
  - references: `${VAR}`, `$(…)`, `secretKeyRef`, `existingSecret`, `*_file`, Helm templates;
  - file paths to keys and tokens;
  - values that are already masked (`****`, `[REDACTED]`, `DATA+OMITTED`, `(sensitive value)`);
  - SealedSecret and SSM ciphertext, public certificates, JWKS, SSH public and host keys;
  - commit SHAs, image digests, UUIDs, trace ids, key ids, AWS role ids, token counts.
  Masked values and placeholders are left unlabelled, not clear.
- **Clear labels:** at most 4 per row, values of 4 or more characters, chosen first from
  values next to a secret or under a secret-looking key. These include user names, hosts,
  secret names, paths and ids, and the certificate data next to a private key. The builder
  re-rolls any row where a clear or ambiguous label overlaps a secret occurrence, so every
  occurrence of a label carries the same meaning.
- **Every value is synthetic.** Domains are `*.example`, `*.internal` or `*.svc.cluster.local`;
  IPs are RFC 1918. Companies and people are invented. Token bodies are random strings in
  the right alphabet and length for their kind. Public vendor endpoints
  (`hooks.slack.com`, `github.com`, `api.github.com`) appear as they would in real pastes.
  Caveat for committing: many tokens follow real provider formats (`ghp_`, `xoxb-`,
  `sk_live_`, `AKIA`, `SG.`), so a push-protection scanner may flag them even though
  none of them is valid.
