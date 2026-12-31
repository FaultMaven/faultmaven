"""API Exception Handlers

Purpose: FastAPI exception handlers for translating service exceptions to HTTP responses.

This module provides exception handlers for:
- NotFoundError → 404 Not Found
- AuthorizationError → 403 Forbidden
- ValidationException → 422 Unprocessable Entity
- ConflictError → 409 Conflict; a ``CaseBeingDeletedError`` also behind a
  ``ServiceException`` or a route's own 5xx ``HTTPException`` (ADR-022)
- ServiceError → 500 Internal Server Error
- ServiceException / LLMException → 402 when billing is declared by type on
  the cause chain; the precise LLM-failure status
  (``llm_service_error_http_exception``) when an LLM failure is on the chain
  (``is_llm_failure``); otherwise a static 500 ``SERVICE_ERROR`` — so a route
  that forgets the mapping does not answer a bare 500, and a non-LLM failure
  is not relabelled as the AI provider's (#552)
- RawModelContentRefused (#1998) → 500 ``SERVICE_ERROR``, on its own or on
  the cause chain of a ``ServiceException``: a refused model call is a
  FaultMaven programming error, never the AI provider's failure
- OAuthProtocolError → the RFC 6749 §5.2 body, at the status it carries
- SessionStoreException → 503 "Session store temporarily unavailable",
  ``Retry-After: 5`` (#2985)
- A database timeout or an unreachable database (``is_database_unavailable``),
  raised or on the cause chain of a ``ServiceError``, a ``ServiceException`` or
  an exception nothing maps → 503 ``DATABASE_UNAVAILABLE``: for GET/HEAD a
  retry detail with ``Retry-After``, for any other method a detail saying the
  request may have been saved and none (#2670)
- HTTPException → `{"detail": "<text>"}`, with the text coerced so a detail
  the encoder cannot render answers its own status instead of crashing the
  handler into a 500. Keyed on FastAPI's HTTPException; Starlette's own class
  (router-raised 404/405) still goes to FastAPI's default handler.
- An exception nothing maps → 500 ``{"detail": "Internal server error"}``,
  naming the request's correlation id in the body and ``X-Correlation-ID``
  (``internal_server_error_handler``, which ``main.py`` registers for status
  500, #2294)

``OAuthProtocolError`` is the one handler here that does not answer the
common ``{"error", "detail", "status_code"}`` shape: the OAuth token and
revocation endpoints answer the RFC's own object so a standards-written
client can dispatch on its ``error`` code (#1150).

It also holds the handler for FastAPI's own ``RequestValidationError``
(→ 422), which is a framework error rather than a domain one: it fires
before any module code runs, and ``main.py`` registers it separately from
``get_exception_handlers()``.

NotFoundError and ConflictError surface their structured metadata
(``resource_type``, ``resource_id``, and ``conflict_reason`` on
ConflictError) in the response body when present. Clients should
branch on those fields rather than parsing the ``detail`` string.

Specification: docs/architecture/specifications/exception-contract.md
"""

import json
import logging
from collections.abc import Mapping, Sized
from json import JSONDecodeError
from typing import Any, Callable, Dict, Iterator, Optional, Type, get_args

from fastapi import HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from pydantic_core.core_schema import ErrorType

from faultmaven.api.loggable_path import loggable_path
from faultmaven.exceptions import (
    CASE_NOT_FOUND,
    LLM_BREAKER_SERVICE,
    LLM_CONFIG_ERROR,
    PROVIDER_CIRCUIT_OPEN,
    PROVIDER_REFUSED,
    QUOTA_EXHAUSTED,
    REDACTION_LIMIT,
    REDACTION_LIMIT_DETAIL,
    TOKEN_LIMIT,
    TURN_BUDGET_EXHAUSTED,
    AuthorizationError,
    CaseBeingDeletedError,
    ConflictError,
    DatabaseTimeout,
    DatabaseUnavailable,
    ExternalCallTimeout,
    LLMException,
    NotFoundError,
    RawModelContentRefused,
    ServiceError,
    ServiceException,
    SessionStoreException,
    ValidationException,
    is_billing_error,
    is_database_unavailable,
    is_llm_breaker,
    walk_cause_chain,
)
from faultmaven.models.exceptions import (
    EMBEDDER_FAILURE_CODES,
    EmbedderUnavailable,
    IndexAdmissionRefused,
    LLMProviderError,
    OAuthProtocolError,
)
from faultmaven.modules.auth.exceptions import TeamOperationRefused
from faultmaven.modules.knowledge.exceptions import (
    INGEST_OUTCOME_UNKNOWN_DETAIL,
    KB_INGEST_OUTCOME_UNKNOWN,
    UPLOAD_OUTCOME_UNKNOWN_DETAIL,
    GateBusy,
    GateFailed,
    GateRefused,
    GateUnavailable,
    IngestOutcomeUnknown,
    ItemTitleScrubUnavailable,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.serialization import to_json_safe

logger = logging.getLogger(__name__)

# User-facing message for billing/quota exhaustion. Single source of truth so
# every endpoint that surfaces QUOTA_EXHAUSTED says the same thing.
QUOTA_EXHAUSTED_DETAIL = (
    "FaultMaven's AI provider is out of quota or credits. An administrator "
    "needs to add credits or update the provider's billing plan before this "
    "can continue."
)


def is_quota_exhausted_service_error(exc: BaseException) -> bool:
    """True if ``QUOTA_EXHAUSTED`` is declared anywhere on ``exc``'s cause chain.

    The signal a ServiceException carries when an LLM-calling service hits
    billing/quota exhaustion. Shared by every route's ``except ServiceException``
    block so billing is detected identically (→ 402) instead of each handler
    re-implementing the lookup.

    Reads the whole ``__cause__`` chain, as a ``details["error_code"]`` or as
    an ``error_code`` attribute, rather than the wrapper's own ``details``
    alone (#552). The typed code lives on the ``LLMException`` the provider
    raised; a service that wraps it with ``raise ServiceException(...) from e``
    and does not copy the code into ``details`` used to lose the billing signal
    at this predicate and answer 500. Reading the chain is what makes the copy
    unnecessary — the wrap preserves it by linking, and
    ``test_service_exception_global_handler`` pins that every in-``except``
    ``ServiceException`` wrap links.

    Deliberately narrower than ``exceptions.is_billing_error``: no English
    marker fallback, so a non-LLM message that happens to contain "billing
    details" is not read as a billing failure here.
    """
    for cursor in walk_cause_chain(exc):
        if _details_error_code(cursor) == QUOTA_EXHAUSTED:
            return True
        if getattr(cursor, "error_code", None) == QUOTA_EXHAUSTED:
            return True
    return False


def _details_error_code(exc: BaseException) -> Optional[str]:
    """``exc.details["error_code"]``, read only when ``details`` is a dict.

    The chain walks here read attributes off exceptions this codebase did not
    define, and ``details`` is not ours to assume: grpc's ``RpcError.details``
    is a METHOD — truthy, with no ``.get`` — so ``(details or {}).get(...)``
    raised ``AttributeError`` inside the global handler, the one component
    whose job is not to crash. Read typed, or not at all.
    """
    details = getattr(exc, "details", None)
    if not isinstance(details, dict):
        return None
    code = details.get("error_code")
    return code if isinstance(code, str) else None


def quota_exhausted_http_exception() -> HTTPException:
    """Build the canonical HTTP 402 response for billing/quota exhaustion.

    A permanent, operator-actionable condition — the provider is out of credits.
    Maps to **402 Payment Required** with ``x-error-code: QUOTA_EXHAUSTED`` and
    **no** ``Retry-After`` (retrying can't help until an operator adds credits).
    Use from any route's ``except`` block when ``exceptions.is_billing_error``
    (or a ServiceException carrying ``error_code == QUOTA_EXHAUSTED``) matches,
    so every LLM-calling endpoint surfaces billing identically.
    """
    return HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail=QUOTA_EXHAUSTED_DETAIL,
        headers={"x-error-code": QUOTA_EXHAUSTED},
    )


# The revocation-check refusal (#1478). One builder, because the condition is
# raised from four request paths — the mandatory and optional auth dependencies
# in ``api/middleware/auth.py``, the optional one in
# ``api/v1/auth_dependencies.py``, and the tenant binder in
# ``api/middleware/tenant_scope.py`` — and an operator reading ``x-error-code``
# must get the same answer whichever one refused.
REVOCATION_STATE_UNKNOWN = "REVOCATION_STATE_UNKNOWN"

#: Deliberately says what is unknown, and says it is not a verdict on the
#: credential. #1478's distinct code exists so that "your token was revoked" and
#: "we could not find out" stop looking identical, and the body a person
#: actually reads is half of that.
REVOCATION_STATE_UNKNOWN_DETAIL = (
    "Could not determine whether this credential is still valid: the token "
    "revocation store is unreachable. This is not a rejection of your "
    "credential. Please retry shortly."
)


def revocation_state_unknown_http_exception() -> HTTPException:
    """The canonical refusal when the revocation store cannot be read (#1478).

    **503, not 401 or 403.** A 401 says "this credential is not accepted" —
    a statement about the caller, which sends a client into a
    re-authentication loop that cannot help. A 403 says the credential is good
    but the action is not. Neither is true here: the credential was never
    judged, because the store that judges it is down. 503 says the server
    cannot serve this right now, which is what happened, and it is the status
    an operator's alerting already reads as a dependency failure.

    ``Retry-After: 5``, because the conditions this covers — a SQLite write
    lock held past ``busy_timeout``, a connection-pool spike, a Redis
    reconnect — are seconds-scale. A client that honours it recovers without
    discarding its credential.

    No ``x-correlation-id``, from this or any builder here: ``LoggingMiddleware``
    sets ``X-Correlation-ID`` to the request's own id on every response that
    passes through it (#2278).
    """
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=REVOCATION_STATE_UNKNOWN_DETAIL,
        headers={
            "x-error-code": REVOCATION_STATE_UNKNOWN,
            "Retry-After": "5",
        },
    )


