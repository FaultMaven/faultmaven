"""
OpenRouter provider implementation.

OpenRouter is an OpenAI-compatible multi-model gateway, so the wire protocol
(request/response shape, tool calling, response_format) is identical to
:class:`OpenAIProvider` and is inherited unchanged.

What is NOT inherited is structured-output capability detection. OpenRouter
model ids are namespaced as ``vendor/model`` (e.g. ``anthropic/claude-sonnet-4-6``,
``google/gemini-2.5-flash``, ``meta-llama/llama-3.3-70b``). OpenAIProvider's
capability heuristics key off OpenAI model *names* (gpt-4o, gpt-5, o1, ...),
which never match a namespaced id — so every routed model would silently
collapse to FUNCTION_CALLING regardless of what the underlying model actually
supports. This subclass detects capability from the routed family instead.
"""

from typing import Optional

from faultmaven.infrastructure.llm.claude_model_id import claude_thinking_is_opt_in
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputCapability,
)

from .openai_provider import OpenAIProvider


class OpenRouterProvider(OpenAIProvider):
    """OpenRouter gateway provider (OpenAI-compatible wire protocol)."""

    # The routed model is not necessarily OpenAI's, and no breakpoint has
    # been measured through this gateway: never send one.
    _SENDS_PROMPT_CACHE_BREAKPOINTS = False

    #: This provider's label: what ``provider_name`` returns, what
    #: ``llm_requests_total`` and ``llm_provider_calls_total`` carry, and what
    #: the model dispatch reads statically for its own reports (#1998).
    LABEL = "openrouter"

    @property
    def provider_name(self) -> str:
        return self.LABEL

    @classmethod
    def _uses_completion_tokens_param(cls, model_name: str) -> bool:
        """OpenRouter's unified API uses the legacy ``max_tokens`` for every
        routed vendor (it normalizes the parameter at its gateway), so we never
        substitute ``max_completion_tokens`` — unlike direct OpenAI, where the
        GPT-5 / o-series models reject ``max_tokens``.

        This is the OPENING GUESS for every route, not a guarantee about the
        gateway (#510): the inherited ``_generate()`` still reads a rejection
        that names ``max_tokens`` and re-sends once under the other spelling,
        so a route whose normalization does not hold is corrected and
        remembered rather than failing. Returning ``False`` here says "start
        with the legacy name", which is the right FIRST move for a gateway
        that normalizes — it is no longer an assertion the request depends
        on."""
        return False

    @classmethod
    def _caps_reasoning_effort(cls, model_name: str) -> bool:
        """OpenRouter controls reasoning through its own gateway-normalized
        ``reasoning`` object, not the top-level OpenAI ``reasoning_effort`` field
        — passing the latter for a routed model (e.g. ``openai/gpt-5``) is at
        best ignored and at worst rejected. Opt out, mirroring
        ``_uses_completion_tokens_param``; a reasoning cap for OpenRouter routes
        belongs in the gateway's own knob, not this OpenAI-specific param."""
        return False

    @classmethod
    def _defaults_reasoning(cls, model_name: str) -> bool:
        """The direct-OpenAI gpt-5.6 accommodation (omit ``temperature``, send
        ``reasoning_effort: "none"`` with tools) must not leak onto
        ``openai/gpt-5.6-*`` routes: the gateway normalizes ``temperature``
        itself and rejects-or-ignores the top-level ``reasoning_effort`` (see
        ``_caps_reasoning_effort``). Opt out, mirroring the sibling
        predicates."""
        return False

    def thinking_off_delivered(self, model: Optional[str] = None) -> bool:
        """False on an ``anthropic/*`` route whose model thinks by default.

        This adapter sends a routed Claude model no thinking control at all
        (see ``_caps_reasoning_effort``), so a thinking-off request reaches it
        as an omitted ``thinking``: off where thinking is opt-in
        (``claude_thinking_is_opt_in``), and possibly thinking on every other
        Claude model, as claude-sonnet-5-5 did through the Anthropic adapter
        before its control was measured (#3238). Other vendors' routes keep
        the base answer."""
        vendor, _, suffix = self.get_effective_model(model).lower().partition("/")
        if vendor != "anthropic":
            return True
        return claude_thinking_is_opt_in(suffix)

    def get_structured_output_capability(
        self, model: Optional[str] = None
    ) -> StructuredOutputCapability:
        """Detect capability from the routed ``vendor/model`` id.

        - ``openai/*`` — reuse OpenAI's strict-json_schema heuristics on the
          routed suffix (so ``openai/gpt-5`` correctly reports STRICT).
        - everything else — FUNCTION_CALLING. OpenRouter normalizes tool
          calling across vendors, and the engine's FUNCTION_CALLING strategy
          forces ``tool_choice=required``; the inherited OpenAI-compatible
          response path extracts ``tool_calls`` and tolerates empty content.
          This is the reliable, gateway-agnostic enforcement path. We do NOT
          claim STRICT for non-OpenAI vendors because json_schema strict-mode
          passthrough is model-dependent and unverified per route (an
          empirical probe, not a static guarantee).

        Note: ``response_schema``-style native enforcement (Gemini direct)
        is intentionally not assumed here — through OpenRouter's OpenAI shim
        those models are driven via tool calling.
        """
        effective_model = self.get_effective_model(model)
        vendor, sep, suffix = effective_model.lower().partition("/")

        if sep and vendor == "openai":
            # Classify the routed suffix with OpenAI's own name heuristics.
            return self._capability_for_model_name(suffix)

        return StructuredOutputCapability.FUNCTION_CALLING
