"""
Base provider interface for LLM providers.

This module defines the abstract base class that all LLM providers must implement,
ensuring consistent behavior and configuration across all provider implementations.
"""

import asyncio
import json
import logging
import math
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, AsyncIterator, Dict, FrozenSet, List, Mapping, Optional

from faultmaven.core.investigation.turn_budget import spendable_turn_budget
from faultmaven.exceptions import is_billing_quota_error
from faultmaven.infrastructure.base_client import remaining_call_time

# Import structured output capability system
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
    StructuredOutputStrategy,
    create_strategy_for_capability,
)

# The keywords ``LLMRouter.route`` accepts, in four groups by what happens to
# them. Together they are the ONE place the router's call surface is declared:
# a provider's ``_merge_extra_kwargs`` discards ``ROUTER_LEVEL_KWARGS``, and
# ``tests/unit/infrastructure/llm/test_router_knobs_never_reach_a_provider.py``
# pins that the union is exactly ``route()``'s signature, so a new parameter
# cannot be added to the router without being classified here.
#
# ROUTER-CONSUMED: used by the router layer (``route()``, or the registry's
# ``route_request`` for ``provider_override``) and never forwarded to a
# provider on a routed call. Only a caller that sends to a concrete provider
# directly (``dispatch.send_to_model``) can hand them to one, and
# ``milestone_engine`` does: with ``DA_PROVIDER`` set it binds a concrete
# provider (#2002). The dispatch reports them (#1998).
ROUTER_CONSUMED_KWARGS: FrozenSet[str] = frozenset(
    {
        "case_id",
        "conversion_id",
        "bypass_cache",
        "store_in_cache",
        "provider_override",
        "data_type",
    }
)

# FORWARDED-KNOB: forwarded by the router to the provider's ``_generate()``,
# which translates or pops them (OpenAI/Gemini translate ``reasoning_intent``,
# Anthropic and OpenAI GPT-5.6+ act on ``cache_prompt`` with breakpoints,
# llama.cpp sends it under its own name). They are not request fields in general, so a provider that
# does not translate one must not send it.
FORWARDED_KNOB_KWARGS: FrozenSet[str] = frozenset(
    {
        "cache_prompt",
        "reasoning_intent",
        "min_output_tokens",
    }
)

# Everything ``_merge_extra_kwargs`` discards. A provider that genuinely
# consumes one of these pops it BEFORE the merge.
ROUTER_LEVEL_KWARGS: FrozenSet[str] = ROUTER_CONSUMED_KWARGS | FORWARDED_KNOB_KWARGS

# PROVIDER-API: the other ``route()`` parameters, forwarded to the provider's
# ``_generate()`` (``prompt`` is its own parameter and not listed). They are the
# generic request vocabulary, not a promise about any one wire format: they
# are request fields for the chat/completions-style APIs, while a transport
# without that field names (llama.cpp ``/completion`` takes a prompt, not
# ``messages``/``tools``/``tool_choice``; Ollama ``/api/chat`` takes
# ``messages`` but its transport here sends no tools) translates, drops or
# refuses them itself. A key the caller left at ``None`` is
# "not given", never a value to send.
PROVIDER_API_KWARGS: FrozenSet[str] = frozenset(
    {
        "model",
        "max_tokens",
        "temperature",
        "tools",
        "tool_choice",
        "response_format",
        "messages",
    }
)

# PROVIDER-OPTION: keywords a provider reads by name that the router never
# passes — only a direct send (``dispatch.send_to_model``) can. Disjoint from
# the three groups above.
PROVIDER_OPTION_KWARGS: FrozenSet[str] = frozenset(
    {
        "system",  # Anthropic; content, checked as such (CONTENT_KWARGS)
        "preamble",  # Cohere; content, checked as such (CONTENT_KWARGS)
        "reasoning_effort",  # OpenAI family
        "stop_sequences",  # Anthropic, Gemini; content (CONTENT_LIST_KWARGS)
        "top_p",  # Gemini
        "top_k",  # Gemini
        "safety_settings",  # Gemini
        "strict_tools",  # Cohere
        "stream",  # Cohere
        "timeout",  # Fireworks
    }
)

# The closed set ``dispatch.send_to_model`` accepts beyond ``prompt``: what the
# router forwards plus what an adapter's ``_generate`` reads by name (#1998).
# Anything else — ``ROUTER_CONSUMED_KWARGS`` included, which a routed call
# never forwards — is reported at the dispatch, because the adapters that merge
# leftover keywords into the request body would otherwise send it.
GENERATE_KWARGS: FrozenSet[str] = (
    FORWARDED_KNOB_KWARGS | PROVIDER_API_KWARGS | PROVIDER_OPTION_KWARGS
)

# DISPATCH-CONSUMED: forwarded by the router and used up by the dispatch, so no
# adapter receives it: the reply schema as prompt text (#3726).
DISPATCH_CONSUMED_KWARGS: FrozenSet[str] = frozenset({"schema_text"})

#: The keywords that carry text to the model: minted ``ModelText`` only.
CONTENT_KWARGS = ("system", "preamble", "schema_text")

#: The keywords that carry a list of text to the model: every element a minted
#: ``ModelText`` (a literal through ``non_case_text``), as for ``system``.
CONTENT_LIST_KWARGS = ("stop_sequences",)