# A database that could not be reached or did not answer in time (#2280,
# #2670). Shaped like the revocation
# refusal above, which answers the same cause on the authentication path: 503,
# its own code, ``Retry-After: 5``.
DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"

DATABASE_UNAVAILABLE_DETAIL = (
    "The database could not be reached or did not answer in time, so this "
    "request was not saved. Please retry shortly."
)


def database_unavailable_http_exception() -> HTTPException:
    """The refusal when the database could not be reached or did not answer,
    and nothing was saved (#2280, #2670, #3056).

    **503**, for the reason the revocation refusal is one: the server cannot
    serve this right now, which is a dependency failure, not a verdict on the
    request. Not the turn route's 504s: ``REQUEST_TIMEOUT`` says the turn used
    its whole ceiling on this input and will likely do so again, which is false
    for a database that stopped answering, and ``LLM_TIMEOUT`` names the AI
    provider.

    ``Retry-After: 5``, the revocation refusal's value: an operator's fix or a
    failover is what ends it, and a client that waits and retries recovers
    with it. Only for a request that committed nothing: a caller that cannot
    say so must not use this.
    """
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=DATABASE_UNAVAILABLE_DETAIL,
        headers={
            "x-error-code": DATABASE_UNAVAILABLE,
            "Retry-After": "5",
        },
    )


#: The request boundary's GET/HEAD detail (#2670). It claims nothing about what
#: was saved: a GET can commit before the database fails (an access-audit row,
#: its own exit COMMIT), and retrying a read is safe either way.
DATABASE_UNAVAILABLE_READ_DETAIL = (
    "The database could not be reached or did not answer in time. Please retry "
    "shortly."
)

DATABASE_UNAVAILABLE_WRITE_DETAIL = (
    "The database could not be reached. Reload before retrying: the request "
    "may have been saved."
)

#: The methods whose retry is safe, so their 503 invites one.
_READ_METHODS = frozenset({"GET", "HEAD"})


def database_unavailable_write_http_exception() -> HTTPException:
    """The refusal when the database failed a request that may write (#2670).

    The same 503 and code as :func:`database_unavailable_http_exception`, for
    a request whose route cannot say nothing committed: an earlier session of
    the same request may have. So the detail says it may have been saved, and
    there is no ``Retry-After``: neither idempotency (2xx only) nor dedup
    absorbs a resend.
    """
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=DATABASE_UNAVAILABLE_WRITE_DETAIL,
        headers={"x-error-code": DATABASE_UNAVAILABLE},
    )


def database_unavailable_http_exception_for(method: str) -> HTTPException:
    """The request boundary's answer to ``is_database_unavailable`` (#2670):
    a GET/HEAD is safe to retry, with ``Retry-After``; any other method may
    have saved, so it is not invited."""
    if method.upper() in _READ_METHODS:
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=DATABASE_UNAVAILABLE_READ_DETAIL,
            headers={"x-error-code": DATABASE_UNAVAILABLE, "Retry-After": "5"},
        )
    return database_unavailable_write_http_exception()


def _log_database_unavailable(request: Request, exc: BaseException) -> None:
    logger.error(
        "Database unavailable: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
    )


async def _database_unavailable_response(
    request: Request, exc: BaseException
) -> JSONResponse:
    _log_database_unavailable(request, exc)
    return await http_exception_handler(
        request, database_unavailable_http_exception_for(request.method)
    )


async def database_unavailable_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """Answer a ``DatabaseTimeout`` or ``DatabaseUnavailable`` no route caught
    (#2670). One with ``CommitOutcomeUnknown`` on its chain may have
    committed: it is re-raised, to be answered as an exception nothing maps."""
    if not is_database_unavailable(exc):
        raise exc
    return await _database_unavailable_response(request, exc)


def _first_engine_error_code(exc: BaseException) -> Optional[str]:
    """The semantic ``error_code`` the engine attached, if any.

    The investigation turn runs LLM calls through ``LLMErrorHandler.with_retry``,
    which converts the provider exception into an ``ErrorResult`` and re-raises a
    ``MilestoneEngineError(error_code=...)`` — a plain exception with no provider
    ``status_code`` and (for the retry-exhaustion path) no ``__cause__`` link to
    the original. Its ``error_code`` (e.g. ``RETRY_EXHAUSTED``, ``UNKNOWN_ERROR``)
    is the DESIGNED cross-layer signal (see ``MilestoneEngineError``'s docstring).
    The turn service threads it onto the wrapper's ``details["error_code"]``;
    prefer that, then fall back to any ``error_code`` on the ``__cause__`` chain.
    """
    threaded = _details_error_code(exc)
    if threaded:
        return threaded
    for c in walk_cause_chain(exc):
        # A string only: a foreign exception's ``error_code`` may be a method
        # or an int, and neither is an engine code.
        code = getattr(c, "error_code", None)
        if isinstance(code, str) and code:
            return code
    return None


def is_redaction_limit(exc: BaseException) -> bool:
    """Redaction withheld a text it could not read in time
    (``RedactionLimitReached``), so nothing was sent."""
    return _first_engine_error_code(exc) == REDACTION_LIMIT


# Semantic engine error codes (``LLMErrorHandler`` → ``MilestoneEngineError``)
# that describe a transient LLM-call failure worth retrying: retries were
# exhausted, the turn's budget for them ran out, the circuit breaker is open,
# the context/output hit a token limit, or the failure could not be classified
# but still originated from an LLM call (not arbitrary server logic).
#
# ``TURN_BUDGET_EXHAUSTED`` belongs here and its ABSENCE would be silent: an
# engine code this set does not recognise falls through to a bare 500
# SERVICE_ERROR, which is a worse answer than the 504 the deadline-aware ladder
# exists to replace.
_RETRYABLE_ENGINE_CODES = frozenset(
    {
        "RETRY_EXHAUSTED",
        TURN_BUDGET_EXHAUSTED,
        PROVIDER_CIRCUIT_OPEN,
        TOKEN_LIMIT,
        # A refusal that stood (#1770) keeps the 503 a refusal always got;
        # whether it should be a 502 is an open owner question.
        PROVIDER_REFUSED,
        "UNKNOWN_ERROR",
    }
)
# Semantic engine codes describing a permanent provider/config rejection — the
# model is misnamed or the credentials are bad; retrying cannot help.
_TERMINAL_ENGINE_CODES = frozenset({"MODEL_NOT_FOUND", "AUTH_FAILED", LLM_CONFIG_ERROR})


#: The body of the unclassifiable ``SERVICE_ERROR`` 500. Static on purpose —
#: see arm 5 of ``llm_service_error_http_exception``.
SERVICE_ERROR_DETAIL = "Unable to process this request. Please try again."


def _llm_http(
    status_code: int,
    error_code: str,
    detail: str,
    retry_after: Optional[str],
) -> HTTPException:
    headers = {"x-error-code": error_code}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


def _model_content_refused(exc: BaseException) -> bool:
    """A model-content refusal (#1998) on the ``__cause__`` chain."""
    return any(isinstance(c, RawModelContentRefused) for c in walk_cause_chain(exc))


def model_content_refused_http_exception() -> HTTPException:
    """The boundary outcome of a model-content refusal (#1998).

    A send site handed the model boundary content the redaction module did not
    mint, and nothing was sent. That is a FaultMaven programming error, so it is
    a 500 ``SERVICE_ERROR`` with the static detail — never an AI-provider
    status (``RawModelContentRefused`` declares ``retryable=False``, which the
    turn mapping would otherwise read as ``LLM_PROVIDER_ERROR``) — and no
    ``Retry-After``: the same request is refused again.
    """
    return _llm_http(500, "SERVICE_ERROR", SERVICE_ERROR_DETAIL, None)


