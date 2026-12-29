"""LLM Error Handler with Retry and Recovery

Handles LLM API errors with automatic retry, exponential backoff,
and recovery strategies.

Design Reference:
- docs/architecture/investigation-engine/error-handling-and-recovery.md Section 2

Usage:
    handler = LLMErrorHandler()
    result, error = await handler.with_retry(llm_call_coroutine)
"""

import asyncio
import json
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    TypeVar,
)

from faultmaven.core.investigation.turn_budget import (
    backstop_turn_budget,
    can_afford_next_attempt,
    collect_model_failures,
    spendable_turn_budget,
)
from faultmaven.exceptions import (
    CALLER_REMEDY_CATEGORIES,
    LLM_BREAKER_SERVICE,
    LLM_CONFIG_ERROR,
    PROVIDER_AUTH_FAILED,
    PROVIDER_CIRCUIT_OPEN,
    PROVIDER_REFUSED,
    QUOTA_EXHAUSTED,
    REDACTION_LIMIT,
    REDACTION_LIMIT_DETAIL,
    TOKEN_LIMIT,
    TURN_BUDGET_EXHAUSTED,
    CircuitBreakerError,
    LLMErrorCategory,
    LLMTurnBudgetSpent,
    RawModelContentRefused,
    declared_llm_category,
    is_billing_error,
    walk_cause_chain,
)
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

T = TypeVar("T")

# WHICH failure a provider reported is decided at the PROVIDER BOUNDARY and
# travels on ``LLMException.category`` (``faultmaven.exceptions``, #509). This
# module used to carry three tuples of provider prose —
# ``CONTEXT_OVERFLOW_PHRASES``, ``_OUTPUT_TRUNCATION_PHRASES``,
# ``_PARAM_ERROR_GUARD_PHRASES`` — and match every exception that reached it
# against all three. That was wrong twice over: nine providers word errors
# differently and may reword them at any release, and the lists were applied to
# messages that never came from a provider at all (the engine's own composed
# text, a JSON decoder's complaint, a ``host:port`` that happened to contain
# "404"). The classifiers below now ASK what the failure was.
#
# Nothing here reads provider wording any more. The one text-shaped test left
# in this module, ``is_truncated_json_error``, tests a POSITION in a body the
# engine itself parsed — not a phrase, and not a provider's.


class OutputTruncationError(Exception):
    """The model's response body was cut off at the generation cap (#513).

    Raised by the caller that OWNS the cap — the engine's structured-output
    loop — because only that caller knows whether raising it is still an option.

    Typed rather than string-matched, because the two sites that observe
    truncation word it in completely unrelated ways: the provider says
    ``finishReason=MAX_TOKENS``, while CPython's JSON decoder says ``Expecting
    ',' delimiter`` or ``Unterminated string starting at``. Neither vocabulary
    covers the other, and matching on either alone is what let the failure
    retry forever without ever raising the cap.

    ``cap_reached`` names the lever that is left:

    * ``False`` — the cap was raised, so an identical retry now has room to
      finish. RETRY — unless the attempts or the turn budget are spent, in
      which case FAIL with ``TOKEN_LIMIT``, as below (#1821).
    * ``True`` — the cap is already at its ceiling; raising it again is a
      no-op, so an identical retry cannot finish. FAIL. The result carries the
      ``TOKEN_LIMIT`` code, which routes the turn to the engine's
      minimal-prompt degrade (#662): one regeneration with a minimal prompt, no
      tools and the default generation cap.
      Without that hand-off the turn spends its remaining attempts on identical
      full-size calls and then fails, breaking the NO-COLLAPSE guarantee.
    """

    def __init__(self, message: str, cap_reached: bool = False):
        super().__init__(message)
        self.cap_reached = cap_reached
        # Declares WHAT it is in the same vocabulary a provider uses (#509), so
        # the degrade metric can label it without anyone re-reading a message.
        # It has to declare rather than inherit: the engine builds this from a
        # JSON decoder's complaint as often as from a provider error, and the
        # re-raise that carries it to the degrade path is deliberately NOT
        # chained.
        self.category = LLMErrorCategory.OUTPUT_TRUNCATION


class ProviderRefusalError(Exception):
    """The provider refused a structured call, and no reduced re-issue is left
    (#1770): a response normalized to ``StopReason.CONTENT_FILTER``.

    Raised by the engine's structured-output loop, the only caller that knows
    whether the one re-issue without ``REFUSAL_OMITTED_FIELDS`` was spent. A
    refusal is not transient, so it FAILs with ``PROVIDER_REFUSED``: never a
    retry at the same size, a raised cap or the minimal-prompt degrade.
    """


def is_output_truncation_error(error: BaseException) -> bool:
    """True when a *provider* reports it cut the response at the generation cap.

    Reads the category the raiser DECLARED (#509), and only that. This one
    category is never DERIVED: a cut answer arrives as an ordinary HTTP 200
    with a short body, so no error body ever reports one, and the party that
    watched it happen is the only party that can say so. Gemini raises on
    ``finishReason=MAX_TOKENS`` from inside ``_generate()``, before any body
    exists to inspect, and passes
    ``category=LLMErrorCategory.OUTPUT_TRUNCATION``; the parse-time site has
    the body and uses the sharper positional test in
    ``is_truncated_json_error`` instead.

    The predecessor matched the literal "finishreason=max_tokens" in Gemini's
    sentence, a coupling the adapter's own comment had to warn against
    rewording. A body that merely SAYS "truncated" is now read as whatever it
    actually is — usually a rejected request, which a bigger generation cap
    cannot help.
    """
    return declared_llm_category(error) is LLMErrorCategory.OUTPUT_TRUNCATION


def is_truncated_json_error(error: BaseException, content: Any) -> bool:
    """True when *error* is a JSON parse failure caused by a body that ran out.

    Truncation is a POSITION, not a phrase. CPython's decoder never emits the
    words this code used to look for: a body cut mid-document raises
    ``Expecting ',' delimiter`` / ``Expecting ':' delimiter`` / ``Expecting
    value`` with ``pos`` at the end of the input, or ``Unterminated string
    starting at``, which by construction means the input ended inside a string
    literal. Neither ``truncated`` nor ``EOF while parsing`` ever appears, so
    the phrase test that guarded this never fired and the max_tokens ladder
    never engaged (#513).

    A document malformed in the MIDDLE — model prose, a stray comma, a bad
    literal — stops with ``pos`` well before the end. That is deliberately NOT
    truncation: a bigger generation cap cannot fix it, and letting it consume
    the truncation ladder would burn the turn's attempts on a retry that has no
    reason to differ.
    """
    if not isinstance(error, json.JSONDecodeError) or not isinstance(content, str):
        return False
    if error.msg.startswith("Unterminated string"):
        return True
    return error.pos >= len(content.rstrip())


