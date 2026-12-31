# Service Exception Contract

## Status

**Current** — Reflects the shared exception hierarchy in
[`faultmaven/exceptions.py`](../../../faultmaven/exceptions.py) and the
global handlers in
[`faultmaven/api/exception_handlers.py`](../../../faultmaven/api/exception_handlers.py).
Migration status under Item 3 of the 2026-05-20
investigation-pipeline-followups handoff series:

- **Conforming**: auth (PR #331), case/routes
  (PR #335), agent/routes, knowledge/verify_draft (PR #334),
  knowledge/routes (`approve_suggestion` and `remediate_pii`,
  PR #337; both handlers were removed with the knowledge-suggestion
  subsystem in #1897).
- **Out of scope**: knowledge/conversion_routes keeps its own
  `ConversionRejectedError`/`ConversionErrorCode` contract mapping to
  413/415/422/503; the only Pattern-B remnant in that file (an LLM
  JSON-parse `except ValueError`) was plugged at the service layer in
  PR #336 so the conversion contract is now fully typed end-to-end.

Item 3 is complete at the route-layer scope. A separate, broader
sweep would still be needed to convert programmer-error
`raise ValueError` sites in service-layer code paths that aren't
caught by routes (they currently leak as 500 via blanket
`except Exception` blocks) — that's a follow-up initiative, not part
of Item 3.

## Purpose

Defines the formal contract between FaultMaven's service layer and
API layer for error propagation:

- Which exception types services may raise.
- How each type maps to an HTTP status code and response body.
- How routes should structure their `try/except` blocks so that
  typed exceptions reach the global handlers instead of being
  re-wrapped as 500.
- The legacy anti-pattern this contract replaces.

This document is the implementation reference. The principle that
backs it lives in
[architectural-design-principles.md §6](../core-architecture/architectural-design-principles.md#6-errors-as-domain-concepts).

## Exception Types and HTTP Mapping

| Service-layer exception | HTTP status | When to raise |
|-------------------------|-------------|---------------|
| `ValidationException` | 422 Unprocessable Entity | Client input is malformed (bad format, missing required field, fails business validation). |
| `ConflictError` | 409 Conflict | Resource state conflict (duplicate username, double-close, attempting an operation incompatible with current state). |
| `NotFoundError` | 404 Not Found | Resource lookup miss (case/session/user does not exist). `NotFoundError("Case", id)` carries `x-error-code: CASE_NOT_FOUND` (#2806). |
| `AuthorizationError` | 403 Forbidden | Caller is authenticated but lacks permission for the operation. A subclass that names an `error_code` carries it as `x-error-code`: `CaseNotDriverError` → `CASE_NOT_DRIVER` (#2806). |
| `ServiceException` | 500 Internal Server Error, unless it wraps an LLM failure (see [LLM Provider Failures](#llm-provider-failures-turn-endpoints)) | Genuine server failure that the client cannot resolve (database error, wrapped infrastructure failure). |

All five inherit from `FaultMavenException` (base class). The
`ServiceError` subclass groups `NotFoundError` / `ConflictError` /
`AuthenticationError` / `AuthorizationError` as a related family —
this is the family the global handlers dispatch by type.

> **Note.** A separate `PermissionDeniedException` exists in
> `exceptions.py` but inherits from `FaultMavenException` directly,
> *not* from `ServiceError`. It has **no global handler** and will
> fall through to FastAPI's default 500 if raised. New code should
> raise `AuthorizationError` for "caller lacks permission" instead.

> **Note.** `CircuitBreakerError`, `ExternalCallTimeout` and
> `LLMProviderError` have no global handler either: every external client
> raises the first two, so a raw one escaping a route answers the default 500
> under the request's correlation id (#2294). The LLM's are answered where
> the route knows it called the model: `convert_document` answers them
> through `global_service_exception_http_exception` (#1632; see
> [LLM Provider Failures](#llm-provider-failures-turn-endpoints)).

## Structured Metadata

`NotFoundError` and `ConflictError` accept structured fields so the
JSON response body carries actionable detail without forcing the
client to parse human-readable messages:

```python
raise NotFoundError(
    resource_type="user",
    resource_id=user_id,
    message=f"User {user_id} not found",  # optional override
)

raise ConflictError(
    f"User with username '{username}' already exists",
    resource_type="user",
    resource_id=username,
    conflict_reason="duplicate_username",
)
```

The handlers surface these fields in the response (`resource_type`,
`resource_id`, `conflict_reason`) so a frontend can distinguish
`duplicate_username` from `duplicate_email` without regex on a
free-text message.

`ConflictError` also takes an `error_code`, sent as the response's
`x-error-code` header, for a conflict a client dispatches on across routes
before it reads a body. Five such codes are defined in
`faultmaven/exceptions.py`. `CASE_TERMINAL`: every 409 that refuses a request
because the case is resolved or closed carries it — the case service's
`ConflictError` and the turn route's and `PUT /cases/{case_id}`'s
`HTTPException`s alike (#1907). `CASE_VERSION_CONFLICT`: a case write that lost
its version race — the turn route on its first conflict (a turn is not re-run),
and `PUT /cases/{case_id}`, `POST /cases/{case_id}/close` and the driver route
once their retries are spent (#2825). `CASE_DELETE_IN_PROGRESS`: a write to a
case that is being deleted (#3566). `CASE_ARCHIVED`: a write to an archived
case, or a read of what it holds (#3576). `ACCOUNT_CHANGED`: a role change
(`POST` and `DELETE` under `/admin/users/{user_id}/roles`) whose account's roles
or enterprise another writer changed since it was read (#3551).
A conflict raised without an `error_code` goes out with no header.
`tests/unit/api/middleware/test_conflict_labelling.py` fails on a 409
`JSONResponse` / `HTTPException` that is neither labelled nor classified
there, so a bare 409 cannot reappear unnoticed on a route whose client reads
the header.

```python
raise ConflictError(
    f"Case {case_id} is already closed",
    resource_type="Case",
    resource_id=case_id,
    conflict_reason="already_closed",
    error_code=CASE_TERMINAL,
)
```

## Unknown revocation state (every authenticated request)

The one auth-path refusal that is neither 401 nor 403, because it is not a
verdict on the credential (#1478).

| Signal | HTTP | `x-error-code` | Retry-After |
|--------|------|----------------|-------------|
| `RevocationStateUnknownError` — the token revocation store could not be read | 503 | `REVOCATION_STATE_UNKNOWN` | 5 |

`AuthService._is_revoked` raises it instead of answering "not revoked", so a
storage failure refuses the request rather than accepting a token nobody
checked. The distinct code is the point: 401 says *this credential is not
accepted* and sends a client into a re-authentication loop that cannot help,
and to an operator it is indistinguishable from an actual revocation. The
canonical response is built once by
`api/exception_handlers.revocation_state_unknown_http_exception`, because four
request paths raise it — the mandatory and optional auth dependencies in
`api/middleware/auth.py`, the optional one in `api/v1/auth_dependencies.py`,
and the tenant binder in `api/middleware/tenant_scope.py`.

The catch is narrowed to store-read failure families
(`AuthService.STORE_READ_FAILURES`: `SQLAlchemyError`, `RedisError`, `OSError`,
`CorruptRevocationEntry`). A programming error propagates unclassified — it
still refuses, via the callers' own handlers, but it is neither named nor
counted as a storage fault. Refusals are counted as
`faultmaven_auth_revocation_state_unknown_total{kind}`.

`CorruptRevocationEntry` is the corrupt-stored-value case, and it is a
dedicated type precisely so the tuple stays narrow. A store raises it from a
three-line `try` around the one point where it turns a persisted watermark
into a number, catching `ValueError` **and** `TypeError` (non-numeric text,
and a `NULL` column arriving as `int(float(None))`). A row that exists and
cannot be interpreted is the purest "we could not find out"; putting the bare
builtins in the tuple instead would have labelled it at the price of labelling
every arithmetic bug in the package the same way, so the precision comes from
where the catch is rather than from a type the classifier has to trust.

## Unavailable session store (a failure that reaches the request boundary)

A session store that could not answer is a dependency failure, not a verdict
on the request (#2985). `RedisSessionStore` raises `SessionStoreException` for
an outage only (redis `ConnectionError`, `TimeoutError`, `BusyLoadingError`,
`ReadOnlyError`, `OutOfMemoryError`, or `OSError`); anything else propagates as
itself. Where it reaches the request boundary with no route's own answer,
`get_exception_handlers()` registers `session_store_unavailable_handler` for it:
login, registration and the SSO exchange reach it when minting the session.

| Signal | HTTP | `x-error-code` | Retry-After |
|--------|------|----------------|-------------|
| `SessionStoreException` — the session store could not answer | 503 | — | 5 |

The detail is "Session store temporarily unavailable". `Retry-After: 5` is
sent, but a retry cannot succeed on two routes: the SSO exchange, whose
single-use code is already spent, so the user signs in again; and registration,
whose account already exists, so a retry gets 409. The heartbeat answers it
itself, the same way; the case routes' session-ownership checks answer it 503
"Session service unavailable" with `Retry-After: 5`.

## Unavailable database (a failure that reaches the request boundary)

A database that did not answer, or could not be reached, is a dependency
failure, not a verdict on the request (#2280, #2670). Answered where it reaches
the request boundary with no route's own answer: `get_exception_handlers()`
registers `database_unavailable_handler` for `DatabaseTimeout` and
`DatabaseUnavailable`, and `service_error_handler`,
`service_exception_handler` and `internal_server_error_handler` answer one
found on the cause chain of what they receive, before anything else.

| Signal | HTTP | `x-error-code` | Retry-After |
|--------|------|----------------|-------------|
| `is_database_unavailable` (a `DatabaseTimeout` or `DatabaseUnavailable` on the cause chain, and no `CommitOutcomeUnknown`) on a GET or HEAD | 503 | `DATABASE_UNAVAILABLE` | 5 |
| the same on any other method | 503 | `DATABASE_UNAVAILABLE` | — |

A GET or HEAD is safe to retry, so it is invited, with a detail that claims
nothing about what was saved: "The database could not be reached or did not
answer in time. Please retry shortly." A GET can commit before the database
fails (an access-audit row, its own exit COMMIT). Any other method may have
saved: an earlier session of the same request may have committed. Its detail
is "The
database could not be reached. Reload before retrying: the request may have
been saved.", with no `Retry-After`, because neither idempotency (2xx only)
nor dedup absorbs a resend (`database_unavailable_write_http_exception`).

`get_db_session` names both: a timeout as `DatabaseTimeout`, and a connect
failure (any `ConnectionError`, an unresolvable name, a Unix socket with no
server, an unreachable host or network, an `OSError` with no errno, SQLSTATE
class `08`, `57P01`-`57P03` or `53300`; never a `PermissionError`) as
`DatabaseUnavailable`, the latter
only before the session's transaction began and before anything on it
committed. The same driver error later is a dropped connection whose work may
have landed, and passes through as itself. `28P01`, `3D000` and a
`PermissionError` are configuration faults and stay a 500. A client TLS
misconfiguration (a certificate file the configuration names that is missing,
a server refusing the SSL upgrade) is configuration too, but it arrives as a `FileNotFoundError` or a
bare `ConnectionError`, which no type tells from a connect failure, so it
answers 503. Only the case repository's save and `mark_deleting` mark a
COMMIT they cannot vouch for as `CommitOutcomeUnknown`, which is never
"unavailable"; `get_db_session`'s own exit COMMIT is not marked, and its
timeout is a plain `DatabaseTimeout`, answered by method.

Not every route reaches the boundary with it: a route arm that catches the
failure and answers it, or swallows it, answers what it always did (#1632).

## LLM Provider Failures (turn endpoints)

An LLM turn can fail deep in a provider call, and reaches the route as a
`ServiceException` on one of two paths. On the **direct** path the raw
`LLMException` is chained (`raise ServiceException(...) from e`), so its
typed `status_code` / `retryable` lives on the `__cause__` chain. On the
**retry-loop** path (`LLMErrorHandler.with_retry` → `MilestoneEngineError`)
the provider exception is converted to a semantic `error_code` and
re-raised without a `__cause__` link — so no provider status is reachable,
only that code (threaded onto the wrapper's `details["error_code"]`; this
is `MilestoneEngineError`'s documented cross-layer signal). Route handlers
must classify off both typed signals via
`llm_service_error_http_exception(exc)`
(`api/exception_handlers.py`), never by substring-matching the message.
Message matching silently mis-routed real failures to a bare 500: a
provider that raised `"…timed out…"` (which does not contain the
`"timeout"` substring the old handler looked for), a Gemini `400`, and a
schema-parse `ValidationError` all fell through — a transient/upstream
provider condition presented to the user as a FaultMaven bug.

| Signal | HTTP | `x-error-code` | Retry-After |
|--------|------|----------------|-------------|
| a model-content refusal (`RawModelContentRefused`, #1998) on the cause chain | 500 | `SERVICE_ERROR` | — |
| billing / quota exhausted (`QUOTA_EXHAUSTED`) | 402 | `QUOTA_EXHAUSTED` | — |
| provider status 429 | 429 | `RATE_LIMIT_EXCEEDED` | 60 |
| provider status 504 (incl. all provider timeouts) | 504 | `LLM_TIMEOUT` | 30 |
| provider status 503 | 503 | `LLM_OVER_CAPACITY` | 60 |
| provider status 5xx (other) | 503 | `LLM_PROVIDER_UNAVAILABLE` | 60 |
| provider status 4xx (other, e.g. Gemini 400) | 502 | `LLM_PROVIDER_ERROR` | — |
| no status, DECLARED `retryable` (any class, incl. `ExternalCallTimeout`) | 503 | `LLM_PROVIDER_UNAVAILABLE` | 30 |
| no status, DECLARED terminal | 502 | `LLM_PROVIDER_ERROR` | — |
| engine `RETRY_EXHAUSTED` / `PROVIDER_CIRCUIT_OPEN` / `TOKEN_LIMIT` / `PROVIDER_REFUSED` / `UNKNOWN_ERROR` | 503 | `LLM_PROVIDER_UNAVAILABLE` | 30 |
| engine `MODEL_NOT_FOUND` / `AUTH_FAILED` / `LLM_CONFIG_ERROR` | 502 | `LLM_PROVIDER_ERROR` | — |
| the open LLM breaker (`is_llm_breaker`), latch transient: none, or not in `PERMANENT_BREAKER_LATCHES` | 503 | `LLM_PROVIDER_UNAVAILABLE` | 30 |
| the open LLM breaker, latch permanent (`PROVIDER_AUTH_FAILED`; billing and `LLM_CONFIG_ERROR` are answered above); `LLMProviderError` | 502 | `LLM_PROVIDER_ERROR` | — |
| direct schema-parse failure (`ValidationError` / `JSONDecodeError`) | 503 | `LLM_INVALID_RESPONSE` | 30 |
| anything else | 500 | `SERVICE_ERROR` | 10 |

**A narrower version of the mapping is the global handler** (#552).
`get_exception_handlers()` registers `service_exception_handler` for both
`ServiceException` and `LLMException`. The table above is for a route where
every failure is an LLM call; it reads generic signals — a declared
`retryable`, a `ValidationError`/`JSONDecodeError` on the chain, billing
*wording* — as provider conditions. On any other route those come from non-LLM
work (a corrupt record, an object-store timeout), so the global handler
applies it only on typed evidence:

| Uncaught failure | HTTP | `x-error-code` | Retry-After |
|------------------|------|----------------|-------------|
| a database failure on the cause chain (`is_database_unavailable`) | 503 | `DATABASE_UNAVAILABLE` | 5 on GET/HEAD, — otherwise ([above](#unavailable-database-a-failure-that-reaches-the-request-boundary)) |
| a model-content refusal on the cause chain | 500 | `SERVICE_ERROR` | — |
| `QUOTA_EXHAUSTED` declared by type anywhere on the cause chain (no wording fallback) | 402 | `QUOTA_EXHAUSTED` | — |
| an LLM failure on the cause chain (`is_llm_failure`): an `LLMException`, an `LLMProviderError`, the LLM's open breaker (`is_llm_breaker`), or an `ExternalCallTimeout` whose `service` is `LLM_BREAKER_SERVICE` (another service's breaker or deadline, or one naming none, is not) | the table above | | |
| anything else | 500 | `SERVICE_ERROR` | — |

**A model-content refusal is FaultMaven's fault, not the provider's** (#1998
P3). `RawModelContentRefused` means a send site handed the model boundary
content the redaction module did not mint, and nothing was sent. It declares
`retryable=False` (so the router's transport neither retries it nor counts it
against the breaker), which the turn mapping would otherwise read as a
terminal provider condition (502 `LLM_PROVIDER_ERROR`). Both mappings check
for it first, and `get_exception_handlers()` registers
`model_content_refused_handler` for one that reaches a route unwrapped (every
handler on a send path re-raises it): a 500 `SERVICE_ERROR` with the static
detail and no `Retry-After`, because the same request is refused again. The
retry loop does not classify it either: `LLMErrorHandler.with_retry`
re-raises it, so it stays on the chain instead of becoming an engine code.

For an LLM failure the global answer equals the inline one. `/turns` keeps
calling the helper inline and keeps the wide reading. No 500 body carries the exception text: a `ServiceException`'s
message carries whatever it wrapped.

What the typed predicate still misroutes: an LLM failure re-wrapped into a
type outside the chain (no `from`, or a `MilestoneEngineError` from the retry
loop, which deliberately does not chain — it reaches only `/turns`, which maps
inline) answers 500; a non-LLM failure that links an `LLMException` somewhere
down its chain is read as an LLM failure.

Two things a global handler cannot reach, and what covers them:

- **A route arm that catches the class itself.** It must call the helper,
  re-raise, or be listed with the reason no LLM failure reaches it —
  `tests/unit/api/test_service_exception_global_handler.py` inventories every
  such arm on the route surface and fails on a new one.
- **A broad `except Exception` arm ahead of any typed arm** — the most common
  shape on the route surface. It swallows the failure before any handler sees
  it; a route that reaches an LLM needs a typed arm (or a bare re-raise of
  `FaultMavenException`) in front of it, and must answer the LLM failures
  that are not `FaultMavenException`s and have no handler itself.
  `convert_document`'s broad arm raises
  `global_service_exception_http_exception(e)` when `is_llm_failure(e)`, and
  its `FaultMavenException` arm does so for the LLM's `ExternalCallTimeout`.
  The configuration error itself, an `LLMProviderError` with
  `LLM_CONFIG_ERROR` or the LLM breaker latched with it, is Step 0's 503
  `LLM_UNAVAILABLE` refusal there; wrapped, the mapping decides (#1632).

The typed signals are read off the `__cause__` chain rather than copied at
wrap time, so a wrap is lossless only if it links: every
`raise ServiceException(...)` inside an `except` carries `from e`, and the
same test file fails on one that does not.

The raw provider status (direct path) is more specific than a threaded
engine code and takes precedence when both are present. A 4xx other than
429 means the provider rejected *this request* — the identical request
retried fails identically, so no `Retry-After`. A schema-parse failure
(direct, or the engine's `UNKNOWN_ERROR` from the retry loop) is retried
because a BEST_EFFORT model may emit valid JSON on the next attempt. Every
provider stamps `status_code=504` on a client/read timeout
(`asyncio.TimeoutError`) so the contract classifies timeouts by typed
status, not the wording of the message.

The same rule holds one layer up. `BaseExternalClient.call_external` bounds
each attempt with its own deadline and has no provider status to stamp, so it
raises `ExternalCallTimeout`, which declares `retryable = True` on the
exception. It previously raised a bare `TimeoutError("… timed out after
30.0s")` and the engine's retry ladder decided by substring — against a list
containing `"timeout"`, which is not a substring of `"timed out"` — so a hung
provider got zero retries while a provider's own 504 got three (#1287). The
ladder now reads a declared `retryable` flag anywhere on the `__cause__`
chain, then `TimeoutError` by type (a bare `asyncio.TimeoutError` stringifies
to the EMPTY STRING, so no phrase list can ever classify one), and only then
falls back to phrases. Adding a phrase is almost always the wrong fix — but
the phrase tier is not vestigial either: `httpx` and `redis` timeouts inherit
from their own bases rather than the builtin `TimeoutError`, so the type rule
does not reach them.

**A declaration outranks prose at BOTH boundaries.** `LLMErrorHandler.handle_error`
once reached substring classifiers before it asked about retryability, and they
matched a bare number anywhere in the message (`"401"`, `"403"`, `"404"`). Once
providers began folding aiohttp's raw text into their messages that text
carried `host:port` — so a declared-retryable connect failure to
`localhost:4040` was answered as `MODEL_NOT_FOUND`, and one to `proxy:8401` as
`AUTH_FAILED`. A declared **transient** failure therefore short-circuits to the
retry ladder ahead of those classifiers; a declared **permanent** one still
falls through to them, because they add semantics the flag does not carry.
Since #2138 neither reads text: the first HTTP status or `PROVIDER_AUTH_FAILED`
declared on the `__cause__` chain decides both. `AUTH_FAILED` needs that declaration to be
`PROVIDER_AUTH_FAILED` or a 401/403, and `MODEL_NOT_FOUND` a 404. A provider
that signals a rejected credential with another status declares
`PROVIDER_AUTH_FAILED` itself: Gemini answers an invalid key with a 400 whose
ErrorInfo reason is `API_KEY_INVALID`. This mapping follows the same rule,
reading the declared flag off any class rather than only off `LLMException`.

`LLM_CONFIG_ERROR` is the engine code for "the LLM layer is not routable" —
no provider in the fallback chain, or the registry cannot build one. It is
TERMINAL: it will not clear until an operator edits the environment, so
answering it with a `Retry-After` (which is what falling into `UNKNOWN_ERROR`
did) tells the user to keep retrying something that cannot succeed.

`PROVIDER_CIRCUIT_OPEN` is the engine code for a request the open LLM breaker
stopped before it reached any provider. It is transient like `RETRY_EXHAUSTED`
and maps to the same 503, but it names a condition an operator can act on
instead of reporting the one failure the system understands completely as
`UNKNOWN_ERROR`. A breaker that latched `QUOTA_EXHAUSTED` or
`PROVIDER_AUTH_FAILED` keeps that classification instead.

## Service-Layer Usage Example

```python
# faultmaven/infrastructure/auth/database_user_store.py
from faultmaven.exceptions import ConflictError, NotFoundError, ValidationException

async def create_user(self, username: str, email: str | None = None) -> DevUser:
    if not self._validate_username(username):
        raise ValidationException(f"Invalid username format: {username}")
    if await self.get_user_by_username(username):
        raise ConflictError(
            f"User with username '{username}' already exists",
            resource_type="user",
            resource_id=username,
            conflict_reason="duplicate_username",
        )
    # ... rest of create flow

async def update_user(self, user: DevUser) -> DevUser:
    existing = await self.user_repository.get(user.user_id)
    if not existing:
        raise NotFoundError(
            resource_type="user",
            resource_id=user.user_id,
            message=f"User {user.user_id} not found",
        )
    # ... rest of update flow
```

## API Layer Translation

Global handlers in
[`api/exception_handlers.py`](../../../faultmaven/api/exception_handlers.py)
are registered once at app startup. Routes do not need to catch
these exceptions individually.

Every response body contains at minimum:

```json
{"error": "<class label>", "detail": "<message>", "status_code": <int>}
```

**One exception answers a different body on purpose.**
`OAuthProtocolError` (`models/exceptions.py`) renders as RFC 6749 §5.2 —
`{"error": "<rfc code>", "error_description": "<text>"}`, with no `detail`
and no `status_code` field — because a standards-written OAuth client
dispatches on `error`, and the RFC fixes the field names. It is raised only
by `POST /auth/oauth/token` and `POST /auth/oauth/revoke` (#1150); every
other route, `GET /auth/oauth/authorize` included, keeps the shape above.
Raising it from anywhere else would hand that caller a body its client does
not read.

`NotFoundError` and `ConflictError` additionally surface their
structured metadata **when present** on the exception instance.
Fields are **omitted** (not `null`) when absent, so the response
stays minimal for callers that raise with only a message:

```python
@app.exception_handler(NotFoundError)
async def not_found_handler(request, exc):
    body = {"error": "Not Found", "detail": str(exc), "status_code": 404}
    if exc.resource_type is not None:
        body["resource_type"] = exc.resource_type
    if exc.resource_id is not None:
        body["resource_id"] = exc.resource_id
    return JSONResponse(status_code=404, content=body)

@app.exception_handler(ConflictError)
async def conflict_exception_handler(request, exc):
    body = {"error": "Conflict", "detail": str(exc), "status_code": 409}
    if exc.resource_type is not None:
        body["resource_type"] = exc.resource_type
    if exc.resource_id is not None:
        body["resource_id"] = exc.resource_id
    if exc.conflict_reason is not None:
        body["conflict_reason"] = exc.conflict_reason
    if exc.error_code is not None:
        return JSONResponse(
            status_code=409, content=body, headers={"x-error-code": exc.error_code}
        )
    return JSONResponse(status_code=409, content=body)

@app.exception_handler(ValidationException)
async def validation_exception_handler(request, exc):
    return JSONResponse(
        status_code=422,
        content={"error": "Validation Error", "detail": str(exc), "status_code": 422},
    )
```

**Example `ConflictError` response body:**

```json
{
  "error": "Conflict",
  "detail": "User with username 'alice' already exists",
  "status_code": 409,
  "resource_type": "user",
  "resource_id": "alice",
  "conflict_reason": "duplicate_username"
}
```

Clients should branch on `conflict_reason` / `resource_type` rather
than regex-matching `detail` — those are the stable machine-readable
keys. The `detail` string is human-facing and may be edited freely
without bumping the contract.

### Framework validation errors (`RequestValidationError`)

FastAPI raises `RequestValidationError` *before* any module code runs,
when it cannot bind the request to the endpoint signature. Its handler
lives beside the domain handlers in `api/exception_handlers.py` but is
registered explicitly in `main.py`, because
`get_exception_handlers()` maps domain exceptions only. It answers with
a different, older shape than the table above:

```json
{
  "detail": "Validation error",
  "errors": [
    {
      "type": "string_too_short",
      "loc": ["body", "username"],
      "msg": "String should have at least 3 characters",
      "input": "a",
      "ctx": {"min_length": 3}
    }
  ]
}
```

Three invariants govern it — the first two learned from fm#1048, the
third from fm#1156:

1. **Serialization must be total.** A pydantic error's `input` is
   whatever object the framework fed to validation — raw `bytes` for a
   non-JSON body, an `UploadFile` for a misbound multipart part — and
   `NaN` or a lone surrogate reaches it from a *valid* JSON body.
   Serializing any of those directly raises inside the handler, and an
   exception in the handler is an opaque 500 plus an `api.error_rate`
   hit for a request that was only malformed. `utils.serialization.
   to_json_safe` is the total converter; `to_json_compatible` is not
   (it passes unknown types through) and must not be used here.
2. **The echoed `input` is bounded** (`MAX_VALIDATION_INPUT_BYTES`).
   A body-level error's `input` is the entire request body, so an
   unbounded echo would mirror up to `MAX_UPLOAD_SIZE_MB` back at an
   unauthenticated caller.
3. **`input` is echoed only where echoing it discloses nothing beyond
   the one field the endpoint declared and the error is about** — in
   the response *and* in the ERROR log, which carry the same sanitized
   errors. Otherwise `input` is an object of the caller's other fields,
   or a field the API never declared, and on `/auth/refresh`,
   `/auth/login` or `PUT /admin/llm/config` those are a refresh token, a
   password or a provider API key. `sanitize_validation_error` withholds
   it in five cases, in this order (the order matters only so that the
   placeholder a caller sees is the accurate one):

   1. `loc == ("body",)` — the error is about the body, so `input` is
      the body;
   2. `missing`, `missing_argument`, `missing_keyword_only_argument` or
      `missing_positional_only_argument` **with an aggregate `input`** —
      no value exists at `loc`, so pydantic substitutes the object the
      field is missing *from*, and `loc` reads field-level while `input`
      is the enclosing object. This is what fm#1156 was. The four are
      named rather than prefix-matched: pydantic's fifth `missing*`
      type, `missing_sentinel_error`, reports the supplied value like
      any other and keeps its `input`. The aggregate condition matters
      too — FastAPI hard-codes `input=None` for a missing query, header,
      cookie, path or form field, where nothing was ever enclosed, and
      those keep their `null`;
   3. `value_error` or `assertion_error` **with a Mapping `input`** — a
      `@model_validator` failing on a sub-object reports that whole
      sub-object, so one cross-field check discloses every field in it;
   4. `extra_forbidden`, `unexpected_keyword_argument` or
      `unexpected_positional_argument`, unconditionally — here `input`
      really is one field's value, but the field is one the endpoint
      never declared, so the API has no schema for it and cannot know it
      is not a credential. An undeclared field is most often a mis-keyed
      declared one, so this is fm#1156's own headline case arriving
      under a different type: `{"refreshToken": ...}` against a
      forbidding model yields a guarded `missing` *and* an
      `extra_forbidden` carrying the token. This case is why the
      invariant is phrased as "declared" rather than "one field's
      value";
   5. `input is exc.body` at any `loc` — defence in depth for an error
      type reporting the whole body somewhere the rules above do not
      name. Guarded by `body is not None`, since `exc.body` is None for
      a GET and for a JSON `null` body and an unguarded identity test
      would rewrite every honest `input: null`.

   This is deliberately **not** a complete classification and cannot be
   one here: a pydantic error carries no schema, so a mapping that is a
   model object and a mapping that is one field's own dict value are
   indistinguishable at runtime, and invariant 2 exists precisely to
   bound the latter rather than withhold it. A model validator raising
   `PydanticCustomError` with its own type string is the known residual.

   The log adds only `describe_request_body`'s content-free shape
   (`<dict: 2 items>`, `<bytes: 57 bytes>`) and logs `request.url.path`
   rather than `request.url`; it must never carry `exc.body` itself,
   because there is no redaction processor in the structlog chain to
   catch it downstream. Field-level errors of every other type keep
   their `input` — it is what makes a 422 actionable.

## Route Pattern

The recommended route structure when an outer `try/except` is
needed (typically for logging or to map otherwise-unforeseen errors
to 500):

```python
@router.post("/login")
async def local_login(request_body: ...):
    try:
        # ... call into services that may raise typed exceptions
        return await user_store.get_user_by_username(...)
    except HTTPException:
        raise  # FastAPI HTTPExceptions pass through unchanged
    except FaultMavenException:
        # Typed service exceptions (ValidationException, ConflictError,
        # NotFoundError, AuthorizationError, ServiceException)
        # propagate to the global handlers, which map them to
        # 422/409/404/403/500 respectively.
        raise
    except Exception as e:
        # Genuine unforeseen failure → 500.
        logger.error(f"Login failed: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Login failed due to an internal error.",
        )
```

The `except FaultMavenException: raise` block is **load-bearing**
when a blanket `except Exception` exists below it. Without it, the
blanket would swallow typed exceptions before FastAPI's global
dispatcher saw them and the response would be 500 regardless of the
intended status.

### When to use the full `try/except` vs. no wrapper at all

Both shapes are valid depending on route needs:

- **Use the full `try/except` with the `FaultMavenException`
  pass-through when** the route needs a route-specific 500 envelope
  (e.g., a domain-specific `error_code`) or a route-specific log
  message on unhandled errors. Pattern from auth `local_login` (PR
  #331).
- **Omit `try/except` entirely when** the route doesn't need either.
  Typed exceptions propagate to global handlers; unhandled
  exceptions get the app's 500, `internal_server_error_handler`
  (`api/exception_handlers.py`). `LoggingMiddleware` logs the
  traceback under the request's correlation id, and the 500 names that
  id in `X-Correlation-ID` and in its body's `correlation_id` (#2294).
  Pattern from knowledge `verify_draft` (PR #334).

The choice is per-route. Use the simpler "no wrapper" form unless
there's a specific reason to add the envelope/logging layer.

## Legacy Anti-Pattern (Pattern B)

The codebase is migrating away from this shape:

```python
# DON'T DO THIS
# Service layer raises ValueError for everything
async def create_user(...) -> User:
    if invalid_format:
        raise ValueError("Invalid username format")     # actually a 422
    if duplicate:
        raise ValueError("Username already exists")     # actually a 409

# Route catches ValueError and returns 400 indiscriminately
@router.post("/register")
async def register(...):
    try:
        return await user_store.create_user(...)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
```

This pattern collapses three semantically distinct errors
(validation / conflict / not-found) into HTTP 400, and risks a 500
leak whenever a route forgets the `except ValueError` block. It is
being replaced module-by-module under Item 3 of the 2026-05-20
investigation-pipeline-followups work; the auth module landed first
(PR #331) as the migration template.

## Cross-References

- Principle: [architectural-design-principles.md §6 Errors as Domain Concepts](../core-architecture/architectural-design-principles.md#6-errors-as-domain-concepts)
- Implementation:
  [`faultmaven/exceptions.py`](../../../faultmaven/exceptions.py),
  [`faultmaven/api/exception_handlers.py`](../../../faultmaven/api/exception_handlers.py)
- Handler tests: [`tests/unit/api/test_exception_handlers.py`](../../../tests/unit/api/test_exception_handlers.py)
- Endpoint-specific application: [Security IAM design — Error Responses](../security/iam-design.md#error-responses-login--register)