def llm_service_error_http_exception(exc: BaseException) -> HTTPException:
    """Map an LLM-calling ``ServiceException`` to a precise HTTP response.

    Classifies off the TYPED metadata already attached to the failure — the
    provider's ``LLMException.status_code`` / ``retryable`` on the ``__cause__``
    chain, and the engine's semantic ``error_code`` (from
    ``MilestoneEngineError``) — instead of substring-matching the message.
    Message matching silently mis-routed real failures to a bare 500: a provider
    that raised "…timed out…" (∌ the ``"timeout"`` substring), a Gemini ``400``,
    and a schema-parse ``ValidationError`` all fell through, so a
    transient/upstream provider condition read to the user as a FaultMaven bug.
    Shared by every ``except ServiceException`` block that wraps an LLM turn so
    the mapping is defined once.

    Two signal sources reach the route, because a turn can fail on two paths:
    a **direct** propagation carries the raw ``LLMException`` on ``__cause__``
    (status/retryable read below); the **retry-loop** path (``with_retry`` →
    ``MilestoneEngineError``) carries only a semantic ``error_code`` — no
    provider status, no ``__cause__`` link. Both are read.

    Mapping (first match wins)::

        model-content refusal (#1998)          → 500  SERVICE_ERROR             (no retry)
        redaction withheld the text            → 422  REDACTION_LIMIT           (no retry)
        billing / quota exhausted              → 402  QUOTA_EXHAUSTED           (no retry)
        provider status 429                    → 429  RATE_LIMIT_EXCEEDED       (retry 60)
        provider status 504                    → 504  LLM_TIMEOUT               (retry 30)
        provider status 503                    → 503  LLM_OVER_CAPACITY         (retry 60)
        provider status 5xx (other)            → 503  LLM_PROVIDER_UNAVAILABLE  (retry 60)
        provider status 4xx (other)            → 502  LLM_PROVIDER_ERROR        (no retry)
        no status, DECLARED retryable          → 503  LLM_PROVIDER_UNAVAILABLE  (retry 30)
        no status, DECLARED terminal           → 502  LLM_PROVIDER_ERROR        (no retry)
        engine RETRY_EXHAUSTED/TOKEN_LIMIT/    → 503  LLM_PROVIDER_UNAVAILABLE  (retry 30)
          TURN_BUDGET_EXHAUSTED/
          PROVIDER_CIRCUIT_OPEN/PROVIDER_REFUSED/
          UNKNOWN_ERROR
        engine MODEL_NOT_FOUND/AUTH_FAILED/    → 502  LLM_PROVIDER_ERROR        (no retry)
          LLM_CONFIG_ERROR
        open LLM breaker, latch transient      → 503  LLM_PROVIDER_UNAVAILABLE  (retry 30)
        open LLM breaker, latch permanent;     → 502  LLM_PROVIDER_ERROR        (no retry)
          LLMProviderError (LLM config error)
        schema-parse failure on the chain      → 503  LLM_INVALID_RESPONSE      (retry 30)
        anything else                          → 500  SERVICE_ERROR             (retry 10)

    The open LLM breaker (``is_llm_breaker``) and ``LLMProviderError`` come
    after every typed declaration, so an outer one still decides (#1635). A
    breaker latched ``QUOTA_EXHAUSTED`` is the billing row and one latched
    ``LLM_CONFIG_ERROR`` the engine-code row; a ``PROVIDER_AUTH_FAILED`` latch
    is as permanent, so 502 like the engine's ``AUTH_FAILED``; any other is
    the engine's ``PROVIDER_CIRCUIT_OPEN`` row. The LLM router's own deadline
    is an ``ExternalCallTimeout``, which declares itself retryable.

    A 4xx (other than 429) means the provider rejected *this request* — the same
    request retried yields the same rejection, so no ``Retry-After``. A parse
    failure (direct, or engine ``UNKNOWN_ERROR`` from the retry loop) is retried
    because a BEST_EFFORT model may emit valid JSON on the next attempt.
    """
    # 0. A model-content refusal (#1998): FaultMaven's fault, not the
    #    provider's, and not transient.
    if _model_content_refused(exc):
        return model_content_refused_http_exception()

    # 0b. Redaction withheld the text (``RedactionLimitReached``): nothing was
    #     sent, and the caller's remedy is a smaller message.
    if is_redaction_limit(exc):
        return _llm_http(422, REDACTION_LIMIT, REDACTION_LIMIT_DETAIL, None)

    # 1. Permanent billing / quota exhaustion — 402, no Retry-After. Checked
    #    first: it must never be mistaken for a transient 429/5xx.
    if is_quota_exhausted_service_error(exc) or is_billing_error(exc):
        return quota_exhausted_http_exception()

    # 2. Provider status on the raw LLMException (direct-propagation path).
    llm = next((c for c in walk_cause_chain(exc) if isinstance(c, LLMException)), None)
    sc = llm.status_code if llm is not None else None
    if sc == 429:
        return _llm_http(
            429,
            "RATE_LIMIT_EXCEEDED",
            "Rate limit exceeded. Please wait before sending another message.",
            "60",
        )
    if sc == 504:
        return _llm_http(
            504,
            "LLM_TIMEOUT",
            "The AI provider timed out. Please try again.",
            "30",
        )
    if sc == 503:
        return _llm_http(
            503,
            "LLM_OVER_CAPACITY",
            "AI service temporarily unavailable due to high demand. "
            "Please try again.",
            "60",
        )
    if sc is not None and sc >= 500:
        return _llm_http(
            503,
            "LLM_PROVIDER_UNAVAILABLE",
            "The AI provider is temporarily unavailable. Please try again.",
            "60",
        )
    if sc is not None:
        # Other 4xx — the provider rejected the request itself; retrying the
        # identical request will not help, so no Retry-After.
        return _llm_http(
            502,
            "LLM_PROVIDER_ERROR",
            "The AI provider could not process this request.",
            None,
        )
    # No provider status. Fall back to the retryability the raising code
    # DECLARED, on any exception in the chain — not only on an ``LLMException``.
    #
    # This used to read ``isinstance(c, LLMException)`` and nothing else, which
    # is the same class-keyed pattern #1287 was filed about one layer down: a
    # typed exception that is not that one concrete class has its declaration
    # ignored. ``ExternalCallTimeout`` is exactly such an exception — it
    # subclasses ``TimeoutError``, not ``LLMException`` — so a client-side
    # deadline reaching this boundary OUTSIDE the retry loop was answered as a
    # bare 500 SERVICE_ERROR despite declaring itself retryable.
    declared = next(
        (
            d
            for d in (getattr(c, "retryable", None) for c in walk_cause_chain(exc))
            if isinstance(d, bool)
        ),
        None,
    )
    if declared is True:
        return _llm_http(
            503,
            "LLM_PROVIDER_UNAVAILABLE",
            "The AI provider is temporarily unavailable. Please try again.",
            "30",
        )
    if declared is False:
        return _llm_http(
            502,
            "LLM_PROVIDER_ERROR",
            "The AI provider could not process this request.",
            None,
        )

    # 3. Engine's semantic failure code (retry-loop path — no LLMException on the
    #    __cause__ chain, only MilestoneEngineError.error_code).
    code = _first_engine_error_code(exc)
    if code in _RETRYABLE_ENGINE_CODES:
        return _llm_http(
            503,
            "LLM_PROVIDER_UNAVAILABLE",
            "The AI provider is temporarily unavailable. Please try again.",
            "30",
        )
    if code in _TERMINAL_ENGINE_CODES:
        return _llm_http(
            502,
            "LLM_PROVIDER_ERROR",
            "The AI provider could not process this request.",
            None,
        )

    # 3b. The LLM failures that are not ``LLMException``s (#1635): the open
    #     LLM breaker, and the LLM layer's configuration error whatever code it
    #     carries.
    if is_llm_breaker(exc, transient=True):
        return _llm_http(
            503,
            "LLM_PROVIDER_UNAVAILABLE",
            "The AI provider is temporarily unavailable. Please try again.",
            "30",
        )
    if is_llm_breaker(exc) or any(
        isinstance(c, LLMProviderError) for c in walk_cause_chain(exc)
    ):
        return _llm_http(
            502,
            "LLM_PROVIDER_ERROR",
            "The AI provider could not process this request.",
            None,
        )

    # 4. Direct schema-parse failure (ValidationError / JSONDecodeError that
    #    propagated raw, not via the retry loop's UNKNOWN_ERROR).
    if any(
        isinstance(c, (ValidationError, JSONDecodeError)) for c in walk_cause_chain(exc)
    ):
        return _llm_http(
            503,
            "LLM_INVALID_RESPONSE",
            "The AI provider returned an incomplete response. Please try again.",
            "30",
        )

    # 5. Genuinely unclassifiable — a static sentence, never the exception
    #    text. This used to append ``str(exc)[:200]``; a ``ServiceException``
    #    is a wrapper whose message carries whatever it wrapped (SQLAlchemy
    #    statements, ``host:port``), and once this mapping became the global
    #    ``ServiceException`` handler (#552) that fallback answers for every
    #    route, not only ``/turns``. The body never carries the text; logging
    #    the failure is the caller's.
    return _llm_http(
        500,
        "SERVICE_ERROR",
        SERVICE_ERROR_DETAIL,
        "10",
    )


async def index_admission_refused_handler(
    request: Request,
    exc: IndexAdmissionRefused,
) -> JSONResponse:
    """Answer a KB document refused before anything was written, because
    indexing it would not fit the request window (#2055).

    **413** ``KNOWLEDGE_DOCUMENT_TOO_LARGE``: the document alone cannot fit;
    the detail is the refusal's own sentence, written for the person who sent
    it (its size and the limit). **503** ``KNOWLEDGE_INDEXING_BUSY`` +
    ``Retry-After``: the indexing queued ahead, or an encode stuck past its
    time bound, is the obstacle. The 503 is rebuilt by the same
    sentence builder (``index_slot.refusal``) for the refusal's reason, its
    wait read from the queue at response time, so nothing the exception
    carries reaches a 5xx (#1400).
    """
    logger.info(
        "Indexing refused (%s): %s %s",
        exc.error_code,
        request.method,
        loggable_path(request),
    )
    if exc.status_code == 413:
        answer = HTTPException(
            status_code=413,
            detail=exc.message,
            headers={"x-error-code": "KNOWLEDGE_DOCUMENT_TOO_LARGE"},
        )
    else:
        from faultmaven.api.dependencies import indexing_busy_refusal

        busy = indexing_busy_refusal("hung" if exc.reason == "hung" else "busy")
        answer = HTTPException(
            status_code=503,
            detail=busy.message,
            headers={
                "x-error-code": "KNOWLEDGE_INDEXING_BUSY",
                "Retry-After": str(busy.retry_after_seconds),
            },
        )
    return await http_exception_handler(request, answer)


#: The 503 detail of each ``EmbedderUnavailable.reason``, as ruled (#2461).
EMBEDDER_UNAVAILABLE_DETAIL = {
    "model_unavailable": (
        "Indexing unavailable: the search model is not ready on this server, "
        "so this document was not added. Retry in a few minutes."
    ),
    "worker_failed": (
        "Indexing failed: the server could not prepare this document for "
        "search, so it was not added. If it fails again, the document may be "
        "too large; try splitting it."
    ),
    "queued_too_long": (
        "Indexing busy: this document waited too long behind other indexing "
        "on this server and was not added. Retry in a few minutes."
    ),
    "encode_timeout": (
        "Indexing timed out: preparing this document for search took too "
        "long, so it was not added. Retry later; a very large document may "
        "need to be split."
    ),
}