# Reason labels for the degrade-recovery metric. Both classes reach the
# minimal-prompt recovery as TOKEN_LIMIT, but by different routes and for
# different reasons. INPUT_OVERFLOW is what that recovery targets directly.
# OUTPUT_TRUNCATION arrives once a truncation's retries stop: the max_tokens
# ladder spent (#513), or the attempt ceiling or the turn budget reached first
# (#1821). Raising the cap is the targeted fix, and shrinking the prompt is the
# fallback when the cap could not buy enough room. So a rising
# OUTPUT_TRUNCATION share means the ceiling is too low for the schemas in play,
# or that a truncation's retries are stopped first — other failures spend the
# attempts, or the turn budget runs out — not that prompts are too large.
RECOVERY_REASON_INPUT_OVERFLOW = "input_overflow"
RECOVERY_REASON_OUTPUT_TRUNCATION = "output_truncation"
RECOVERY_REASON_UNCLASSIFIED = "unclassified"

# The message on every stop that reports a truncation's ``TOKEN_LIMIT`` once
# the attempt ceiling or the turn budget stops its retries (#1821). It names the
# truncation and those two stops, not the provider: the message tracks the code.
TRUNCATION_STOP_MESSAGE = (
    "Response truncated; the attempt ceiling or the turn budget stopped the "
    "retries to finish it."
)


def classify_token_limit_reason(error: BaseException) -> str:
    """Which class of token failure *error* is, for metric labeling.

    Reads the declared category rather than re-deriving one, so the label and
    the recovery can never disagree about the same failure. ``unclassified``
    covers a pure engine ``TOKEN_LIMIT`` signal that reached the degrade path
    without a provider exception on its ``__cause__`` chain — reportable, not
    an error.
    """
    category = declared_llm_category(error)
    if category is LLMErrorCategory.CONTEXT_OVERFLOW:
        return RECOVERY_REASON_INPUT_OVERFLOW
    if category is LLMErrorCategory.OUTPUT_TRUNCATION:
        return RECOVERY_REASON_OUTPUT_TRUNCATION
    return RECOVERY_REASON_UNCLASSIFIED


# Class-name fragments naming a transport failure, for the LAST-RESORT tier of
# :meth:`LLMErrorHandler.is_retryable_error` (#509).
#
# This replaced a list of message PHRASES ("rate limit", "500", "bad gateway",
# "connection", "timeout", …). The tier it serves is reached only by an
# exception that declares no ``retryable`` anywhere on its ``__cause__`` chain
# and is not a typed engine or builtin-timeout signal — i.e. an untyped
# third-party exception. Nothing FaultMaven raises should reach it.
#
# A class NAME is API surface: ``httpx.ReadTimeout`` and
# ``redis.exceptions.TimeoutError`` are names their libraries publish and
# cannot rename without a breaking release. A message is not, which is the
# whole of #509 and the worked example in #1287 — "timed out after 30.0s"
# against a list containing ``"timeout"``, which is not a substring of "timed
# out". Under the name rule those two spellings are the same class and the
# question does not arise.
#
# Measured, and the reason the rule is by name rather than by ``isinstance``:
# ``aiohttp.ServerTimeoutError`` DOES inherit from the builtin ``TimeoutError``
# (so the type tier above already catches it), but ``httpx.TimeoutException``,
# ``httpx.ReadTimeout``, ``httpx.ConnectError``, ``redis.exceptions.TimeoutError``
# and ``redis.exceptions.ConnectionError`` inherit from NEITHER builtin, and
# declare no ``retryable``. Deleting the old phrase list without this rule
# turned every one of them from retryable to PERMANENT — a regression a
# previous review caught, and the reason ``"timeout"`` was kept in the phrase
# list at the time.
_TRANSIENT_TYPE_NAME_FRAGMENTS: Tuple[str, ...] = (
    "timeout",
    "timedout",
    "connect",  # ConnectError, ConnectionError, ClientConnectorError, …
)


def _declared_http_status(exc: BaseException) -> Optional[int]:
    """An HTTP status this exception object carries, if it carries one.

    Structural, not textual: ``aiohttp.ClientResponseError.status``,
    ``LLMException.status_code``, ``httpx.HTTPStatusError.response.status_code``.
    Reading the number off the object is what the old ``"500"``/``"502"``/…
    phrases were approximating — badly, since a ``host:port`` of ``:8404`` also
    contains one.

    Bounded to 100–599 and rejecting ``bool`` (an ``int`` subclass) so an
    unrelated attribute of the same name cannot answer, and so a ``Mock``'s
    auto-attribute — which is not an ``int`` — never does.
    """

    def _as_status(value: Any) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if 100 <= value <= 599 else None

    for attr in ("status_code", "status"):
        status = _as_status(getattr(exc, attr, None))
        if status is not None:
            return status
    response = getattr(exc, "response", None)
    if response is not None:
        for attr in ("status_code", "status"):
            status = _as_status(getattr(response, attr, None))
            if status is not None:
                return status
    return None


def _first_declaration(
    error: BaseException,
) -> Tuple[Optional[int], bool]:
    """What the first declaring cursor on the ``__cause__`` chain declared.

    The one chain rule for AUTH_FAILED and MODEL_NOT_FOUND (#2138): the first
    cursor that declares an HTTP status or ``error_code ==
    PROVIDER_AUTH_FAILED`` settles both questions, as the nearest raiser that
    saw a response. Returns ``(status, auth_failed)`` for that cursor, or
    ``(None, False)`` when no cursor declares either. Never the message text.
    """
    for cursor in walk_cause_chain(error):
        status = _declared_http_status(cursor)
        auth_failed = getattr(cursor, "error_code", None) == PROVIDER_AUTH_FAILED
        if status is not None or auth_failed:
            return status, auth_failed
    return None, False


def _transient_by_structure(error: BaseException) -> bool:
    """Last-resort retryability for an exception that declared none.

    Reads the exception's own STRUCTURE — a status it carries, or the class it
    is — walking the ``__cause__`` chain like every other classifier here. A
    status settles the question outright (5xx and 429 transient, every other
    4xx permanent) rather than continuing the walk: it is the most
    authoritative thing an undeclared exception has.
    """
    for cursor in walk_cause_chain(error):
        status = _declared_http_status(cursor)
        if status is not None:
            return status >= 500 or status == 429
        name = type(cursor).__name__.lower()
        if any(fragment in name for fragment in _TRANSIENT_TYPE_NAME_FRAGMENTS):
            return True
    return False


