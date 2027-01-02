"""
OpenAI provider implementation.

This module implements the OpenAI LLM provider for GPT models.
"""

import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

import aiohttp

from faultmaven.exceptions import LLMErrorCategory, LLMException, declared_llm_category
from faultmaven.infrastructure.llm.prompt_cache import cache_boundary_parts
from faultmaven.infrastructure.llm.provider_timeout import client_timeout
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
)
from faultmaven.utils.exception_name import exception_log_name

from .base import (
    BaseLLMProvider,
    LLMResponse,
    ProviderConfig,
    ReasoningIntent,
    choice_stop_reason,
    extract_provider_error_code,
    post_waiting_out_rate_limits,
)


class OpenAIProvider(BaseLLMProvider):
    """OpenAI LLM provider implementation"""

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        # Token-cap spellings this endpoint has DEMONSTRATED, keyed by
        # effective model id (#510). Written only by a correction that then
        # succeeded; read ahead of the static family expectation. Bounded by
        # the number of distinct models one provider instance is asked for,
        # and never persisted — a fact about a live endpoint, re-learned in
        # one round trip by a fresh process.
        self._token_param_learned: Dict[str, str] = {}
        # Effective model ids this endpoint has REFUSED a non-default
        # ``temperature`` for, learned the same way: written only by a re-send
        # without the parameter that then succeeded. The family table below
        # (``_DEFAULT_REASONING_MODEL_FAMILIES``) is the opening guess; this is
        # the endpoint's answer, and the same model can differ between
        # endpoints (gpt-5.4-mini takes 0.2 from OpenAI, and Azure AI Foundry's
        # deployment of it refuses anything but the default, measured
        # 2026-11-10).
        self._temperature_refused: Set[str] = set()
        # Effective model ids this endpoint has REFUSED a
        # ``prompt_cache_breakpoint`` for (an Azure deployment type or model
        # without breakpoint support answers 400), learned like the two above.
        self._cache_breakpoint_refused: Set[str] = set()

    #: This provider's label: what ``provider_name`` returns, what
    #: ``llm_requests_total`` and ``llm_provider_calls_total`` carry, and what
    #: the model dispatch reads statically for its own reports (#1998).
    LABEL = "openai"

    @property
    def provider_name(self) -> str:
        return self.LABEL

    def is_available(self) -> bool:
        """Check if OpenAI provider is properly configured"""
        return bool(self.config.api_key and self.config.base_url and self.config.models)

    def get_supported_models(self) -> List[str]:
        """Get list of supported models"""
        return self.config.models.copy()

    # Modern OpenAI models with strict json_schema support
    # (response_format.type = "json_schema", strict=True).
    # Order: most-specific first to avoid false-positive prefix matches.
    _STRICT_MODEL_INDICATORS = (
        "gpt-3.5-turbo-0125",  # GPT-3.5 Turbo with structured output (legacy carve-out)
        "gpt-4o",  # All GPT-4 Omni variants (gpt-4o, gpt-4o-mini, ...)
        "gpt-4-turbo",  # GPT-4 Turbo
        "gpt-4-2024",  # GPT-4 with 2024 date suffix
        "gpt-4.1",  # GPT-4.1 family
        "gpt-4.5",  # GPT-4.5 family
        "gpt-5",  # All GPT-5.x — matches "gpt-5", "gpt-5.4", "gpt-5-mini", ...
        "gpt-6",  # GPT-6 (gpt-6-luna strict json_schema probe-verified 2026-11-14)
        "chatgpt-4o",  # chatgpt-4o-latest
        "o1",  # OpenAI o1 reasoning models
        "o3",  # OpenAI o3 reasoning models
        "o4",  # OpenAI o4 reasoning models
    )
    # INVARIANT: every reasoning family in ``_COMPLETION_TOKENS_MODEL_FAMILIES``
    # (gpt-5, gpt-6, o1, o3, o4) MUST also appear above as STRICT. Otherwise it routes
    # structured extraction through FUNCTION_CALLING (``tools``) instead of
    # ``response_format``, and the reasoning-effort cap below — scoped to
    # ``response_format`` — would silently miss the call that needs it, starving
    # the schema JSON on that model (the #625 truncation).

    # OpenAI model families known to REQUIRE ``max_completion_tokens`` and to
    # reject the legacy ``max_tokens`` with a 400 ``unsupported_parameter``
    # error (the o-series reasoning models and the GPT-5 family). Older Chat
    # Completions models (gpt-4o, gpt-4, gpt-3.5) still take ``max_tokens``.
    # Kept separate from the STRICT indicators because the two axes don't
    # coincide — gpt-4o is STRICT but still uses ``max_tokens``.
    #
    # ‼ For the token spelling, this list is the OPENING GUESS, not a
    # prediction the request depends on (#510). Which spelling a model takes is
    # a fact the endpoint owns, and ``_correct_token_param_and_retry`` below
    # learns it from the endpoint's own 400: an unlisted family (``gpt-7``,
    # ``o5``) costs ONE extra round trip the first time it is called and is
    # then remembered for the life of the provider instance — it does not fail.
    # But the same tuple also decides ``_caps_reasoning_effort``: an unlisted
    # reasoning family is sent no ``reasoning_effort`` at all (uncapped default
    # reasoning on structured calls, intents ignored). So add a family only
    # once a probe shows it reasons and takes ``max_completion_tokens``, never
    # speculatively. gpt-6 probed on gpt-6-luna 2026-11-14: 400 on
    # ``max_tokens``; efforts none/low/medium/high/xhigh accepted.
    _COMPLETION_TOKENS_MODEL_FAMILIES = ("gpt-5", "gpt-6", "o1", "o3", "o4")
    # Anchored at the start of the (optionally ``vendor/``-prefixed) id so a
    # family token embedded MID-name (e.g. ``my-gpt-4-o1-test``) does not
    # false-match; the real families always LEAD the id (``o3-mini``,
    # ``gpt-5.4-mini``, ``openai/o4-mini``). A trailing ``-``/``.``/end keeps
    # ``o1`` from matching a hypothetical ``o10``.
    _COMPLETION_TOKENS_MODEL_RE = re.compile(
        r"(?:^|/)(?:" + "|".join(_COMPLETION_TOKENS_MODEL_FAMILIES) + r")(?:[-.]|$)"
    )

    # Reasoning effort applied to reasoning-family models on structured/tool
    # calls. These models bill hidden reasoning tokens against the output
    # budget; on a deep structured turn the reasoning can exhaust the reserve
    # and truncate the schema JSON (``MAX_TOKENS`` → 500) — the same starvation
    # the Gemini ``thinkingLevel: "low"`` cap prevents. ``"low"`` is the
    # broadly-valid floor across the gpt-5 and o-series families (gpt-5 also
    # accepts ``"minimal"``, but o-series may not — ``"low"`` is the safe common
    # denominator, mirroring the Gemini choice). The reasoning families coincide
    # with ``_COMPLETION_TOKENS_MODEL_FAMILIES``; non-reasoning models
    # (gpt-4.1/gpt-4o) reject the param and must never receive it.
    _STRUCTURED_REASONING_EFFORT = "low"

    # Effort applied to PLAIN chat calls -- no ``tools``, no ``response_format``
    # -- on families that reason by DEFAULT. Those models bill hidden reasoning
    # against ``max_completion_tokens``, the same budget the answer is drawn
    # from, so an uncapped plain call can spend nearly all of it reasoning and
    # return a truncated stub. Observed on the KB synthesis path: a 2000-token
    # budget produced a 215-character answer, ~1950 tokens having gone to hidden
    # reasoning, while sibling calls on the same prompt returned 5-8KB.
    #
    # The two branches below cover tools (forced ``"none"``) and structured JSON
    # (capped ``"low"``); a plain chat call matched NEITHER and so went out with
    # no effort param at all. ``"none"`` rather than ``"low"`` because the plain
    # calls that reach here are grounded generation -- answer strictly from
    # context supplied in the prompt -- where hidden reasoning adds little and
    # competes with the answer for one budget. Verified accepted WITHOUT tools
    # on gpt-5.6 (the tools branch only proves it valid alongside them).
    _DEFAULT_REASONING_PLAIN_EFFORT = "none"

    # Effort for a caller-declared INFERENCE intent (#1118). ``"medium"`` is
    # the API's own default level for reasoning models — the intent knob
    # re-requests the model's default rather than inventing an allocation.
    # The single-shot diagnostic turn (core/investigation/milestone_engine/
    # turn_generation.py) declares INFERENCE with
    # TOOLLESS_INFERENCE_OUTPUT_FLOOR; this is its translation.
    _INFERENCE_REASONING_EFFORT = "medium"

    # The two spellings of the /chat/completions generation cap. Exactly one is
    # ever sent; sending both 400s on the models that reject the legacy name.
    _TOKEN_LIMIT_PARAM_LEGACY = "max_tokens"
    _TOKEN_LIMIT_PARAM_MODERN = "max_completion_tokens"

    @classmethod
    def _uses_completion_tokens_param(cls, model_name: str) -> bool:
        """Whether the model is EXPECTED to take ``max_completion_tokens``.

        The o-series and GPT-5 families reject ``max_tokens`` with a 400
        ``unsupported_parameter`` error and require ``max_completion_tokens``
        instead. Older models keep ``max_tokens``. Overridable so a subclass
        that targets a different gateway (e.g. OpenRouter, whose unified API
        normalizes the legacy parameter itself) can opt out.

        This is an EXPECTATION, not a requirement (#510): a wrong answer here
        costs one round trip, because ``_generate()`` reads the endpoint's own
        rejection and re-sends under the other name. See
        ``_COMPLETION_TOKENS_MODEL_FAMILIES``.
        """
        return bool(cls._COMPLETION_TOKENS_MODEL_RE.search(model_name.lower()))

    @classmethod
    def _other_token_param(cls, param: str) -> str:
        """The spelling that is not *param*."""
        return (
            cls._TOKEN_LIMIT_PARAM_MODERN
            if param == cls._TOKEN_LIMIT_PARAM_LEGACY
            else cls._TOKEN_LIMIT_PARAM_LEGACY
        )

    def _token_limit_param(self, model: str) -> str:
        """Which spelling to send for *model* — learned answer first.

        The per-instance memo is written only by a correction that actually
        SUCCEEDED against this endpoint, so it outranks the static expectation:
        an observation of the live endpoint beats a guess about it. Per
        instance rather than per class because the answer is a property of the
        endpoint as well as the model — one process can hold an OpenAI provider
        and an OpenRouter provider whose ``config.base_url`` differ, and a
        class-level memo would let one teach the other something false.
        """
        learned = self._token_param_learned.get(model)
        if learned is not None:
            return learned
        return (
            self._TOKEN_LIMIT_PARAM_MODERN
            if self._uses_completion_tokens_param(model)
            else self._TOKEN_LIMIT_PARAM_LEGACY
        )

    @classmethod
    def _is_token_param_rejection(cls, error: LLMException, sent_param: str) -> bool:
        """Whether *error* is the endpoint refusing the token-cap SPELLING.

        Two conditions, both required (#510):

        1. The failure is a :attr:`LLMErrorCategory.REQUEST_REJECTED` — this
           request shape is permanently wrong, so re-sending it unchanged is
           futile and changing it is the only thing that can help. A transient,
           an overflow or an unclassified failure must never land here: the
           retry ladder owns those, and spending a parameter swap on them would
           send a DIFFERENT request than the one the ladder is retrying.
        2. The rejection NAMES the parameter we sent. ``REQUEST_REJECTED``
           also covers ``unsupported_value``, ``invalid_value``, a schema the
           model will not compile, an unsupported region — none of which a
           rename can fix, and all of which would otherwise buy a wasted round
           trip on every call. Requiring the parameter's own name is what keeps
           the swap keyed to the one failure it answers.

        The two spellings are not substrings of each other (``max_tokens`` does
        not occur inside ``max_completion_tokens``), so a plain containment test
        cannot confuse "the name I sent" with "the name it recommends" — a body
        that names only the OTHER spelling is a rejection of something we did
        not send, and is re-raised.

        A value complaint that happens to name the same parameter
        (``max_tokens must be greater than 0``) does slip the gate. It costs one
        round trip and then surfaces, because the swapped request fails the same
        way and the second failure is raised: bounded, never looping, never
        silently masked.
        """
        if error.category is not LLMErrorCategory.REQUEST_REJECTED:
            return False
        return sent_param in str(error).lower()

    #: The OpenAI error schema names the refused parameter in ``param``.
    _TEMPERATURE_PARAM_RE = re.compile(r'"param"\s*:\s*"temperature"')

    @classmethod
    def _is_temperature_rejection(cls, error: LLMException) -> bool:
        """Whether *error* is the endpoint refusing the ``temperature`` we sent.

        The same two conditions as ``_is_token_param_rejection``: a permanent
        :attr:`LLMErrorCategory.REQUEST_REJECTED` (``unsupported_value``,
        ``unsupported_parameter``), and a rejection that NAMES the parameter —
        here through the error body's ``param`` field, so a refusal of some
        other parameter whose message merely mentions temperature never
        buys a re-send.
        """
        if error.category is not LLMErrorCategory.REQUEST_REJECTED:
            return False
        return bool(cls._TEMPERATURE_PARAM_RE.search(str(error)))

    # o1 variants that DON'T accept ``reasoning_effort`` (o1-preview / o1-mini
    # shipped before the param existed and 400 on it), even though they DO
    # require ``max_completion_tokens`` — so the two axes diverge here and the
    # reasoning-effort detection can't simply reuse the completion-tokens regex.
    _REASONING_EFFORT_UNSUPPORTED = ("o1-mini", "o1-preview")

    @classmethod
    def _caps_reasoning_effort(cls, model_name: str) -> bool:
        """Whether ``reasoning_effort`` should be capped for this model.

        True for the reasoning families that accept the param (gpt-5.x, o1 GA,
        o3/o4) — they starve the output budget without a cap. False for
        non-reasoning models (gpt-4.1/gpt-4o), which reject the param, and for
        the ``o1-preview``/``o1-mini`` variants, which predate ``reasoning_effort``
        and 400 on it. Overridable so a gateway subclass can opt out.
        """
        name = model_name.lower()
        if any(u in name for u in cls._REASONING_EFFORT_UNSUPPORTED):
            return False
        return bool(cls._COMPLETION_TOKENS_MODEL_RE.search(name))

    # Model families with server-side DEFAULT reasoning on /v1/chat/completions:
    # they reject non-default ``temperature`` (only 1 accepted) and reject
    # function tools unless ``reasoning_effort`` is explicitly ``"none"``
    # ("use /v1/responses" otherwise). Earlier reasoning families don't share
    # either constraint — on OpenAI's endpoint gpt-5.4-mini accepts
    # ``temperature: 0.2`` (Azure AI Foundry's deployment does not; that case
    # is learned per model, see ``_temperature_refused``) and tool
    # calls without an effort param — so this family needs its own axis rather
    # than reusing the completion-tokens regex. The tuple lists EXACTLY the
    # verified families (probed 2026-08-03): if a later release (gpt-5.7, …)
    # ships the same constraints it must be added here deliberately — until
    # then it fails loudly with the API's own 400, never a silent behavior
    # change.
    # gpt-6-luna probe-verified 2026-11-14 (Azure deployment of
    # gpt-6-luna-2026-09-22): 400 on ``temperature: 0.2`` ("only the default
    # (1)") and on function tools with any effort but ``"none"``; reasons by
    # default on a structured call with no effort sent. Listed by its full
    # family name, not ``gpt-6``: other gpt-6 lines are unprobed.
    _DEFAULT_REASONING_MODEL_FAMILIES = ("gpt-5.6", "gpt-6-luna")
    _DEFAULT_REASONING_MODEL_RE = re.compile(
        r"(?:^|/)(?:"
        + "|".join(re.escape(f) for f in _DEFAULT_REASONING_MODEL_FAMILIES)
        + r")(?:[-.]|$)"
    )

    # Prompt-cache breakpoints (#613's OpenAI half). From GPT-5.6, OpenAI
    # (Azure included) matches the prompt cache only at message ends and at
    # explicit breakpoints, never inside a message: "Supported for gpt-5.6
    # and later models" (Chat Completions reference, prompt_cache_options).
    # The investigation prompt's durable prefix shares one user message with
    # this turn's case, so without a breakpoint at CACHE_BOUNDARY the prefix
    # is never read back across turns. Measured live on Azure gpt-6-luna-1
    # (2026-11-17): a second turn read 11,116 cached tokens without the
    # breakpoint (system + tools) and 32,933 with it; one byte changed inside
    # the prefix fell back to 11,116.
    # Gated by version, not by family list, because the reference states a
    # floor ("gpt-5.6 and later") and a wrong guess costs one refused round
    # trip per model (learned below), never a failed call.
    _PROMPT_CACHE_BREAKPOINT_FLOOR = (5, 6)
    _GPT_VERSION_RE = re.compile(r"(?:^|/)gpt-(\d+)(?:\.(\d+))?(?:[-.]|$)")
    #: Whether this endpoint takes ``prompt_cache_breakpoint`` at all. A
    #: gateway subclass whose routed models are not OpenAI's opts out.
    _SENDS_PROMPT_CACHE_BREAKPOINTS = True

    @classmethod
    def _marks_cache_boundary(cls, model_name: str) -> bool:
        """Whether a ``cache_prompt`` request to *model_name* gets a
        ``prompt_cache_breakpoint`` at ``CACHE_BOUNDARY``."""
        if not cls._SENDS_PROMPT_CACHE_BREAKPOINTS:
            return False
        m = cls._GPT_VERSION_RE.search(model_name.lower())
        if m is None:
            return False
        version = (int(m.group(1)), int(m.group(2) or 0))
        return version >= cls._PROMPT_CACHE_BREAKPOINT_FLOOR

    @staticmethod
    def _is_cache_breakpoint_rejection(error: LLMException) -> bool:
        """Whether *error* is the endpoint refusing the breakpoint we sent: a
        permanent rejection whose body names ``prompt_cache_breakpoint``."""
        return (
            error.category is LLMErrorCategory.REQUEST_REJECTED
            and "prompt_cache_breakpoint" in str(error)
        )

    @classmethod
    def _defaults_reasoning(cls, model_name: str) -> bool:
        """Whether the model reasons by default on /v1/chat/completions.

        These models take only default ``temperature`` (omit the param) and
        need ``reasoning_effort: "none"`` whenever function tools are sent.
        Overridable so a gateway subclass can opt out.
        """
        return bool(cls._DEFAULT_REASONING_MODEL_RE.search(model_name.lower()))

    def tools_disable_reasoning(self, model: Optional[str] = None) -> bool:
        """True on the families ``_generate`` pins to ``reasoning_effort:
        "none"`` beside function tools (``_defaults_reasoning``)."""
        return self._defaults_reasoning(self.get_effective_model(model))

    def shows_strict_schema(self, model: Optional[str] = None) -> bool:
        """On OpenAI's own API only, not a subclass for another service or another
        server at ``OPENAI_API_BASE``."""
        host = f".{urlsplit(self.config.base_url or '').hostname}"
        return type(self) is OpenAIProvider and host.endswith(".api.openai.com")

    @classmethod
    def _capability_for_model_name(cls, model_name: str) -> StructuredOutputCapability:
        """Classify an OpenAI model *name* (no config lookup).

        Pure string classifier so subclasses that route to OpenAI-named
        models under a different namespace (e.g. OpenRouter's
        ``openai/gpt-5``) can reuse the indicator list without going through
        ``get_effective_model()`` (whose config.models won't contain the
        stripped suffix).
        """
        model_lower = model_name.lower()
        if any(ind in model_lower for ind in cls._STRICT_MODEL_INDICATORS):
            return StructuredOutputCapability.STRICT
        # Older OpenAI models support function calling as fallback
        return StructuredOutputCapability.FUNCTION_CALLING

    def get_structured_output_capability(
        self, model: Optional[str] = None
    ) -> StructuredOutputCapability:
        """
        Determine structured output capability for OpenAI models.

        OpenAI's "structured outputs" feature (``response_format.type=json_schema``
        with ``strict: true``) is supported on gpt-4o and gpt-4o-mini from
        2024-08-06 onward, and on all subsequent gpt-4.x / gpt-5.x / o1 / o3
        releases. Older models (gpt-3.5-turbo, gpt-4 legacy) fall back to
        FUNCTION_CALLING.

        The previous allow-list missed several modern model families
        (gpt-4.1, gpt-5.x, chatgpt-4o-latest, o1/o3 reasoning models),
        meaning recent operator configs (e.g. ``CHAT_MODEL=GPT-5.4``)
        silently downgraded to FUNCTION_CALLING instead of STRICT.

        Args:
            model: Model name to check (uses default if None)

        Returns:
            StructuredOutputCapability: STRICT or FUNCTION_CALLING
        """
        return self._capability_for_model_name(self.get_effective_model(model))

    @classmethod
    def _shape_default_effort(
        cls, defaults_reasoning: bool, has_response_format: bool
    ) -> Optional[str]:
        """The effort this call SHAPE gets by default, or None for no default.

        Single source for a policy that was previously written twice — once as
        two guarded assignments in ``_generate()`` and once as a ternary in
        ``_apply_reasoning_intent`` — in different vocabulary. They agreed, but
        the next family verified for ``"none"`` on structured calls would be
        added to one and not the other, and the stale copy would still look
        correct because the intent tests pin the old mapping independently.

        Shapes (tools excluded — that decision is a hard constraint made by the
        caller of this helper, not a default):

        - structured (``response_format``): ``"low"`` — the broadly-valid floor
          that stops hidden reasoning starving the schema body (#625);
        - plain chat on a default-reasoning family: ``"none"`` — grounded
          generation, verified accepted on gpt-5.6;
        - plain chat elsewhere: no default (the model does not reason unasked).
        """
        if has_response_format:
            return cls._STRUCTURED_REASONING_EFFORT
        if defaults_reasoning:
            return cls._DEFAULT_REASONING_PLAIN_EFFORT
        return None

    def _operator_reasoning_effort(
        self,
        model: str,
        *,
        has_response_format: bool,
        defaults_reasoning: bool,
    ) -> Optional[str]:
        """The operator-configured effort for this call shape, or ``None``.

        ``OPENAI_REASONING_EFFORT`` replaces the SHAPE default (the value
        ``_shape_default_effort`` would pick), nothing stronger: per-call
        ``reasoning_intent`` (#1118) and an explicit ``reasoning_effort``
        kwarg are applied later and still win, and the caller only consults
        this on shapes where the parameter is sendable at all
        (``_caps_reasoning_effort``, no function tools).

        Starve-protection is not operator-overridable, and degradation is
        always toward LESS reasoning, never silent:

        - structured calls (``response_format``): "medium"/"high" degrade to
          the "low" floor — hidden reasoning starving the schema body is the
          documented failure this floor exists for (#625);
        - "none" degrades to "low" wherever "none" is unverified — it is
          verified only for PLAIN calls on the
          ``_DEFAULT_REASONING_MODEL_FAMILIES`` families (the capability map
          to extend when a new family is verified).

        "Less" is measured against what the call would otherwise do, not
        against the absence of a parameter. On a plain call to a reasoning
        family the shape default is ``None``, so today's payload carries no
        ``reasoning_effort`` at all — and a model that accepts the parameter
        reasons at the API's own default ("medium") when none is sent. Sending
        ``"low"`` therefore ADDS a key while REDUCING the reasoning, which is
        the direction this helper promises; ``_DEFAULT_REASONING_MODEL_FAMILIES``
        is the "requires ``none`` alongside tools / rejects non-default
        temperature" axis, not a list of the models that reason.
        """
        configured = self.config.reasoning_effort
        if configured is None:
            return None

        if has_response_format and configured in ("medium", "high"):
            self.logger.warning(
                f"OPENAI_REASONING_EFFORT='{configured}' would let hidden "
                f"reasoning starve the structured-output body on {model} "
                f"(#625) — degrading to the 'low' floor for this call"
            )
            return self._STRUCTURED_REASONING_EFFORT

        if configured == "none" and (has_response_format or not defaults_reasoning):
            self.logger.warning(
                f"OPENAI_REASONING_EFFORT='none' is unverified for this call "
                f"shape on {model} ('none' is verified only for plain calls "
                f"on the {self._DEFAULT_REASONING_MODEL_FAMILIES} families) — "
                f"sending the broadly-valid 'low' instead; extend "
                f"_DEFAULT_REASONING_MODEL_FAMILIES once a family is verified"
            )
            return self._STRUCTURED_REASONING_EFFORT

        return configured

    def _log_operator_effort_suppressed(self, model: str, *, has_tools: bool) -> None:
        """Report ONCE per provider instance that ``OPENAI_REASONING_EFFORT``
        did not reach a call.

        ``reasoning_intent`` has ``_log_unhonoured_intent`` for exactly this
        class of drop; the operator knob had no equivalent, and its blind spot
        is the dominant path: the investigation tool loop always sends
        ``tools``, so an operator who sets the knob to make investigations
        reason harder saw no warning, no INFO and no behavior change — with
        ``.env.example`` describing it as the operator default that only hard
        model constraints override.

        Once per instance rather than per call, because the suppressed shapes
        are the HOT ones (every tool-loop iteration of every turn) and the
        condition cannot change between calls on one provider instance —
        per-call logging would be warning volume proportional to request rate.
        """
        if getattr(self, "_operator_effort_suppression_logged", False):
            return
        self._operator_effort_suppression_logged = True

        if has_tools:
            why = (
                "this model 400s on reasoning_effort alongside function tools "
                "on /v1/chat/completions (the gpt-5.6 family additionally "
                "requires 'none' there), so no operator value can be sent"
            )
        else:
            why = (
                "this provider/model does not accept reasoning_effort at all "
                "(gpt-4o/gpt-4.1, o1-mini/o1-preview, or a gateway subclass "
                "that opts out)"
            )
        self.logger.warning(
            f"OPENAI_REASONING_EFFORT='{self.config.reasoning_effort}' is not "
            f"applied on {model} for this call shape: {why}. The model reasons "
            f"at its own default and hidden reasoning still bills against the "
            f"output budget. Logged once per provider instance; the "
            f"investigation tool loop is the shape this most often affects."
        )

    def _log_unhonoured_intent(self, intent: ReasoningIntent, message: str) -> None:
        """Report an intent this call could not apply.

        INFERENCE warns, EXTRACTION informs — the caller asking for reasoning
        and not getting it is what an operator must see under the runbook's
        ``LOG_LEVEL=WARNING``, while an unapplied EXTRACTION risks spend rather
        than silence. Routing every arm through one helper is what stops a new
        branch being added with a level, or with no log at all.
        """
        if intent is ReasoningIntent.INFERENCE:
            self.logger.warning(message)
        else:
            self.logger.info(message)

    def _apply_reasoning_intent(
        self,
        payload: Dict[str, Any],
        intent: ReasoningIntent,
        model: str,
        *,
        has_tools: bool,
        has_response_format: bool,
        defaults_reasoning: bool,
    ) -> None:
        """Translate a caller's :class:`ReasoningIntent` into ``reasoning_effort``.

        Caller intent is a request; the model's hard constraints override it:

        - Function tools on /chat/completions: the gpt-5.6 family REQUIRES
          ``reasoning_effort: "none"`` (already forced above — that branch is
          correctness, not policy), and the other reasoning families 400 on the
          param alongside tools. Either way no intent can move the effort here.
        - Models that reject the param entirely (gpt-4o/gpt-4.1,
          o1-mini/o1-preview, gateway subclasses that opt out): nothing to set.

        Where the param is available:

        - INFERENCE → ``"medium"`` (the API's default reasoning level).
        - EXTRACTION → the verified minimum: ``"none"`` on the gpt-5.6 family
          for plain calls (the only shape it is verified on), ``"low"``
          otherwise — ``"low"`` is the broadly-valid floor across the gpt-5 and
          o-series families, and the safe choice wherever ``"none"`` is
          unverified.

        An intent that cannot be honoured is logged, never silently dropped
        (#1118) — including EXTRACTION on a model that rejects the parameter,
        where the model still reasons at its own default. "Rejects the
        parameter" and "will not reason" are different things, and conflating
        them is how an operator diagnosing starvation rules out the true cause.
        The one case deliberately NOT logged is an intent that was in fact
        delivered: on a default-reasoning family with tools, the forced
        ``"none"`` IS what EXTRACTION asked for.
        """
        if has_tools:
            # Nothing here can move the effort. WHY differs by model, and the
            # log has to say which — an operator sent after "/v1/responses"
            # for a model that has no reasoning at all is sent nowhere.
            if defaults_reasoning:
                # ``"none"`` was already forced by _generate(): the API rejects
                # tools alongside reasoning on this family.
                if intent is ReasoningIntent.INFERENCE:
                    self.logger.warning(
                        f"reasoning_intent='inference' cannot be honoured on "
                        f"{model} with function tools: this family rejects "
                        f"tools alongside reasoning on /chat/completions, so "
                        f"reasoning_effort is pinned to 'none' — reasoning "
                        f"would need /v1/responses support"
                    )
                # EXTRACTION is silent here on purpose: the pinned "none" is
                # exactly what it requested, at the minimum the family
                # accepts. Logging a failure that did not happen spends the
                # signal these logs exist to carry.
            elif self._caps_reasoning_effort(model):
                # A reasoning family that accepts the param, but not next to
                # function tools — no effort parameter is sent at all and the
                # model reasons at its server-side default.
                self._log_unhonoured_intent(
                    intent,
                    f"reasoning_intent='{intent.value}' not applied on {model} "
                    f"with function tools: this model 400s on reasoning_effort "
                    f"alongside tools, so no effort parameter is sent and the "
                    f"model reasons at its own default — hidden reasoning "
                    f"still bills against the output budget",
                )
            else:
                # Same two populations as the no-tools branch below, and the
                # same reason not to conflate them: ``_caps_reasoning_effort``
                # False means "this provider/model does not take the
                # parameter", NOT "this model does not reason".
                # ``OpenRouterProvider`` overrides it to False unconditionally
                # because it drives reasoning through its own gateway object,
                # so every gateway route lands here —
                # ``anthropic/claude-sonnet-4-6``, ``openai/gpt-5``,
                # ``google/gemini-3.5-flash`` all reason, and tools are the
                # NORMAL OpenRouter shape. Telling an operator they have no
                # reasoning mode would rule out the true cause of starvation.
                self._log_unhonoured_intent(
                    intent,
                    f"reasoning_intent='{intent.value}' not applied on {model} "
                    f"with function tools: this provider/model does not accept "
                    f"reasoning_effort, so the model's own default reasoning "
                    f"behavior stands — if it reasons natively, hidden "
                    f"reasoning still bills against the output budget and this "
                    f"intent does not change that",
                )
            return

        if not self._caps_reasoning_effort(model):
            # Two very different populations reach here: models with no
            # reasoning mode (gpt-4o), and models that reason natively but
            # reject THIS parameter (o1-mini/o1-preview; OpenRouter, which
            # opts out because it drives reasoning through its own gateway
            # object). Only the first is "no reasoning happens".
            self._log_unhonoured_intent(
                intent,
                f"reasoning_intent='{intent.value}' not applied on {model}: "
                f"this provider/model does not accept reasoning_effort, so the "
                f"model's own default reasoning behavior stands — if it "
                f"reasons natively, hidden reasoning still bills against the "
                f"output budget and this intent does not change that",
            )
            return

        if intent is ReasoningIntent.INFERENCE:
            payload["reasoning_effort"] = self._INFERENCE_REASONING_EFFORT
        else:  # EXTRACTION
            # Same policy the shape-based defaults use — one source, so a
            # newly-verified family cannot be updated in one place and stay
            # stale in the other. ``or`` covers the shapes with no default
            # (a non-default-reasoning plain call), where the verified
            # minimum is "low".
            payload["reasoning_effort"] = (
                self._shape_default_effort(defaults_reasoning, has_response_format)
                or self._STRUCTURED_REASONING_EFFORT
            )

    async def _generate(
        self,
        prompt: str,
        model: Optional[str] = None,
        max_tokens: int = 1000,
        temperature: float = 0.7,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        **kwargs,
    ) -> LLMResponse:
        """Generate response using OpenAI API

        Args:
            prompt: Input prompt
            model: Specific model to use
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            tools: List of function/tool definitions for function calling
            tool_choice: Control tool usage ("auto", "none", or specific tool)
            **kwargs: Additional OpenAI-specific parameters
        """

        self._start_timing()

        # Get effective model
        effective_model = self.get_effective_model(model)

        # Prepare request
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

        # Handle messages for multi-turn conversations
        messages = kwargs.pop("messages", None)
        # Translated below into a breakpoint at CACHE_BOUNDARY where the model
        # takes one; every other OpenAI-family request ignores it.
        cache_prompt = bool(kwargs.pop("cache_prompt", False))

        # GPT-5 / o-series models reject the legacy ``max_tokens`` parameter and
        # require ``max_completion_tokens``; older models keep ``max_tokens``.
        # The token limit is owned by the explicit ``max_tokens`` arg + this
        # selection; drop any stray copy from kwargs so the later
        # ``payload.update(kwargs)`` can't inject a conflicting/duplicate key
        # (sending both 400s on the models that reject the legacy name).
        kwargs.pop("max_tokens", None)
        kwargs.pop("max_completion_tokens", None)
        # Caller-declared reasoning intent (#1118), translated into
        # ``reasoning_effort`` after the shape-based defaults below. Popped
        # here so neither key can leak into the request body. None preserves
        # the shape-based defaults exactly. ``min_output_tokens`` (#1117) is
        # enforced at the router (budget bump + floor check) — there is no
        # OpenAI parameter to translate it into on /chat/completions.
        # The router normalizes, but this provider is also called directly
        # (milestone_engine binds a concrete provider; connection tests) — so
        # coerce here too, or a raw string spelling would fail every ``is``
        # comparison below and be silently ignored.
        reasoning_intent = ReasoningIntent.coerce(kwargs.pop("reasoning_intent", None))
        kwargs.pop("min_output_tokens", None)
        # Which spelling of the generation cap this endpoint takes for this
        # model: the learned answer if one call has already been corrected,
        # otherwise the static expectation (#510).
        token_limit_param = self._token_limit_param(effective_model)
        # One evaluation serves both the temperature and reasoning_effort
        # decisions below — split call sites with opposite polarity invite the
        # two axes drifting apart when the predicate's scope changes.
        defaults_reasoning = self._defaults_reasoning(effective_model)
        request_messages = (
            messages if messages else [{"role": "user", "content": prompt}]
        )
        payload = {
            "model": effective_model,
            "messages": request_messages,
            token_limit_param: max_tokens,
        }
        # The gpt-5.6 family accepts only the default temperature and 400s on
        # any other value; omission means default. So does any model this
        # endpoint has already refused one for (learned, see below).
        if not defaults_reasoning and effective_model not in self._temperature_refused:
            payload["temperature"] = temperature

        # Add function calling support
        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
            # The gpt-5.6 family rejects function tools on /v1/chat/completions
            # unless reasoning is explicitly disabled — there is no combination
            # on this endpoint where tools run WITH reasoning (that would need
            # /v1/responses support), so "none" is mandatory, not a preference:
            # pop any stray kwargs copy so the merge below can't restore the
            # 400. Trade-off: tool-loop turns on these models run without
            # hidden reasoning.
            if defaults_reasoning:
                kwargs.pop("reasoning_effort", None)
                payload["reasoning_effort"] = "none"

        # Add response format if specified in kwargs
        response_format = kwargs.pop("response_format", None)
        if response_format:
            payload["response_format"] = response_format

        # Shape-based reasoning effort, from the single policy helper.
        #
        # Structured JSON (``response_format``) on a reasoning family is capped
        # so hidden reasoning can't starve the output reserve and truncate the
        # schema (#625); a plain chat call on a default-reasoning family is
        # pinned to "none" so uncapped server-side reasoning can't bill against
        # the answer's own budget. Set BEFORE the kwargs merge, so a caller
        # passing ``reasoning_effort`` deliberately still overrides it.
        #
        # Scoped to calls WITHOUT ``tools``: newer GPT-5.x (e.g. gpt-5.4-mini)
        # 400 on ``reasoning_effort`` + FUNCTION TOOLS on /v1/chat/completions
        # ("use /v1/responses instead"), and the gpt-5.6 tools branch above has
        # already pinned its mandatory "none". ``_caps_reasoning_effort`` is
        # the "does this model accept the parameter at all" predicate and the
        # documented opt-out hook for gateway subclasses.
        if not tools and self._caps_reasoning_effort(effective_model):
            shape_effort = self._shape_default_effort(
                defaults_reasoning, bool(response_format)
            )
            # Operator default (OPENAI_REASONING_EFFORT) replaces the shape
            # default when set — clamped by the starve guards, and still
            # subordinate to reasoning_intent below and to an explicit
            # reasoning_effort kwarg in the merge.
            operator_effort = self._operator_reasoning_effort(
                effective_model,
                has_response_format=bool(response_format),
                defaults_reasoning=defaults_reasoning,
            )
            effort = operator_effort if operator_effort is not None else shape_effort
            if effort is not None:
                payload["reasoning_effort"] = effort
        elif self.config.reasoning_effort is not None:
            # The operator set the knob and this call shape cannot carry it.
            # Never silent: see _log_operator_effort_suppressed.
            self._log_operator_effort_suppressed(effective_model, has_tools=bool(tools))

        # Caller-declared intent (#1118) refines the shape-based defaults
        # above; the hard constraints (tools, models that reject the param)
        # stay in charge. Runs BEFORE the kwargs merge so an explicit
        # ``reasoning_effort`` kwarg still has the last word.
        if reasoning_intent is not None:
            self._apply_reasoning_intent(
                payload,
                reasoning_intent,
                effective_model,
                has_tools=bool(tools),
                has_response_format=bool(response_format),
                defaults_reasoning=defaults_reasoning,
            )

        # Discards the router-level knobs (this provider has already consumed
        # the intent above; the discard is what stops a FUTURE knob leaking),
        # drops the Anthropic-only caching hint, then merges the rest.
        self._merge_extra_kwargs(payload, kwargs, model=effective_model)

        # The durable prefix's breakpoint. ``unmarked`` keeps the messages as
        # they were, for the one re-send without it on a refusal.
        unmarked = None
        if (
            cache_prompt
            and effective_model not in self._cache_breakpoint_refused
            and self._marks_cache_boundary(effective_model)
        ):
            marked = _mark_prompt_cache_breakpoint(request_messages)
            if marked is not None:
                unmarked = request_messages
                payload["messages"] = marked

        if unmarked is None:
            return await self._send_with_param_corrections(
                headers, payload, effective_model, token_limit_param
            )
        # The breakpoint only saves cost, so the call never fails for it: a
        # refusal naming it, whether on the first send or on a parameter
        # correction's re-send, drops it and sends again through the same
        # corrections. The 400 is the endpoint's answer, so it is remembered
        # at once, before the re-send.
        try:
            return await self._send_with_param_corrections(
                headers, payload, effective_model, token_limit_param
            )
        except LLMException as rejected:
            if not self._is_cache_breakpoint_rejection(rejected):
                raise
            self._cache_breakpoint_refused.add(effective_model)
            self.logger.warning(
                f"{self.provider_name} refused 'prompt_cache_breakpoint' on "
                f"{effective_model} ({exception_log_name(rejected)}) — re-sending "
                f"without it; learned for the life of this provider instance, so "
                f"its durable prefix is not cached across turns.",
                extra={
                    "status": rejected.status_code,
                    "category": declared_llm_category(rejected),
                },
            )
            payload["messages"] = unmarked
            try:
                return await self._send_with_param_corrections(
                    headers, payload, effective_model, token_limit_param
                )
            except LLMException as still_failing:
                raise still_failing from rejected

    async def _send_with_param_corrections(
        self,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        effective_model: str,
        token_limit_param: str,
    ) -> LLMResponse:
        """POST *payload*, answering a refusal of ``temperature`` or of the
        token-cap spelling with its one in-line correction."""
        # A rejection that names the spelling we sent is the endpoint telling
        # us our expectation for this model is wrong. Take its word for it:
        # one in-line re-send under the other name, then remember (#510).
        try:
            return await self._post_chat_completion(headers, payload, effective_model)
        except LLMException as rejected:
            # Same rule for ``temperature``: a refusal naming it means this
            # endpoint serves the model at its default only.
            if "temperature" in payload and self._is_temperature_rejection(rejected):
                return await self._omit_temperature_and_retry(
                    headers,
                    payload,
                    effective_model,
                    token_limit_param=token_limit_param,
                    rejected=rejected,
                )
            if not self._is_token_param_rejection(rejected, token_limit_param):
                raise
            return await self._correct_token_param_and_retry(
                headers,
                payload,
                effective_model,
                sent_param=token_limit_param,
                rejected=rejected,
            )

    async def _omit_temperature_and_retry(
        self,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        effective_model: str,
        *,
        token_limit_param: str,
        rejected: LLMException,
    ) -> LLMResponse:
        """Re-send *payload* once without ``temperature``, then remember.

        The ``temperature`` counterpart of ``_correct_token_param_and_retry``,
        under the same rules: one in-line re-send of an otherwise identical
        payload, on a permanent rejection naming the parameter, outside the
        retry ladder; the model is remembered only once a re-send succeeded.
        Omission is the model's default, the only value such a model takes.

        If the re-send is then refused for the token-cap SPELLING, that
        correction runs too (its own single re-send), so a model that needs
        both is served on its first call rather than failing it. Any other
        second failure is raised, chained from the first.
        """
        self.logger.warning(
            f"{self.provider_name} refused 'temperature' on {effective_model} "
            f"({exception_log_name(rejected)}) — re-sending once with the model's "
            f"default.",
            extra={
                "status": rejected.status_code,
                "category": declared_llm_category(rejected),
            },
        )
        del payload["temperature"]
        try:
            response = await self._post_chat_completion(
                headers, payload, effective_model
            )
        except LLMException as still_failing:
            if not self._is_token_param_rejection(still_failing, token_limit_param):
                raise still_failing from rejected
            response = await self._correct_token_param_and_retry(
                headers,
                payload,
                effective_model,
                sent_param=token_limit_param,
                rejected=still_failing,
            )

        self._temperature_refused.add(effective_model)
        self.logger.warning(
            f"{self.provider_name} model {effective_model} takes only the "
            f"default temperature — learned for the life of this provider "
            f"instance."
        )
        return response

    async def _correct_token_param_and_retry(
        self,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        effective_model: str,
        *,
        sent_param: str,
        rejected: LLMException,
    ) -> LLMResponse:
        """Re-send *payload* once under the other token-cap spelling (#510).

        The endpoint has just told us, in its own error body, that the spelling
        we chose is not the one this model takes. That is a more authoritative
        answer than any list we could keep, so we take it: swap the key, re-send
        the otherwise IDENTICAL payload, and — if that works — remember the
        answer for this model so the correction is paid once per model per
        provider instance rather than on every call.

        This is deliberately NOT a rung of the retry ladder
        (``LLMErrorHandler.with_retry``) and must not become one:

        * It is bounded at exactly ONE re-send, in-line, and the first attempt's
          exception never escapes ``_generate()`` when it fires — so it consumes
          no part of the ladder's budget for transient failures, and the
          router's circuit breaker records no failure for a call that succeeded.
        * It fires only on a permanent rejection naming the parameter we sent
          (see ``_is_token_param_rejection``), which is the one failure a
          re-send can only help by being DIFFERENT. The ladder's job is the
          opposite: re-sending the same request in the hope the provider
          recovers.
        * The extra round trip is a fast one by construction — a rejected
          request shape is refused before any generation happens — so the turn
          budget pays a refusal, not a second completion.

        If the swapped request fails too, that failure is raised (chained from
        the original, so both are in the traceback) and nothing is learned. The
        second failure is the truthful one to surface: it describes the request
        that was actually sent last, and its own category is what the ladder
        above must act on — collapsing it into the first would report a
        rate-limit as a permanent rejection.
        """
        alternative = self._other_token_param(sent_param)
        self.logger.warning(
            f"{self.provider_name} rejected '{sent_param}' on {effective_model} "
            f"({exception_log_name(rejected)}) — re-sending once with "
            f"'{alternative}'. The static expectation for this model is wrong; the "
            f"endpoint's answer wins.",
            extra={
                "status": rejected.status_code,
                "category": declared_llm_category(rejected),
            },
        )
        # Move the value rather than re-deriving it: the re-send must differ
        # from the rejected request in the KEY and in nothing else. ``pop``
        # without a default because a payload with no cap at all is a silent
        # behavior change, not a fallback.
        payload[alternative] = payload.pop(sent_param)
        try:
            response = await self._post_chat_completion(
                headers, payload, effective_model
            )
        except LLMException as still_failing:
            raise still_failing from rejected

        self._token_param_learned[effective_model] = alternative
        self.logger.warning(
            f"{self.provider_name} model {effective_model} takes "
            f"'{alternative}', not '{sent_param}' — learned for the life of "
            f"this provider instance. Add its family to "
            f"_COMPLETION_TOKENS_MODEL_FAMILIES to skip this round trip."
        )
        return response

    async def _post_chat_completion(
        self,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        effective_model: str,
    ) -> LLMResponse:
        """POST one prepared /chat/completions body and read the answer.

        Split out of ``_generate()`` so the request can be issued a second time
        under the other token-cap spelling (#510) without duplicating the
        response parsing, and so the retry is visibly ONE re-send of the SAME
        prepared payload rather than a second trip through payload assembly.
        """
        timeout = client_timeout(self.config.timeout)
        try:
            async with aiohttp.ClientSession() as session:
                async with post_waiting_out_rate_limits(
                    session,
                    f"{self.config.base_url.rstrip('/')}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as response:

                    if response.status != 200:
                        error_text = await response.text()
                        raise LLMException(
                            f"{self.provider_name} API error {response.status}: {error_text}",
                            status_code=response.status,
                            provider_error_code=extract_provider_error_code(error_text),
                        )

                    data = await response.json()

                    # Extract response content
                    if not data.get("choices") or len(data["choices"]) == 0:
                        raise LLMException(
                            f"{self.provider_name} API returned no choices"
                        )

                    choice = data["choices"][0]
                    message = choice["message"]

                    # Why generation stopped. "length" means the body was cut at
                    # max_completion_tokens and is INCOMPLETE — the caller has to
                    # be able to see that, so it travels on the response instead
                    # of being dropped here (#1094).
                    stop_reason = choice_stop_reason(choice)

                    # Extract content (empty if tool_calls present, or on a refusal)
                    content = message.get("content") or ""
                    if content:
                        content = self._validate_response_content(content)

                    # Extract tool calls if present
                    tool_calls = self._extract_tool_calls_from_message(message)
                    # If tool_calls present but no content, parse function
                    # arguments as content.
                    if tool_calls and not content:
                        try:
                            content = tool_calls[0].function.get("arguments", "{}")
                        except Exception:
                            content = "{}"

                    # Extract token usage. prompt_tokens is INCLUSIVE of cached
                    # and cache-written prompt tokens on OpenAI-family APIs, so
                    # subtract both to keep the buckets disjoint for cost
                    # summing. GPT-5.6+ reports writes (billed 1.25x input) as
                    # prompt_tokens_details.cache_write_tokens.
                    usage = data.get("usage") or {}
                    prompt_tokens = usage.get("prompt_tokens") or 0
                    output_tokens = usage.get("completion_tokens") or 0
                    tokens_used = usage.get("total_tokens") or (
                        prompt_tokens + output_tokens
                    )
                    prompt_details = usage.get("prompt_tokens_details") or {}
                    cache_read_tokens = prompt_details.get("cached_tokens") or 0
                    cache_write_tokens = prompt_details.get("cache_write_tokens") or 0
                    input_tokens = max(
                        prompt_tokens - cache_read_tokens - cache_write_tokens, 0
                    )

                    # Part of completion_tokens; absent = no figure reported.
                    reasoning_tokens = (
                        usage.get("completion_tokens_details") or {}
                    ).get("reasoning_tokens")

                    response_time = self._get_response_time_ms()

                    return LLMResponse(
                        content=content,
                        confidence=self.config.confidence_score,
                        provider=self.provider_name,
                        model=effective_model,
                        thinking_tokens=(
                            reasoning_tokens
                            if isinstance(reasoning_tokens, int)
                            else None
                        ),
                        tokens_used=tokens_used,
                        response_time_ms=response_time,
                        tool_calls=tool_calls,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                        prompt_cache_hit=bool(cache_read_tokens > 0),
                        stop_reason=stop_reason,
                    )
        except asyncio.TimeoutError:
            raise LLMException(
                f"{self.provider_name} API request timed out after {timeout}s "
                f"(model: {effective_model})",
                status_code=504,  # gateway timeout — transient/retryable
            )
        except aiohttp.ClientError as e:
            # Transport failure with no HTTP status — typed so retryability is
            # DECLARED rather than inferred from aiohttp's wording (#1287).
            # Inherited by every subclass (OpenRouter, Azure, HuggingFace).
            raise LLMException(
                f"{self.provider_name} connection error: {str(e)}", retryable=True
            )


def _mark_prompt_cache_breakpoint(
    messages: List[Dict[str, Any]],
) -> Optional[List[Dict[str, Any]]]:
    """*messages* with the first user message split at ``CACHE_BOUNDARY``, or
    None when there is nothing to mark.

    The first non-system message must be a user message with string content
    holding the boundary (the investigation prompt: the tool loop's base and
    the single shot). Its head, ending with the boundary line, carries an
    explicit ``prompt_cache_breakpoint``; the tail is this turn's case. The
    request keeps OpenAI's implicit mode, so the end of the latest message is
    still written, which a later tool-loop iteration reads. A new list is
    returned: the caller's messages are the tool loop's own.
    """
    for i, msg in enumerate(messages):
        role = msg.get("role")
        if role in ("system", "developer"):
            continue
        content = msg.get("content")
        if role != "user" or not isinstance(content, str):
            return None
        parts = cache_boundary_parts(
            content, {"prompt_cache_breakpoint": {"mode": "explicit"}}
        )
        if parts is None:
            return None
        marked = list(messages)
        marked[i] = {**msg, "content": parts}
        return marked
    return None