async def embedder_unavailable_handler(
    request: Request, exc: EmbedderUnavailable
) -> JSONResponse:
    """Answer a document whose indexing embed failed, so nothing was indexed
    (#2461): **503**, ``x-error-code`` the exception's code, and the sentence
    for its ``reason``. Never the exception's own message (#1400), and no
    ``Retry-After``."""
    logger.error(
        "Indexing failed (%s, %s): %s %s",
        exception_log_name(exc),
        exc.reason,
        request.method,
        loggable_path(request),
        exc_info=exc,
    )
    # Matched against the tables, so only their values reach the response; a
    # reason outside them gets the sentence true of any cause.
    reason = next(
        (r for r in EMBEDDER_UNAVAILABLE_DETAIL if r == exc.reason), "worker_failed"
    )
    answer = HTTPException(
        status_code=503,
        detail=EMBEDDER_UNAVAILABLE_DETAIL[reason],
        headers={"x-error-code": EMBEDDER_FAILURE_CODES[reason]},
    )
    return await http_exception_handler(request, answer)


async def gate_refused_handler(request: Request, exc: GateRefused) -> JSONResponse:
    """A runbook check stopped for its input alone (#2661): the gate's 422 on
    every route that runs it, with ``reason`` and its sentence. Nothing was
    saved."""
    logger.warning(
        "Runbook check refused (%s): %s %s",
        exc.reason,
        request.method,
        loggable_path(request),
    )
    return JSONResponse(
        status_code=422,
        content={
            "error": "Validation Error",
            "detail": exc.message,
            "message": exc.message,
            "errors": exc.errors,
            "warnings": exc.warnings,
            "help": exc.message,
            "reason": exc.reason,
        },
    )


async def gate_unavailable_handler(
    request: Request, exc: GateUnavailable
) -> JSONResponse:
    """A runbook check with no slot within its wait (``RUNBOOK_VALIDATION_BUSY``)
    or that could not run (``RUNBOOK_VALIDATION_UNAVAILABLE``): 503 +
    ``Retry-After`` (#2661). The gate fails closed, so nothing was saved."""
    logger.warning(
        "Runbook check unavailable (%s): %s %s",
        exc.error_code,
        request.method,
        loggable_path(request),
    )
    # The class's own sentence, never text the exception carries.
    refusal = GateBusy if isinstance(exc, GateBusy) else GateUnavailable
    answer = HTTPException(
        status_code=503,
        detail=refusal.message,
        headers={
            "x-error-code": refusal.error_code,
            "Retry-After": str(refusal.retry_after_seconds),
        },
    )
    return await http_exception_handler(request, answer)


async def gate_failed_handler(request: Request, exc: GateFailed) -> JSONResponse:
    """A runbook check that raised (#2661): a defect in the check, which no
    retry changes. The static 500 ``SERVICE_ERROR`` with no ``Retry-After``;
    the worker's failure is logged where the gate read it, never answered.
    Nothing was saved."""
    logger.error("Runbook check failed: %s %s", request.method, loggable_path(request))
    return await http_exception_handler(
        request, _llm_http(500, "SERVICE_ERROR", SERVICE_ERROR_DETAIL, None)
    )


async def item_title_scrub_unavailable_handler(
    request: Request,
    exc: ItemTitleScrubUnavailable,
) -> JSONResponse:
    """Answer an uncaught ``ItemTitleScrubUnavailable`` 503 (#1981).

    A knowledge item's title is redacted before anything is written, and the
    check could not run: the deployment's sanitizer or its pseudonym key is
    unavailable. That is a server-side dependency, not a fault in the request
    (not a 4xx) and not an unexpected error (not a bare 500): the client may
    retry, and nothing was saved. The detail is generic. It does not name the
    title, what the check found or why it failed; the cause is in the log by
    exception type.
    """
    cause = exc.__cause__
    logger.warning(
        "Title scrub unavailable: %s %s - %s",
        request.method,
        loggable_path(request),
        type(cause).__name__ if cause is not None else type(exc).__name__,
        exc_info=exc,
    )
    return await http_exception_handler(
        request,
        HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "The sensitive-data check on titles is temporarily unavailable. "
                "Nothing was saved; retry later."
            ),
        ),
    )


async def session_store_unavailable_handler(
    request: Request, exc: SessionStoreException
) -> JSONResponse:
    """Answer a session-store failure no route caught (#2985): **503**,
    ``Retry-After: 5``. Login, registration and the SSO exchange reach it
    through session minting. A retry of the SSO exchange cannot succeed (its
    single-use code is already spent, so the user signs in again), nor can one
    of registration (the account already exists, so it gets 409)."""
    logger.error(
        "Session store unavailable: %s %s: %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
        exc_info=exc,
    )
    return await http_exception_handler(
        request,
        HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session store temporarily unavailable",
            headers={"Retry-After": "5"},
        ),
    )


async def ingest_outcome_unknown_handler(
    request: Request,
    exc: IngestOutcomeUnknown,
) -> JSONResponse:
    """Answer an ``IngestOutcomeUnknown`` 500 (#2396).

    An authored runbook's completing COMMIT raised and its outcome could not be
    learned, so the runbook may be live. **500, not 503**: a 503 here says
    nothing was saved, and a client honouring its ``Retry-After`` would
    publish the upload twice. So no ``Retry-After``; the body tells the caller
    to look before retrying.
    """
    cause = exc.__cause__
    logger.error(
        "Authored ingest outcome unknown: %s %s - knowledge item %s (%s)",
        request.method,
        loggable_path(request),
        exc.item_id,
        type(cause).__name__ if cause is not None else type(exc).__name__,
        exc_info=exc,
    )
    return await http_exception_handler(
        request,
        HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                UPLOAD_OUTCOME_UNKNOWN_DETAIL
                if exc.from_upload
                else INGEST_OUTCOME_UNKNOWN_DETAIL
            ),
            headers={"x-error-code": KB_INGEST_OUTCOME_UNKNOWN},
        ),
    )


async def not_found_exception_handler(
    request: Request,
    exc: NotFoundError,
) -> JSONResponse:
    """Handle NotFoundError.

    Translates NotFoundError to HTTP 404 Not Found response. The
    structured ``resource_type`` and ``resource_id`` fields carried on
    the exception are surfaced in the response body so clients can
    branch on the missing-resource kind without parsing the
    human-readable ``detail`` string.

    Args:
        request: FastAPI request object
        exc: NotFoundError exception

    Returns:
        JSONResponse with 404 status, detail, and structured metadata.
        ``resource_type`` / ``resource_id`` are omitted (not null) when
        the exception was raised without them.
    """
    logger.warning(
        "Resource not found: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
    )

    body = {
        "error": "Not Found",
        "detail": str(exc),
        "status_code": 404,
    }
    # Omit-when-absent: keeps the response shape minimal for callers
    # raising NotFoundError(message=...) without the structured fields.
    if exc.resource_type is not None:
        body["resource_type"] = exc.resource_type
    if exc.resource_id is not None:
        body["resource_id"] = exc.resource_id

    # A case the caller cannot read is labelled, whichever route looked it up
    # (#2806): the label a client closes the case on. ``resource_type`` is the
    # discriminator because ``NotFoundError("Case", ...)`` is the case lookup's
    # one raiser; a file, evidence or report inside the case names its own
    # type and goes out unlabelled.
    headers = {"x-error-code": CASE_NOT_FOUND} if exc.resource_type == "Case" else None
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND, content=body, headers=headers
    )


async def authorization_exception_handler(
    request: Request,
    exc: AuthorizationError,
) -> JSONResponse:
    """Handle AuthorizationError.

    Translates AuthorizationError to HTTP 403 Forbidden response.

    Args:
        request: FastAPI request object
        exc: AuthorizationError exception

    Returns:
        JSONResponse with 403 status and error details
    """
    logger.warning(
        "Authorization denied: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
    )

    # A refusal that names its reason carries it (``CaseNotDriverError``:
    # ``CASE_NOT_DRIVER``, #2806); every other 403 goes out as it did.
    error_code = getattr(exc, "error_code", None)
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "error": "Forbidden",
            "detail": str(exc),
            "status_code": 403,
        },
        headers={"x-error-code": error_code} if error_code else None,
    )


async def validation_exception_handler(
    request: Request,
    exc: ValidationException,
) -> JSONResponse:
    """Handle ValidationException.

    Translates ValidationException to HTTP 422 Unprocessable Entity response.

    Args:
        request: FastAPI request object
        exc: ValidationException exception

    Returns:
        JSONResponse with 422 status and error details
    """
    logger.warning(
        "Validation error: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
    )

    return JSONResponse(
        status_code=422,
        content={
            "error": "Validation Error",
            "detail": str(exc),
            "status_code": 422,
        },
    )


def _refused_as_being_deleted(exc: BaseException) -> Optional[CaseBeingDeletedError]:
    """The ``CaseBeingDeletedError`` behind a failure a caller wrapped, or
    ``None``: a delete marked the case after the write's own check, and the
    database refused the write (ADR-022). Found here once, for every route that
    answers an unexpected failure with its own 500; such an ``HTTPException``
    names what it was handling only as its context."""
    if isinstance(exc, HTTPException) and exc.__cause__ is None:
        exc = exc.__context__ or exc
    return next(
        (c for c in walk_cause_chain(exc) if isinstance(c, CaseBeingDeletedError)),
        None,
    )


async def conflict_exception_handler(
    request: Request,
    exc: ConflictError,
) -> JSONResponse:
    """Handle ConflictError.

    Translates ConflictError to HTTP 409 Conflict response. The
    structured ``resource_type`` / ``resource_id`` / ``conflict_reason``
    fields carried on the exception are surfaced in the response body so
    clients can distinguish conflict shapes (e.g. ``duplicate_username``
    vs ``duplicate_email`` vs ``already_verified``) programmatically
    without parsing the ``detail`` string.

    The response carries ``x-error-code`` when the raiser named one
    (``ConflictError.error_code``): a terminal case's refusal is
    ``CASE_TERMINAL`` (#1907), a case's lost version race
    ``CASE_VERSION_CONFLICT`` (#2825), an account changed since it was read
    ``ACCOUNT_CHANGED`` (#3551). The rest go out without the header and are told
    apart by ``conflict_reason`` — none is raised on the turn route,
    where a client reads the header first.

    Args:
        request: FastAPI request object
        exc: ConflictError exception

    Returns:
        JSONResponse with 409 status, detail, and structured metadata.
        Fields are omitted (not null) when the exception was raised
        without them.
    """
    logger.warning(
        "Conflict error: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
    )

    body = {
        "error": "Conflict",
        "detail": str(exc),
        "status_code": 409,
    }
    if exc.resource_type is not None:
        body["resource_type"] = exc.resource_type
    if exc.resource_id is not None:
        body["resource_id"] = exc.resource_id
    if exc.conflict_reason is not None:
        body["conflict_reason"] = exc.conflict_reason

    if exc.error_code is not None:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=body,
            headers={"x-error-code": exc.error_code},
        )
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=body)