# Statuses a provider answers with once it has spent its own deadline: 504
# Gateway Timeout, and Cloudflare's 524 (an origin timeout, which OpenRouter
# passes through with its status).
_DEADLINE_STATUSES = (504, 524)


def is_deadline_shaped(error: BaseException) -> bool:
    """True when the failed attempt spent its deadline before failing (#1294).

    What the failure WAS, never which layer timed out: a ``TimeoutError``
    anywhere on the ``__cause__`` chain (the router's ``ExternalCallTimeout``,
    the backstop ``wait_for``), or a status saying the provider spent its own
    deadline, read off any exception that carries one (every adapter turns its
    client timeout into a 504; an untyped aiohttp/httpx 504 counts too). Such
    an attempt cost a full deadline and learned nothing, so it gets
    ``max_deadline_retries``; a prompt 5xx or a 429 was cheap to try and keeps
    ``max_retries``. By kind, not elapsed time: the handler has no per-call
    ceiling to compare against (``with_retry`` does not re-derive the router's),
    so a non-504 5xx that arrives late keeps the full ladder.
    """
    for cursor in walk_cause_chain(error):
        if isinstance(cursor, TimeoutError):
            return True
        if _declared_http_status(cursor) in _DEADLINE_STATUSES:
            return True
    return False


def spent_a_deadline(failure: BaseException) -> bool:
    """Whether one recorded send failure spent its provider a deadline (#2319).

    A cancellation (the attempt's own deadline or a ``wait_for`` cut the send), or a
    deadline-shaped failure (``is_deadline_shaped``) that is not a verdict on
    the request: an overflow or truncation 504 asks the caller to change the
    request, and says nothing about the provider.
    """
    if isinstance(failure, asyncio.CancelledError):
        return True
    return (
        is_deadline_shaped(failure)
        and declared_llm_category(failure) not in CALLER_REMEDY_CATEGORIES
    )


@contextmanager
def deadlines_spent_into(counts: Dict[str, int]) -> Iterator[None]:
    """Bind a collector around one judged model call (#2319).

    On exit, adds to ``counts``, per send key (``label/model``, the provider
    configuration the dispatch names), the recorded failures that
    spent a deadline (``spent_a_deadline``), and keeps no exception.
    """
    failures: Dict[str, List[BaseException]] = {}
    try:
        with collect_model_failures(failures):
            yield
    finally:
        for key, recorded in failures.items():
            spent = sum(map(spent_a_deadline, recorded))
            if spent:
                counts[key] = counts.get(key, 0) + spent
        failures.clear()


class ErrorAction(str, Enum):
    """Actions to take after error handling.

    Only ``RETRY`` is branched on (``with_retry``); every other outcome is
    ``FAIL``. What the failure WAS travels on ``ErrorResult.error_code``.
    """

    RETRY = "retry"
    FAIL = "fail"


@dataclass
class RetryConfig:
    """Configuration for LLM retry behavior."""

    max_retries: int = 3
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 30.0
    exponential_base: float = 2.0
    # Retries a deadline-shaped failure (``is_deadline_shaped``) gets in one
    # ladder, under ``max_retries``. One, the floor: a hung
    # provider got zero before #1287, and that was the bug. Two would cost
    # ``3T + 6`` (three paid attempts under the breaker), barely under the full
    # ladder's ``3T + 14`` (#1294), the bound on every ladder the breaker cuts.
    # A ladder with a throttle 429 (#2793) or a caller remedy (#2858) in it is
    # not cut by it at three and can pay one more attempt, which the
    # turn-budget refusal stops when it would not fit.
    max_deadline_retries: int = 1


@dataclass
class ErrorResult:
    """Result of error handling."""

    action: ErrorAction
    message: str
    error_code: Optional[str] = None
    retry_count: int = 0
    # The exception that produced this result, preserved so the caller can
    # surface its real message. Losing it turned an informative provider
    # overflow ("prompt is too long: 250000 > 200000") into an opaque engine
    # message. Callers fold this into their raised message text for
    # diagnostics; they do NOT chain it via ``raise ... from`` when a semantic
    # error_code is the authoritative signal, because a typed LLMException on
    # the __cause__ chain would override that code at the HTTP boundary. Set in
    # ``with_retry``.
    original_exception: Optional[BaseException] = None
    # The provider's typed ``LLMErrorCategory`` for the triggering exception,
    # when one declared it (#509). Relayed rather than re-derived downstream:
    # the engine re-raises WITHOUT ``raise ... from``, so the provider
    # exception is not on the resulting ``__cause__`` chain and nothing
    # downstream could recover this by walking. Set in ``with_retry``.
    category: Optional[LLMErrorCategory] = None
    # True on a RETRY granted under ``max_deadline_retries`` (#1294). The
    # function that grants a retry records its class, and ``with_retry`` counts
    # from it, so the cap and the count cannot classify one failure twice.
    deadline_retry: bool = False
    # Set on a RETRY whose failure names the code to report if the ladder
    # stops before the retry succeeds: ``TOKEN_LIMIT`` on a truncation retry
    # (#1821). ``with_retry``'s own stops report it, so the stop the engine
    # sees does not depend on which ceiling ended the ladder.
    stop_code: Optional[str] = None


