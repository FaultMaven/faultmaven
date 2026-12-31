# Client Protection and Abuse Prevention

## Overview

This document describes FaultMaven's defense mechanisms against malicious or malfunctioning clients that could overwhelm the system through excessive requests, infinite loops, or resource abuse.

## Background

**Incident Analysis**: A frontend bug caused infinite title generation requests, leading to:
- Excessive LLM API calls and costs
- Server resource exhaustion
- Poor user experience for legitimate users
- Potential system instability

**Root Cause**: Lack of server-side protections against client misbehavior.

## Defense Strategy

### Phase 1: Immediate Protection (Critical)

#### 1. Rate Limiting Middleware
**Purpose**: Prevent rapid-fire requests that can overwhelm the system.

**Scope**:
- Per-account limits: separate buckets for costly work, other writes and cheap reads (below)
- Global limits: 500 requests/minute across all clients, keyed on client address

**Implementation**: Redis-backed sliding window rate limiter. The window counts
**requests**, not time buckets — one sorted-set entry per request inside it, so a
limit of L admits exactly L requests however they distribute across seconds. See
[rate-limiting-sliding-window.md](../../architecture/security/rate-limiting-sliding-window.md)
for the algorithm and its invariants.

**Configuration** (the hardened preset, which is what every deployment runs
unless `PROTECTION_PROFILE=development` is set explicitly — see the table
below; the *degrade policy* is keyed separately, on `ENVIRONMENT`):

```python
RATE_LIMITS = {
    "global": {"requests": 500, "window": 60},
    "per_account_costly": {"requests": 10, "window": 60},
    "per_account_costly_hourly": {"requests": 60, "window": 3600},
    "per_account_costly_slack": {"requests": 60, "window": 60},
    "per_account_costly_slack_hourly": {"requests": 600, "window": 3600},
    "per_account_write": {"requests": 60, "window": 60},
    "per_account_write_hourly": {"requests": 600, "window": 3600},
    "per_account_write_slack": {"requests": 300, "window": 60},
    "per_account_write_slack_hourly": {"requests": 3000, "window": 3600},
    "per_account_read": {"requests": 120, "window": 60},
    "per_account_read_hourly": {"requests": 1200, "window": 3600},
    "per_address_costly": {"requests": 10, "window": 60},
    "per_address_costly_hourly": {"requests": 60, "window": 3600},
    "title_generation": {"requests": 1, "window": 600},  # 10 minutes
}
```

#### 1a. Limits are per account and by cost

A request with a valid access token is counted against the account the token
names (its `sub`), whichever client, device or session sent it. Every request is
also counted against `global`, which is keyed on the client address.

Knowledge search also serves callers who are not signed in. Their searches are
counted against `per_address_costly` and `per_address_costly_hourly`, keyed on the
client address. A signed-in caller never draws on that pair. The other costly
routes answer such a request `401`.

An account holds independent pairs of buckets, a per-minute and an hourly one,
and each request is charged to exactly one pair:

| Traffic | Buckets | Why |
|---------|---------|-----|
| Costly work: the routes listed below | `per_account_costly`, `per_account_costly_hourly` | Spends LLM, embedding or runbook-check compute. |
| The same, from a Slack workspace's service account | `per_account_costly_slack`, `per_account_costly_slack_hourly` | One account speaks for everyone in the workspace. |
| Every other write | `per_account_write`, `per_account_write_hourly` | A database write or two. |
| The same, from a Slack workspace's service account | `per_account_write_slack`, `per_account_write_slack_hourly` | A new thread writes its case, and each turn counts as a write too (below), so this is five times the workspace's costly allowance. |
| Cheap reads: `GET` / `HEAD` / `OPTIONS` outside the list below | `per_account_read`, `per_account_read_hourly` | Ordinary navigation: loading a case, its messages, its files. Issued in bursts. |