async def team_operation_refused_handler(
    request: Request,
    exc: TeamOperationRefused,
) -> JSONResponse:
    """Handle TeamOperationRefused (ADR-017 D4).

    The team-and-invitation surface refuses at three statuses — 403, 409 and
    410 — for reasons a client has to tell apart to say anything useful: "you
    are already a member" and "that address cannot join a team in this
    enterprise" are the same status in some designs and are never the same
    message. So the exception carries the status it means AND a **reason slug**,
    and the slug is surfaced as its own field, exactly as ``ConflictError``
    surfaces ``conflict_reason``. Clients branch on ``reason``; ``detail`` is
    for a person.

    **404 is deliberately not in that set.** The read shape ADR-017 D2 requires
    — an id in another enterprise is *absent*, never *forbidden* — must carry no
    reason at all, because a reason is something to tell apart and there is
    nothing to tell apart. Those raise ``NotFoundError`` and go to
    :func:`not_found_exception_handler`, which is the house envelope for it;
    a second not-found shape with its own title map was one more thing to keep
    in step for nothing.

    A handler rather than an ``HTTPException`` raised at the route, because
    ``http_exception_handler`` flattens a dict ``detail`` down to its human
    message — deliberately, since clients render ``detail`` verbatim — and the
    slug would not survive the trip.

    ``error`` is derived from the status rather than from the slug: it is the
    HTTP reason phrase every other handler here emits, and duplicating the slug
    into it would invite a client to read the wrong one of the two.
    """
    logger.warning(
        "Team operation refused: %s %s - %s (%s)",
        request.method,
        loggable_path(request),
        exc.reason,
        exc.status_code,
    )

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": _TEAM_REFUSAL_TITLES.get(exc.status_code, "Refused"),
            "detail": str(exc),
            "status_code": exc.status_code,
            "reason": exc.reason,
        },
    )


#: The reason phrase for each status ``TeamOperationRefused`` can carry. A map
#: rather than ``http.HTTPStatus(...).phrase`` so an unexpected status is a
#: default rather than a ``ValueError`` raised inside an exception handler.
_TEAM_REFUSAL_TITLES = {
    status.HTTP_403_FORBIDDEN: "Forbidden",
    status.HTTP_409_CONFLICT: "Conflict",
    status.HTTP_410_GONE: "Gone",
}


async def service_error_handler(
    request: Request,
    exc: ServiceError,
) -> JSONResponse:
    """Handle ServiceError.

    Translates ServiceError to HTTP 500 Internal Server Error response.
    Hides internal error details from clients for security.

    Args:
        request: FastAPI request object
        exc: ServiceError exception

    Returns:
        JSONResponse with 500 status and generic error message
    """
    if is_database_unavailable(exc):
        return await _database_unavailable_response(request, exc)
    logger.error(
        "Service error: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
        exc_info=True,
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": "Internal Server Error",
            "detail": "An unexpected error occurred",
            "status_code": 500,
        },
    )


# =============================================================================
# Framework HTTP errors
# =============================================================================


#: Ceiling on the human-facing `detail` string, in characters.
#:
#: Deliberately its own constant rather than `to_json_safe`'s default. That
#: default (512) is tuned for bounding an *echoed request body* in a 422 — a
#: different job with a different right answer — and borrowing it would
#: silently truncate error text where callers previously got the whole
#: message.
#:
#: This used to name "twenty `str(e)` details in `admin.py` and
#: `admin_config.py`" as the population, and those were 5xx arms that #1400
#: replaced with static sentences. Naming them was always the weaker
#: statement: `_detail_text` runs on every explicitly raised
#: `HTTPException`'s `detail` (`http_exception_handler` is the only caller),
#: so the bound is a property of that whole surface rather than of any file.
#: What carries a variable-length message there now is the typed-domain 4xx
#: family — `detail=str(e)` on a `ValidationException`, `NotFoundError`,
#: `ConflictError` or `InvalidGrantError` arm, which #866/#966 keep on
#: purpose because that message is written FOR the caller.
#:
#: Note what is NOT in scope, since the old wording implied it: the domain
#: handlers below (`not_found_exception_handler` and its siblings) build
#: their bodies as dicts and return them directly, never through
#: `_detail_text`, so this constant does not bound them.
#:
#: Retuning the echo bound for echo reasons must not move error-message length
#: with it, which is exactly what sharing the constant would have done, with
#: nothing to notice.
#:
#: 2048 is a ceiling rather than a target: past a couple of thousand characters
#: a "message" is a payload, and an unbounded detail makes an unbounded
#: response.
MAX_DETAIL_CHARS = 2048


def _detail_text(value: Any) -> str:
    """A renderable string for the `detail` field, for any input.

    Three properties, and all are load-bearing:

    * **Total.** `to_json_safe` guards `repr` internally, so this cannot raise.
      Calling `str()` first does not: `str()` on a container invokes `repr()`
      on its members, so a dict whose value has a raising `__repr__` blew up
      *inside the handler* and turned a deliberate 4xx into a 500 — the defect
      class #1048 closed elsewhere, reachable here through the fallback.
    * **A string.** Clients render `detail` verbatim as user-facing text, so
      the field's type is part of the contract. Passing a list or an int
      through `to_json_safe` alone would publish it as a JSON array or number
      where it used to be stringified.
    * **Bounded**, at `MAX_DETAIL_CHARS` rather than at `to_json_safe`'s
      default — see that constant for why the two must not be the same number.
    """
    safe = to_json_safe(value, max_string_chars=MAX_DETAIL_CHARS)
    return safe if isinstance(safe, str) else str(safe)


async def http_exception_handler(request: Request, exc: HTTPException):
    """Custom HTTPException handler to ensure consistent error response format"""
    if exc.status_code >= 500 and (refused := _refused_as_being_deleted(exc)):
        return await conflict_exception_handler(request, refused)

    detail = exc.detail

    # Two dict-detail shapes reach here, and both must yield the human message
    # because clients render `detail` verbatim as user-facing text:
    #
    #   nested — `ErrorResponse.model_dump()`, built at runtime by the case
    #            router: {"schema_version": ..., "error": {"code", "message"}}
    #   flat   — written literally: {"error": "<code>", "message": "<text>"}
    #
    # The `error` value is a str in the flat shape, so the nested branch must
    # test the *type* before subscripting: `"message" in detail["error"]` alone
    # is a substring test over the error code, and a code such as
    # "message_send_failed" would take the branch and raise TypeError here,
    # inside the exception handler.
    if isinstance(detail, dict):
        nested = detail.get("error")
        if isinstance(nested, dict) and "message" in nested:
            message = nested["message"]
        else:
            # `detail` itself, not `str(detail)`: the stringification is
            # what could raise, so it has to happen after coercion.
            message = detail.get("message") or detail.get("detail") or detail
        return JSONResponse(
            status_code=exc.status_code,
            # Coerced for the same reason #1048 made the validation handler's
            # serialization total: whatever is pulled out of a dict `detail`
            # goes straight into JSONResponse, and a value the encoder cannot
            # render raises *inside the handler* — turning a deliberate 4xx
            # into a 500 with none of the message the client was meant to see.
            # Neither branch above can promise a str: `nested["message"]` is
            # whatever the raising code put there, and `detail.get("message")`
            # is unconstrained too. Verified: a non-serializable message made
            # a 400 answer 500.
            content={"detail": _detail_text(message)},
            headers=getattr(exc, "headers", None),
        )
    # If detail is a string, return it as expected by tests
    else:
        return JSONResponse(
            status_code=exc.status_code,
            # Coerced for the same reason as the dict branch above. `str` is
            # not a safe type here: a lone surrogate reaches a detail from a
            # *valid* JSON body — `json.loads('"\ud800"')` succeeds — and
            # user-supplied strings are interpolated straight into details
            # (auth.py's `username`, admin_config.py's `provider_name`). The
            # encoder then raises inside this handler and the deliberate 4xx
            # becomes a 500 carrying none of the message.
            content={"detail": _detail_text(detail)},
            headers=getattr(exc, "headers", None),
        )