class LLMErrorHandler:
    """
    Handles LLM API errors with automatic recovery.

    Features:
    - Exponential backoff for transient errors
    - Error classification (retryable vs non-retryable)
    - Fallback prompt support
    - Error tracking for patterns
    """

    def __init__(self, config: Optional[RetryConfig] = None):
        self.config = config or RetryConfig()
        self._error_counts: dict[str, int] = {}

    def is_retryable_error(self, error: Exception) -> bool:
        """Check if error is retryable.

        Four tiers, in strict precedence order:

        1. The engine's own typed truncation signal.
        2. **A DECLARED ``retryable`` flag** on any exception in the ``__cause__``
           chain. The raising code states what it knows; nothing downstream
           re-derives it. ``LLMException`` sets it from ``status_code`` per the
           4xx/5xx contract in ``faultmaven.exceptions``, and
           ``ExternalCallTimeout`` declares it directly.
        3. ``TimeoutError`` by TYPE — a deadline expiring means the call did not
           finish, which no message needs to say. This catches a bare
           ``asyncio.TimeoutError`` from any ``wait_for`` that is not wrapped
           (``str()`` on one is the EMPTY STRING, so a message-based fallback
           could never see a timeout at all).
        4. Only then :func:`_transient_by_structure` — a last resort for
           untyped third-party exceptions, reading a status they carry or the
           class they are. Never their wording (#509).

        Tier 2 replaced an ``isinstance(cursor, LLMException)`` test. Keying on
        one concrete class meant every other typed exception — including the
        timeout ``BaseExternalClient`` raises for the LLM router — fell to tier
        4 and was classified by prose. That prose said "timed out"; the phrase
        list of the day said "timeout"; a hung provider got zero retries while a
        provider's own 504 timeout got three (#1287). Tier 4 no longer reads
        prose at all, so that class of mismatch is gone rather than moved.

        The flag must be a genuine ``bool``. ``getattr`` alone would accept a
        ``Mock``'s auto-attribute (truthy — every mocked error retryable
        forever) or an unset/``None`` marker (falsy — a permanent verdict from a
        class that never made one). Anything that is not ``True``/``False`` is
        no declaration, so the walk continues past it.
        """
        # The engine's typed truncation signal: retryable exactly while raising
        # the generation cap is still an option. Checked before the declared-flag
        # walk, because the provider exception it was built from may be on the
        # chain and would answer for the wrong question.
        if isinstance(error, OutputTruncationError):
            return not error.cap_reached

        declared = self._declares_retryable(error)
        if declared is not None:
            return declared

        # A declaration outranks the type rule, so this runs only when nothing
        # on the chain declared anything.
        if any(isinstance(c, TimeoutError) for c in walk_cause_chain(error)):
            return True

        return _transient_by_structure(error)

    @staticmethod
    def _declares_retryable(error: BaseException) -> Optional[bool]:
        """The retryability the raising code DECLARED, or ``None`` if nobody did.

        Same rule as tier 2 of :meth:`is_retryable_error`: the first genuine
        ``bool`` on the ``__cause__`` chain. ``None`` means no declaration —
        never "False" — so a caller can tell "said it is permanent" from "said
        nothing", which is exactly the distinction ``handle_error`` needs in
        order to know whether prose is still allowed to decide.
        """
        for cursor in walk_cause_chain(error):
            declared = getattr(cursor, "retryable", None)
            if isinstance(declared, bool):
                return declared
        return None

    @staticmethod
    def _first_error_code(error: BaseException) -> Optional[str]:
        """The first ``error_code`` on the ``__cause__`` chain, if any."""
        for cursor in walk_cause_chain(error):
            code = getattr(cursor, "error_code", None)
            if code:
                return code
        return None

    def is_billing_error(self, error: Exception) -> bool:
        """Detect a permanent billing/quota-exhaustion failure.

        Thin wrapper over the shared ``exceptions.is_billing_error`` so the
        engine handler and other layers classify identically.
        """
        return is_billing_error(error)

    def is_auth_error(self, error: Exception) -> bool:
        """A rejected credential: the first declaring cursor (see
        :func:`_first_declaration`) carries ``PROVIDER_AUTH_FAILED`` or a
        401/403."""
        status, auth_failed = _first_declaration(error)
        return auth_failed or status in (401, 403)

    def is_model_not_found_error(self, error: Exception) -> bool:
        """A missing model: the first declaring cursor (see
        :func:`_first_declaration`) carries a 404 and not
        ``PROVIDER_AUTH_FAILED``."""
        status, auth_failed = _first_declaration(error)
        return status == 404 and not auth_failed

    def is_token_limit_error(self, error: Exception) -> bool:
        """Check if an error is a context-window overflow.

        Reads the category the provider boundary declared (#509), never the
        message. Input overflow only: the prompt is too large for the context
        window, so shrinking the prompt is the direct remedy. Output truncation is a
        different failure with a different first remedy (raise the generation
        cap) and reaches ``TOKEN_LIMIT`` once its retries stop — the ladder
        spent, the attempt ceiling or the turn budget reached (#1821) — it
        travels as ``OutputTruncationError`` and is dispatched on type.

        The two failures this must never confuse it with are both settled by
        the category rather than re-tested here. A request-shape 400 that
        merely *names* a token parameter — OpenAI's "Unsupported parameter:
        'max_tokens' is not supported with this model" — is
        ``REQUEST_REJECTED``, and the provider publishes
        ``code: unsupported_parameter`` to say so; reading it as an overflow is
        what masked the real cause as "Context too large". It would also route
        the failure, as ``TOKEN_LIMIT``, to the engine's minimal-prompt degrade,
        which regenerates with the default cap and the same rejected request
        shape, so it cannot help. A cut ANSWER is ``OUTPUT_TRUNCATION``.
        Neither can reach this branch, and neither depends on a phrase list
        being kept in step with nine providers' prose.
        """
        return declared_llm_category(error) is LLMErrorCategory.CONTEXT_OVERFLOW

    def calculate_delay(self, retry_count: int) -> float:
        """Calculate delay for next retry using exponential backoff."""
        delay = self.config.base_delay_seconds * (
            self.config.exponential_base**retry_count
        )
        return min(delay, self.config.max_delay_seconds)

    async def handle_error(
        self,
        error: Exception,
        retry_count: int = 0,
        next_attempt_seconds: float = 0.0,
        deadline_retries_spent: int = 0,
    ) -> ErrorResult:
        """
        Handle LLM API error with appropriate recovery.

        Args:
            error: The exception that occurred
            retry_count: Number of retries attempted
            next_attempt_seconds: What one more attempt is expected to cost, in
                seconds. Only consulted inside a turn with a bound deadline (see
                ``turn_budget``), where it decides whether the backoff and the
                attempt after it still fit. Defaults to 0.0, which makes the
                budget check guard the BACKOFF alone — the honest reading for a
                caller that has no cost estimate to offer.
            deadline_retries_spent: Retries already granted to deadline-shaped
                failures in this ladder (``is_deadline_shaped``);
                a deadline-shaped ``error`` is retried only while it is below
                ``max_deadline_retries``.

        Returns:
            ErrorResult with recovery action and message
        """
        # Track error for pattern detection
        error_type = type(error).__name__
        self._error_counts[error_type] = self._error_counts.get(error_type, 0) + 1

        # The router refused the call for a spent turn, before any provider
        # (#2983): the budget's own outcome, as the ladder's refusal reports it.
        if isinstance(error, LLMTurnBudgetSpent):
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="The request budget is spent. Please try again in a few minutes.",
                error_code=TURN_BUDGET_EXHAUSTED,
                retry_count=retry_count,
            )

        # Redaction withheld the text (``RedactionLimitReached``): no provider
        # was called, and the same text meets the same limit.
        if getattr(error, "error_code", None) == REDACTION_LIMIT:
            return ErrorResult(
                action=ErrorAction.FAIL,
                message=REDACTION_LIMIT_DETAIL,
                error_code=REDACTION_LIMIT,
                retry_count=retry_count,
            )

        # A refusal (#1770) is the engine's own typed signal too, and final.
        if isinstance(error, ProviderRefusalError):
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="The AI provider refused to answer this request.",
                error_code=PROVIDER_REFUSED,
                retry_count=retry_count,
            )

        # Output truncation is a typed signal the engine raised about its OWN
        # generation cap, so it is dispatched first, ahead of every classifier
        # below.
        if isinstance(error, OutputTruncationError):
            if error.cap_reached:
                # Nothing left to raise, so an identical retry cannot finish.
                # FAIL, with the same TOKEN_LIMIT code an input overflow
                # carries: that code routes the turn to the engine's
                # minimal-prompt degrade (#662), which regenerates once with a
                # minimal prompt, no tools and the default generation cap.
                return ErrorResult(
                    action=ErrorAction.FAIL,
                    message=(
                        "Response truncated at the maximum generation cap, "
                        "with no room left to raise it."
                    ),
                    error_code=TOKEN_LIMIT,
                    retry_count=retry_count,
                )
            # The cap was raised; the identical call now has room to finish.
            # If the attempt ceiling or the turn budget refuses that retry,
            # report TOKEN_LIMIT rather than a retry/budget code (#1821): the
            # engine selects its minimal-prompt degrade on that code, and
            # swapping it out here would turn a recoverable overflow into a
            # hard failure whose message blames the provider (#662's
            # NO-COLLAPSE guarantee).
            result = await self._retry_or_exhaust(
                retry_count, next_attempt_seconds, stop_code=TOKEN_LIMIT
            )
            if result.action is ErrorAction.RETRY:
                # And if a stop in with_retry ends the ladder before the
                # retry succeeds, that stop reports TOKEN_LIMIT too.
                result.stop_code = TOKEN_LIMIT
            return result

        # Permanent billing / quota exhaustion (non-retryable). The provider
        # account is out of credits or quota; retrying or waiting cannot help —
        # an operator must add credits / enable billing. Surface a clear,
        # operator-actionable message and a stable error_code so the API and UI
        # can tell the user to top up rather than uselessly retry. Checked first
        # because it must not be mistaken for a transient 429/5xx.
        if self.is_billing_error(error):
            logger.error(
                f"LLM provider billing/quota exhausted: {exception_log_name(error)}"
            )
            return ErrorResult(
                action=ErrorAction.FAIL,
                message=(
                    "FaultMaven's AI provider is out of quota or credits, so the "
                    "investigation can't continue right now. An administrator "
                    "needs to add credits or update the provider's billing plan. "
                    "Once that's done, resend your message to continue."
                ),
                error_code=QUOTA_EXHAUSTED,
            )

        # The LLM circuit breaker is open: this request never reached a
        # provider, so there is no provider status and no provider wording to
        # classify from. Dispatched on TYPE, before the prose-matching
        # classifiers below — its message ("Circuit breaker is open for
        # LLM_Providers") matches no retry phrase, so it used to fall all the
        # way through to the UNKNOWN_ERROR tail and report the one failure the
        # system understands completely as unclassified (#1287).
        #
        # Placed AFTER the billing check on purpose: the breaker latches the
        # error_code of the failure that opened it, and a quota-latched breaker
        # must keep failing as QUOTA_EXHAUSTED (the case_b639fac38fe0 chain).
        # A latched credential rejection is the same shape — permanent until an
        # operator rotates the key — so it is routed to the same terminal
        # AUTH_FAILED an unwrapped 401 gets, rather than to a transient code
        # that invites the user to resend.
        #
        # NOT retryable: the breaker's recovery window (30s) outlasts either
        # backoff ladder (2+4+8 = 14s; a deadline-shaped failure's is 2s, #1294),
        # so every retry would be spent on a breaker guaranteed to still be open.
        # At the shipped timeouts (T = 30, A = 120), a hung provider (every
        # attempt a timeout) reaches two breaker failures of three on a
        # ladder-only turn: that turn ends RETRY_EXHAUSTED, and the next
        # ladder's first attempt pays one timeout and opens the breaker, so its
        # retry lands here. A turn with tools reaches two (the tool loop's send,
        # then the ladder's one attempt, #2319), and the next turn's tool send
        # opens it. Where
        # the turn affords fewer attempts (T = 120, A = 240), each turn pays
        # fewer and the breaker opens a turn or two later. A provider that
        # fails fast (a refused connection) is status-shaped, and opens it
        # inside its first ladder.
        #
        # Tested on ``error`` itself rather than walked down ``__cause__``,
        # because on this path it arrives unwrapped and that is a property of
        # the path, not an accident: the router re-raises it bare (``except
        # Exception as e: ... raise``) and ``milestone_engine.llm_operation``
        # re-raises it bare too (its only wrap is the truncation branch, which
        # this message cannot enter). If a future wrapper is introduced between
        # them, this must become a chain walk — a wrapped breaker error would
        # otherwise silently fall back to the UNKNOWN_ERROR tail this branch
        # exists to prevent.
        # Scoped to the LLM breaker by ``service``. ``CircuitBreakerError`` is
        # raised by EVERY ``BaseExternalClient`` — ChromaDB, Redis, Presidio and
        # the runbook KB included — so an unscoped ``isinstance`` would answer a
        # ChromaDB outage with "The AI provider failed repeatedly", which is
        # both wrong and unactionable. A breaker that carries no service name
        # (an older raiser, or a hand-built one in a test) is read as the
        # LLM's: this handler wraps a model call, so it knows what it called.
        # The API boundary does not, and ``is_llm_breaker`` there reads the
        # named breaker only (#1632).
        if isinstance(error, CircuitBreakerError) and getattr(
            error, "service", None
        ) in (None, LLM_BREAKER_SERVICE):
            latched = getattr(error, "error_code", None)
            if latched == PROVIDER_AUTH_FAILED:
                logger.error(
                    f"LLM circuit breaker open on rejected credential: {exception_log_name(error)}"
                )
                return ErrorResult(
                    action=ErrorAction.FAIL,
                    message="System configuration error. Please contact support.",
                    error_code="AUTH_FAILED",
                    retry_count=retry_count,
                )
            logger.error(f"LLM circuit breaker open: {exception_log_name(error)}")
            return ErrorResult(
                action=ErrorAction.FAIL,
                message=(
                    "The AI provider failed repeatedly, so calls to it are "
                    "paused briefly to let it recover. Please try again in a "
                    "minute."
                ),
                error_code=PROVIDER_CIRCUIT_OPEN,
                retry_count=retry_count,
            )

        # Context-window overflow, ahead of the declaration gate below.
        #
        # TOKEN_LIMIT is not a permanence claim, it is a DIFFERENT RECOVERY:
        # the prompt did not fit, so shrinking it is the only thing that helps,
        # and an identical retry cannot. That holds even when the raising code
        # declared the failure retryable — a gateway can answer 5xx with
        # "context length exceeded" in the body — so the gate must not let a
        # declaration divert an overflow onto the ladder, where it would spend
        # every attempt re-sending the same oversized prompt.
        #
        # Safe to put ahead of the gate: this one reads a category the
        # PROVIDER declared about its own failure (#509), so nothing about the
        # message text — a ``host:port``, the engine's own wording, a JSON
        # decoder's complaint — can reach it. (``is_auth_error`` and
        # ``is_model_not_found_error`` read declarations too since #2138; they
        # stay behind the gate because a declared transient failure must reach
        # the ladder first.)
        if self.is_token_limit_error(error):
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="Context too large for the model's window.",
                error_code=TOKEN_LIMIT,
                retry_count=retry_count,
            )

        # A DECLARED transient failure goes straight to the ladder, ahead of
        # the auth and model-not-found classifiers below (#1287 follow-up).
        #
        # This is where "a declaration outranks prose" first had to hold.
        # Putting that rule only inside ``is_retryable_error`` was not enough:
        # ``handle_error`` then reached substring classifiers first, which
        # matched bare numbers anywhere in the message — ``is_auth_error`` on
        # "401"/"403", ``is_model_not_found_error`` on "404". Typing the
        # transport raise sites made every provider fold aiohttp's raw text
        # into the message, and that text carries ``host:port``. Measured
        # before this gate existed:
        #
        #   "…Cannot connect to host localhost:4040…"  -> MODEL_NOT_FOUND, no retry
        #   "…Cannot connect to host 10.0.0.5:8404…"   -> MODEL_NOT_FOUND, no retry
        #   "…Cannot connect to host proxy:8401…"      -> AUTH_FAILED, no retry
        #
        # all with ``retryable=True`` declared and discarded. Any local model
        # server or proxy on a port containing 404/401/403 became permanently
        # unavailable on its first connect failure.
        #
        # Since #2138 neither classifier reads the message at all: each reads
        # the first status or ``PROVIDER_AUTH_FAILED`` declared on the
        # ``__cause__`` chain, so no text can decide either code. The gate
        # stays ahead of them: a raiser that declared its failure transient is
        # retried even when its chain also carries a 4xx status.
        #
        # Only ``True`` short-circuits. A declared NON-retryable error still
        # falls through, because the classifiers below carry SEMANTICS the flag
        # does not — a 404 is MODEL_NOT_FOUND, a 401 is AUTH_FAILED, an
        # overflow is TOKEN_LIMIT — and all three are already non-retryable.
        #
        # Billing stays ahead of this: quota exhaustion is permanent whatever
        # the transport said, and ``is_billing_error`` walks the same chain.
        if self._declares_retryable(error) is True:
            return await self._retry_or_exhaust(
                retry_count,
                next_attempt_seconds,
                deadline_shaped=is_deadline_shaped(error),
                deadline_retries_spent=deadline_retries_spent,
            )

        # A configuration failure the LLM layer diagnosed for itself: no
        # provider is configured, or the registry cannot build one. Permanent
        # until an operator edits the environment, and the message already says
        # what to set — but it is not an ``LLMException``, declares no
        # ``retryable``, and matches no phrase, so it used to reach the
        # UNKNOWN_ERROR tail and surface as "LLM error (LLMProviderError): …"
        # with a Retry-After. Read the ``error_code`` its raiser already sets
        # rather than adding a fourth substring test.
        if self._first_error_code(error) == LLM_CONFIG_ERROR:
            logger.error(f"LLM configuration error: {exception_log_name(error)}")
            return ErrorResult(
                action=ErrorAction.FAIL,
                message=f"FaultMaven's AI provider is not configured: {error}",
                error_code=LLM_CONFIG_ERROR,
                retry_count=retry_count,
            )

        # Check for auth errors (non-retryable)
        if self.is_auth_error(error):
            logger.error(f"Authentication error: {exception_log_name(error)}")
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="System configuration error. Please contact support.",
                error_code="AUTH_FAILED",
            )

        # Check for model not found errors (non-retryable configuration issue)
        if self.is_model_not_found_error(error):
            logger.error(f"Model not found error: {exception_log_name(error)}")
            # Extract more details from the error for better diagnostics
            error_details = str(error)[:300]  # First 300 chars for context
            return ErrorResult(
                action=ErrorAction.FAIL,
                message=f"503 LLM service unavailable: Model not found or inaccessible. Please check LLM provider configuration. Details: {error_details}",
                error_code="MODEL_NOT_FOUND",
            )

        # Check for retryable errors
        if self.is_retryable_error(error):
            return await self._retry_or_exhaust(
                retry_count,
                next_attempt_seconds,
                deadline_shaped=is_deadline_shaped(error),
                deadline_retries_spent=deadline_retries_spent,
            )

        # Unknown error — fail fast and surface details for diagnostics.
        logger.error(
            f"Unknown LLM error (retry {retry_count}): {exception_log_name(error)}",
            exc_info=True,
        )

        error_preview = str(error)[:200]
        error_type = type(error).__name__

        return ErrorResult(
            action=ErrorAction.FAIL,
            message=f"LLM error ({error_type}): {error_preview}",
            error_code="UNKNOWN_ERROR",
            retry_count=retry_count,
        )

    async def _retry_or_exhaust(
        self,
        retry_count: int,
        next_attempt_seconds: float = 0.0,
        stop_code: Optional[str] = None,
        *,
        deadline_shaped: bool = False,
        deadline_retries_spent: int = 0,
    ) -> ErrorResult:
        """Back off and retry, or report the attempts spent.

        Shared by the string-classified retryable branch and the typed
        output-truncation signal, so a truncation retry honours the same
        ceiling and the same backoff as every other retry rather than getting
        its own budget.

        Two ceilings apply, and BOTH are checked before the backoff is slept:
        the configured attempt count, and — inside a turn that bound a deadline
        — what is left of the turn budget. The second one has to be checked
        *here*, before ``asyncio.sleep``, because the backoff is itself part of
        what the ladder spends: deciding after the sleep would already have
        burnt 2, 4 or 8 seconds of a budget that could not afford them.

        The attempt count has two caps (#1294). ``max_retries`` bounds every
        ladder; a ``deadline_shaped`` failure is also stopped once
        ``deadline_retries_spent`` reaches ``max_deadline_retries``, with the
        same ``RETRY_EXHAUSTED`` a spent full ladder reports.

        ``stop_code`` lets a caller name the code to report whenever this
        function stops the ladder: on the attempt ceiling or the turn budget,
        with ``TRUNCATION_STOP_MESSAGE``. Only the truncation branch passes one:
        its recovery is the engine's minimal-prompt degrade, which is selected
        by ``TOKEN_LIMIT`` on the raised error, and reporting a
        retry/budget/availability code there would silently disable the
        NO-COLLAPSE recovery (#662) instead of degrading — whichever ceiling
        stopped it (#1821). Of the attempt ceiling's two caps only
        ``max_retries`` can stop a truncation: a truncation is never
        deadline-shaped, so the deadline cap never applies to it.
        """
        # The cap that governs this failure's class, for the check and the logs.
        if deadline_shaped:
            granted, cap = deadline_retries_spent, self.config.max_deadline_retries
        else:
            granted, cap = retry_count, self.config.max_retries
        if retry_count >= self.config.max_retries or granted >= cap:
            if stop_code is not None:
                return ErrorResult(
                    action=ErrorAction.FAIL,
                    message=TRUNCATION_STOP_MESSAGE,
                    error_code=stop_code,
                    retry_count=retry_count,
                )
            return ErrorResult(
                action=ErrorAction.FAIL,
                message="LLM service temporarily unavailable. Please try again in a few minutes.",
                error_code="RETRY_EXHAUSTED",
                retry_count=retry_count,
            )

        delay = self.calculate_delay(retry_count)

        # A bounded operation must not begin a step it cannot finish inside its
        # own bound. Being cancelled mid-attempt by the turn-wide wait_for
        # discards the classification this handler exists to produce, and the
        # caller gets an opaque 504 instead of the honest 503 + Retry-After
        # (#1278, #1292).
        spendable = spendable_turn_budget()
        if not can_afford_next_attempt(spendable, delay, next_attempt_seconds):
            # WHICH verdict this is depends on whether the budget actually cost
            # the caller a provider attempt.
            #
            # Refusing the ladder's LAST iteration costs nothing that could have
            # changed the answer: by then every attempt the retry policy allows
            # has been made and failed. Reporting a budget problem there sends
            # the operator to GET /admin/config/status, which — on a
            # configuration whose ladder genuinely fits — tells them the
            # timeouts are coherent. That is a diagnostic dead end, and the
            # honest verdict is the ordinary one: the provider failed every
            # attempt.
            #
            # Refusing an EARLIER iteration is different: attempts that could
            # have succeeded were not made, the two timeouts are the reason, and
            # the config-status remediation is exactly right.
            #
            # The test is structural — the ladder's own length — and deliberately
            # NOT a question about the circuit breaker. The handler holds no
            # breaker reference and cannot observe its state; claiming
            # PROVIDER_CIRCUIT_OPEN here would assert something unverified, and
            # would collide with the genuine open-breaker path, which reports
            # that code because it actually ASKED and got CircuitBreakerError.
            #
            # The class's own cap was settled by the early return above, so a
            # retry refused here is one its class still grants, and the
            # structural test alone decides (#1294). A hung provider whose ONE
            # retry is refused lost a paid attempt; measuring against
            # ``max_deadline_retries`` would read ``1 < 1`` there.
            lost_a_provider_attempt = retry_count + 1 < self.config.max_retries
            code = (
                stop_code
                if stop_code is not None
                else (
                    TURN_BUDGET_EXHAUSTED
                    if lost_a_provider_attempt
                    else "RETRY_EXHAUSTED"
                )
            )
            logger.warning(
                "Turn budget cannot afford retry %d/%d: %.1fs spendable, "
                "%.1fs backoff + %.1fs estimated attempt. Reporting %s now "
                "rather than being cancelled mid-attempt.",
                granted + 1,
                cap,
                spendable,
                delay,
                next_attempt_seconds,
                code,
            )
            return ErrorResult(
                action=ErrorAction.FAIL,
                # The message tracks the code. Telling an operator "the request
                # budget is spent" while reporting RETRY_EXHAUSTED would put
                # back, in prose, the same misdirection this branch removes
                # from the code.
                message=(
                    TRUNCATION_STOP_MESSAGE
                    if stop_code is not None
                    else (
                        "LLM service temporarily unavailable and the request "
                        "budget is spent. Please try again in a few minutes."
                        if lost_a_provider_attempt
                        else "LLM service temporarily unavailable. Please try "
                        "again in a few minutes."
                    )
                ),
                error_code=code,
                retry_count=retry_count,
            )

        shape = "deadline-shaped " if deadline_shaped else ""
        logger.info(
            f"Retryable {shape}error, waiting {delay:.1f}s before retry {granted + 1}/{cap}"
        )
        await asyncio.sleep(delay)

        return ErrorResult(
            action=ErrorAction.RETRY,
            message=f"Transient error. Retrying ({granted + 1}/{cap})...",
            retry_count=retry_count + 1,
            deadline_retry=deadline_shaped,
        )

    async def with_retry(
        self,
        operation: Callable[[], Awaitable[T]],
        prior_deadlines: Mapping[str, int] = MappingProxyType({}),
        first_attempt_seconds: Optional[float] = None,
    ) -> Tuple[Optional[T], Optional[ErrorResult]]:
        """
        Execute operation with automatic retry on transient errors.

        Inside a turn that bound a deadline (``turn_budget.bind_turn_deadline``,
        applied by the route that also applies the turn-wide ``asyncio.wait_for``)
        the ladder is budgeted against it two ways:

        * **Every attempt is CLAMPED** to what is left of the turn. This is what
          makes the invariant unconditional — the ladder physically cannot run
          past the deadline and be cancelled mid-attempt, whatever the provider
          timeout is configured to and however wrong the estimate below is.
        * **A retry is REFUSED** when the backoff plus another attempt of the
          worst cost observed so far would not fit. This is the efficiency half:
          without it the ladder would keep starting ever-shorter clamped attempts
          and still spend the entire turn budget before answering, which is the
          two-minute wait #1278 reported.

        The worst OBSERVED attempt cost is used as the estimate rather than the
        configured LLM request timeout, because the handler would otherwise have
        to re-derive the router's per-provider timeout resolution and could drift
        from it. It is also self-calibrating in the right direction: a provider
        failing fast (a 503 in 200ms) keeps every retry affordable, while a
        provider that hangs is estimated at the full hang and stops the ladder.

        Outside a bound turn every one of these checks is inert — the budget
        reads ``None``, nothing is clamped and nothing is refused — which is the
        behaviour direct-call tests, background jobs and the CLI already had.

        A deadline-shaped failure (``is_deadline_shaped``) is retried at most
        ``max_deadline_retries`` times in this ladder; every other retryable
        failure keeps the ``max_retries`` ladder (#1294).

        ``prior_deadlines`` is what the turn's tool loop handed off: the
        deadlines its failing send spent, by provider configuration (the
        dispatch's ``label/model`` key, #2319). A failed attempt counts toward
        this ladder's deadline cap the least ``prior_deadlines`` holds for the
        providers that SPENT A DEADLINE in that attempt (``spent_a_deadline``);
        a provider that failed it fast, with a status error, is not among them,
        and an attempt where none spent one counts nothing extra. So a provider
        that hung in the tool loop is not granted that retry again, and a
        failure on another provider configuration never spends it. Empty,
        every attempt counts exactly as it always has.

        ``first_attempt_seconds`` is what the tool loop measured for the first
        send of an iteration whose cut call's retry the turn could not afford
        (#3238), or whose schema-tool arguments did not parse (#3609), passed
        only when this ladder sends to the same receiver. The first attempt is
        not started unless it fits too: it redraws the answer from that
        receiver at the same cap and thinking control, without tools, so that
        send's duration is the best estimate of its cost, though the redraw
        might have finished sooner. Refused, the ladder ends
        ``TURN_BUDGET_EXHAUSTED`` at once instead of spending the rest of the
        turn on an attempt clamped short of it.
        ``None``, the first attempt always starts.

        Args:
            operation: Async operation to execute
            prior_deadlines: Deadlines already spent, by send key
            first_attempt_seconds: An estimate of the least the first attempt costs

        Returns:
            Tuple of (result, error_result) where result is None if all attempts failed
        """
        retry_count = 0
        deadline_retries_spent = 0
        last_error_result: Optional[ErrorResult] = None
        # Worst attempt cost seen in THIS ladder. Local, not instance state: one
        # handler serves every turn in the process, so an instance attribute
        # would leak one case's hung provider into another case's budgeting.
        worst_attempt_seconds = 0.0

        if first_attempt_seconds is not None and not can_afford_next_attempt(
            spendable_turn_budget(), 0.0, first_attempt_seconds
        ):
            logger.warning(
                "Turn budget cannot fit a first attempt of %.1fs; not starting it.",
                first_attempt_seconds,
            )
            return None, ErrorResult(
                action=ErrorAction.FAIL,
                message=(
                    "The request budget left cannot fit another answer. Please "
                    "try again in a few minutes."
                ),
                error_code=TURN_BUDGET_EXHAUSTED,
                retry_count=0,
            )

        while retry_count <= self.config.max_retries:
            spendable = spendable_turn_budget()
            if spendable is not None and spendable <= 0:
                # No room even to start. Reached when an earlier ladder in the
                # same turn has already spent the budget — #1278's "each
                # subsequent call in the turn starts its own retry ladder".
                logger.warning(
                    "Turn budget spent (%.1fs); not starting an LLM attempt.",
                    spendable,
                )
                # After a granted retry that named its stop code, that code
                # (#1821); otherwise the budget's own.
                exhausted = self._granted_stop(
                    last_error_result, retry_count
                ) or ErrorResult(
                    action=ErrorAction.FAIL,
                    message=(
                        "The request budget is spent. Please try again in a "
                        "few minutes."
                    ),
                    error_code=TURN_BUDGET_EXHAUSTED,
                    retry_count=retry_count,
                )
                # A FRESH result, never ``last_error_result``. Reaching here
                # after an attempt means the last result was a RETRY, and a
                # RETRY carries no ``error_code`` — returning it would hand the
                # HTTP boundary a ``None`` code, which is not in
                # ``_RETRYABLE_ENGINE_CODES`` and falls through to a bare 500.
                # The provider's own wording is kept for diagnostics, which is
                # the only part of the earlier result worth carrying.
                if last_error_result is not None:
                    exhausted.original_exception = last_error_result.original_exception
                return None, exhausted

            started = time.monotonic()
            # This attempt's deadline-spending failures, by send key.
            attempt_deadlines: Dict[str, int] = {}
            try:
                # BACKSTOP only. Each attempt of a router-borne walk is already
                # bounded by its own deadline (ProviderRegistry.route_request,
                # #2983), clamped to the spendable budget, which expires ~0.75s
                # earlier (see TURN_BUDGET_BACKSTOP_RESERVE_SECONDS) and leaves
                # the failure on the path that records a circuit-breaker
                # failure. This wrapper exists for the paths that reach a
                # provider WITHOUT the router; when it fires it cancels the
                # coroutine, which no handler below can observe.
                backstop = backstop_turn_budget()
                with deadlines_spent_into(attempt_deadlines):
                    if backstop is None:
                        result = await operation()
                    else:
                        result = await asyncio.wait_for(operation(), timeout=backstop)
                return result, None
            except RawModelContentRefused:
                # A refusal is a programming error, never a fallback (#1998).
                raise
            except Exception as e:
                worst_attempt_seconds = max(
                    worst_attempt_seconds, time.monotonic() - started
                )
                error_result = await self.handle_error(
                    e,
                    retry_count,
                    worst_attempt_seconds,
                    deadline_retries_spent=deadline_retries_spent
                    + min(
                        (prior_deadlines.get(key, 0) for key in attempt_deadlines),
                        default=0,
                    ),
                )
                # Preserve the triggering exception so the caller can surface its
                # real message (see ErrorResult.original_exception — callers fold
                # it into their message text, deliberately NOT onto __cause__).
                error_result.original_exception = e
                error_result.category = declared_llm_category(e)
                last_error_result = error_result

                if error_result.action == ErrorAction.RETRY:
                    retry_count = error_result.retry_count
                    # Counted from the grant, which recorded its class.
                    deadline_retries_spent += error_result.deadline_retry
                    continue

                else:
                    # Non-retryable error
                    return None, error_result

        return None, (
            self._granted_stop(last_error_result, retry_count) or last_error_result
        )

    @staticmethod
    def _granted_stop(
        last: Optional[ErrorResult], retry_count: int
    ) -> Optional[ErrorResult]:
        """The stop a granted retry named, or ``None`` if it named none (#1821).

        ``last`` is the RETRY the ladder granted before stopping. When it
        carries a ``stop_code``, the stop reports that code with
        ``TRUNCATION_STOP_MESSAGE``, keeping the failure's category for the
        degrade metric.
        """
        if last is None or last.stop_code is None:
            return None
        return ErrorResult(
            action=ErrorAction.FAIL,
            message=TRUNCATION_STOP_MESSAGE,
            error_code=last.stop_code,
            retry_count=retry_count,
            category=last.category,
        )

    def get_error_summary(self) -> dict:
        """Get summary of errors encountered."""
        return {
            "error_counts": dict(self._error_counts),
            "total_errors": sum(self._error_counts.values()),
        }