class StopReason(str, Enum):
    """Why the model stopped generating, normalised across nine provider APIs.

    Every provider reports this and every provider words it differently —
    OpenAI ``finish_reason: "length"``, Anthropic ``stop_reason: "max_tokens"``,
    Gemini ``finishReason: "MAX_TOKENS"``, Ollama ``done_reason: "length"``,
    llama.cpp a ``stopped_limit`` boolean. Consumers must never match on those
    strings: a normalised enum is the single vocabulary, and the raw value is
    only ever read by the provider that produced it.

    ``UNKNOWN`` is a real state, not a synonym for "finished normally". A
    response we did not parse a reason out of lands here, as does any finish
    value newer than the alias table below. Collapsing
    it into "not truncated" would make every ``if response.is_truncated`` check
    fail open — silently reporting a cut body as complete, which is exactly the
    defect this field exists to close.

    ``CONTENT_FILTER`` is deliberately distinct from ``MAX_TOKENS``. Both cut
    the body short, but the recovery is opposite: retrying a length-stop with a
    bigger budget is correct, retrying a safety block with a bigger budget just
    spends money to be refused again.
    """

    STOP = "stop"  # Model finished on its own (or hit a stop sequence)
    MAX_TOKENS = "max_tokens"  # Output cut at the generation cap — INCOMPLETE
    CONTENT_FILTER = "content_filter"  # Blocked by its safety layer, or refused
    TOOL_CALLS = "tool_calls"  # Stopped to hand control back for a tool call
    UNKNOWN = "unknown"  # No signal parsed — NOT a claim that it completed


# Raw provider spellings → normalised reason. Keys are lowercased before lookup.
#
# One shared table rather than a map per provider because the vocabularies are
# disjoint: no provider spells "length" to mean anything but the output cap, and
# no two providers use the same token for different reasons. A single table is
# therefore unambiguous, and it means a new provider usually needs no new
# mapping code at all.
_STOP_REASON_ALIASES: Dict[str, "StopReason"] = {
    # Natural completion
    "stop": StopReason.STOP,
    "stop_sequence": StopReason.STOP,
    "end_turn": StopReason.STOP,  # Anthropic
    "complete": StopReason.STOP,  # Cohere v2
    "eos_token": StopReason.STOP,  # HuggingFace TGI
    "eos": StopReason.STOP,
    # Output cap reached — the body is INCOMPLETE
    "length": StopReason.MAX_TOKENS,  # OpenAI-family, Ollama done_reason
    "max_tokens": StopReason.MAX_TOKENS,  # Anthropic, Cohere v2, Gemini
    "max_length": StopReason.MAX_TOKENS,  # HuggingFace TGI
    "stopped_limit": StopReason.MAX_TOKENS,  # llama.cpp
    "model_length": StopReason.MAX_TOKENS,  # vLLM
    # Safety / policy block — NOT truncation, do not retry bigger
    "content_filter": StopReason.CONTENT_FILTER,  # OpenAI-family
    "safety": StopReason.CONTENT_FILTER,  # Gemini
    "recitation": StopReason.CONTENT_FILTER,  # Gemini
    "prohibited_content": StopReason.CONTENT_FILTER,  # Gemini
    "blocklist": StopReason.CONTENT_FILTER,  # Gemini
    # Gemini's "blocked for a reason it did not name" — still a block, and the
    # Gemini provider treated it as one before this table existed.
    "block_reason_unspecified": StopReason.CONTENT_FILTER,
    "spii": StopReason.CONTENT_FILTER,  # Gemini
    "image_safety": StopReason.CONTENT_FILTER,  # Gemini
    "refusal": StopReason.CONTENT_FILTER,
    # Handing control back for a tool call
    "tool_calls": StopReason.TOOL_CALLS,  # OpenAI-family
    "tool_call": StopReason.TOOL_CALLS,  # Cohere v2
    "tool_use": StopReason.TOOL_CALLS,  # Anthropic
    "function_call": StopReason.TOOL_CALLS,
}


def normalize_stop_reason(raw: Any) -> StopReason:
    """Map a provider's raw stop/finish value onto :class:`StopReason`.

    Anything unrecognised — including ``None``, an empty string, and a value a
    provider added after this table was written — becomes ``UNKNOWN`` rather
    than ``STOP``. Guessing "it finished" from silence is the failure mode the
    enum exists to prevent.
    """
    if raw is None:
        return StopReason.UNKNOWN
    if isinstance(raw, StopReason):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return StopReason.UNKNOWN
    return _STOP_REASON_ALIASES.get(text, StopReason.UNKNOWN)


def choice_stop_reason(choice: Dict[str, Any]) -> StopReason:
    """The stop reason of one OpenAI-shaped ``choices[]`` entry.

    A refusal is stated in ``message.refusal``, not in ``finish_reason``, which
    stays ``"stop"`` beside an empty body (#2694). Read alone, the finish field
    hands the refusal on as a natural stop with nothing in it. A message that
    carries tool calls is not a refusal, whatever else it says.
    """
    message = choice.get("message") or {}
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal and not message.get("tool_calls"):
        return StopReason.CONTENT_FILTER
    return normalize_stop_reason(choice.get("finish_reason"))