async def oauth_protocol_error_handler(
    request: Request, exc: OAuthProtocolError
) -> JSONResponse:
    """Render an RFC 6749 §5.2 error body for the OAuth token endpoints.

    The OAuth token and revocation endpoints answer errors as
    ``{"error": ..., "error_description": ...}`` rather than the
    ``{"detail": ...}`` every other route uses, because a standards-written
    client dispatches on the `error` code (#1150). `main.py`'s HTTPException
    handler flattens any raised HTTPException to ``detail``, so this shape
    cannot be produced that way.

    Only ``OAuthProtocolError`` is rendered here, and only the two endpoints
    that speak the OAuth wire format raise it — no other route's error shape
    changes.

    RFC 6749 §5.1: a refusal names an expired or revoked credential, so it is
    no more cacheable than the token response it replaces.

    The description goes through `_detail_text` so no text can raise here (#2974).
    """
    description = _detail_text(exc.error_description)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.error, "error_description": description},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def is_llm_failure(exc: BaseException) -> bool:
    """Typed evidence that ``exc`` is an LLM-call failure, on the ``__cause__``
    chain (``exc`` itself included): an ``LLMException``; an
    ``LLMProviderError``, the LLM layer's configuration error; the LLM
    router's open breaker (``is_llm_breaker``); or its deadline, an
    ``ExternalCallTimeout`` whose ``service`` is ``LLM_BREAKER_SERVICE``
    (#1635). Every external client raises breakers and deadlines, so one
    naming another service, or none, is not an LLM failure.

    Deliberately NOT: a ``retryable`` flag (``ExternalCallTimeout`` declares
    one for any external call), a ``ValidationError`` / ``JSONDecodeError``
    (a corrupt stored record raises those too), an engine ``error_code``
    (``UNKNOWN_ERROR`` is generic), or wording. Those are LLM signals only
    where the caller already knows an LLM was called — which is why
    ``llm_service_error_http_exception`` reads them and ``/turns`` calls it
    inline, and why the global handler does not.
    """
    return is_llm_breaker(exc) or any(
        isinstance(c, (LLMException, LLMProviderError))
        or (isinstance(c, ExternalCallTimeout) and c.service == LLM_BREAKER_SERVICE)
        for c in walk_cause_chain(exc)
    )


def global_service_exception_http_exception(exc: BaseException) -> HTTPException:
    """The global handler's mapping — narrower than the ``/turns`` one (#552).

    0. A model-content refusal on the chain (#1998) → 500 ``SERVICE_ERROR``
       (:func:`model_content_refused_http_exception`).
    1. Billing declared by type anywhere on the chain → 402. The NARROW
       predicate: no English-marker fallback, so a message that merely says
       "billing details" is not told to buy credits.
    2. An LLM failure on the chain (:func:`is_llm_failure`) → the full LLM
       mapping. Here an LLM is known to be involved, so every signal it reads
       is sound. A text redaction withheld (:func:`is_redaction_limit`) is
       read there too → 422 ``REDACTION_LIMIT``.
    3. Anything else → a static 500 ``SERVICE_ERROR`` with no
       ``Retry-After``: a data fault is not transient, and it is not the AI
       provider's.
    """
    if _model_content_refused(exc):
        return model_content_refused_http_exception()
    if is_quota_exhausted_service_error(exc):
        return quota_exhausted_http_exception()
    if is_redaction_limit(exc) or is_llm_failure(exc):
        return llm_service_error_http_exception(exc)
    return _llm_http(500, "SERVICE_ERROR", SERVICE_ERROR_DETAIL, None)