Separate pairs, in both windows, keep the failure modes independent (fm#994): a
burst of navigation can only refuse reads, never the next turn.

**The costly routes** are `COSTLY_ROUTES` in
`faultmaven/api/middleware/rate_limiting.py`:

- `POST /cases/{case_id}/turns` and `/title`
- `POST /knowledge/convert`, `/knowledge/runbooks/create`, `/knowledge/scan`,
  `/knowledge/documents`, `/knowledge/search` and `/knowledge/drafts/verify-batch`
- `PUT /knowledge/documents/{document_id}`
- `PUT /knowledge/conversions/{conversion_id}/drafts/{draft_id}`, and `POST` to
  its `/verify`
- `GET /cases/{case_id}/report-recommendations`, which embeds a query
- `POST /admin/llm/config/test`

**A turn sent with an `Idempotency-Key`** counts as an ordinary write each time it
is sent, and as costly work only when it runs. A client that lost its connection
asks again about the same turn every few seconds, and those asks run nothing.
Only the turn route can tell an ask from a run, so the limiter leaves the costly
charge for it to settle: after its replay and in-progress answers, before anything
of the turn runs (`infrastructure/protection/deferred_charge.py`). A turn that
failed and runs again under its key is charged again. A turn without a key is
charged as costly before the route.

Two tests keep the list complete, both in `tests/unit/api/middleware/`:

- `test_rate_limit_write_cost_classification.py` holds the recorded cost of every
  write route. A new write route fails it until someone records one.
- `test_rate_limit_read_cost_classification.py` asks, of every read route,
  whether its handler can reach an embedder or vector store. Only the routes that
  can need a recorded verdict, so an ordinary read endpoint costs nothing to add.

**How a Slack service account is recognised.** Its access token carries
`service_channel: slack`, minted from `users.service_channel`. An access token
minted before that claim existed gets the ordinary limits until the agent next
refreshes it.

**A revoked token** still counts against its own account until it expires: the
limiter checks signature and expiry, and the route refuses the request.

**Shipped values**:

Two presets ship, and **`PROTECTION_PROFILE` picks between them**:
`development` selects the first column, and everything else — including an
unset value, which is what every deployment that configures nothing has —
selects the second.

`ENVIRONMENT` does *not* pick between them, and that is fm#985 item 15. It used
to: `development` selected the permissive column, and the standalone quickstart
leaves `ENVIRONMENT` unset, which falls to the settings default `development`.
Every self-hosted operator therefore ran a limiter that any request could
switch off by carrying `X-Dev-Bypass`. Standalone is a deployment *shape*;
development is who is editing the code; one value cannot answer both.
`ENVIRONMENT` can still *refuse* a development profile — `staging` and
`production` veto it — so the two keys together are never looser than
`PROTECTION_PROFILE` alone.

| Bucket | development | hardened (the default) |
|--------|-------------|--------------------------|
| `global` | 5000 / 60s | 500 / 60s |
| `per_account_costly` | 50 / 60s | 10 / 60s |
| `per_account_costly_hourly` | 600 / 3600s | 60 / 3600s |
| `per_account_costly_slack` | 300 / 60s | 60 / 60s |
| `per_account_costly_slack_hourly` | 6000 / 3600s | 600 / 3600s |
| `per_account_write` | 300 / 60s | 60 / 60s |
| `per_account_write_hourly` | 6000 / 3600s | 600 / 3600s |
| `per_account_write_slack` | 1500 / 60s | 300 / 60s |
| `per_account_write_slack_hourly` | 30000 / 3600s | 3000 / 3600s |
| `per_account_read` | 600 / 60s | 120 / 60s |
| `per_account_read_hourly` | 6000 / 3600s | 1200 / 3600s |
| `per_address_costly` | 50 / 60s | 10 / 60s |
| `per_address_costly_hourly` | 600 / 3600s | 60 / 3600s |

**Sharing a Redis instance across environments is still not recommended, but the
protection keys no longer collide.** The Redis key prefix is fixed rather than
configurable: `faultmaven_dev` comes with the development *preset*,
`faultmaven_prod` with the hardened one, and `faultmaven_staging` replaces the
latter when `ENVIRONMENT=staging`. So a deployment that sets no
`PROTECTION_PROFILE` writes under `faultmaven_prod` whatever its environment —
a standalone box included, which since fm#985 item 15 no longer writes under
`faultmaven_dev`. Nothing is orphaned by that move: `fm-wipe-deployment`
enumerates all three prefixes (`ALL_REDIS_KEY_PREFIXES`) rather than the one
the current configuration selects. Staging runs the hardened *preset* — strict
limits and no bypass headers; its degrade policy follows the profile like
everyone else's since fm#1566 — but is given its own
*namespace*, because sharing production's
would mean a staging load test consuming production's quota and an identical
request submitted in both being answered `409` in the second. Staging installed
no protection middleware at all before fm#1023, so it has never written keys
under any prefix and the split orphans nothing.

That closes the collision that mattered, not every reason to keep the instances
apart: the prefix scopes only the protection stack's own keys, and nothing
separates two deployments' memory budget, eviction policy or a stray `FLUSHDB`.

**A missing pair narrows, it never widens.** The limiter allows anything it holds
no configuration for, so a request routed to an unconfigured bucket would not be
metered. The middleware therefore requires *both* keys of a pair. With either
missing it charges those requests to another pair that is no roomier (reads and
Slack writes to the write buckets, everything else to the costly ones) and logs
which key is missing. Presence is the test, not `enabled`: a bucket shipped with
`enabled: false` has been asked not to be metered.

#### 2. Request Deduplication
**Purpose**: Prevent processing identical requests within short time windows.

**Scope**:
- Blocks an *exact* resubmit that arrives within the endpoint's TTL of the
  first request's arrival, while that request is running, once it was
  answered 2xx, or while it left its claim standing (see Cache Strategy)
- Hash-based identification: SHA-256 over length-prefixed
  (session_id, method, path, canonical query, raw body bytes)
- Keyed on the session — a request with no session id is not deduplicated
- `GET`s, `/health*`, `/metrics*`, `/static*`, `POST /api/v1/cases`,
  `POST /api/v1/sessions` and `multipart/form-data` are skipped

A duplicate is answered **409** with `Retry-After` and an `x-error-code`.

**Cache Strategy**: Redis with TTL-based expiration. The key is claimed when the
request arrives, for a fixed window that is never renewed (#2508). A 2xx keeps the
claim; any other answer, a route exception, or the fail-closed 503 of a failed
check releases it at once (a compare-and-delete, so a request never releases a
newer request's claim), and an identical retry reaches the route. A claim also
stands for up to its TTL without a 2xx after a cancellation, an exception raised
after the response started, or a failed release. So `DUPLICATE_REQUEST` means an
identical request arrived within the TTL and is still running, was answered
2xx, or left its claim standing (a cancellation, an exception after the
response started, a failed release). A key Redis still holds is refused
whatever any app clock reads, and its `Retry-After` is the key's remaining life
in Redis, rounded up, at least 1 (#2514). A 2xx keeps the key for that whole
life, so the wait is exact unless the first request ends without a 2xx and
releases its claim sooner (#2508). The stored value is the claiming request's
timestamp plus a random token; the timestamp feeds only the refusal's message.
No response body is cached.

#### 3. Agent Execution Timeouts
**Purpose**: Prevent runaway agent processes from consuming resources indefinitely.

**Timeouts**:
- Agent execution: 60 seconds maximum
- LLM calls: 30 seconds maximum
- Individual phase execution: 45 seconds maximum

**Implementation**: asyncio.timeout with graceful cleanup.

## Technical Specifications

### Rate Limiting Middleware

```python
class RateLimitMiddleware:
    """
    Multi-level rate limiting with Redis backend

    Features:
    - Sliding window algorithm (counts requests, not seconds)
    - Multiple limit types (global by address; per account by cost, per minute and hourly)
    - Every window a request is subject to decided in ONE atomic script, so a
      refusal by any of them consumes quota in none
    - Graceful degradation when Redis unavailable
    """
```

**`Retry-After` is the caller's own remaining wait**, not a flat window
duration: it counts down to the moment that client's oldest in-window request
ages out. There is no penalty escalation.

**Headers Added** (by the limiter that enforced, and by nothing else):
- `X-RateLimit-Limit`: Current limit
- `X-RateLimit-Remaining`: Requests remaining
- `X-RateLimit-Reset`: Window reset time

A response that carries none of these was not rate-limit-checked, or was
checked by a limiter with nothing to report (a disabled limit, or a check that
failed open). That absence is deliberate — no layer substitutes a default.

### Client identity: what a limit is keyed on

The `global` limit is the only one that applies to unauthenticated traffic, and
it is keyed on the client's address. That address is resolved by one shared
rule, in `faultmaven/api/middleware/client_ip.py`:

> **`X-Forwarded-For` is honoured only when the socket peer is a configured
> trusted proxy, and never otherwise. `X-Real-IP` is never honoured at all.**

`X-Real-IP` carries a single value and no chain, so nothing distinguishes what
a trusted proxy wrote from what a caller sent. It is read only as a signal that
a proxy may be present (for the warning below), never to pick the address.

Both halves matter, and getting either wrong breaks the limit:

| Policy | Failure |
|--------|---------|
| Always trust the headers | The limited party picks its own key. Rotating the header draws a fresh quota per request, so there is no limit at all. |
| Never trust the headers | Behind an ingress every client resolves to the ingress address and shares one bucket, so one caller exhausts everybody's quota. |

When the peer is trusted, the `X-Forwarded-For` chain is walked **from the
right** and the first hop that is not itself a trusted proxy wins. The
right-hand end was appended by infrastructure we trust; the left-hand end is
whatever the caller sent. That is what makes a forged prefix inert — a caller
sending `X-Forwarded-For: 1.2.3.4` is still keyed on the address the ingress
appended. Hops that do not parse as an address are skipped rather than used, so
attacker-supplied text cannot enter a Redis key.

Configure it with `PROTECTION_TRUSTED_PROXIES` (see below). **The default is
empty**, which means no header is believed and every limit keys on the socket
peer. That is correct for a standalone install with no proxy in front of it,
and it is the safe direction for everything else: the worst case is a limit
that is too coarse, never one that can be evaded. A reverse proxy on the same
host is no exception: it is believed only when its address (`127.0.0.1`) is
listed.

Entries are parsed **strictly**: write the network address (`10.244.0.0/16`),
not a host inside it (`10.244.226.134/16`). The lenient parse would round the
second form outward to the first and trust 65,536 addresses on a typo, so a
malformed entry is dropped with an ERROR instead — a mistake must narrow trust,
never widen it. A bare address (`10.42.0.7`) is accepted and means that host
alone.

**Kubernetes deployments must set this.** Until they do, all external traffic
shares one `global` bucket, and one caller crossing the limit refuses traffic
for everyone. It is not silent, and it is reported twice: the production preset
warns at startup when the value is empty, and the resolver warns at request
time (throttled to one every 5 minutes) whenever forwarding headers arrive from
an unlisted address.

In practice the value is the **cluster pod CIDR**, not the two current ingress
controller pod IPs — those change on every reschedule, and a stale list
silently collapses all traffic onto one bucket again, which is the failure this
setting exists to prevent. The residual is worth naming rather than hiding:
trusting the pod CIDR makes *any pod that can reach the API* able to set its own
forwarding header, so an in-cluster caller can still rotate its own `global`
key. That is bounded by the `allow-api-ingress` NetworkPolicy, which already
restricts who can connect to the ingress controller, first-party FaultMaven
pods, the Slack agent and monitoring — and the dashboard genuinely does proxy
`/api`, so trusting it is correct rather than merely tolerated. This setting
defends against the open internet, not against a compromised in-cluster
workload; that boundary is the NetworkPolicy's job.

**Response Codes**:
- `429 Too Many Requests`: Rate limit exceeded
- `503 Service Unavailable`: System overloaded

### Request Deduplication

```python
class RequestDeduplicationMiddleware:
    """
    Hash-based request deduplication

    Features:
    - Exact request hashing (no content normalization)
    - Per-endpoint TTL configuration
    - Redis-backed storage
    - Duplicates answered with a labelled 409 + Retry-After
    """
```

**Hash Algorithm**: a request is identified *exactly* — same session, method,
path, query and body bytes. Components are length-prefixed rather than joined by
a delimiter, so no component's content can pose as a field boundary.

```python
def generate_request_hash(session_id, endpoint, method, query_params, body) -> str:
    digest = hashlib.sha256()
    for component in (session_id, method.upper(), endpoint,
                      canonical_query(query_params), body or ""):
        encoded = component.encode("utf-8")
        digest.update(f"{len(encoded)}:".encode("ascii"))
        digest.update(encoded)
    return digest.hexdigest()
```

**The body is deliberately not normalized.** An earlier version rewrote
timestamps, UUIDs, 10-digit numbers and `/tmp` paths to placeholders and dropped
body fields by name. For a product whose request bodies are mostly IDs, epochs
and log fragments, that collapsed genuinely different messages onto one digest —
"check order 4232342342" and "check order 9994442211" hashed alike, so the user's
second message was classified as a duplicate of the first. Normalization can only
manufacture false duplicates here: an accidental double-submit is byte-identical
by construction.

Headers are deliberately excluded from the digest. An identical body resubmitted
under a different `Accept-Encoding` — or retried after a content-type correction
— is the same submit.

### Agent Execution Timeouts

```python
class AgentTimeoutManager:
    """
    Timeout management for agent operations

    Features:
    - Hierarchical timeouts (operation < phase < total)
    - Graceful cleanup on timeout
    - Resource monitoring
    - Timeout escalation
    """
```

**Timeout Hierarchy**:
1. **LLM Call Timeout**: 30 seconds
2. **Phase Timeout**: 45 seconds
3. **Total Agent Timeout**: 60 seconds
4. **Emergency Shutdown**: 90 seconds (force kill)

## Configuration

### Environment Variables

These are read on every deployment:

```bash
# Which preset the protection middleware is installed from, AND which Redis
# degrade policy it runs. THE axis, and the only one — see
# ``config/protection.resolve_protection_profile``.
#
# Absent, or anything unrecognised -> `hardened`: tight limits, no bypass
#                                     headers, fail-OPEN on a Redis outage.
#                                     The self-hosted posture. (`cloud`, if
#                                     DEPLOYMENT_MODE=cloud — see below.)
# `development`                    -> the permissive preset, with `X-Dev-Bypass`
#                                     and `X-Test-Bypass` LIVE: the mere
#                                     presence of either header skips all rate
#                                     limiting. A contributor's checkout only.
# `cloud`                          -> hardened's preset, fail-CLOSED on a Redis
#                                     outage. The multi-replica fleet posture.
#                                     Implied by DEPLOYMENT_MODE=cloud.
#
# `development` is additionally REFUSED, with an ERROR line, unless ENVIRONMENT
# is `development` or unset AND the deployment is not cloud. So no deployed box
# can arm the bypass headers, and no deployment that sets nothing can either.
#
# The three are ordered development < hardened < cloud and the strictest input
# wins, so no combination of keys is looser than this one alone says.
# DEPLOYMENT_MODE=cloud can therefore raise what you write here — including an
# explicit `hardened` — and never lower it. It warns when it does.
#
# No value installs an empty protection stack; the choice is which preset, not
# whether.
PROTECTION_PROFILE=hardened

# Deployment environment. Selects staging's Redis key namespace, vetoes a
# development protection profile, gates the debug router, decides whether a
# protection SETUP failure refuses the boot, and decides the CORS policy —
# `staging` counts as deployed, and so does any DEPLOYMENT_MODE=cloud box
# whatever it names its environment. It does NOT choose the preset and, since
# fm#1566, does NOT choose the Redis degrade policy.
ENVIRONMENT=production

# Degrade policy for rate limiting and deduplication when Redis is
# unreachable. Governs nothing else — in particular not PII redaction.
# The profile sets the default (`cloud` closed, the other two open); this key
# overrides it on all three, and overriding `cloud` is logged at WARNING.
PROTECTION_RATE_LIMIT_FAIL_OPEN=true

# Proxies whose X-Forwarded-For may be believed when deciding which client a
# limit applies to. Addresses or CIDRs, comma-separated. Empty (the default)
# means no forwarding header is honoured and limits key on the socket peer.
# Kubernetes: set this to the pod CIDR. X-Real-IP is never believed.
PROTECTION_TRUSTED_PROXIES=
```

**No environment variable sets a limit, a TTL or a timeout.** A loader reading
them once existed, but nothing on a healthy deployment reached it: it ran only
when `get_settings()` itself raised, and on every other path the numbers came
from code. Setting those variables therefore changed nothing, and they were
removed along with the loader (fm#1023) rather than left looking configurable.
The exact spellings that are now gone:

- `RATE_LIMITING_ENABLED`, `DEDUPLICATION_ENABLED`, `TIMEOUTS_ENABLED`
- `RATE_LIMIT_GLOBAL`, `RATE_LIMIT_PER_SESSION`, `RATE_LIMIT_PER_SESSION_HOURLY`,
  `RATE_LIMIT_PER_SESSION_READ`, `RATE_LIMIT_PER_SESSION_READ_HOURLY`,
  `RATE_LIMIT_TITLE_GENERATION` — each a `requests:window` pair
- `DEDUP_DEFAULT_TTL`
- `TIMEOUT_AGENT_TOTAL`, `TIMEOUT_AGENT_PHASE`, `TIMEOUT_LLM_CALL`,
  `TIMEOUT_EMERGENCY_SHUTDOWN`
- `BASIC_PROTECTION_ENABLED`, `PROTECTION_BYPASS_HEADERS`, `REDIS_KEY_PREFIX`

Three further spellings were removed for the same reason (fm#985 item 16). They
were `settings.security` fields rather than loader inputs, so they survived
fm#1023, but no enforcement path read them either:

- `RATE_LIMIT_ENABLED` — did **not** turn rate limiting off
- `RATE_LIMIT_REQUESTS_PER_MINUTE` — was not any bucket's limit
- `RATE_LIMIT_BURST_SIZE` — read by nothing at all, not even a report

Setting any of them today is inert: `SecuritySettings` ignores unknown keys, so a
stale `.env` or manifest still carrying one is dropped rather than rejected.

Changing the limits a deployment actually runs on means changing the preset in
`faultmaven/config/protection.py`.

### The Redis degrade policy is a deployment-shape question

`PROTECTION_RATE_LIMIT_FAIL_OPEN` decides what a request meets when the shared
Redis is unreachable, and which posture is right depends on how many replicas
there are — not on what the box calls its environment.

| Deployment | Profile | `fail_open` | What a Redis outage does |
|---|---|---|---|
| Standalone quickstart (`ENVIRONMENT` unset) | `hardened` | `true` | Falls back to the in-process FakeRedis stand-in; limits still enforced, requests still served |
| Contributor checkout (`PROTECTION_PROFILE=development`) | `development` | `true` | Same |
| Self-hosted install, `ENVIRONMENT=production` | `hardened` | `true` | Same |
| Multi-replica fleet (`DEPLOYMENT_MODE=cloud`, or `PROTECTION_PROFILE=cloud`) | `cloud` | `false` | Refuses: `503` on every request but the liveness and readiness probes |

Until fm#1566 the policy was `environment != development`, so the third row
failed **closed** — a single self-hosted replica, with nothing to shed load
onto, answering 503 to its one user because its operator had truthfully set
`ENVIRONMENT=production`. The flag is not only about refusing: it also feeds
`RedisRateLimiter.fallback_enabled`, so fail-closed **removes the per-replica
stand-in rung** as well. Fail-closed is a recovery posture, not only a refusal
posture.

A fleet keeps fail-closed because its degraded rung is per replica: N replicas
running FakeRedis enforce N independent copies of a limit whose configured
value only means anything when it is shared. That is a floor, not a substitute.
A **self-hosted deployment that runs more than one replica** is in the same
position and should say so, with either `PROTECTION_PROFILE=cloud` or
`PROTECTION_RATE_LIMIT_FAIL_OPEN=false`.

The table gives each profile's **default**. `PROTECTION_RATE_LIMIT_FAIL_OPEN`,
when set, overrides it on any of the three — including `cloud`, which logs the
override at WARNING. That hatch matters because `DEPLOYMENT_MODE=cloud` raises
the profile on its own: without it, a cloud-mode process with no reachable
Redis has no configuration at all that yields a serving limiter, and answers
`503` to everything.

### Preflight OPTIONS are not metered in-process

`CORSMiddleware` is the outermost layer, so it answers a preflight `OPTIONS`
and returns before rate limiting, deduplication, logging or metrics see it.
Preflights therefore consume **no rate-limit quota**, produce **no request log
line** and appear in **no application metric**.

**This is accepted, not an oversight** (fm#985 item 10). A preflight executes
no application code: it reaches no route, touches no database and calls no LLM,
so the resource it is supposed to protect is not at risk from it, and metering
it would spend a Redis round trip per request to defend nothing. What a
preflight *can* do is consume connections and bandwidth, and that is an edge
concern: the ingress in front of any deployed box already sees every preflight
and can rate limit it there. A deployment that needs preflight visibility or
preflight limits configures them on the ingress.

The one thing this costs is that a client hammering `OPTIONS` alone is
invisible in the application's own logs. Look for it at the ingress.

Moving the meter inside CORS would also re-create the defect that put CORS
outermost: with rate limiting outside, a client whose limit had already tripped
had its *preflight* refused with a `429`, so the browser never sent the real
request and the limit could not report itself — the caller saw an opaque
network error instead of "you are being rate limited".

### Checking whether a deployment is rate limited

`GET /admin/config/status` reports `rate_limit_enabled`, and the dashboard draws
it as the **Rate Limiting** row. It answers one question — is
`RateLimitMiddleware` installed on this app — read from the running middleware
stack rather than from configuration.

Two `features` rows beside it report the **posture** of that limiter, read the
same way — off the `ProtectionSettings` it was installed with, not off the
environment keys, so a caller-supplied settings object and a profile resolved
from two inputs are both reported honestly:

- `request_protection_hardened` — true when no bypass header skips the limiter.
- `request_protection_fails_open` — true when a Redis outage falls back to the
  per-replica stand-in rather than answering `503`.

Beside it, `features.request_protection_hardened` answers the second question:
whether any header can switch that limiter off. `true` means no bypass header
is honoured; `false` names the ones that are, or says no limiter is installed
at all. Read from the `ProtectionSettings` the middleware was installed with —
not from `PROTECTION_PROFILE` — because the posture and the knob can differ: a
caller-supplied settings object, the environment veto, and a process that
composed no limiter are all states the key cannot describe. It is reported at
all because the failure is silent: a deployment honouring `X-Dev-Bypass` serves
exactly like one that does not, right up until someone sends the header.

That distinction is the whole point of the field. While it was sourced from
`settings.security.rate_limit_enabled` it was wrong in both directions and right
only by accident:

- `CONFIG_PRESET=local` used to set `RATE_LIMIT_ENABLED=false`, so it reported
  **disabled** on a deployment the `development` protection preset — which that
  same preset selected, via the `ENVIRONMENT=development` it writes into the
  environment — was rate limiting. (`ENVIRONMENT` no longer selects a
  protection preset at all; `PROTECTION_PROFILE` does.)
- `SKIP_SERVICE_CHECKS=true` skipped protection setup entirely until fm#990
  removed that gate, and the development carve-out in `main.py` still boots
  unprotected when setup raises. Both reported **enabled**, over a deployment
  anyone could flood. Only the carve-out remains: no environment variable now
  decides whether the limiter is installed.

An installed limiter that is degrading on a Redis outage still reports
`true`. That is deliberate: the degrade is transient, and this field is about
what is installed, not about what Redis is doing this second. Which way it
degrades is the separate `request_protection_fails_open` row above.

Note that the fail-*open* degrade is genuinely quiet — it emits no
`X-RateLimit-*` headers at all, and their absence is indistinguishable from a
bypassed request or a probe path. Redis health is a question for the logs and
for `/metrics`, not for this field or for the response.

### Per-endpoint rate limits

**There are none.** `RateLimitMiddleware` once reserved an `endpoint_configs`
hook for limits attached to a single path; both entries declared limit types the
dispatch path never read and neither carried a `special_handling` callable, so
the check was an awaited no-op that left the feature looking configurable. It
was removed in fm#985 item 12. The `title_generation` entry the presets
configure, and the `agent_query` entry the `ProtectionSettings` model default
carries, remain configured but unchecked — no code path passes either type to
the limiter. Per-account cost control is done by the costly buckets above, not
here.

There is no progressive penalty ladder. A refused client is told how long its
own window actually takes to free quota, and nothing longer: repeat offenders
are not punished with escalating waits.

## Monitoring and Alerting

### Metrics Tracked

```python
PROTECTION_METRICS = {
    "rate_limit_hits": "Counter of rate limit violations",
    "duplicate_requests": "Counter of duplicate request blocks",
    "agent_timeouts": "Counter of agent execution timeouts",
    "session_suspensions": "Counter of suspended sessions",
    "protection_overhead": "Histogram of protection processing time"
}
```

### Alert Conditions

- **High Rate Limit Violations**: >100/minute (potential attack)
- **Excessive Duplicates**: >50% duplicate rate (client bug)
- **Frequent Timeouts**: >10% timeout rate (performance issue)
- **Protection Overhead**: >10ms average (performance impact)

## Error Handling

### Graceful Degradation

1. **Redis Unavailable**: the limiter walks a ladder — the shared application
   Redis client, then a client built by the central factory, then (only when
   the resolved policy is fail-open) an in-process FakeRedis stand-in, which
   still enforces every limit but **per replica**, so the effective ceiling is
   the configured limit times the replica count. There is no separate
   in-memory limiter. When the resolved policy is fail-closed the limiter
   refuses the stand-in and requests are answered `503` instead (liveness and
   readiness probes are exempt — a 503'd probe kills the pod). The policy is
   `PROTECTION_RATE_LIMIT_FAIL_OPEN` (default `true`) on the `development` and
   `hardened` profiles, and pinned closed on `cloud` — see "The Redis degrade
   policy is a deployment-shape question" above.
2. **Timeout Service Down**: Continue with warnings
3. **High System Load**: Increase rate limit strictness

### Error Responses

```json
{
  "error": "rate_limit_exceeded",
  "message": "Too many requests. Please wait 45 seconds.",
  "retry_after": 45,
  "error_code": "RL001",
  "correlation_id": "abc123"
}
```

**This body has no `detail` field, and that is a contract clients get wrong.**
Every FastAPI handler in the service puts its human-readable text in `detail`;
`ProtectionErrorResponse` — the shape above, used by every 429 from rate
limiting and the 409/503 from deduplication — puts it in `message` instead. A
client that reads only `detail` therefore discards the explanation on exactly
the responses that carry the most of it, and shows a generic fallback instead of
the limit and the window.

That is not hypothetical: it is what made a rate-limited case view in the
Copilot report a fabricated string rather than the server's own (fm#994), and
the extension had thirteen call sites independently reading `detail` alone.
Clients should read `detail ?? message`, from one shared helper rather than at
each call site. In `faultmaven-copilot` that helper is
`errorBodyText` (`src/lib/errors/error-body.ts`).

Two further things a client needs from a 429, both of which are headers rather
than body fields: `Retry-After` (the caller's own remaining wait — see above)
and `X-RateLimit-*`. A client that surfaces a countdown must read `Retry-After`;
the body's `retry_after` mirrors it, but the headers are what the served-response
path advertises too.

## Testing Strategy

### Unit Tests
- Rate limiting algorithms
- Hash generation consistency
- Timeout mechanisms
- Configuration validation

### Integration Tests
- End-to-end protection flows
- Redis integration
- Middleware interaction
- Performance impact measurement

### Load Tests
- Rate limit effectiveness under load
- Memory usage under attack simulation
- Response time impact
- Resource cleanup verification

## Security Considerations

### Attack Vectors Addressed
- **Request flooding**: Rate limiting
- **Infinite loops**: Deduplication + timeouts
- **Resource exhaustion**: Timeouts + limits
- **Many sessions or devices**: an account's requests share one allowance
- **Cost attacks**: LLM call limits

### Potential Bypasses
- **IP rotation**: Mitigated by account-based limits
- **Request variation**: **Not mitigated by deduplication, by design.** Varying
  one byte produces a different hash and defeats the dedup window. Dedup exists
  to catch accidental resubmits, not adversaries; a client varying its payload
  is bounded by the rate limiter, which counts requests regardless of content.
  Attempting to close this at the hash was the source of the false-duplicate
  defect described above.
- **Slow attacks**: Mitigated by hourly limits
- **Distributed attacks**: Mitigated by global limits

## Implementation Order

1. **Rate Limiting Middleware** (highest impact)
2. **Request Deduplication** (prevents exact incident)
3. **Agent Timeouts** (prevents resource exhaustion)
4. **Integration & Testing** (ensures reliability)
5. **Monitoring & Alerting** (operational visibility)

## Future Enhancements (Phase 2+)

- Machine learning-based anomaly detection
- Behavioral analysis and scoring
- Distributed rate limiting across instances
- Advanced circuit breakers
- Client reputation system