def extract_provider_error_code(body: Any) -> Optional[str]:
    """The machine-readable error code from a provider's error response body.

    The counterpart to :func:`normalize_stop_reason` for the failure path
    (#509): every provider publishes a code and every provider nests it
    somewhere different, so the extraction lives here once and the nine
    adapters each pass the result to ``LLMException(provider_error_code=...)``,
    where :func:`faultmaven.exceptions.classify_llm_error` turns it into a
    typed category.

    Shapes handled, in the order they are preferred:

    * ``{"error": {"code": "context_length_exceeded"}}`` — OpenAI, Groq,
      Fireworks, OpenRouter, vLLM's OpenAI-compatible surface.
    * ``{"error": {"status": "RESOURCE_EXHAUSTED"}}`` — Google/Gemini. Its
      sibling ``code`` is the HTTP status as an INTEGER, which is why numeric
      values are skipped rather than stringified: "400" is not an error code,
      and admitting it would let the code tier answer for every 400.
    * ``{"error": {"type": "overloaded_error"}}`` — Anthropic, and the OpenAI
      family's coarser fallback when ``code`` is absent.
    * ``{"type": "BadRequestError"}`` / ``{"code": "..."}`` at top level —
      vLLM and Ollama.

    Returns ``None`` for a body that is not JSON, not an object, or carries no
    string code — Cohere's ``{"message": "..."}`` is the shipped example.
    ``None`` means "no machine signal", which is what makes the wording tier
    downstream reachable; it is never confused with a code that says nothing.
    """
    if not isinstance(body, str) or not body.strip():
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    containers = []
    error_obj = parsed.get("error")
    if isinstance(error_obj, dict):
        containers.append(error_obj)
    containers.append(parsed)

    for container in containers:
        for key in ("code", "status", "type"):
            value = container.get(key)
            # ``bool`` is an ``int`` subclass; both are HTTP-status-shaped
            # noise here, not codes.
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


# How a provider's 429 is waited out at the provider boundary (#2793): the one
# policy every provider's POST uses, through ``post_waiting_out_rate_limits``.
# Re-sends after a 429 per POST, at most; the next 429 is raised. A call that
# POSTs more than once (a #510 or temperature re-send) can wait more in total.
RATE_LIMIT_MAX_RETRIES = 2
# The longest single wait taken; a provider asking for longer is raised at once.
RATE_LIMIT_MAX_WAIT_SECONDS = 20.0
# The first wait when the 429 names none, doubled per further attempt (2 s, 4 s).
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 2.0
# A wait is taken only when this many times it is less than what is left of each
# bound deadline: the re-send gets at least as long as the wait.
RATE_LIMIT_DEADLINE_FACTOR = 2.0

_rate_limit_logger = logging.getLogger(__name__)


def _finite_seconds(value: str, scale: float = 1.0) -> Optional[float]:
    """``value`` as non-negative seconds, or ``None`` when it is not a finite
    number (unreadable, ``nan`` or ``inf``)."""
    try:
        seconds = float(value) / scale
    except ValueError:
        return None
    return max(seconds, 0.0) if math.isfinite(seconds) else None


def _retry_after_seconds(headers: Mapping[str, str]) -> Optional[float]:
    """The wait a 429's headers ask for, or ``None`` when they name none.

    ``retry-after-ms`` (Azure, OpenAI) first, then ``retry-after`` as seconds or
    as the HTTP-date RFC 9110 also allows. An unreadable or non-finite value
    names nothing.
    """
    millis = headers.get("retry-after-ms")
    if millis is not None:
        seconds = _finite_seconds(millis, 1000.0)
        if seconds is not None:
            return seconds
    value = headers.get("retry-after")
    if value is None:
        return None
    seconds = _finite_seconds(value)
    if seconds is not None:
        return seconds
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


def rate_limit_wait(headers: Mapping[str, str], attempt: int) -> Optional[float]:
    """Seconds to wait before re-sending after a 429, or ``None`` to raise now.

    ``attempt`` is the number of waits already taken for this POST. The wait
    is the one the headers ask for, else ``RATE_LIMIT_DEFAULT_WAIT_SECONDS``
    doubled per attempt. ``None`` after ``RATE_LIMIT_MAX_RETRIES`` waits for
    this POST, for a wait over ``RATE_LIMIT_MAX_WAIT_SECONDS``, and for a wait
    that ``RATE_LIMIT_DEADLINE_FACTOR`` times is not less than what is left of
    the enclosing ``call_external`` call (``remaining_call_time``) or of a bound
    turn (``spendable_turn_budget``). The call's deadline bounds all of its
    waits, across every POST it makes.
    """
    if attempt >= RATE_LIMIT_MAX_RETRIES:
        return None
    wait = _retry_after_seconds(headers)
    if wait is None:
        wait = RATE_LIMIT_DEFAULT_WAIT_SECONDS * 2**attempt
    if wait > RATE_LIMIT_MAX_WAIT_SECONDS:
        return None
    for remaining in (remaining_call_time(), spendable_turn_budget()):
        if remaining is not None and not RATE_LIMIT_DEADLINE_FACTOR * wait < remaining:
            return None
    return wait


@asynccontextmanager
async def post_waiting_out_rate_limits(
    session: Any, url: str, **kwargs: Any
) -> AsyncIterator[Any]:
    """``session.post(url, **kwargs)``, re-sent after each 429 ``rate_limit_wait``
    allows a wait for. Yields the first response it does not wait out, which
    may be a 429 for the caller to raise. A quota-exhaustion 429 is yielded at
    once: no wait adds credits. The connection is released before each wait.
    """
    attempt = 0
    while True:
        async with session.post(url, **kwargs) as response:
            wait = None
            if response.status == 429:
                # aiohttp caches the body, so the caller's own read still works.
                text = await response.text()
                if not is_billing_quota_error(
                    text, 429, extract_provider_error_code(text)
                ):
                    wait = rate_limit_wait(response.headers, attempt)
            if wait is None:
                yield response
                return
        _rate_limit_logger.warning(
            "Provider answered 429 for %s; waiting %.2fs before re-send %d of %d",
            url.split("?", 1)[0],
            wait,
            attempt + 1,
            RATE_LIMIT_MAX_RETRIES,
        )
        await asyncio.sleep(wait)
        attempt += 1