async def service_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Answer an uncaught ``ServiceException`` / ``LLMException`` (#552).

    An LLM failure reaches a route wrapped as ``ServiceException`` (or, less
    often, as the raw ``LLMException``). Before this handler existed neither
    class had one, so any route that did not catch it and call
    ``llm_service_error_http_exception`` answered a bare 500 — a billing
    exhaustion the operator has to act on read as a FaultMaven bug.

    It does NOT apply the ``/turns`` mapping to everything. That mapping was
    written for a route where every failure is an LLM call, and it reads
    generic signals (``retryable``, a parse error on the chain, billing
    wording) as provider conditions. On any other route those come from
    non-LLM work — a corrupt record, a non-LLM timeout — and would be answered
    as a retryable AI-provider failure. ``global_service_exception_http_exception``
    applies the LLM mapping only on typed evidence of an LLM failure; the rest
    get a static 500.

    Rendered through ``http_exception_handler`` so, for an LLM failure, body
    and headers match an inline ``raise llm_service_error_http_exception(e)``.

    What this does NOT reach, measured when it was added: a route arm that
    catches ``ServiceException`` itself (inventoried by
    ``test_service_exception_global_handler``), and a broad ``except
    Exception`` arm ahead of any typed arm (#1632).

    A database failure on the chain (``is_database_unavailable``) is the
    database's 503, before any of that (#2670).
    """
    if is_database_unavailable(exc):
        return await _database_unavailable_response(request, exc)
    if refused := _refused_as_being_deleted(exc):
        return await conflict_exception_handler(request, refused)
    logger.error(
        "Unhandled %s: %s %s",
        exception_log_name(exc),
        request.method,
        loggable_path(request),
        exc_info=exc,
    )
    return await http_exception_handler(
        request, global_service_exception_http_exception(exc)
    )


async def model_content_refused_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Answer a model-content refusal no route caught (#1998): 500 ``SERVICE_ERROR``.

    A refusal is a programming error that reaches its request boundary
    unwrapped (every handler on a send path re-raises it), so this is where it
    is answered and logged: the message names where and what kind, never the
    content.
    """
    logger.error(
        "Model call refused: %s %s - %s",
        request.method,
        loggable_path(request),
        exception_log_name(exc),
        exc_info=exc,
    )
    return await http_exception_handler(request, model_content_refused_http_exception())


# =============================================================================
# The 500 for an unhandled exception (#2294)
# =============================================================================

#: The ``request.state`` attribute that carries the correlation id
#: ``LoggingMiddleware`` logged an unhandled exception under. ``request.state``
#: is the ASGI ``scope["state"]`` dict, one per request and shared by every
#: layer's ``Request``, so the 500 built outside the middleware reads what it
#: wrote. The ``request_context`` ContextVar cannot carry the id there:
#: ``end_request`` clears it before the middleware re-raises, and a
#: ``BaseHTTPMiddleware`` outside it runs it in a child task whose context
#: the outer layer never sees.
_LOGGED_FAILURE_CORRELATION_ID = "logged_failure_correlation_id"


def record_logged_failure(request: Request, correlation_id: str) -> None:
    """Tell the 500's builder this request's unhandled exception was logged,
    and under which correlation id.

    ``LoggingMiddleware`` calls it on its error path, after logging the failure
    and before re-raising.
    """
    setattr(request.state, _LOGGED_FAILURE_CORRELATION_ID, correlation_id)


async def internal_server_error_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """The 500 for an exception nothing inside the app mapped to a response.

    Two layers answer one. ``main.py`` registers this for status 500, which
    Starlette gives to ``ServerErrorMiddleware``, the outermost layer.
    ``PerformanceTrackingMiddleware``, mounted outside ``LoggingMiddleware``
    unless ``SKIP_SERVICE_CHECKS`` is set (no deployment sets it), catches the
    exception first and answers with this too, so the two answers are one.

    The body can name two ids, which mean different things:

    - ``correlation_id``, also set as ``X-Correlation-ID``: the request's own
      id. ``LoggingMiddleware`` stamps it on every log line of the request and
      returns it on every other response, so it is the id a user reports and
      an operator's log query finds (#2278). Present when ``LoggingMiddleware``
      saw the exception, which covers the route, its dependencies and every
      middleware registered before it. An exception raised outside it was
      served under no correlation id, and this names none.
    - ``request_id``, also set as ``X-Request-ID``: ``RequestIdMiddleware``'s
      id, the caller's own ``X-Request-ID`` when it accepted one. Kept when that
      middleware ran, which is on every deployment and never in a pytest-built
      app: a caller that sent its own id gets it back. The middleware sets the
      header on every response it returns, and an exception leaves it without
      one, so it is set here.

    The exception is logged once. ``LoggingMiddleware`` logged it already,
    under the correlation id and with its traceback, when it handed one over;
    otherwise it is logged here. Path only, never the full URL: the SSO
    callback's query string carries the identity provider's authorization code.

    A database failure on the chain (``is_database_unavailable``) is not a 500:
    it is the database's 503 (#2670), with the same ids and logged on the same
    rule.
    """
    correlation_id = getattr(request.state, _LOGGED_FAILURE_CORRELATION_ID, None)
    request_id = getattr(request.state, "request_id", None)

    content: Dict[str, Any] = {"detail": "Internal server error"}
    headers: Dict[str, str] = {}
    unavailable = is_database_unavailable(exc)
    if unavailable:
        answer = database_unavailable_http_exception_for(request.method)
        content["detail"] = answer.detail
        headers.update(answer.headers or {})
        if correlation_id is None:
            _log_database_unavailable(request, exc)
    elif correlation_id is None:
        # With the traceback: on a deployed stack this is the one record of an
        # exception LoggingMiddleware never saw (one raised before its ``try``).
        logger.error(
            "Internal server error on %s %s: %s",
            request.method,
            loggable_path(request),
            exception_log_name(exc),
            exc_info=exc,
            extra={"request_id": request_id} if request_id else {},
        )

    if correlation_id is not None:
        content["correlation_id"] = correlation_id
        headers["X-Correlation-ID"] = correlation_id
    if request_id:
        content["request_id"] = request_id
        headers["X-Request-ID"] = request_id
    if unavailable:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=content,
            headers=headers,
        )
    return JSONResponse(status_code=500, content=content, headers=headers)


def get_exception_handlers() -> dict[Type[Exception], Callable]:
    """Get all exception handlers as a dictionary.

    Returns:
        Dictionary mapping exception types to handler functions
    """
    return {
        NotFoundError: not_found_exception_handler,
        AuthorizationError: authorization_exception_handler,
        ValidationException: validation_exception_handler,
        ConflictError: conflict_exception_handler,
        TeamOperationRefused: team_operation_refused_handler,
        ItemTitleScrubUnavailable: item_title_scrub_unavailable_handler,
        IngestOutcomeUnknown: ingest_outcome_unknown_handler,
        IndexAdmissionRefused: index_admission_refused_handler,
        EmbedderUnavailable: embedder_unavailable_handler,
        GateRefused: gate_refused_handler,
        GateUnavailable: gate_unavailable_handler,
        GateFailed: gate_failed_handler,
        DatabaseTimeout: database_unavailable_handler,
        DatabaseUnavailable: database_unavailable_handler,
        ServiceError: service_error_handler,
        ServiceException: service_exception_handler,
        LLMException: service_exception_handler,
        SessionStoreException: session_store_unavailable_handler,
        RawModelContentRefused: model_content_refused_handler,
        OAuthProtocolError: oauth_protocol_error_handler,
    }


# =============================================================================
# Framework validation errors (fm#1048)
# =============================================================================

# Per-error ceiling on the echoed `input`, measured in UTF-8 bytes because that
# is what the response is encoded as: counting characters lets a CJK payload
# through at ~3x the stated ceiling. Pre-#1048 the reflection was already 1:1
# for field-level errors — a 200 KB bad field produced a 200 KB 422.
MAX_VALIDATION_INPUT_BYTES = 2048

# Ceiling on how many errors one 422 reports. Pydantic emits one per offending
# item, so a request whose body is a long list of wrong-typed values produces a
# response many times its own size: a measured 128,900-byte body yielded 20,000
# errors and a 2,057,820-byte response (x16), and the log holds one entry per error.
# The per-error budget above cannot bound that — only a cap on the count can.
MAX_VALIDATION_ERRORS = 50

#: Pydantic's own error types whose ``msg`` and ``ctx`` the schema writes. A
#: ``value_error``'s or ``assertion_error``'s message is a validator's, and a
#: custom type's is its author's: either can quote the value. Some of
#: pydantic's own quote the input too: ``union_tag_invalid`` its tag,
#: ``uuid_parsing`` and ``bytes_invalid_encoding`` a character of it.
_PYDANTIC_MESSAGES = frozenset(get_args(ErrorType)) - {
    "value_error",
    "assertion_error",
    "union_tag_invalid",
    "uuid_parsing",
    "bytes_invalid_encoding",
}

# `loc == ("body",)` means the whole body failed to bind, so `input` IS the whole
# body. Echoing it hands a caller's own credentials back in the response: the
# form-encoded POST that motivated #1048 is exactly this shape, and on
# /auth/oauth/token or /auth/login the body is a refresh token or a password.
# Before #1048 that echo could not happen — the handler crashed instead — so
# restoring the 422 without this would have introduced it. Field-level errors
# keep their `input`; it is what makes a 422 actionable, and it names one field
# rather than the whole payload.
_WHOLE_BODY_LOC = ("body",)

# Beyond that, `input` is echoed only where echoing it discloses nothing
# beyond the one field the endpoint DECLARED and the error is about. Three
# shapes reach this handler where that does not hold:
#
#  * a **missing** field. No value exists at `loc`, so pydantic substitutes the
#    object the field is missing FROM. `loc` reads field-level while `input` is
#    a whole object of the caller's other fields, and the whole-body guard does
#    not fire. `POST /auth/refresh` with `{"refreshToken": ...}` — camelCase,
#    the commonest client mistake and the one most likely to be carrying a live
#    credential — echoed the token straight back.
#  * a **model-level validator failure** on a sub-object. `@model_validator`
#    raising reports the whole sub-object as `input` at the sub-object's `loc`,
#    so one cross-field check discloses every sibling field inside it.
#  * an **undeclared field** (`extra="forbid"`). Here `input` really is one
#    field's value — but the field is one the endpoint never declared, so the
#    API has no schema for it and cannot know it is not a credential. That is
#    not hypothetical: an undeclared field is most often a *mis-keyed* declared
#    one, which is #1156's own headline case. `POST /auth/refresh` with
#    `{"refreshToken": ...}` against a forbidding model yields two errors — a
#    `missing` on `refresh_token`, guarded, and an `extra_forbidden` on
#    `refreshToken` carrying the live token. Withholding costs nothing: the
#    fix is to remove or rename the key, which `loc` and `msg` already say.
#    This is why the rule is phrased as "declared" rather than "one field's
#    value" — the narrower phrasing let this through, and did so silently.
#
# Type-keyed, not keyed on identity with `exc.body`: identity holds only for a
# flat body model. Measured across the shapes FastAPI builds —
#
#   body model, missing field          loc ("body", "refresh_token")     True
#   nested model, missing field        loc ("body", "inner", "…")        False
#   Body(embed=True), missing field    loc ("body", "b", "…")            False
#   two body params, missing field     loc ("body", "a", "…")            False
#   nested @model_validator raising    loc ("body", "credentials")       False
#
# — every False row still echoes an object of the caller's fields. Identity is
# kept below as well, for a body reported whole at a field-level `loc`, but it
# is not what catches these.
#
# ---------------------------------------------------------------------------
# The boundary, stated exactly, because a reader who trusts an overclaim here
# is how this reopens: **this is not a complete classification, and it cannot
# be one at this layer.** A pydantic error dict carries no schema, so at
# runtime a mapping that is a *model object* (named fields, aggregating) and a
# mapping that is the caller's own dict *value* for one field are the same
# object. #1048 deliberately echoes the latter — bounded by
# MAX_VALIDATION_INPUT_BYTES, pinned by
# `test_budget_is_measured_in_utf8_bytes_not_characters` — so withholding every
# mapping would regress a deliberate decision in order to close a narrower
# hole.
#
# What the rules below cover is therefore the shapes *demonstrated* to
# aggregate, not the category. Known still-echoing residual: a model validator
# raising `PydanticCustomError` with its own type string lands outside
# `_AGGREGATE_INPUT_TYPES` and still echoes its model object. No published
# route has a nested model validator of any kind today.
# ---------------------------------------------------------------------------

# Scoped to an *aggregate* `input` on purpose. FastAPI hard-codes `input=None`
# for a missing query, header, cookie, path or form field
# (`get_missing_field_error`): there was never an enclosing object, nothing is
# disclosed, and rewriting that `null` into a sentence would change the single
# commonest client error across the whole API — and add up to
# MAX_VALIDATION_ERRORS x ~57 bytes of constant text to a response — for no
# security gain.
#
# Enumerated, not prefix-matched: pydantic's fifth "missing*" type,
# `missing_sentinel_error`, reports the supplied value like every other type
# and must keep its `input`. `test_missing_family_is_pinned_in_both_directions`
# fails on a rename AND on a newly added `missing_*` type.
_NO_VALUE_AT_LOC_TYPES = frozenset(
    {
        "missing",
        "missing_argument",
        "missing_keyword_only_argument",
        "missing_positional_only_argument",
    }
)

# The two error types a `@model_validator` raises (`ValueError` →
# `value_error`, `AssertionError` → `assertion_error`), both measured. Applied
# only when `input` is a Mapping, which is what makes it an object of named
# fields; a `value_error` from a *field* validator carries that field's own
# scalar and keeps it. A field validator on a dict-typed field is the one case
# this withholds without needing to — accepted, since the alternative is
# echoing every model object.
_AGGREGATE_INPUT_TYPES = frozenset({"value_error", "assertion_error"})

# A value supplied under a name the endpoint does not declare. `extra_forbidden`
# is the body-model spelling; the other two are what `validate_call` raises for
# the same thing, enumerated for the same symmetry as the missing family above.
# No condition on the value: unlike the rules above, this one is not about the
# input's *shape* but about the API having no schema for it at all.
_UNDECLARED_FIELD_TYPES = frozenset(
    {
        "extra_forbidden",
        "unexpected_keyword_argument",
        "unexpected_positional_argument",
    }
)

# Withholding costs nothing here: for a missing field `input` is not the
# field's value, and `loc` + `msg` ("Field required") already say everything
# the caller needs to fix the request.
_NO_VALUE_ECHO = "<input not echoed: no value was supplied at this location>"

# Here it costs the object's other keys, which is the point — `loc`, `msg` and
# `ctx` still name the field and the reason it was rejected.
_AGGREGATE_ECHO = "<input not echoed: the value here holds other supplied fields>"

# Naming the key is the whole diagnosis for an undeclared field; its value
# adds nothing, because the fix is to drop or rename the key.
_UNDECLARED_ECHO = "<input not echoed: this field is not one the endpoint declares>"


def _byte_count(value: Any) -> Optional[int]:
    """Bytes in a bytes-like value, or None if it is not one.

    Shared by :func:`_withheld_input`'s placeholder and
    :func:`describe_request_body` so the two cannot disagree about which types
    carry a byte count — they did, over ``memoryview``, which
    ``utils.serialization`` also treats as body-like on this same path.
    ``memoryview`` needs ``nbytes``: ``len`` counts elements, not bytes, for a
    non-byte format.
    """
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    if isinstance(value, memoryview):
        return value.nbytes
    return None


def _is_aggregate(value: Any) -> bool:
    """Does ``value`` hold other values the caller supplied?

    ``Sized`` rather than a type list, so ``FormData`` and
    ``ImmutableMultiDict`` — what a multipart or form-encoded request actually
    produces — are covered alongside dict/list/tuple/set. ``str``/``bytes`` are
    Sized but are one value, not a container of them.
    """
    if isinstance(value, (str, bytes, bytearray, memoryview)):
        return False
    return isinstance(value, Sized)


def _withheld_input(error: Mapping[str, Any], body: Any) -> Optional[str]:
    """The placeholder for ``error``'s ``input``, or None to echo it.

    Decided entirely from the *raw* error so the caller can skip converting a
    value it is about to discard: a 20,000-key body producing 60 errors was
    walked by :func:`to_json_safe` once per error and thrown away each time.
    """
    if "input" not in error:
        return None

    raw = error.get("input")
    error_type = error.get("type")

    def _body_placeholder() -> str:
        count = _byte_count(raw)
        size = "" if count is None else f": {count} bytes"
        return f"<request body not echoed{size}>"

    # Ordered so each placeholder is the accurate one, not merely a safe one.
    # 1. The error is about the body itself, so `input` IS the body. Echoing it
    #    hands a caller's own credentials back: the form-encoded POST that
    #    motivated #1048 is exactly this shape, and on /auth/oauth/token or
    #    /auth/login the body is a refresh token or a password. Before #1048
    #    that echo could not happen — the handler crashed instead — so
    #    restoring the 422 without this would have introduced it.
    if tuple(error.get("loc") or ()) == _WHOLE_BODY_LOC:
        return _body_placeholder()

    # 2., 3. and 4. The error is about a field, but echoing `input` would
    #    disclose more than the one declared field the error is about — see the
    #    block comment above for all three shapes and the limits of this
    #    classification.
    if error_type in _NO_VALUE_AT_LOC_TYPES and _is_aggregate(raw):
        return _NO_VALUE_ECHO
    if error_type in _AGGREGATE_INPUT_TYPES and isinstance(raw, Mapping):
        return _AGGREGATE_ECHO
    if error_type in _UNDECLARED_FIELD_TYPES:
        return _UNDECLARED_ECHO

    # 5. Belt to those braces: some other error type reporting the whole body
    #    at a field-level `loc`. `body is not None` guards this rather than a
    #    sentinel, because `exc.body` is None for a GET and for a JSON `null`
    #    body — an unguarded `raw is body` would then rewrite every legitimate
    #    `input: null` into a message about a request body that is not what it
    #    was.
    if body is not None and raw is body:
        return _body_placeholder()
    return None


def sanitize_validation_error(
    error: Mapping[str, Any], body: Any = None
) -> Dict[str, Any]:
    """Make one pydantic error dict renderable, and bound its echoed input.

    Args:
        error: One entry from ``RequestValidationError.errors()``.
        body: ``exc.body``, when the caller has it. Supplying it adds the
            identity check in :func:`_withheld_input` — defence in depth for a
            body reported whole at a field-level ``loc``. The type-keyed rules
            are what catch the demonstrated cases; this is belt to those
            braces.
    """
    withheld = _withheld_input(error, body)

    # Convert without the doomed `input` when it is being withheld: it can be
    # the entire request body, and walking it only to overwrite the result is
    # the whole cost of a hostile request on this path.
    source: Mapping[str, Any] = (
        error if withheld is None else {k: v for k, v in error.items() if k != "input"}
    )
    safe = to_json_safe(source)
    if not isinstance(safe, dict):  # pragma: no cover - errors() yields dicts
        return {"msg": str(safe)}

    if withheld is not None:
        safe["input"] = withheld
        return safe

    if "input" not in safe:
        return safe

    # to_json_safe is total, so this dumps cannot raise. Measured after encoding
    # for the reason given on MAX_VALIDATION_INPUT_BYTES.
    rendered = len(json.dumps(safe["input"], ensure_ascii=False).encode("utf-8"))
    if rendered > MAX_VALIDATION_INPUT_BYTES:
        safe["input"] = (
            f"<input omitted: {rendered} bytes exceeds the "
            f"{MAX_VALIDATION_INPUT_BYTES}-byte echo budget>"
        )
    return safe


def describe_request_body(body: Any) -> Optional[str]:
    """Name the *shape* of a request body without echoing any of its content.

    What the ERROR log needs from the body is its shape, not its bytes. That is
    what the body was diagnostic for in #1048 — a form-encoded POST arriving at
    a JSON endpoint is visible as ``<bytes: 57 bytes>`` where a JSON one is
    ``<dict: 1 items>`` — and the shape is the half that carries no credential.

    Logging it verbatim was the other half of #1156: the response guard withheld
    a refresh token from the 422 while this line wrote it to an ERROR record, and
    logs are retained, aggregated and read by people who were not party to the
    request. The two channels disagreeing about whether a value was sensitive is
    what marked it as an oversight rather than a decision.

    Key names are deliberately not reported either. They would be useful (they
    are what makes a camelCase mistake obvious) and they are *usually* not
    secret — but "this part of the body is never sensitive" is exactly the
    assumption that produced #1156, and the ``validation_errors`` on the same
    record already name every offending ``loc`` (an undeclared key by its
    length).

    Containers render as ``<{type}: {n} items>`` to match how
    ``utils.serialization.to_json_safe`` summarizes a container, because both
    describe one request — ``body`` on the ERROR record, an echoed ``input`` in
    the 422 — and two spellings of the same fact invite the reader to think
    they differ.
    ``Sized`` covers ``FormData`` and ``ImmutableMultiDict`` as well as the
    builtins, which matters because form-encoded shape is the reason this
    exists at all.

    Total, like everything else on this path: it runs inside an exception
    handler, so it must not raise, and it must not copy a body of unbounded size
    just to measure it.
    """
    if body is None:
        return None
    try:
        count = _byte_count(body)
        if count is not None:
            return f"<{type(body).__name__}: {count} bytes>"
        if isinstance(body, str):
            # Characters, not bytes: encoding to count would copy the whole body.
            return f"<str: {len(body)} characters>"
        if _is_aggregate(body):
            return f"<{type(body).__name__}: {len(body)} items>"
        return f"<{type(body).__name__}>"
    except Exception:
        # Reached by anything whose __len__ raises. Not hypothetical hygiene:
        # a raise here is a 500 in place of a 422, which is #1048 exactly.
        return "<unrepresentable request body>"


def _declared_names(request: Request) -> set[str]:
    """What a validation error's ``loc`` can hold that is ours: the parts of a
    request, and every field its route's body declares, at any depth."""
    names, seen = {"body", "query", "path", "header", "cookie"}, []
    body = getattr(request.scope.get("route"), "body_field", None)
    todo = [body.field_info.annotation] if body else []
    while todo:
        kind = todo.pop()
        todo += get_args(kind)
        if isinstance(kind, type) and issubclass(kind, BaseModel) and kind not in seen:
            seen.append(kind)
            for name, field in kind.model_fields.items():
                names.add(field.alias or name)
                todo.append(field.annotation)
    return names


async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Handle FastAPI's RequestValidationError → 422.

    Distinct from :func:`validation_exception_handler` above, which handles the
    domain-layer ``ValidationException``: this one fires *before* any module
    code runs, on the request FastAPI could not bind to the endpoint's
    signature. It is registered explicitly in ``main.py`` rather than through
    :func:`get_exception_handlers`, which maps domain exceptions only.

    The invariant that matters here is that this handler **cannot raise**.
    A pydantic error's ``input`` is whatever object the framework fed to
    validation, and ``ctx`` values are likewise arbitrary; serializing them
    directly is how a well-formed 422 turned into an opaque 500 (fm#1048).
    Five request shapes did it, and only the first was diagnosed from the
    symptom:

    * a form-encoded (or any non-JSON) body on a JSON endpoint → ``input`` is
      raw ``bytes`` → TypeError;
    * a file part supplied for a scalar ``Form`` field → ``input`` is an
      ``UploadFile`` → TypeError;
    * ``NaN``/``Infinity`` in a JSON body (``json.loads`` accepts both) →
      ValueError, because Starlette renders with ``allow_nan=False``;
    * a lone surrogate in a JSON string (``"\\ud800"``) → UnicodeEncodeError at
      ``.encode("utf-8")``, from a plain ``str``;
    * anything else pydantic hands back that json cannot render.

    So the fix is not a bytes special-case — the previous handler already had a
    special-case of exactly that shape, for ``ValueError`` in ``ctx``, and this
    is the same bug one type later. :func:`to_json_safe` is total instead.

    Three ceilings bound what a 422 costs, because restoring the response is
    what makes them reachable: ``MAX_VALIDATION_INPUT_BYTES`` per echoed value,
    ``MAX_VALIDATION_ERRORS`` on the count, and no echo at all for the ``input``
    shapes :func:`_withheld_input` names — which is where the boundary of the
    #1156 guard is written down, limits included.

    The log line carries each error's ``loc`` (a body key our schema does not
    declare by its length), ``type``, pydantic's own ``msg`` and ``ctx`` (none for a
    validator's message, nor for those of pydantic's own that quote the input), and
    the raw input's length (its type when it is not
    text), never the input (case content, principles §7 rule 3), plus
    :func:`describe_request_body`'s content-free shape, and no other request
    content: ``loggable_path`` rather than ``request.url`` (which would put a
    query-string credential on an ERROR record), as every sibling handler in
    this file logs, and no ``exc.body``. Logging the body verbatim
    was the other half of fm#1156 — it put an auth endpoint's credentials in an
    ERROR record even on the requests where the response deliberately withheld
    them, and there is no redaction processor in the structlog chain to catch
    that downstream.
    """
    raw_errors = exc.errors()
    body = getattr(exc, "body", None)
    errors = [
        sanitize_validation_error(error, body)
        for error in raw_errors[:MAX_VALIDATION_ERRORS]
    ]
    if len(raw_errors) > MAX_VALIDATION_ERRORS:
        errors.append(
            {
                "type": "too_many_errors",
                "loc": ["body"],
                "msg": (
                    f"{len(raw_errors) - MAX_VALIDATION_ERRORS} further "
                    f"validation errors were not reported"
                ),
            }
        )

    declared = _declared_names(request)
    logged = []
    for e, raw in zip(errors, [*raw_errors[:MAX_VALIDATION_ERRORS], {}]):
        loc, kind = e.get("loc"), e.get("type")
        line: Dict[str, Any] = {"loc": loc, "type": kind}
        if loc and (loc[0] == "body" or kind == "extra_forbidden"):
            line["loc"] = [
                p if type(p) is int or p in declared else f"<key_len={len(str(p))}>"
                for p in loc
            ]
        if kind in _PYDANTIC_MESSAGES:
            line["msg"] = e.get("msg")
            if isinstance(e.get("ctx"), dict):
                line["ctx"] = {k: v for k, v in e["ctx"].items() if k != "input"}
        if "input" in raw:
            value = raw["input"]
            text = isinstance(value, (str, bytes, bytearray))
            line["input_len" if text else "input_type"] = (
                len(value) if text else type(value).__name__
            )
        logged.append(line)
    logger.error(
        "Validation error on %s %s: %s",
        request.method,
        loggable_path(request),
        logged,
        extra={
            "validation_errors": logged,
            "body": describe_request_body(body),
        },
    )

    return JSONResponse(
        status_code=422,
        content={"detail": "Validation error", "errors": errors},
    )
