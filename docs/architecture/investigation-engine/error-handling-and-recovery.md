# Error Handling and Recovery Patterns

**Version**: 3.0
**Last Updated**: 2026-10-25
**Status**: Operational Design
**Architecture**: Evidence-Driven Investigation Framework

---

## Overview

This document defines error handling and recovery strategies for the FaultMaven investigation framework, ensuring graceful degradation and automatic recovery from failure conditions.

**Related Documents**:

- [Evidence-Driven Investigation Framework](./evidence-driven-investigation-framework.md) - Core architecture
- [Investigation Data Models](./investigation-data-models.md) - Data structures
- [Investigation Lifecycle Logic](./investigation-lifecycle-logic.md) - State transitions

---

## Table of Contents

1. [Error Categories](#1-error-categories)
2. [LLM Error Handling](#2-llm-error-handling)
3. [Response Parsing Errors](#3-response-parsing-errors)
   - 3.1 [Graceful Parsing with Fallback](#31-graceful-parsing-with-fallback)
   - 3.2 [System Feedback Loop](#32-system-feedback-loop)
   - 3.3 [Defensive Schema Coercion](#33-defensive-schema-coercion)
4. [State Validation](#4-state-validation)
5. [Progress Transparency](#5-progress-transparency)
6. [Recovery Strategies](#6-recovery-strategies)
7. [Error Context Propagation](#7-error-context-propagation)

---

## 1. Error Categories

### 1.1 Transient Errors (Retryable)

- LLM API rate limiting (HTTP 429)
- Network timeouts
- Temporary service unavailability (HTTP 5xx)
- Redis connection failures

**Strategy**: Automatic retry with exponential backoff. `LLMException` with `status_code >= 500`, `status_code == 429`, or explicit `retryable=True` triggers retries.

**A rate-limit 429 is first waited out at the provider boundary** (#2793). Every provider's POST goes through `post_waiting_out_rate_limits` (`infrastructure/llm/providers/base.py`), which re-sends after the wait `rate_limit_wait` allows: `retry-after-ms`, else `retry-after` (seconds or HTTP-date; a non-finite value names nothing), else 2 s doubled per attempt. At most `RATE_LIMIT_MAX_RETRIES` (2) re-sends per POST, so a call that POSTs twice (the #510 or temperature re-send) can wait up to four times; no single wait over `RATE_LIMIT_MAX_WAIT_SECONDS` (20 s); and a wait is taken only when `RATE_LIMIT_DEADLINE_FACTOR` (2) times it is less than what is left of the enclosing `call_external` call's timeout (`remaining_call_time()`) and of a bound turn (`spendable_turn_budget()`), so the re-send gets at least as long as the wait. The call's deadline bounds all of its waits. A quota-exhaustion 429 is not waited on. A rate-limit 429 those waits do not outlast is raised, and is a **throttle** (`is_rate_limit_throttle`): the throttle itself is counted by neither the router's circuit breaker nor the registry's per-provider health, because the provider is up and has said when to come back. Which of a chain's failures is raised, the throttle or one seen earlier, follows the ranks in [§2.1](#21-retry-configuration-and-error-retryability) (#2833); a re-send that runs out the call's timeout is counted as the timeout it is.

> **Not all 429s are transient.** Providers reuse HTTP 429 for both rate-limiting (transient) and **billing/quota exhaustion** (permanent). A 429 whose body indicates exhausted credits/quota is classified as billing, not rate-limiting — see [§1.6](#16-billing--quota-exhaustion-operator-action-required).

### 1.2 Non-Retryable Client Errors (Fail Fast)

- Invalid API key (HTTP 401/403; Gemini answers 400 with reason `API_KEY_INVALID`, which its adapter declares as `PROVIDER_AUTH_FAILED`)
- Malformed request / invalid model (HTTP 400, 404)
- Tool calling incompatibility (e.g., DeepSeek proprietary tokens)

**Strategy**: Fail immediately, no retries. `LLMException` with `status_code` 4xx or `retryable=False` (default). The router fails fast rather than burning timeout retrying errors that will never succeed.

### 1.3 User-Recoverable Errors

- Invalid user input
- Missing required information
- Ambiguous evidence classification
- Blocked evidence access

**Strategy**: Request clarification or alternative input

### 1.4 System Errors (Escalation Required)

- LLM authentication failures
- State corruption
- Database connection loss
- Unrecoverable parsing failures

**Strategy**: Log error, notify monitoring, suggest escalation

### 1.5 Logic Errors (Investigation Stalls)

- No progress for 5+ turns
- Hypothesis anchoring (same category tested repeatedly)
- Evidence contradictions
- Gate milestone dependencies violated

**Strategy**: Progress transparency surfaces milestone dependencies when stalled; agent state repair handles internal failures (see [Progress Transparency](./progress-transparency.md))

### 1.6 Billing / Quota Exhaustion (Operator Action Required)

- LLM provider out of credits / hard spend cap reached
- Billing not enabled for the account or tier
- Provider quota exhausted (e.g. OpenAI `insufficient_quota`, HTTP 402)

**Strategy**: Fail fast, **never retry**, surface an operator-actionable message. This is a *permanent* condition distinct from transient rate-limiting — waiting cannot add credits, so retrying only burns time and trips the circuit breaker. The error is classified with a stable `error_code` of `QUOTA_EXHAUSTED` that propagates through every layer (provider → circuit breaker → error handler → engine → API → UI), so the user is told to add credits rather than "try again". At the API boundary it maps to **HTTP 402 Payment Required** (`x-error-code: QUOTA_EXHAUSTED`, no `Retry-After`).

**How it is detected — three tiers, most authoritative first** (`is_billing_quota_error`, #548):

| Tier | Signal | Who it covers |
|---|---|---|
| 1 | The provider's machine-readable error code, where it means billing and nothing else (`_BILLING_PROVIDER_ERROR_CODES`) | OpenAI `insufficient_quota` (and OpenRouter, which subclasses it); Anthropic `billing_error` |
| 2 | HTTP **402 Payment Required** | OpenRouter and HuggingFace, whose credit exhaustion *is* the status |
| 3 | English markers in the body (`_BILLING_ERROR_MARKERS`) — the **fallback** | Everyone else, Gemini's billing-disabled 403 included |

Tier 1 is the one added by #548, and it costs no new per-provider plumbing:
every adapter already reads its own body shape once through
`extract_provider_error_code` and hands the result to
`LLMException(provider_error_code=...)`, where it decided the `category` and
was ignored for billing. Reading it here is what stops billing classification
depending on nine providers' English, which a rewording or a localization can
change without notice — the `case_b639fac38fe0` regression.

Tier 3 stays, and is still load-bearing: **six of the nine providers publish
no structured billing code**, and HuggingFace may not either. Cohere sends a
bare `{"message": …}`, Groq/Fireworks an OpenAI-compatible envelope with no
billing-specific code of their own, and Local has no billing at all.
HuggingFace's retired Inference API sent a bare string; the error-body shape of
its router (`router.huggingface.co`, #2111) is unverified. Gemini —
the shipped default — publishes only `RESOURCE_EXHAUSTED`, which it reuses for
a transient per-minute limit, and `PERMISSION_DENIED`, which it reuses for a
mis-scoped key; the unambiguous fact lives in `error.details[].reason ==
"BILLING_DISABLED"`, deeper than the shared extractor reaches. Admitting either
would make every Gemini rate limit permanent — the inverse of the incident — so
Gemini rides the marker tier, where "billing has not been enabled" classifies
it today.

---

## 2. LLM Error Handling

### 2.1 Retry Configuration and Error Retryability

LLM errors carry retryability information via `LLMException`:

```python
from faultmaven.exceptions import LLMException

class LLMException(FaultMavenException):
    def __init__(self, message, status_code=None, retryable=None, error_code=None,
                 provider_error_code=None):
        self.status_code = status_code
        # Auto-classify permanent billing/quota exhaustion at a single
        # chokepoint: off the provider's machine-readable code where it
        # publishes one, off the body wording where it does not (every provider
        # folds the upstream body into the message). See is_billing_quota_error().
        if error_code is None and is_billing_quota_error(
            message, status_code, provider_error_code
        ):
            error_code = QUOTA_EXHAUSTED
        self.error_code = error_code
        # Retryability: billing (permanent) > explicit > status_code > default.
        if error_code == QUOTA_EXHAUSTED:
            self.retryable = False  # waiting cannot add credits
        elif retryable is not None:
            self.retryable = retryable
        elif status_code is not None:
            self.retryable = status_code >= 500 or status_code == 429
        else:
            self.retryable = False  # Fail-fast default
```

The `BaseExternalClient.call_external()` method checks `retryable` before retrying:

- `retryable=True` (5xx, 429, explicit): retry with exponential backoff
- `retryable=False` (other 4xx, billing, default): fail immediately, no retries

**Which failure a fallback chain raises** (#2832). The provider registry raises a provider's error directly (preserving retryability and `error_code`) rather than wrapping it in a generic exception. When no provider in a chain returned a response, the chain raises the highest-ranked failure, the later one on a tie. The ranks, highest first:

1. a failure that carries a caller remedy: the categories the engine acts on, context overflow and output truncation; never counted by the breaker, retryable or not (#2858);
2. service-scoped: quota, rejected credentials (the breaker then latches their `error_code`);
3. a 5xx, a timeout, or an unclassified failure (one with no status, such as "returned no choices"); the breaker counts the retryable ones;
4. a throttle the provider's waits did not outlast;
5. any other request-scoped rejection: a 4xx status;
6. `CallShapeUnsupported`.

A low-confidence response still beats every failure, and `RawModelContentRefused` still aborts the chain. **A provider's health** records every failure except a throttle, a call-shape refusal and a 4xx rejection that carries a status code; a malfunction raised with no status (such as "returned no choices") is recorded. Both rules read the failure itself: the first `LLMException` on the `__cause__` chain, past any wrapper that is not one, so a no-status malfunction raised from an earlier 400 is recorded and a wrapped quota ranks as quota. Two consequences follow: [quota, request-scoped 400] raises quota, so three such calls open the breaker with a 402 latch; and a provider that rejects every request with a status-carrying 4xx (a deprecated model's 404) is never recorded on health, so it can stay ahead in routing. The rule is `chain_failure_rank` and `records_on_provider_health` (`faultmaven/infrastructure/llm/providers/registry.py`), pinned by `tests/unit/infrastructure/llm/providers/test_chain_failure_order_2833.py`.

**Circuit breaker carries the classification.** When repeated failures open the breaker, `CircuitBreakerError` carries the `error_code` of the failure that tripped it (latched across the failing streak so a trailing transient error does not erase a permanent billing signal). This keeps a billing condition distinguishable as `QUOTA_EXHAUSTED` even on turns where the request never reaches the provider — without it, an open breaker would mask billing as a generic 500.

### 2.2 Error Handler Implementation

```python
class LLMErrorHandler:
    """Handles LLM API errors with automatic recovery."""

    def __init__(self, config: RetryConfig = None):
        self.config = config or RetryConfig()

    async def handle_error(
        self,
        error: Exception,
        case: Case,
        retry_count: int = 0
    ) -> ErrorResult:
        """
        Handle LLM API errors with appropriate recovery.

        Args:
            error: The exception that occurred
            case: Current investigation case
            retry_count: Number of retries attempted

        Returns:
            ErrorResult with recovery action and message
        """

        # Billing/quota exhaustion is checked first — it is permanent and must
        # not be mistaken for a transient 429/5xx. is_billing_error() inspects
        # the typed error_code (walking __cause__ for wrapped errors) and falls
        # back to body markers.
        if self.is_billing_error(error):
            return self._handle_billing(error)

        elif isinstance(error, RateLimitError):
            return await self._handle_rate_limit(error, retry_count)

        elif isinstance(error, TimeoutError):
            return await self._handle_timeout(
                error, case, retry_count, deadline_retries_spent
            )

        elif isinstance(error, AuthenticationError):
            return self._handle_auth_error(error)

        elif isinstance(error, TokenLimitError):
            return self._handle_token_limit(error, case)

        else:
            return await self._handle_unknown(error, retry_count)

    async def _handle_rate_limit(
        self,
        error: RateLimitError,
        retry_count: int
    ) -> ErrorResult:
        """Handle rate limiting with exponential backoff."""

        if retry_count >= self.config.max_retries:
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="LLM service temporarily unavailable. Please try again in a few minutes.",
                error_code="RATE_LIMIT_EXCEEDED"
            )

        delay = min(
            self.config.base_delay_seconds * (self.config.exponential_base ** retry_count),
            self.config.max_delay_seconds
        )

        await asyncio.sleep(delay)

        return ErrorResult(
            action=ErrorAction.RETRY,
            message=f"Rate limited. Retrying in {delay:.1f}s...",
            retry_count=retry_count + 1
        )

    async def _handle_timeout(
        self,
        error: TimeoutError,
        case: Case,
        retry_count: int,
        deadline_retries_spent: int,
    ) -> ErrorResult:
        """Handle a deadline-shaped failure: its own count and cap (§2.3)."""

        if (
            retry_count >= self.config.max_retries
            or deadline_retries_spent >= self.config.max_deadline_retries
        ):
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="LLM service temporarily unavailable. Please try again in a few minutes.",
                error_code="RETRY_EXHAUSTED"
            )

        return ErrorResult(
            action=ErrorAction.RETRY,
            message="Transient error. Retrying (1/1)...",
            retry_count=retry_count + 1,
            deadline_retry=True,  # with_retry counts the grant from this
        )

    def _handle_billing(self, error: Exception) -> ErrorResult:
        """Handle billing/quota exhaustion (permanent, operator-actionable)."""

        logger.error(f"LLM provider billing/quota exhausted: {error}")

        return ErrorResult(
            action=ErrorAction.FAIL,
            message=(
                "FaultMaven's AI provider is out of quota or credits. An "
                "administrator needs to add credits or update the provider's "
                "billing plan before the investigation can continue."
            ),
            error_code="QUOTA_EXHAUSTED"  # → HTTP 402 at the API boundary
        )

    def _handle_auth_error(self, error: AuthenticationError) -> ErrorResult:
        """Handle authentication errors (non-retryable)."""

        logger.error(f"LLM authentication error: {error}")

        return ErrorResult(
            action=ErrorAction.FAIL,
            message="System configuration error. Please contact support.",
            error_code="AUTH_FAILED"
        )

    def _handle_token_limit(self, error: TokenLimitError, case: Case) -> ErrorResult:
        """Handle a context-window overflow.

        FAIL. The result carries TOKEN_LIMIT, which routes the turn to the
        engine's minimal-prompt degrade (§2.x). Nothing here shrinks the prompt.
        """

        return ErrorResult(
            action=ErrorAction.FAIL,
            message="Context too large for the model's window.",
            error_code="TOKEN_LIMIT"
        )


class ErrorAction(str, Enum):
    """Actions to take after error handling.

    Only RETRY is branched on; every other outcome is FAIL, and what the
    failure was travels on ErrorResult.error_code.
    """
    RETRY = "retry"
    FAIL = "fail"


@dataclass
class ErrorResult:
    """Result of error handling."""
    action: ErrorAction
    message: str
    error_code: str = None
    retry_count: int = 0
```

### 2.3 Two ladders: deadline-shaped and status-shaped failures (#1294)

A failure that spent its deadline gets fewer attempts than one that did not.
`is_deadline_shaped` (`core/investigation/llm_error_handler.py`) names the class
by what the failure WAS, never by which layer timed out: a `TimeoutError`
anywhere on the `__cause__` chain (the router's `ExternalCallTimeout`, the
ladder's backstop `wait_for`), or a 504 or 524 status on any exception that
carries one, typed or not (every adapter turns its own client timeout into a
504; Cloudflare's 524 is an origin timeout OpenRouter passes through). Such an attempt cost a full `T` and
learned nothing. A prompt 502/503/500 and a 429 are cheap to have tried and
weaker evidence the provider is down.

| Class | Retries (`RetryConfig`) | Worst case, one ladder |
|---|---|---|
| Deadline-shaped (hang, 504, 524) | `max_deadline_retries = 1` | `2T + 2s`, the pure deadline-shaped cost: two paid attempts, one backoff, under the breaker |
| Status-shaped (5xx, 429, transport fault) | `max_retries = 3` | `3T + 14s`: three paid attempts (the breaker refuses the fourth), three backoffs. This bounds every ladder the breaker cuts, a mix of counted failures included (a timeout, then slow 503s). A ladder with a throttle 429 (§1.1, #2793) or a caller remedy (§2.1, #2858) in it is not cut by the breaker at three and can pay the fourth attempt; `with_retry`'s turn-budget refusal stops that attempt when it would not fit, so the turn is never overrun |

`T` is what one routed attempt costs a hung provider: each attempt of the
router's walk runs on its own provider's `T` (its
`LLM_PROVIDER_TIMEOUT_OVERRIDES` entry, else `LLM_REQUEST_TIMEOUT`, #2983), so
under `STRICT_PROVIDER_MODE=true` it is the chat provider's and otherwise the
sum over the fallback chain, the worst case of every provider hanging. At the
defaults a non-strict two-provider chain's hang ladder is `2·60 + 2 = 122 s`,
which does not fit a 120 s turn: both providers hung, the turn fails at about
60 s; a primary that fails fast keeps the retry.
The class is by kind, not by elapsed time: the handler has no `T` to compare an
attempt against, so a non-504 5xx that arrives late keeps the full ladder. The
floor is one retry, never zero (#1287). When the deadline cap stops a ladder the
result is the same `FAIL` / `RETRY_EXHAUSTED` a spent full ladder reports, so
the HTTP mapping does not move. A budget refusal of a hung provider's one retry
still reports `TURN_BUDGET_EXHAUSTED`: a paid attempt was lost.

**A turn with tools pays the tool loop's send first, and the fallback ladders
count it (#2319).** The tool loop's send fails outside any ladder (the loop
raises `ToolCallingUnsupportedError` chained from the provider's failure); it
hands the deadlines that send spent, per provider configuration (label and
model), to both fallback ladders. A failed attempt counts toward the deadline
cap the least of them over the providers that spent a deadline in that attempt;
a provider that failed it fast with a status error is not one. So a hung
provider pays `T` in the tool loop and one ladder attempt, never its retry
again; a different provider configuration (another vendor, or the same vendor on
another model) keeps its own retry. The rule — what records, what spends a deadline,
how an attempt counts it — is stated once in `.claude/rules/llm-providers.md`
§"The retry ladder is budgeted against the turn deadline". The retry a grant
makes is recorded on the `ErrorResult` (`deadline_retry`), and `with_retry`
counts from it.

Measured on a virtual clock (`asyncio` timers at nominal cost) against a
provider that never answers, through the real `_generate_structured_output_inner`
and the router's breaker, before → after (#1294 for the ladder-only row, #2319
for the with-tools row):

| Turn | T = 30 s, A = 120 s | T = 30 s, A = 240 s | T = 120 s, A = 240 s |
|---|---|---|---|
| Ladder only | 96 → 62 s | 104 → 62 s | 120 → 120 s (`TURN_BUDGET_EXHAUSTED`) |
| With tools | 92 → 60 s | 92 → 60 s | 235.5 → 235.5 s (`TURN_BUDGET_EXHAUSTED` → `RETRY_EXHAUSTED`) |

**A gathering step leaves the answer its time (#3625).** Where the tool loop
only gathers (`orchestration-capabilities.md` §5.5, "Gather, then answer"),
`hold_back_turn_budget(ANSWER_SECONDS)` moves the deadline that every
send in the loop reads 50 s earlier, or by half of what is left when that is
less; a send to a dedicated DA provider, which no router clamps, is bounded by
it too. A gathering send that fails or runs out of time ends the step, and the
answer is asked from what was gathered. The answer runs on the ladder above,
which counts the deadlines the gathering send spent. Its `T` is `ANSWER_SECONDS`
where the provider's is shorter (`allow_call_time`), in the routed attempt and in
the client: this call reasons, and about a quarter of the measured ones ran past
the 30 s default. A provider's own `LLM_PROVIDER_TIMEOUT_OVERRIDES` entry is kept
as it is. On a fallback chain each provider asked for the answer may take that
long, so a first provider that hangs leaves the next one up to 20 s less than
before: slow answers are common and hangs are rare, so the slow answer wins. At the defaults a hung provider's answer costs `2·50 + 2 = 102 s`, so
its retry fits the 120 s turn only when gathering took about 13 s or less.
`GET /admin/config/status` prices its ladders at the provider's own `T`, not at
this call's. When the ladder gives up,
the turn answers 503 with an `x-error-code` and `Retry-After`, never a reply and
never the provider's own 429. Nothing of the turn is committed, so the same
message can be sent again, under the same `Idempotency-Key` or a new one.

**Breaker consequence.** The router's breaker opens on the third consecutive
failure. At the shipped timeouts (T = 30 s, A = 120 s), a hung provider (every
attempt a timeout) reaches two breaker failures of three on a ladder-only turn,
so that turn ends `RETRY_EXHAUSTED`, where it ended `PROVIDER_CIRCUIT_OPEN`
whenever the full ladder fit; both answer 503 with `Retry-After: 30`, with
different messages. The next turn pays one `T`, opens the breaker, and its
retry is refused at once; the turn after is refused without an attempt. Over
three turns: 62 + 32 + 0 s where it was 96 + 0 + 0 s. A turn with tools reaches
two failures in its first turn (the tool loop's send, then the ladder's one
attempt), and the next turn's tool send opens it: 60 + 30 + 0 s where it was
92 + 0 + 0 s, a gain in per-turn latency, not in total cost. Where the turn affords fewer attempts
(T = 120 s, A = 240 s), each turn pays fewer and the breaker opens a turn or two
later. A provider that fails fast (a refused connection) is status-shaped, and
opens it inside its first ladder. The breaker threshold is #1513's question.

`GET /admin/config/status`'s `llm_retry_ladder_fits_turn_budget` models both
ladders from the same `RetryConfig` the running ladder reads
(`config/retry_budget.model_retry_ladders`) and is true only when both fit.

### 2.x Context-overflow degrade (NO-COLLAPSE)

A context-window overflow is **recoverable**: the input is too large for the
window, but the same turn recompiled with a minimal prompt fits. FaultMaven must
degrade and answer, never fail the turn on a recoverable overflow (the
NO-COLLAPSE guarantee). The recovery is two layers that compose:

1. **Classification** — `LLMErrorHandler.handle_error` detects the overflow
   (`is_token_limit_error`) and returns `ErrorAction.FAIL` with the
   shared `TOKEN_LIMIT` error_code (the code, not the action, is what the engine
   keys on). `with_retry` does not itself shrink the prompt
   (it only holds the operation closure), so it treats the action as non-retryable
   and returns the result; `_generate_structured_output_inner` then raises a
   `MilestoneEngineError(error_code=TOKEN_LIMIT)`, **folding the provider's wording
   into the message text** so it survives for diagnostics.

   It deliberately does **not** chain the provider exception via `raise ... from`:
   a context overflow is an HTTP 400 at the provider, and
   `llm_service_error_http_exception` reads a provider `status_code` off the
   `__cause__` chain *before* the engine `error_code` — so chaining would silently
   re-route the documented `TOKEN_LIMIT → 503` to `4xx → 502`. The engine
   `error_code` is the authoritative signal for this failure.

2. **Degrade** — the outer `_generate_structured_output` catches that error,
   recognizes it as a context-length failure via `_is_context_length_error`, and
   retries **once** with the minimal `FALLBACK_*` prompt and tools dropped
   (`get_fallback_prompt_for_case`). The turn completes degraded instead of
   failing.

The load-bearing seam is that `_is_context_length_error` keys on the deterministic
engine signal (the shared `TOKEN_LIMIT` error_code, walking the `__cause__` chain),
not on provider phrasing in the message — because the retry loop has already
consumed the provider's wording by the time the error reaches layer 2. Keying on
the message alone left the degrade path unreachable, so a recoverable overflow
hard-failed instead of degrading (#662). If even the minimal prompt overflows,
the `TOKEN_LIMIT` error propagates and the API boundary maps it to a retryable
503 — a genuinely over-limit turn, the only case that is not silently degraded.

Its second reader — the direct-propagation path, where a raw provider exception
reaches layer 2 without passing through the retry loop — is the typed
`LLMErrorCategory` (#509, below). That used to be the same tuple of provider
phrases the error handler matched, imported from it so the two could not drift.

`TOKEN_LIMIT` is defined once in `faultmaven/exceptions.py` beside
`QUOTA_EXHAUSTED`, because three modules participate in it (error handler sets it,
engine reads it, API boundary maps it) and a typo in any one would silently
disable the degrade path rather than fail loudly.

**Output truncation shares this path.** A response cut off at the generation cap
likewise yields `TOKEN_LIMIT` once its retries stop, whether the `max_tokens`
ladder, the attempt ceiling or the turn budget stopped them (#1821) — it travels
as the engine's typed `OutputTruncationError` and is dispatched on type, never
mistaken for an input overflow. Those turns therefore also get the minimal-prompt
retry. That is a smaller *input* rather than a larger output cap, so it is not a
targeted fix — the inner loop's `max_tokens` escalation is — but it frees budget
and is strictly better than the hard failure it replaced. When the
tool loop cannot parse the answer in the schema tool's arguments, cut or malformed,
it hands the turn to the no-tools path, which asks again with what the tools found
(#3609), under the turn-budget check of #3238 below. A refused one is not handed
over. On a schema with a field to omit it is re-issued once without it, which can
still answer (#1770); on any other schema, or when the re-issue does not fit the
turn or brings no answer, the turn ends in `PROVIDER_REFUSED`.

### 2.y Typed error categories (#509)

**Which failure a provider reported is decided once, at the provider boundary.**
`LLMException` carries an `LLMErrorCategory` — `CONTEXT_OVERFLOW`,
`OUTPUT_TRUNCATION`, `REQUEST_REJECTED`, `TRANSIENT`, `UNKNOWN` — derived in
`faultmaven/exceptions.py:classify_llm_error` from the `status_code` and the
machine-readable code the provider publishes in its error body
(`providers/base.py:extract_provider_error_code`). Everything downstream —
`is_token_limit_error`, `is_output_truncation_error`,
`classify_token_limit_reason`, `_is_context_length_error` — asks the exception
WHAT it is. None of them reads a message.

Four tiers, in strict precedence order:

| Tier | Signal | Example |
|---|---|---|
| 1 | The provider's machine-readable error code | OpenAI `context_length_exceeded`, `unsupported_parameter`; Anthropic `overloaded_error`; Gemini `RESOURCE_EXHAUSTED` |
| 2 | That provider's wording, read against its own body | Anthropic "prompt is too long: 250000 > 200000"; Gemini "…exceeds the maximum number of tokens allowed" |
| 3 | The HTTP status | 5xx / 429 → `TRANSIENT`; any other 4xx → `REQUEST_REJECTED` |
| 4 | — | `UNKNOWN` |

Tier 2 exists because tier 1 does not cover everyone: OpenAI-compatible
providers publish a code narrow enough to mean something, while Anthropic and
Gemini publish nothing narrower than the undifferentiated 400 family
(`invalid_request_error`, `INVALID_ARGUMENT`), which covers an overflow and a
bad parameter alike. Mapping those would assert a distinction the provider did
not make, so they fall through. What changed in #509 is not that prose
disappeared but **where it is read**: once, against the provider's own
response, instead of against every exception that reached the engine.

Tier 2 outranks tier 3 deliberately — a gateway can answer 5xx with an overflow
body, and reading that as merely transient would spend every retry re-sending
the same oversized prompt and then fail the turn instead of degrading.

A provider that observes a failure itself, with no HTTP error to read, declares
its category instead: Gemini on `finishReason=MAX_TOKENS` passes
`category=OUTPUT_TRUNCATION`, and the engine's own `OutputTruncationError`
declares the same. An explicit category always wins over the derivation.

**The category rides alongside `error_code`, never instead of it.**
`TOKEN_LIMIT` remains the signal the #662 degrade selects on, and
`ErrorResult.category` / `MilestoneEngineError.category` relay the typed fact
past the deliberately unchained re-raise so the degrade metric keeps its reason
label.

**Retryability follows the same rule.** `RetryConfig.retryable_patterns` — a
list of sentences (`"rate limit"`, `"500"`, `"bad gateway"`, `"timeout"`) — is
gone. Its tier is reached only by an untyped third-party exception, and reads
that exception's structure instead: a status it carries
(`aiohttp.ClientResponseError.status`, `httpx.HTTPStatusError.response.status_code`)
or its class name (`httpx.ReadTimeout`, `redis.exceptions.ConnectionError`).
A class name is API surface a library cannot change without a breaking release;
a message is not. That is also what closes #1287's shape for good: "timed out"
and "timeout" are the same class, so the spelling cannot diverge from the list
again.

**How truncation is detected (#1094).** There are three triggers, and only the
third is direct:

| Trigger | Fires when | Blind to |
|---|---|---|
| `is_output_truncation_error` — the provider's declared `OUTPUT_TRUNCATION` category | The provider *raises* on the cut. Only Gemini does, and only on structured requests | Every other provider, which returns HTTP 200 with a cut body |
| `is_truncated_json_error` — parse position | The body fails to parse *at its end* | Prose (a cut sentence is valid text), and a cut that lands on syntactically complete JSON |
| `LLMResponse.stop_reason` — the provider says so | Any provider reports `MAX_TOKENS` | Only providers that supply no signal at all (`UNKNOWN`) |

The first two are side effects; the third is the fact. All nine providers now
populate `stop_reason`.

The engine consults it **after** attempting the parse, not before. A cut only
matters if it cost us the answer, and on prompt-only / BEST_EFFORT modes the
answer is not the whole body — those models routinely emit a complete ```json
block and then keep talking, so a cap landing in the trailing prose leaves
valid JSON. Gating before the parse would discard that response, spend a second
full-size generation, and on a second trailing-off hand the turn to the
minimal-prompt degrade, losing the prompt context as well. So the ladder
engages only once something has actually failed — at which point the stop
reason rescues the two shapes the positional test declines: a body both cut and
malformed mid-document, and a `ValidationError` from a body that parsed but
lost a required field to the cut.

`UNKNOWN` is a distinct state and never triggers the ladder: a provider that
reports nothing is not evidence of a cut.

**A response the provider reported as cut is never cached.** The response cache
keys on `(case, prompt, model)` and deliberately not on `max_tokens`, so a
stored truncated body is exactly what a retry at a bigger cap would be served
instead of reaching the provider — turning "retry with more room" into "return
the same cut body", silently and indistinguishably from a genuine second
truncation. Declining the write closes that for every caller without a flag to
remember. It does not replace the engine ladder's `bypass_cache`: the two cover
disjoint halves, since a cut body from a provider that reports nothing is
invisible to the store rule and IS cached, and there the parse-time test plus
`bypass_cache` are what keep the retry off it. The truncation helper never
retries on `UNKNOWN`, so it cannot reach that half.

Outside the engine, consumers use
`infrastructure/llm/truncation.generate_with_truncation_retry` — call, and if
the provider says it ran out, double the cap once and retry. What to do when
the retry is *also* cut is per consumer, and the split is deliberate: read
paths (KB/evidence QA synthesis, tier-2 deep analysis) return the partial with
an explicit truncation notice **prefixed** — head-first because the relays
downstream trim to a character cap by keeping the head, so a tail notice is
dropped exactly when the answer is longest (the same reason engine system
feedback is prepended) — because refusing would destroy real
value; write paths (runbook conversion) refuse, because a half-procedure
persisted to the knowledge base and later retrieved as authoritative is worse
than no runbook. Case titles fall back to the placeholder without retrying —
the budget is a handful of tokens, so a cut means the model ignored the length
instruction, not that it needed more room.

**Inside a turn the helper's retry must fit the turn budget** (#3238). It asks
for more output than the attempt just cut, so that attempt's measured duration
estimates the least it costs. When `spendable_turn_budget()` is below it, the
retry is not sent, and the call ends as it would at the ceiling: the partial is
returned (a KB/evidence answer then carries the truncation notice) or a floor
error is re-raised. The estimate runs high when the first attempt also waited
out a 429, failed over, or paid a prefill the retry would read from the prompt
cache; then a retry that would have fit is not sent. The tool loop instead asks
for `TruncationRetryUnaffordable`, which fails the iteration: the
`ToolCallingUnsupportedError` carries the cost as `unaffordable_seconds`. When
the answer in the schema tool's arguments does not parse, cut or malformed, the
error carries the duration of that iteration's first send the same way (#3609);
one that arrives as text and does not parse carries none. When
the loop sent through the router (no `DA_PROVIDER`), the no-tools fallback asks
the same receiver at the same cap and thinking control, so its `with_retry`
takes the cost as `first_attempt_seconds`. It does not start that attempt
unless the cost fits, and answers `TURN_BUDGET_EXHAUSTED` at once, naming the
failed call as the cause. That is a judgment, not a certainty: the fallback is a
redraw without tools (carrying what the tool loop's finding tools returned, #3253), which might
have finished where the failed call did not,
so a turn that could have answered by ~116 s now fails at ~61 s. Failing
fast was the owner's choice on #3238; in the reported turn the attempt the
registry clamped to what was left timed out. Unlike #2802's starved re-issue,
which asks for less reasoning and so is cheaper by construction, the fallback
keeps the cap and the thinking control, so the gate takes the whole measured
cost rather than a fraction of it. An answer that does not fit the cap fails
either way; its remedy is the cap and thinking sizing (#3243), not this gate. A dedicated
DA provider's cost says nothing about the router's model, so there the fallback
starts as before. Before this, a 60 s cut on
claude-sonnet-5-5 started a doubled send with 55 s left, the registry clamped
it to a timeout, and the turn answered the same 503 at ~116 s instead of ~61 s.
Outside a turn the budget reads `None` and nothing changes. This narrows the
amplifier; it does not remove it. A first attempt that is slow but not cut
still spends its share of the turn, and the estimate cannot tell a slow
receiver from a long answer.

### 2.x.1 Surfacing a degraded turn

A silent degrade is its own (softer) risk to guarantee 1: the user cannot tell a
context-starved answer from a normal one. Two things make it visible.

**To the operator** — `prompt_context_recovery_total`, labeled `reason`
(`input_overflow` | `output_truncation` | `unclassified`), alongside the
`prompt_context_error_recovered` log line which carries the case id. Read the
metric as a *rate*: an occasional degrade is the guarantee working; a sustained
rate means turns are routinely over the window, which points at prompt sizing
rather than at this recovery. A rising `output_truncation` share means the
`max_tokens` ceiling is too low for the schemas in play, or that a truncation's
retries are stopped first — other failures spend the attempts, or the turn budget
runs out (#1821) — not that prompts are too large.

**To the user** — the recovery appends `DEGRADED_NO_TOOLS_NOTICE` to the fallback
body, instructing the agent to say in one sentence that it could not inspect the
evidence this turn and not to present a cause as established. This is *required,
not cosmetic*: the fallback body renders addressable file stubs (see
`_fallback_stub_block`, written for a tool-capable turn) while this
retry drops the tool set — so without the notice the agent is invited to search
files it cannot reach.

The notice is appended **only** on this runtime recovery, never by the two
compile-time fallbacks (`prompt_starvation_fallback`,
`prompt_overflow_fallback`), which keep their tools and where the text would
therefore be false.

---

## 3. Response Parsing Errors

### 3.1 Graceful Parsing with Fallback

```python
class ResponseParser:
    """Parse LLM responses with fallback handling."""

    def parse_structured_response(
        self,
        llm_response: str,
        schema: Type[BaseModel]
    ) -> Tuple[Optional[BaseModel], bool]:
        """
        Parse LLM response into structured format.

        Args:
            llm_response: Raw LLM output
            schema: Expected Pydantic schema

        Returns:
            (parsed_response, used_fallback)
        """

        # Try JSON extraction first
        try:
            json_content = self._extract_json(llm_response)
            if json_content:
                parsed = schema.model_validate_json(json_content)
                return parsed, False
        except (json.JSONDecodeError, ValidationError) as e:
            logger.warning(f"JSON parsing failed: {e}")

        # Fallback: Extract minimal response
        return self._extract_minimal_response(llm_response, schema), True

    def _extract_json(self, text: str) -> Optional[str]:
        """Extract JSON from response text."""

        # Try markdown code block
        json_match = re.search(r'```(?:json)?\s*([\s\S]*?)```', text)
        if json_match:
            return json_match.group(1).strip()

        # Try raw JSON object
        brace_match = re.search(r'\{[\s\S]*\}', text)
        if brace_match:
            return brace_match.group(0)

        return None

    def _extract_minimal_response(
        self,
        text: str,
        schema: Type[BaseModel]
    ) -> BaseModel:
        """Extract minimal valid response when parsing fails."""

        # Create minimal response with just agent_response
        return schema(
            agent_response=text[:2000],  # Truncate if too long
            state_updates=None,
            _parse_fallback=True
        )
```

### 3.2 System Feedback Loop

Validation errors from multiple sources are recorded as `system_notices` on the turn record, one whole notice each (#2499: the record cuts nothing, and the next prompt renders whole notices from the head of the list until its `system_feedback_max_tokens` budget is spent, then one line saying how many it omitted). The next prompt reads it from the last record, `turn_history[-1]`, through `context_builder.assembly.system_feedback_block()`, which the main prompt and the minimal fallback both use:

| Source | Feedback Key | Content |
|--------|-------------|---------|
| Reasoning-first validator | none: the strip in `_process_response_structured` prepends it, so it is the last notice the prompt's budget would drop (#2499) | The milestones that were not recorded and why (no justification, no `evidence_trail`, no evidence) |
| Progress monitor | `breakout_action` (turn metadata; the monitor result also carries a `prompt_injection` field) | Transparency guidance + repair-pattern injection (e.g., "try different category" on anchoring) |

This ensures the LLM receives corrective instructions for the next turn even when the current turn's issues are non-fatal.

**Delivery across turns that build no prompt (#1688).** A notice is addressed to the next prompt that is built, which is not always the next turn. Some turns build no prompt:

- the pending-transition gate branches, recorded by `_finish_deterministic_turn`;
- the routes the service answers itself (greetings, file reclassification, the terminal short-circuit), recorded by `_backfill_consumed_turn`.

Both record their turn through `milestone_engine.progress.record_promptless_turn`. It copies the previous record's notices onto the new record and marks the record `system_feedback_forwarded` when it carries any. It records the turn's own notices beside them (#3343): only the status-menu close has any, the withdrawal of a revision and what its held relief answers decided, narrated before the record. The two lists merge by the channel's rule (`merge_system_notices`, the turn as the later writer: its prepended notices, then the forwarded ones, then the rest of its own, none repeated), bounded as every record is. The prompt then names the turn that wrote the notices ("SYSTEM FEEDBACK FROM TURN N (not shown to you until now)") instead of "PREVIOUS TURN", because the conversation history above it ends on the exchanges that carried it. A forwarded record that also holds its own turn's notices has no single origin: it is headed "SYSTEM FEEDBACK FROM EARLIER TURNS (not shown to you until now)". Of its own notices, the withdrawal names its turn (and, when a workaround held for the revision predates the user's relief decline, that decision's turn) and a discard line names the turn of the answer it discards. Any other names no turn of its own: a turn it does name is that of what it reports, such as an attempt or a reading, not the notice's. A record holding only its own notices reads "PREVIOUS TURN", then "TURN N" once a later turn forwards it. A turn that builds a prompt records only the feedback it produced itself, so each notice is delivered once. On a closed or resolved case nothing is forwarded, because no prompt renders feedback there. A new route that records a turn without building a prompt must go through `record_promptless_turn`, or it hides the pending notice from the next prompt.

The minimal fallback prompt renders the notice too, guarded above the user's message and capped at 100 tokens; see [prompt-token-budget-allocation.md §7](./prompt-token-budget-allocation.md#7-overflow--starvation-backstop).

The reasoning-first validator judges only milestones the model is newly claiming. A milestone the case already records is a restatement: it is not validated, not stripped, and produces no feedback. The prompt asks for a justification only for a milestone the model changes, and models routinely restate standing booleans; rejecting the restatement would tell the model an achieved milestone was rejected.

`TurnProgress.validation_repairs` is a separate channel: a persisted per-turn record of what the engine corrected, which nothing feeds back into the prompt. It carries the state validator's repairs, the apply step's rejections (`metadata["validation_repairs"]` — before fm#1502 those were appended and never reached the record), and the schema's out-of-range confidence repairs (fm#1502, §3.4). The #1142 telemetry stream's `validation_repairs` count is the state validator's alone.

Rule 2 (Evidence-Grounded) compliance is enforced solely at the prompt layer; there is no post-generation diagnostic-reasoning validator. See [agent-behavioral-rules.md § Post-Generation Validators (Historical Case Study)](./agent-behavioral-rules.md#post-generation-validators-historical-case-study) for the architectural reasoning behind the earlier removal.

### 3.3 Defensive Schema Coercion

Some LLMs (notably Fireworks/DeepSeek V3) return shapes that would otherwise fail Pydantic validation with a hard 500: required fields omitted, object fields returned as JSON-encoded strings, or `null` where an object is expected. The response schemas (`faultmaven/core/investigation/schemas.py`) carry narrow `mode="before"` validators / Optional-with-default fields so these LLM quirks degrade to safe defaults instead of crashing the turn:

| Field | Defensive treatment | Rationale |
| --- | --- | --- |
| `*StateUpdate.outcome` | `Optional[TurnOutcome]` with default `CONVERSATION` | The server recomputes outcome from actual state changes via `determine_turn_outcome()`; the LLM's value is ignored. Making it optional turns an LLM omission into a no-op instead of a 500. |
| `BaseInteractionResponse.suggested_follow_ups` | `field_validator(mode="before")` parses a JSON string into a list, returning `None` on parse failure | Suggestions are advisory UI affordances; a malformed list shouldn't fail the entire turn. |
| `state_updates` (top-level) | The leaked single-parameter form (`<parameter name="K">VALUE`, one open tag and no closer, K a field of the state-update model) is recovered on all three parse paths, with any state field that leaked to the top level lifted back in: a text field keeps VALUE as text, any other field takes it JSON-decoded. A VALUE that field cannot decode is kept as raw text, so the recovery still stands, counted `xml_recovered`, and the ladder costs K alone (§3.4 step 2, outcome `pruned`), keeping the lifted siblings (fm#1823). A lifted sibling the schema rejects costs only its own field (§3.4 step 2), exactly as it would inside a delivered object, so it cannot cost the recovered value. A string whose leading JSON value is an object holding an applied field of the state-update model (one not in `_UNAPPLIED_STATE_FIELDS`), with the response's other fields leaked after it (`{…},"evidence_trail":{…},…}`, `claude-sonnet-5-5`), is recovered too, counted `json_recovered` (#3249): a member that follows lifts into the response when it is a response field the arguments lack and that field validates it, and into the state when it is a state field the object lacks, never overwriting a key already present. A rest that does not parse lifts nothing; when it could have carried a state field (it holds `{` or an applied state field's name), the response is marked `PARTIAL` and the drop warning names its `form`. Before this, the nested-JSON decode takes a `state_updates` string only when it parses whole, so no repair recovers one around these rules (#3249). Any other non-blank string and any string in a response the provider reported cut at `max_tokens`, a blank one included, become `{}` (`string_dropped`), as does a non-empty list, which would otherwise fail the turn (`non_object_dropped`); both can still validate `clean` (fm#1753). The list is lost state, and so is a string that could have carried a state field: one holding `{` or the name of an applied state field, or any string in cut tool input (provider-built tool arguments the provider reported cut, which can be partial and still parse; a text body that parses strictly is whole). Each marks the response `WHOLE`, so the user is told (§3.4, "What the user is told"). A filler string (`none`, `N/A`) is counted `string_dropped` but carried no update and is not marked. The drop warning's `form` names the dropped string's structural form, never its content: `leaked_parameter_nested`, `leaked_parameter_other`, `json_object_trailing_unparsed`, `json_non_object`, `json_unclosed`, `fenced` or `text`. A value that could not have carried a state field — missing, `null`, a blank string in a response that was not cut, `[]`, a number or a bool — becomes `{}` as `absent_defaulted`, with nothing lost, except that in cut tool input a missing or `null` value marks `WHOLE`, since the cut can have taken it. Each is counted by `schema` and `repair` on `faultmaven_schema_state_updates_repairs_total` (`xml_recovered`, `json_recovered`, `string_dropped`, `non_object_dropped`, `absent_defaulted`). See `milestone_engine/structured_output.py` `_normalize_state_updates` | Allows Pydantic field defaults to fire when the LLM truncates output mid-object, and keeps the state `claude-opus-5` leaks as a parameter tag and `claude-sonnet-5-5` leaks as a JSON object with the response after it. A cut value looks exactly like the unclosed form, so it is never recovered. |
| `InvestigationResponse_*.check_readings` | Dropped at the first step every parse path shares (`_parse_nested_json`), whatever its value | The model's working on the turn's checks ([agent-behavioral-rules.md, Rule 2](./agent-behavioral-rules.md#rule-2-evidence-grounded)). Nothing reads it, so the value of a top-level `check_readings` key costs nothing once the arguments have parsed to an object. A response that leaked its reply into this field, or stopped before its reply and still parses, gets the #1442 placeholder (§3.4); one that does not parse takes the path of any cut or refused body. |
| The ten `[0, 1]` confidence fields | By role (fm#1502): an ADD-shaped value in `(1, 100]` is rescaled as a percentage and a `bool` coerced; an UPDATE-shaped value is dropped (the stored value stands); a link's is set aside for ingest to decide new versus re-emitted | A provider that does not enforce `ge=0, le=1` answers `90` meaning 90%. The bound stays on the wire; this decides what a value that ignored it costs. See `docs/reference/llm-model-capabilities.md` §"Value constraints". |

The rule: defensive coercion is reserved for fields where the server has an authoritative or safe-default value. Fields whose values genuinely come from the LLM (`agent_response`, `evidence_to_add` entries, milestone justifications) stay strict — they cannot be quietly defaulted without losing fidelity, so they remain required and surface as a validation error when missing.

### 3.4 Never-500 Backstop for Parse-Time Validation Errors

A single malformed sub-record emitted by the LLM (e.g. `evidence_to_add` with `source_type=text` and no `source_file_id`; `evidence_need_updates{state: FULFILLED}` with no `fulfilling_evidence_id`) makes the *whole* `InvestigationResponse_*` fail `model_validate_json` — an unhandled `ValidationError` that 500s the turn **before any milestone logic runs**, so the per-milestone surgical strip never gets a chance. The cross-field invariants themselves are correct and stay (they gate on real facts); what's added is a general parse-time recovery policy, `_validate_with_degradation` (general, not per-invariant):

Before step 1, every parse path corrects an off-enum value in a property that carries an inline `enum` to its close match (`_fix_enum_violations`). A value with none takes the enum's first member outside `state_updates`; inside it, the value is left for step 2 to prune, so the case never records a member the model did not send (#3021).

1. Validate as-is.
2. On failure, **prune exactly what the `ValidationError` loc points at** — the list entry at the deepest index of a loc carrying one, walking any shallower index on the way (general across `evidence_to_add` / `evidence_need_updates` / `hypotheses_to_add` / any list field, and a list inside a list entry such as `fulfilling_evidence_ids`; a path it cannot walk is reported as unhandled, #3020); for a loc without one, the deepest *optional* sub-object on its path, which is nulled (`root_cause_conclusion`, `milestones`, …; fm#1502), or else the state field it falls under, which is deleted so it takes its default (`outcome` with any value outside its enum, `documentation_links` sent as a string, …) — and re-validate. An invalid state field costs that field and nothing else, whether it arrived inside `state_updates` or as a leaked sibling (§3.3). Prune and re-validate repeat while a pass prunes something, at most three passes (`_PRUNE_PASSES`): a prune can fail the model that held the value, as a `FULFILLED` need whose only id was pruned then fails, and the next pass prunes the need. The pruned parts are logged (`structured_output_degraded`, `pruned_by_pass`) as one list per pass, whose indexes refer to the body that pass pruned, and counted `pruned`; the rest of the turn survives.
3. Else drop `state_updates` entirely and keep the conversational `agent_response`. This rung builds on the pruned body, so a record step 2 removed outside `state_updates` stays removed. The ladder always receives `state_updates` as an object (§3.3), and the state-update models have no required field and no model validator that can reject, so step 2 places every error inside it. No engine schema reaches this rung today, nor `response_synthesized_state_dropped` below; both stay as backstops for an error the prune step cannot place under `state_updates`.
4. Else re-raise: an error outside `state_updates` that step 2 cannot place, such as a `suggested_follow_ups` that is a number.

Between steps 3 and 4, a body whose `agent_response` is missing or not a string is validated with a blank answer (`response_synthesized`), and if that fails, with `state_updates` dropped too (`response_synthesized_state_dropped`). The engine then writes the #1442 placeholder in its place.

**What the user is told (#2811).** The response the ladder returns carries a marker of what it lost of `state_updates` (`StateDrop`, read through `response_synthesis.state_drop_of`). `WHOLE` is set at step 3, at `response_synthesized_state_dropped`, and when §3.3 coerced away a value that was lost state. `PARTIAL` is set when step 2 pruned a path under an applied state field, including a `response_synthesized` return built on that pruned body, and when a `json_recovered` object (§3.3) lost a rest that could carry state. `WHOLE` wins. A prune outside `state_updates` (a follow-up chip, an `evidence_trail` conclusion, a chat data block) or of a state field the server never applies (`_UNAPPLIED_STATE_FIELDS`: `outcome`, which `determine_turn_outcome` recomputes; `working_conclusion`, which the engine builds itself; `evidence_quality_issues`, which is only logged; and `final_summary_update`, `documentation_links` and `solution_feedback`, which nothing reads), a confidence settled inside Pydantic before step 2 (§3.3, told on `validation_repairs`), and an unknown key `extra="ignore"` discards are not marked: not every lost value is announced. On a marked turn `_compose_turn_reply` places one note, its text by kind in `response_synthesis._STATE_DROP_TEXTS`:
- after the model's text, below `---` and above any gate prose or INV-40 notice;
- after a #1442 placeholder, below `---`: the placeholder note for its kind, and the reply stays flagged `agent_response_synthesized` on both the row and the turn record;
- where engine prose replaced the placeholder (the #1442 rule clears the flag): the placeholder note, `---`, then that prose. The terminal-summary append is not reachable on an LLM turn today, so the note never lands on a turn that just closed.

The engine's outcome statement ("**Case record:** …", #2811 S2c-3a) goes last in each case, below any INV-40 notice, and under a kept placeholder below its note (`investigation-lifecycle-logic.md`, *The outcome statement*).

Terminal turns are not composed there and show no note.

**What the next prompt is told.** Every marked turn prepends one `system_notices` entry for its kind (`ResponseApplier.process_response_structured`), so it sits among the prepended notices at the head of the list. On a placeholder turn whose flag is kept, that entry is the only channel, since a flagged row is never quoted (`prompts/context_builder/history.py`); otherwise the note also arrives in the quoted reply. The turn's telemetry row carries the kind as `state_drop` (`docs/reference/case-telemetry-stream.md`).

An out-of-range confidence is usually settled before step 2, inside Pydantic (§3.3). Validators report what they did through the validation context, one sink per attempt, and the ladder counts the successful attempt's reports: `faultmaven_schema_field_repairs_total`, a `repaired` outcome for a body whose only defects were repaired, and a note on the turn's `validation_repairs`.

Wired into every validation site: the schema-tool call, the text fallback, and the non-tool single-shot path. This is distinct from the field-level defensive coercion in §3.3 (which handles known per-field LLM quirks): the backstop is the general safety net for *any* schema with cross-field validators. Provider-native constrained generation remains the upstream mitigation; the backstop is the safety net, not a per-variant patch.

---

## 4. State Validation

### 4.1 Evidence-Driven State Validator

The `StateValidator` validates investigation state consistency using the **evidence-driven** architecture with gate milestones and progress milestones.

```python
from enum import Enum
from dataclasses import dataclass
from typing import List, Optional, Tuple

from faultmaven.modules.case.contracts import (
    Case,
    CaseState,
    InvestigationProgress,
    HypothesisState,
)


class ValidationSeverity(str, Enum):
    """Severity of validation issues."""
    WARNING = "warning"      # Non-blocking, log only
    ERROR = "error"          # Blocking, requires correction
    CRITICAL = "critical"    # Severe inconsistency


@dataclass
class ValidationIssue:
    """Single validation issue."""
    code: str
    message: str
    severity: ValidationSeverity
    field: Optional[str] = None
    suggested_fix: Optional[str] = None


class StateValidator:
    """Validates investigation state consistency."""

    def validate_case(self, case: Case) -> List[ValidationIssue]:
        """Run all validations on a case."""
        issues = []
        issues.extend(self._validate_milestone_ordering(case.progress))
        issues.extend(self._validate_status_consistency(case))
        issues.extend(self._validate_hypothesis_states(case))
        issues.extend(self._validate_evidence_links(case))
        issues.extend(self._validate_likelihood_bounds(case))
        return issues

    def _validate_milestone_ordering(
        self,
        progress: InvestigationProgress
    ) -> List[ValidationIssue]:
        """
        Validate gate milestone and progress milestone dependencies.

        Gate milestones: mitigation_accepted, mitigation_verified,
            solution_accepted, solution_verified
        Progress indicators: symptom_verified, cause_state, solution_proposed

        Milestones can only go False → True, never revert.
        Some milestones have logical dependencies.
        """
        issues = []

        # solution_verified requires solution_proposed
        if progress.solution_verified and not progress.solution_proposed:
            issues.append(ValidationIssue(
                code="MILESTONE_ORDER_001",
                message="solution_verified=True but solution_proposed=False",
                severity=ValidationSeverity.ERROR,
                field="progress.solution_verified",
                suggested_fix="Set solution_proposed=True or reset solution_verified=False"
            ))

        # solution_accepted requires solution_proposed
        if progress.solution_accepted and not progress.solution_proposed:
            issues.append(ValidationIssue(
                code="MILESTONE_ORDER_002",
                message="solution_accepted=True but solution_proposed=False",
                severity=ValidationSeverity.ERROR,
                field="progress.solution_accepted",
                suggested_fix="Set solution_proposed=True"
            ))

        # solution_verified requires solution_accepted (stage-gate dependency)
        if progress.solution_verified and not progress.solution_accepted:
            issues.append(ValidationIssue(
                code="MILESTONE_ORDER_003",
                message="solution_verified=True but solution_accepted=False",
                severity=ValidationSeverity.ERROR,
                field="progress.solution_verified",
                suggested_fix="Set solution_accepted=True or reset solution_verified=False"
            ))

        # mitigation_verified requires mitigation_accepted (stage-gate dependency).
        # Post-redesign the mitigation gates live on the single mitigation record.
        _mit = progress.mitigation
        if _mit is not None and _mit.verified and not _mit.accepted:
            issues.append(ValidationIssue(
                code="MILESTONE_ORDER_004",
                message="mitigation_verified=True but mitigation_accepted=False",
                severity=ValidationSeverity.ERROR,
                field="progress.mitigation",
                suggested_fix="Set mitigation_accepted=True or reset mitigation_verified=False"
            ))

        # cause_state == IDENTIFIED should have a likelihood (progress consistency).
        # The LLM's grounded cause signal materializes into cause_state; the
        # boolean root_cause_identified field was removed (replaced by the enum).
        if progress.cause_state == CauseState.IDENTIFIED:
            likelihood = getattr(progress, "root_cause_likelihood", None)
            if likelihood is None or likelihood == 0.0:
                issues.append(ValidationIssue(
                    code="MILESTONE_INCOMPLETE_001",
                    message="cause_state=IDENTIFIED but root_cause_likelihood is not set",
                    severity=ValidationSeverity.WARNING,
                    field="progress.root_cause_likelihood",
                    suggested_fix="Set root_cause_likelihood to confidence value"
                ))

        return issues

    def _validate_status_consistency(self, case: Case) -> List[ValidationIssue]:
        """Ensure status matches progress state."""
        issues = []

        # RESOLVED requires solution_verified
        if case.state == CaseState.RESOLVED and not case.progress.solution_verified:
            issues.append(ValidationIssue(
                code="STATUS_MISMATCH_001",
                message="Status is RESOLVED but solution_verified=False",
                severity=ValidationSeverity.ERROR,
                field="status",
                suggested_fix="Set solution_verified=True or change status to INVESTIGATING"
            ))

        # INVESTIGATING should have problem_statement
        if case.state == CaseState.INVESTIGATING:
            has_statement = (
                case.problem_verification and
                case.problem_verification.symptom_statement
            )
            if not has_statement:
                issues.append(ValidationIssue(
                    code="STATUS_MISMATCH_002",
                    message="Status is INVESTIGATING but symptom_statement is empty",
                    severity=ValidationSeverity.WARNING,
                    field="problem_verification.symptom_statement"
                ))

        return issues

    def _validate_hypothesis_states(self, case: Case) -> List[ValidationIssue]:
        """Validate hypothesis lifecycle states."""
        issues = []

        for hyp_id, hypothesis in case.hypotheses.items():
            # VALIDATED is derived from the chain root node (project_hypothesis_states_from_roots
            # is the sole writer): a hypothesis reads VALIDATED iff its chain ROOT node is
            # VALIDATED. Assert that invariant via the shared is_chain_root_validated (the same
            # predicate the projection and synthesize_rcc use) — not the retired flat
            # "≥2 supporting_evidence" bar — so a node-axis-grounded hypothesis is not
            # spuriously flagged.
            if hypothesis.state == HypothesisState.VALIDATED and not is_chain_root_validated(
                hypothesis, case.causal_nodes
            ):
                issues.append(ValidationIssue(
                    code="HYPOTHESIS_STATE_001",
                    message=f"Hypothesis {hyp_id} is VALIDATED but its chain root node is not VALIDATED",
                    severity=ValidationSeverity.WARNING,
                    field=f"hypotheses.{hyp_id}",
                    suggested_fix="VALIDATED is derived from the chain root node; only project_hypothesis_states_from_roots may set it"
                ))

        return issues

    def _validate_evidence_links(self, case: Case) -> List[ValidationIssue]:
        """Validate evidence-hypothesis links are consistent."""
        issues = []
        evidence_ids = {e.evidence_id for e in case.evidence}

        for hyp_id, hypothesis in case.hypotheses.items():
            # evidence_links is a List[HypothesisEvidenceLink]; iterate
            # directly and read the FK from each link row.
            for link in hypothesis.evidence_links:
                ev_ref = link.evidence_id
                # Skip new_index references (created same turn)
                if ev_ref.startswith("new_index_"):
                    continue
                if ev_ref not in evidence_ids:
                    issues.append(ValidationIssue(
                        code="LINK_DANGLING_001",
                        message=f"Hypothesis {hyp_id} links to non-existent evidence {ev_ref}",
                        severity=ValidationSeverity.WARNING,
                        field=f"hypotheses.{hyp_id}.evidence_links"
                    ))

        return issues

    def _validate_likelihood_bounds(self, case: Case) -> List[ValidationIssue]:
        """Validate all likelihood/confidence values are in [0, 1]."""
        issues = []

        for hyp_id, hypothesis in case.hypotheses.items():
            if hypothesis.likelihood < 0.0 or hypothesis.likelihood > 1.0:
                issues.append(ValidationIssue(
                    code="BOUNDS_001",
                    message=f"Hypothesis {hyp_id} likelihood {hypothesis.likelihood} outside [0,1]",
                    severity=ValidationSeverity.ERROR,
                    field=f"hypotheses.{hyp_id}.likelihood"
                ))

        return issues

    def is_valid(self, case: Case) -> Tuple[bool, List[ValidationIssue]]:
        """Check if case state is valid (no ERROR or CRITICAL issues)."""
        issues = self.validate_case(case)
        blocking = [
            i for i in issues
            if i.severity in (ValidationSeverity.ERROR, ValidationSeverity.CRITICAL)
        ]
        return len(blocking) == 0, issues
```

---

## 5. Progress Transparency

> **Redesigned.** The `StagnationDetector` and `StagnationBreaker` have been replaced by `ProgressMonitor` (`core/investigation/progress_monitor.py`). See [Progress Transparency](./progress-transparency.md) for the full design.

### 5.1 Overview

The progress monitor tracks investigation progress per stage and surfaces milestone dependencies when progress stalls. It operates in two modes: **silent** (default) and **transparent** (activated after N investigative turns without a milestone completing).

Key design principles:

- Only detect agent-internal failures, never judge user behavior
- Influence through visibility (making the situation clear), not steering
- Stage-scoped: counter resets on milestone completion or stage change

### 5.2 Agent State Repair Patterns

The five repair patterns (HYPOTHESIS_ANCHORING, HYPOTHESIS_DEADLOCK, EXHAUSTED, FIX_FAILURE_CYCLE, ACTION_LOOP) — their stages, detection thresholds, and repair actions — are canonical in:

See **[Progress Transparency — Agent State Repair](./progress-transparency.md#agent-state-repair-exception-handling)**.

### 5.3 Integration

Called after each turn in `MilestoneEngine.process_turn()`. Prompt injection stored in `system_feedback` for next turn. `ProgressTransparencyInfo` returned in API response for frontend display.

---

## 6. Recovery Strategies

### 6.1 Recovery Manager

```python
class RecoveryManager:
    """Manages automatic recovery from error conditions."""

    def __init__(self, llm_provider: ILLMProvider):
        self.llm = llm_provider

    async def attempt_recovery(
        self,
        error: Exception,
        case: Case,
        context: Dict
    ) -> RecoveryResult:
        """
        Attempt automatic recovery from error.

        Tries strategies in order until one succeeds.
        """

        strategies = [
            ("simplify_hypotheses", self._try_simplify_hypotheses),
            ("fallback_prompt", self._try_fallback_prompt),
            ("milestone_reset", self._try_milestone_reset),
        ]

        for name, strategy in strategies:
            try:
                result = await strategy(error, case, context)
                if result.success:
                    logger.info(f"Recovery successful: {name}")
                    return result
            except Exception as e:
                logger.warning(f"Recovery strategy '{name}' failed: {e}")
                continue

        return RecoveryResult(
            success=False,
            case=case,
            message="All recovery strategies failed. Manual intervention required."
        )

    async def _try_simplify_hypotheses(
        self,
        error: Exception,
        case: Case,
        context: Dict
    ) -> RecoveryResult:
        """Retire low-likelihood hypotheses to simplify state."""

        retired_count = 0
        for hypothesis in case.hypotheses.values():
            if hypothesis.likelihood < 0.3 and hypothesis.state == HypothesisState.ACTIVE:
                hypothesis.state = HypothesisState.RETIRED
                retired_count += 1

        if retired_count > 0:
            return RecoveryResult(
                success=True,
                case=case,
                message=f"Retired {retired_count} low-likelihood hypotheses"
            )

        return RecoveryResult(success=False, case=case)

    async def _try_fallback_prompt(
        self,
        error: Exception,
        case: Case,
        context: Dict
    ) -> RecoveryResult:
        """Use simplified prompt template."""

        context["use_fallback_prompt"] = True

        return RecoveryResult(
            success=True,
            case=case,
            message="Switched to simplified prompt template",
            context_updates={"use_fallback_prompt": True}
        )

    async def _try_milestone_reset(
        self,
        error: Exception,
        case: Case,
        context: Dict
    ) -> RecoveryResult:
        """
        Reset to earlier milestone state.

        Only used as last resort - reverts recent progress.
        """

        # Find last successful milestone
        if not case.turn_history:
            return RecoveryResult(success=False, case=case)

        # Find turn with last milestone completion
        for turn in reversed(case.turn_history[:-3]):
            if turn.milestones_completed:
                # Reset turns_without_progress counter
                case.turns_without_progress = 0

                return RecoveryResult(
                    success=True,
                    case=case,
                    message=f"Reset progress counter. Last milestone: {turn.milestones_completed[-1]}"
                )

        return RecoveryResult(success=False, case=case)


@dataclass
class RecoveryResult:
    """Result of recovery attempt."""
    success: bool
    case: Case
    message: str = ""
    context_updates: Dict = None
```

---

## 7. Error Context Propagation

### 7.1 Error Context Model

```python
@dataclass
class ErrorContext:
    """Comprehensive error context for debugging and monitoring."""

    # Error identification
    error_id: str = field(default_factory=lambda: f"err_{uuid4().hex[:12]}")
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    error_type: str = ""
    error_message: str = ""
    stack_trace: str = ""

    # Investigation context
    case_id: str = ""
    current_turn: int = 0
    current_status: str = ""
    current_stage: str = ""

    # Operation context
    operation: str = ""  # "process_turn", "parse_response", "validate_state", etc.
    operation_params: Dict = field(default_factory=dict)

    # State snapshot
    milestones_completed: List[str] = field(default_factory=list)
    active_hypotheses_count: int = 0
    evidence_count: int = 0
    turns_without_progress: int = 0

    # Recovery context
    recovery_attempted: bool = False
    recovery_strategy: Optional[str] = None
    recovery_success: bool = False

    def to_dict(self) -> Dict:
        """Convert to dict for logging/monitoring."""
        return {
            "error_id": self.error_id,
            "timestamp": self.timestamp.isoformat(),
            "error_type": self.error_type,
            "error_message": self.error_message,
            "case_id": self.case_id,
            "current_turn": self.current_turn,
            "current_status": self.current_status,
            "operation": self.operation,
            "recovery_attempted": self.recovery_attempted,
            "recovery_success": self.recovery_success
        }

    def to_log_context(self) -> Dict:
        """Minimal context for structured logging."""
        return {
            "error_id": self.error_id,
            "case_id": self.case_id,
            "operation": self.operation,
            "error_type": self.error_type
        }
```

### 7.2 Error Tracking Integration

```python
class ErrorTracker:
    """Track and report errors for monitoring."""

    def __init__(self):
        self.recent_errors: List[ErrorContext] = []
        self.max_recent = 100

    def record_error(self, context: ErrorContext) -> None:
        """Record error for tracking and monitoring."""

        # Log with context
        logger.error(
            f"Investigation error: {context.error_type}",
            extra=context.to_log_context()
        )

        # Store in recent errors
        self.recent_errors.append(context)
        if len(self.recent_errors) > self.max_recent:
            self.recent_errors.pop(0)

        # Check for error patterns
        self._check_error_patterns(context)

    def _check_error_patterns(self, context: ErrorContext) -> None:
        """Detect recurring error patterns."""

        recent_same_type = [
            e for e in self.recent_errors[-10:]
            if e.error_type == context.error_type
        ]

        if len(recent_same_type) >= 5:
            logger.warning(
                f"Error pattern detected: {context.error_type} occurred 5+ times recently",
                extra={"error_type": context.error_type, "count": len(recent_same_type)}
            )
```

---

## 8. Concurrency Protection

### 8.1 Per-Case Asyncio Locks

The `process_turn()` method performs read-modify-write on case state across an LLM invocation that takes seconds. Without protection, concurrent requests for the same case can interleave and corrupt state (lost evidence, milestone regression, duplicate hypotheses).

```python
class MilestoneEngine:
    def __init__(self):
        # Per-case asyncio locks (defaultdict creates lock on first access)
        self._case_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def process_turn(self, case: Case, ...) -> dict:
        # Acquire per-case lock — concurrent turns on DIFFERENT cases proceed in parallel
        async with self._case_locks[case.case_id]:
            return await self._process_turn_impl(case, ...)
```

**Key characteristics:**

- Locks are per-case, not global — different cases process concurrently
- Uses `asyncio.Lock` (cooperative, not OS-level) — suitable for the async architecture
- Lock is acquired at the top of `process_turn()` before any state reads
- `defaultdict(asyncio.Lock)` creates locks lazily on first access
- Concurrent requests for the same case queue and execute sequentially

---

## Summary

This error handling framework provides:

1. **Categorized error handling** - Different strategies for transient, user-recoverable, system, and logic errors

2. **Automatic retry with backoff** - For transient LLM errors

3. **Graceful parsing fallback** - Extract meaningful responses even when JSON parsing fails

4. **System feedback loop** - Wire structural validation errors and breakout prompts to next-turn context

5. **Evidence-driven state validation** - Ensure gate milestone and progress milestone consistency

6. **Progress monitoring** - Identify when investigation is stalled and surface pending-milestone guidance (includes repair patterns for anchoring, deadlock, action loops, fix-failure cycles, and exhaustion). See [Progress Transparency](./progress-transparency.md).

7. **Recovery strategies** - Hypothesis simplification, fallback prompts. A context overflow is not one of them: the handler returns FAIL with `TOKEN_LIMIT`, and the engine answers that code with its minimal-prompt degrade (§2.x)

8. **Error context propagation** - Comprehensive error tracking for debugging

9. **Concurrency protection** - Per-case asyncio locks prevent state corruption from concurrent turns

**Integration Points**:

- `MilestoneEngine.process_turn()` - Per-case lock, calls StateValidator, ProgressMonitor, and stage-gate side effects
- `LLMProvider.generate()` - Uses LLMErrorHandler for retry logic
- `ResponseParser.parse()` - Handles parsing failures gracefully
- `system_feedback_block()` - Reads the pending system_feedback for the main and the fallback prompt
- `record_promptless_turn()` - Forwards it across turns that build no prompt

---

**END OF DOCUMENT**