class ReasoningIntent(str, Enum):
    """What a call needs from hidden reasoning, declared by the CALLER (#1118).

    Before this existed, providers inferred the reasoning decision from the
    call's *shape* (tools present / ``response_format`` / plain chat). Shape is
    a proxy for purpose, and a coarse one: of two calls of one shape, one can be
    grounded extraction and the other inference over candidate causes, and the
    provider cannot tell them apart from shape alone.

    The vocabulary is deliberately semantic, not a raw effort level.
    ``reasoning_effort`` is OpenAI's word, ``thinkingLevel`` is Gemini's,
    Anthropic partitions a ``thinking`` budget — a caller in a tool module has
    no business knowing which provider it landed on. Each provider translates
    the intent into its own mechanism, and the mapping can change per provider
    without touching a single call site.

    Layering: caller intent is a REQUEST; provider/model hard constraints are
    the override (e.g. gpt-5.6 rejects function tools alongside reasoning on
    /chat/completions — that call runs with reasoning off no matter what the
    caller asked). An intent that cannot be honoured is logged, never silently
    dropped, so "I asked for reasoning and did not get it" is diagnosable.

    ``None`` (the parameter's default, not an enum member) preserves the
    shape-based per-provider defaults exactly — existing callers see no change.
    """

    # Grounded transformation of context supplied in the prompt ("answer
    # strictly from the provided documents"). Hidden reasoning adds little and
    # competes with the answer for one shared token budget — translate to the
    # provider's minimum reasoning.
    EXTRACTION = "extraction"

    # Reasoning over candidates (hypothesis generation, causal analysis).
    # Reasoning is welcome — translate to the provider's default/moderate
    # reasoning where the model allows it. Declared by the tool-less
    # single-shot diagnostic call (fm#1116, ``milestone_engine``), which is
    # what #1116's experiment answered: a turn with nothing to search reasons
    # at zero on the tool loop, and diagnosis is reasoning over candidates.
    # It is the one shipped site that asks for MORE reasoning, so it must also
    # declare ``min_output_tokens`` — the router refuses the pair otherwise.
    INFERENCE = "inference"

    @classmethod
    def coerce(cls, value: Any) -> Optional["ReasoningIntent"]:
        """Normalise ``None`` / a member / the string spelling to a member.

        Every consumer compares with ``is`` against a member, so a raw string
        that reaches a comparison evaluates ``False`` and the intent is
        silently ignored — no exception, no log, the declaration simply lost.
        The router normalises, but providers are reached directly too
        (``milestone_engine`` binds a concrete provider; ``admin_config``
        tests connections), so each entry point coerces through here rather
        than re-implementing the check. ``cls(member) is member`` for a
        str-enum, so this is idempotent, and an unknown spelling raises
        ``ValueError`` at the boundary that introduced it.
        """
        if value is None:
            return None
        return cls(value)


@dataclass
class ToolCall:
    """Tool/function call from LLM.

    `provider_metadata` carries opaque provider-specific artifacts that must
    round-trip with the tool call across turns — e.g. Gemini 3.x's
    `thought_signature`, Anthropic's thinking-block signatures, or OpenAI
    Responses-API reasoning IDs. Stays `None` for providers that don't emit
    such artifacts (Gemini 2.5, OpenAI Chat Completions, all non-reasoning
    models). Provider serializers ignore the field when absent — zero
    behavior change for existing flows.
    """

    id: str
    type: str  # "function"
    function: Dict[str, Any]  # {"name": "...", "arguments": "..."}
    provider_metadata: Dict[str, Any] | None = None


@dataclass
class NormalizedResponse:
    """
    Normalized LLM response with validity checking.

    This replaces the old confidence-based system with explicit validity checks.
    Provider layer determines if response is actionable; orchestration layer
    assesses quality on normalized output.

    Design principles:
    - Binary validity check: is_valid property
    - Separates network/API failures from content refusals
    - Distinguishes hard refusals from helpful hedged responses
    - Provider-agnostic structure
    """

    provider: str
    model: str
    content: str = ""
    tool_calls: List[ToolCall] = None
    usage: Dict[str, int] = None
    response_time_ms: int = 0
    cached: bool = False
    raw_response: Any = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    prompt_cache_hit: bool = False

    def __post_init__(self):
        if self.tool_calls is None:
            self.tool_calls = []
        if self.usage is None:
            self.usage = {}

    @property
    def is_valid(self) -> bool:
        """
        Determines if the response is actionable.

        A response is VALID if:
        - Has non-empty content OR has tool_calls
        - Does not contain a hard refusal

        A response is INVALID if:
        - Both content and tool_calls are empty
        - Contains hard refusal ("I cannot help", "I'm unable to assist")

        IMPORTANT: Hedged responses are VALID:
        - "I cannot verify X without Y, but here's what I can tell you..."
        - "I'm not able to see Z, but based on the evidence..."

        Returns:
            bool: True if response is actionable, False otherwise
        """
        # Check for empty response
        has_content = bool(self.content.strip())
        has_tool_calls = bool(self.tool_calls)

        if not has_content and not has_tool_calls:
            return False

        # Check for hard refusals (complete inability to help)
        if has_content:
            content_lower = self.content.lower()

            # Hard refusal patterns - these invalidate the entire response
            hard_refusal_patterns = [
                "i cannot help",
                "i'm unable to assist",
                "i can't assist",
                "i'm not able to help",
                "i don't have access to",
                "i'm sorry, but i cannot",
                "i apologize, but i cannot",
            ]

            # Check if response starts with hard refusal (first 200 chars)
            response_start = content_lower[:200]
            for pattern in hard_refusal_patterns:
                if pattern in response_start:
                    # Check if there's substantial content after the hedge
                    # If response is short (<150 chars), it's a pure refusal
                    if len(self.content.strip()) < 150:
                        return False

                    # If response is longer, check if it's actually providing value
                    # Look for value indicators after the hedge
                    value_indicators = [
                        "however",
                        "but",
                        "although",
                        "based on",
                        "here's what",
                        "i can tell you",
                        "i notice",
                        "the evidence shows",
                    ]

                    has_value_after_hedge = any(
                        indicator in content_lower for indicator in value_indicators
                    )

                    if not has_value_after_hedge:
                        return False

        # Response is valid if we got here
        return True

    @property
    def has_structured_output(self) -> bool:
        """Check if response contains structured output (tool calls)."""
        return bool(self.tool_calls)

    @property
    def is_text_only(self) -> bool:
        """Check if response is text-only (no tool calls)."""
        return bool(self.content.strip()) and not self.tool_calls


@dataclass
class LLMResponse:
    """One provider response, normalised across the nine provider APIs.

    This carried a "DEPRECATED, will be replaced by NormalizedResponse" note
    for years. ``NormalizedResponse`` was in fact written — it is directly
    above — but nothing ever constructed it: every provider returns this type,
    and every consumer reads it. The note was therefore misdirection either
    way, inviting new cross-provider fields to be deferred to a successor that
    never arrived, which is part of how the stop reason went nine providers
    without a home. Treat THIS as the normalised response and add such fields
    here; migrating to the other class is a separate decision that has not been
    taken in either direction.

    Fields are additive with defaults. Downstream repos pin core ``@main`` and
    construct responses of their own, so a new field must never be required.
    """

    content: str
    confidence: float
    provider: str
    model: str
    tokens_used: int
    response_time_ms: int
    cached: bool = False
    tool_calls: Optional[List[ToolCall]] = None  # Function calling support
    sanitized_prompt: Optional[str] = None  # PII-sanitized prompt for telemetry
    # Provider-specific message-level artifacts that must round-trip across
    # turns. Used by Gemini 3.x to preserve the full `parts[]` array (text +
    # functionCall + thought) verbatim — each part may carry its own
    # thoughtSignature, and skipping any one of them produces an HTTP 400 on
    # the next turn. Stays `None` for providers that don't need this.
    provider_metadata: Optional[Dict[str, Any]] = None
    # Fine-grained token accounting. Buckets are DISJOINT so they can be summed
    # for cost: input_tokens is the *uncached* prompt tokens only; cached prompt
    # tokens are reported separately in cache_read_tokens. Providers whose API
    # reports an inclusive prompt count (OpenAI-family: prompt_tokens already
    # contains cached_tokens) must subtract before populating input_tokens.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    # True when the provider served part of the prompt from ITS OWN prompt cache
    # (a real, reduced-rate billed read). Distinct from `cached`, which means the
    # response was served from FaultMaven's local LLMResponseCache (zero provider
    # spend). Never conflate the two — doing so mislabels billed calls as free.
    prompt_cache_hit: bool = False
    # Why generation stopped, normalised (see StopReason). Defaults to UNKNOWN
    # so a provider that has not been taught to report — or a response we could
    # not parse a reason out of — never claims to have finished cleanly.
    stop_reason: StopReason = StopReason.UNKNOWN
    # Hidden-reasoning tokens the provider reported for this call (#1800).
    # `None` means the provider reported no figure — never read it as 0. An
    # int is PART of `output_tokens` (thinking bills inside the output
    # budget), never in addition to it, so the two are not summed for cost.
    # Filled by Anthropic from `usage.output_tokens_details.thinking_tokens` and
    # by the OpenAI wire from `usage.completion_tokens_details.reasoning_tokens`.
    thinking_tokens: Optional[int] = None

    @property
    def is_truncated(self) -> bool:
        """True only when the provider SAID it cut the body at the output cap.

        Derived, never stored: ``UNKNOWN`` reads as False here because there is
        nothing to act on, but it stays distinguishable on ``stop_reason`` for
        anything that needs to tell "completed" from "no signal" — logging and
        metrics especially, where the UNKNOWN share is what tells you which
        providers still have a blind spot.
        """
        return self.stop_reason is StopReason.MAX_TOKENS


@dataclass
class ProviderConfig:
    """Configuration for an LLM provider"""

    name: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    models: List[str] = None
    timeout: int = 30
    default_model: Optional[str] = None
    confidence_score: float = 0.8
    # Provider-interpreted extended-thinking knobs (#1116). `None` (the
    # default everywhere) means thinking off: AnthropicProvider sends each
    # model its measured OFF control, which is no thinking configuration at
    # all on a model not measured (#1800). Currently only AnthropicProvider
    # reads these ("off" | "adaptive" | "enabled"); other providers ignore
    # them. Additive with defaults so every existing ProviderConfig
    # construction site is unaffected.
    thinking_mode: Optional[str] = None
    thinking_budget_tokens: Optional[int] = None
    # Operator default for OpenAI ``reasoning_effort`` (OPENAI_REASONING_EFFORT,
    # "none"|"low"|"medium"|"high"). Same contract as the thinking knobs above:
    # `None` everywhere by default, read only by OpenAIProvider, where it
    # replaces the SHAPE default — starve-protection clamps and hard model
    # constraints still win. Additive so every existing construction site is
    # unaffected.
    reasoning_effort: Optional[str] = None
    # Operator declaration of a self-hosted endpoint's tool-calling support
    # (LOCAL_LLM_TOOL_CALLING, #1356). Same contract as the two knobs above:
    # `None` everywhere by default, read only by LocalProvider, where `None`
    # means "derive the answer from the transport". Only a self-hosted endpoint
    # needs it — every other provider's capability is a property of a catalogue
    # FaultMaven can know, while a local endpoint's is known only to the
    # operator who built it. Additive so every existing ProviderConfig
    # construction site is unaffected.
    tool_calling: Optional[bool] = None

    def __post_init__(self):
        if self.models is None:
            self.models = []
        if self.default_model is None and self.models:
            self.default_model = self.models[0]


class BaseLLMProvider(ABC):
    """Abstract base class for all LLM providers"""

    def __init__(self, config: ProviderConfig):
        self.config = config
        self.start_time = None
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Return the unique name of this provider"""
        pass

    @abstractmethod
    async def _generate(
        self,
        prompt: Optional[str],
        model: Optional[str] = None,
        max_tokens: int = 1000,
        temperature: float = 0.7,
        **kwargs: Any,
    ) -> LLMResponse:
        """Send one request to this provider's API.

        A provider has no public send method (#1998). This is called only by
        :func:`~faultmaven.infrastructure.llm.dispatch.send_to_model`, after
        its check of the call's model-bound content, with plain values:
        ``prompt`` and every message's text are exact ``str``, and every
        keyword is one in :data:`GENERATE_KWARGS`.

        Args:
            prompt: Input prompt (``None`` when ``messages`` carries the call)
            model: Specific model to use (optional)
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            **kwargs: ``messages``, ``tools``, ``tool_choice`` and the other
                keywords in :data:`GENERATE_KWARGS` the caller passed

        Returns:
            LLMResponse with generated content
        """

    @abstractmethod
    def is_available(self) -> bool:
        """Check if the provider is properly configured and available"""
        pass

    @abstractmethod
    def get_supported_models(self) -> List[str]:
        """Get list of models supported by this provider"""
        pass

    def _start_timing(self):
        """Start timing for response measurement"""
        self.start_time = time.time()

    def _get_response_time_ms(self) -> int:
        """Get response time in milliseconds"""
        if self.start_time is None:
            return 0
        return int((time.time() - self.start_time) * 1000)

    def _validate_response_content(self, content: str) -> str:
        """Validate and clean response content"""
        if content is None:
            raise ValueError(f"{self.provider_name} returned None content")

        content = content.strip()
        if not content:
            raise ValueError(f"{self.provider_name} returned empty content")

        return content

    def get_effective_model(self, requested_model: Optional[str] = None) -> str:
        """Get the model to use, with fallback logic.

        A requested model is honoured only when it is in ``config.models`` —
        the registry populates that list with every model a role resolves to
        on this provider (``role_routing.provider_models``), so
        anything else here is a model this provider was never configured to
        run (typically another provider's model name arriving through the
        fallback chain). The fallback to the default is the safe behavior,
        but it must never be silent: running a different model than the
        caller named is exactly the class of quiet substitution that made the
        per-task model matrix a no-op for months.
        """
        if requested_model and requested_model in self.config.models:
            return requested_model

        if requested_model:
            # Once per (provider, requested model), not once per call. The
            # registry passes the SAME requested model to every provider in the
            # routing order, so one call on a 3-provider fallback chain emits a
            # line from each provider that does not own the model — and the
            # condition is documented as NORMAL ("typically another provider's
            # model name arriving through the fallback chain"). Per-call
            # logging is therefore warning volume proportional to request rate
            # for something that cannot change between calls. The FIRST one
            # stays at WARNING: it is load-bearing, and it is what makes a real
            # per-task-override misconfiguration visible.
            warned = getattr(self, "_discarded_requested_models", None)
            if warned is None:
                warned = set()
                self._discarded_requested_models = warned
            if requested_model not in warned:
                warned.add(requested_model)
                self.logger.warning(
                    f"⚠️ Requested model '{requested_model}' is not configured for "
                    f"provider '{self.provider_name}' (configured: "
                    f"{self.config.models}) — falling back to "
                    f"'{self.config.default_model or (self.config.models[0] if self.config.models else '?')}'. "
                    f"If this was a per-task override, set the matching "
                    f"{{PROVIDER}}_{{TASK}}_MODEL for THIS provider, or route the "
                    f"call to the right provider via its role provider setting. "
                    f"(Logged once per provider instance per requested model.)"
                )

        if self.config.default_model:
            return self.config.default_model

        if self.config.models:
            return self.config.models[0]

        raise ValueError(f"No valid model available for provider {self.provider_name}")

    @staticmethod
    def _extract_tool_calls_from_message(
        message: Dict[str, Any],
    ) -> Optional[List[ToolCall]]:
        """Build a list of ToolCall from an OpenAI-style message dict, or None.

        Shared by every provider that speaks the OpenAI chat-completions wire
        format (OpenAI, OpenRouter, Groq, Fireworks, Cohere v2, local
        OpenAI-compatible servers). Uses defensive ``.get()`` access so a
        malformed tool_call (missing ``id``/``type``/``function`` — possible
        from less-strict local/self-hosted servers) degrades to a best-effort
        ToolCall instead of raising ``KeyError`` and failing the turn.

        Returns ``None`` when the message carries no tool calls, so callers can
        keep ``response.tool_calls = None`` as the "no structured call" signal.
        """
        raw = message.get("tool_calls")
        if not raw:
            return None
        return [
            ToolCall(
                id=tc.get("id", ""),
                type=tc.get("type", "function"),
                function=tc.get("function", {}),
            )
            for tc in raw
        ]

    def _discard_reasoning_kwargs(
        self, kwargs: Dict[str, Any], model: Optional[str] = None
    ) -> None:
        """Pop the router-level reasoning knobs this provider cannot act on.

        ``reasoning_intent`` (#1118) and ``min_output_tokens`` (#1117) travel
        to every provider as ``_generate()`` kwargs. Providers with a reasoning
        control (OpenAI ``reasoning_effort``, Gemini ``thinkingLevel``)
        translate the intent themselves; every other provider calls this at
        the top of ``_generate()`` — mirroring the ``cache_prompt`` pattern —
        so the keys can never leak into a request body, and so an intent that
        cannot be applied is LOGGED rather than silently dropped.

        ``min_output_tokens`` needs no log: it is enforced at the router
        (pre-call budget bump + post-call floor check), so a provider with no
        reasoning partition to size loses nothing by dropping it.
        """
        intent = kwargs.pop("reasoning_intent", None)
        kwargs.pop("min_output_tokens", None)
        if intent is None:
            return
        # TOLERANT on purpose — deliberately not ``ReasoningIntent.coerce``.
        # This is a pure logging path in providers that have no reasoning
        # mechanism at all; raising here would turn an unrecognised intent
        # into a hard failure from a provider that was never going to act on
        # it, and behind the fallback chain every provider would raise the
        # same thing and surface it as "All providers failed".
        #
        # This is a deliberate SPLIT, not an inconsistency with the providers
        # that do raise. ``route()`` and the providers that read the intent
        # (OpenAI; OpenRouter, Azure and HuggingFace via inheritance; Gemini)
        # coerce and therefore raise, because they are about to ACT on the
        # value and a typo there must fail at the call site that made it. This path only reports, so
        # tolerance costs nothing and refusing costs a turn. Validate where you
        # act; tolerate where you narrate.
        intent_value = getattr(intent, "value", intent)
        # Worded as "does not act on", not "has no reasoning control": a
        # provider may well have a reasoning mechanism (or grow one) that
        # simply is not driven by the intent yet — the log records that the
        # DECLARED intent was not translated, nothing more.
        message = (
            f"reasoning_intent='{intent_value}' declared, but "
            f"{self.provider_name} does not act on reasoning intent on this "
            f"call path (model: {model or self.config.default_model}) — "
            f"proceeding with the provider's configured behavior"
        )
        # INFERENCE warns, EXTRACTION informs. An unhonoured INFERENCE is the
        # caller asking for reasoning and not getting it — the case an
        # operator needs to see, and a fallback chain can land it on any of
        # these providers. Logging it at INFO made diagnosability a function
        # of which provider answered, because the runbook prescribes
        # ``LOG_LEVEL=WARNING`` as the log-volume remedy
        # (docs/operations/monitoring/operations-runbook.md) and OpenAI warns
        # for the identical condition. EXTRACTION stays INFO: the intent asks
        # for LESS reasoning, so not applying it risks spend, not silence.
        # Compares on the VALUE, case-insensitively, so an uncoerced string
        # spelling is classified the same as the member — the tolerance above
        # must not silently demote an INFERENCE warning to INFO, and a caller
        # that wrote ``"INFERENCE"`` meant the same thing as ``"inference"``.
        if str(intent_value).strip().lower() == ReasoningIntent.INFERENCE.value:
            self.logger.warning(message)
        else:
            self.logger.info(message)

    def _discard_router_kwargs(
        self, kwargs: Dict[str, Any], model: Optional[str] = None
    ) -> None:
        """Pop every router-level knob (``ROUTER_LEVEL_KWARGS``) from *kwargs*.

        The reasoning knobs go through ``_discard_reasoning_kwargs`` so an
        intent this provider cannot act on is still logged. A transport that
        genuinely consumes one of the others (llama.cpp's ``cache_prompt``)
        lifts it out of *kwargs* BEFORE calling this.
        """
        self._discard_reasoning_kwargs(kwargs, model=model)
        for knob in ROUTER_LEVEL_KWARGS:
            kwargs.pop(knob, None)

    def _merge_extra_kwargs(
        self,
        payload: Dict[str, Any],
        kwargs: Dict[str, Any],
        model: Optional[str] = None,
    ) -> None:
        """Discard the router-level knobs, then merge what remains into *payload*.

        Six providers repeat ``payload.update({k: v for k, v in kwargs.items()
        if v is not None})`` verbatim, which sends every unconsumed kwarg to
        the provider API as a body field. That makes "remember to pop the
        router's knobs first" a convention rather than a mechanism — and the
        convention already had holes: ``cache_prompt``, and then ``case_id``
        (#2002), which the DA tool loop passes straight to a concrete provider.
        A provider written from the checklist in
        ``.claude/rules/llm-providers.md`` with the copied merge idiom would
        send ``reasoning_intent`` and ``min_output_tokens`` on every routed
        call and be dead on arrival against any OpenAI-compatible endpoint.

        Routing the merge through here makes the discard automatic: a provider
        that consumes a knob pops it before calling this, and one that does not
        cannot leak it. The set discarded is ``ROUTER_LEVEL_KWARGS``, the one
        list of router-level knobs. ``None`` values are still filtered,
        so a caller passing ``tools=None`` cannot overwrite a constructed
        payload field.

        NOTE: ``registry.route_request`` is deliberately NOT the chokepoint —
        ``milestone_engine`` and ``admin_config`` send to a concrete provider
        directly (``dispatch.send_to_model``), so a registry-level pop would
        miss them.
        """
        self._discard_router_kwargs(kwargs, model=model)
        payload.update({k: v for k, v in kwargs.items() if v is not None})

    def shows_strict_schema(self, model: Optional[str] = None) -> bool:
        """Whether this server is known to show the model a strict format's schema
        (``schema_reaches_model``, #3726). Default False: it is sent as text too."""
        return False

    def tools_disable_reasoning(self, model: Optional[str] = None) -> bool:
        """Whether this adapter turns the model's reasoning OFF on a call that
        carries function tools, where the same call without tools reasons.

        True makes the investigation engine write a tool turn's answer in a
        call of its own, without tools (#3625). Default False: the model
        reasons (or does not) the same with and without tools.
        """
        return False

    def supports_tool_calling(self, model: Optional[str] = None) -> bool:
        """Whether this provider/model supports function calling (tools API).

        Default returns True since most providers support OpenAI-compatible
        tool calling. Providers should override for models that don't support it.

        Args:
            model: Model name to check (uses default if None)

        Returns:
            True if tool calling is supported
        """
        return True

    def forced_tool_choice_enforced(self, model: Optional[str] = None) -> bool:
        """Whether ``tool_choice="required"`` is ENFORCED on *model* (the
        provider default if None), or only requested (#1755). A provider that
        cannot send forcing on some models overrides this (Anthropic above its
        forcing ceiling sends ``auto`` plus an instruction). Read by the startup
        advisory only: the engine decides from each reply, whatever answered.
        Independent of ``get_structured_output_capability``."""
        return True

    def thinking_off_delivered(self, model: Optional[str] = None) -> bool:
        """Whether a request this provider sends with thinking off reaches
        *model* (the provider default if None) as off. A provider whose models
        can think through it, because the control is unmeasured, overrides
        this (Anthropic, #3238). Read by the startup advisory and
        ``GET /admin/config/status`` only."""
        return True

    def adaptive_effort_bounded(self, model: Optional[str] = None) -> bool:
        """Whether a tool call this provider sends with adaptive thinking to
        *model* carries an effort that bounds it. A provider that can send
        adaptive thinking with none overrides this (Anthropic, #3243). Read by
        ``GET /admin/config/status`` only."""
        return True

    def supports_engine_response_schemas(self, model: Optional[str] = None) -> bool:
        """Whether this provider/model can SERVE the investigation engine's schemas.

        Separate axis from ``get_structured_output_capability``, which answers
        *how* a schema is enforced (STRICT / FUNCTION_CALLING / BEST_EFFORT). This
        answers whether the model can accept the engine's schemas **at all**: a
        constrained-decoding backend compiles the schema into a state machine and
        can reject an otherwise-valid schema for exceeding its own budget. That is
        a hard, deterministic rejection — the same model will refuse the same
        schema every time — so it is a *capability*, not a transient failure, and
        belongs beside ``supports_tool_calling`` where the startup gate can see it.

        The schema every investigating stage sends is large by design (over 31 KB
        resolved, with more than 100 leaf fields), and a model that cannot serve
        it fails only once the case reaches INVESTIGATING — several turns into a
        live investigation, not at boot.

        Default True: only providers with a measured, reproducible limit override.

        Args:
            model: Model name to check (uses the provider default if None)

        Returns:
            True unless this provider/model is known to reject the engine's schemas
        """
        return True

    def get_structured_output_capability(
        self, model: Optional[str] = None
    ) -> StructuredOutputCapability:
        """
        Get the structured output capability for this provider/model.

        **IMPORTANT: All provider subclasses MUST override this method.**

        This method determines what level of structured output support is available
        for the given model. Each provider implements provider-specific logic to
        detect capabilities based on model names and features.

        **Provider Override Pattern:**
        Subclasses MUST override this method to provide accurate capability detection:

        ```python
        def get_structured_output_capability(
            self, model: Optional[str] = None
        ) -> StructuredOutputCapability:
            effective_model = self.get_effective_model(model)

            # Provider-specific logic
            if "model-with-strict-support" in effective_model:
                return StructuredOutputCapability.STRICT
            elif "model-with-function-calling" in effective_model:
                return StructuredOutputCapability.FUNCTION_CALLING
            else:
                return StructuredOutputCapability.BEST_EFFORT
        ```

        **Default Behavior:**
        If not overridden, returns BEST_EFFORT as a conservative fallback and logs
        a warning that the provider should implement this method.

        Args:
            model: Model name to check (uses default if None)

        Returns:
            StructuredOutputCapability: One of STRICT, FUNCTION_CALLING, BEST_EFFORT, or NONE

        Design Reference:
            Template Method pattern - base provides default, subclasses specialize
        """
        # Conservative fallback for providers that haven't implemented this yet
        self.logger.warning(
            f"{self.provider_name} provider has not overridden get_structured_output_capability(). "
            f"Returning BEST_EFFORT as conservative default. Provider should implement this method."
        )
        return StructuredOutputCapability.BEST_EFFORT

    def get_structured_output_strategy(
        self, schema: Dict[str, Any], model: Optional[str] = None
    ) -> StructuredOutputStrategy:
        """
        Get the appropriate structured output strategy for this provider/model.

        This method determines the best strategy for requesting structured output
        based on the model's capabilities.

        Args:
            schema: Pydantic JSON schema
            model: Model name (uses default if None)

        Returns:
            StructuredOutputStrategy with configuration
        """
        capability = self.get_structured_output_capability(model)
        strategy = create_strategy_for_capability(capability, schema)

        # Log strategy for debugging
        self.logger.info(
            f"Using structured output strategy for {self.provider_name}: "
            f"mode={strategy.mode.value}, include_schema_in_prompt={strategy.include_schema_in_prompt}"
        )

        return strategy
