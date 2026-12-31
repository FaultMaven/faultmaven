import json
import re
from typing import (
    Any,
    NamedTuple,
    Optional,
)

from faultmaven.exceptions import (
    TOKEN_LIMIT,
    LLMErrorCategory,
    declared_llm_category,
)
from faultmaven.infrastructure.security.model_content import non_case_text, provenance


class _ToolLoopBudget(NamedTuple):
    """The two limits on one tool-loop call (#614), kept apart because they
    bound different things.

    - ``soft`` — the size/cost target on ``messages`` alone:
      ``prompt_target + tool_observation_max_tokens``. The ``tools=`` payload is
      not counted against it. It governs observation elision only, exactly as
      before #614.
    - ``window`` — the receiving model's context window when the resolver knows
      it, else ``None``; ``response_reserve`` is the output room the registry
      holds for that model. Together they give the HARD cap, :meth:`hard`.
    """

    soft: int
    window: Optional[int]
    response_reserve: int = 0

    def hard(self, max_tokens: int) -> Optional[int]:
        """The prompt tokens — ``messages`` plus ``tools=`` — a call may send
        when it asks for ``max_tokens`` of completion, so that prompt plus
        completion stays inside the window: ``window - max(max_tokens,
        response_reserve)``. ``None`` when the window is unknown. Keyed on the
        call's OWN completion cap, because the loop asks for more than the
        registry's reserve (8,000 against 6,000 by default) and a truncation
        retry doubles it (to 16,000)."""
        if self.window is None:
            return None
        return self.window - max(max_tokens, self.response_reserve)


# Stands in for the elided tool-exchange groups (INV-4: never a silent drop).
# One string, so the head-fit check before the loop and the bound inside it
# reserve the same marker.
_TOOL_LOOP_ELISION_MARKER = (
    "[Earlier tool calls and their results were elided to stay within "
    "the context budget. Re-run a search if you need those specifics.]"
)


def _tool_loop_message_tokens(
    m: dict,
    provider_name: Any,
    model: Any,
    token_cache: Optional[dict] = None,
) -> int:
    """The estimator the tool-loop bound applies to one message:
    ``estimate_tokens`` for the loop's provider name and model — tiktoken
    cl100k for openai/openrouter/azure/anthropic/fireworks, ``len // 4`` for
    gemini, local and the rest. Through the router the loop passes the route
    the engine asks it for (``prompt_sizing_identity``, #3418), never the
    router's own class name."""
    from faultmaven.utils.token_estimation import estimate_tokens

    # Memoize by object identity — `messages` is append-only within a turn and
    # every dict is held alive in it, so ids are stable and the large,
    # unchanging head is tokenized once, not once per iteration.
    key = id(m)
    if token_cache is not None and key in token_cache:
        return token_cache[key]
    parts = [str(m.get("content") or "")]
    if m.get("tool_calls"):
        parts.append(str(m.get("tool_calls")))
    # Reasoning artifacts are part of the WIRE payload and must be counted, or
    # this bound is not a bound. For a thinking-carrying assistant turn the
    # provider serializes provider_metadata["assistant_content"] (Anthropic
    # thinking / redacted_thinking blocks) or ["assistant_parts"] (Gemini parts
    # with thoughtSignatures) INSTEAD OF `content` — reasoning text that can
    # run to thousands of tokens. Estimating from `content` alone under-counts
    # those turns by roughly the size of their reasoning, so the bound would
    # report "under budget" while the request it green-lights blows the
    # provider's context limit — precisely the failure it exists to prevent.
    if m.get("provider_metadata"):
        parts.append(str(m.get("provider_metadata")))
    val = estimate_tokens(
        " ".join(parts),
        provider=provider_name if isinstance(provider_name, str) else "local",
        model=model if isinstance(model, str) else None,
    )
    if token_cache is not None:
        token_cache[key] = val
    return val


def _tool_payload_tokens(
    tools: Optional[list],
    provider_name: Any,
    model: Any,
    token_cache: Optional[dict] = None,
) -> int:
    """Estimated tokens of one call's ``tools=`` payload (#614): the same
    ``estimate_tokens`` call as the messages, over the JSON the definitions are
    sent as. Memoized under a tuple key, which cannot collide with the
    messages' int keys in a shared cache."""
    if not tools:
        return 0
    from faultmaven.utils.token_estimation import estimate_tokens

    key = ("tools", id(tools))
    if token_cache is not None and key in token_cache:
        return token_cache[key]
    val = estimate_tokens(
        json.dumps(tools, default=str),
        provider=provider_name if isinstance(provider_name, str) else "local",
        model=model if isinstance(model, str) else None,
    )
    if token_cache is not None:
        token_cache[key] = val
    return val


def _is_context_length_error(exc: Exception) -> bool:
    """True if *exc* is a provider context-length / prompt-too-long rejection.

    Provider-agnostic: the gateway may enforce a smaller window than our registry
    estimate (proxy/aggregator/reduced-context serving). We classify ONLY on
    length-specific phrases — deliberately NOT on a bare ``400 + "token"`` or the
    generic Pydantic phrase ``"string too long"``, which fire on ordinary
    request-validation errors and would trigger needless fallback retries.

    Two shapes reach here, and each has its own authoritative signal.

    The **retry-loop path** (``with_retry`` → ``handle_error`` classifies the
    overflow as ``TOKEN_LIMIT`` → ``_generate_structured_output_inner``
    re-raises a ``MilestoneEngineError``) stamps the shared ``TOKEN_LIMIT``
    error_code on the raised exception. Recognizing that deterministic engine
    signal — and walking the ``__cause__`` chain in case it is wrapped — is
    what makes the degrade-recovery in ``_generate_structured_output`` actually
    reachable for an overflow that surfaced through the retry loop. Without it
    a *recoverable* overflow fails the turn instead of degrading to the minimal
    fallback prompt (the NO-COLLAPSE guarantee; #662).

    A **raw provider exception** (proxy/aggregator path) carries the typed
    ``LLMErrorCategory`` the provider boundary stamped on it (#509). This used
    to re-match ``CONTEXT_OVERFLOW_PHRASES`` — the same tuple the error handler
    matched, imported from it so the two could not drift. Asking the exception
    what it IS removes the drift question rather than managing it: there is one
    classification, made once, and both readers get the same answer because
    there is only one answer.
    """
    # Deterministic engine signal from the retry-loop path (see docstring).
    # ``seen`` bounds the walk: ``__cause__`` is assignable, so a hand-built cycle
    # would otherwise spin here — and hanging this classifier would stall the very
    # turn the degrade path exists to rescue. (We cannot reuse
    # ``api.exception_handlers._walk_cause_chain``; core importing the API layer
    # breaks import-linter contract 2.)
    cursor: Optional[BaseException] = exc
    seen: set[int] = set()
    while cursor is not None and id(cursor) not in seen:
        if getattr(cursor, "error_code", None) == TOKEN_LIMIT:
            return True
        seen.add(id(cursor))
        cursor = cursor.__cause__

    return declared_llm_category(exc) is LLMErrorCategory.CONTEXT_OVERFLOW


# Appended to a tool result the tool loop cut at the cap (#1088).
TOOL_RESULT_TRUNCATED_MARKER = "\n[truncated]"

# In place of a tool result redaction could not read within its time limit.
TOOL_RESULT_WITHHELD = (
    "Error: this result was withheld. It is too large or too complex to check "
    "for secrets. Ask for a smaller part of the file."
)
# In place of one that waited too long for other long texts to be read.
TOOL_RESULT_NOT_READ = (
    "Error: this result was not read. Too many long texts are being checked for "
    "secrets at the moment. Go on without it; it may be asked for again later."
)
#: How long a tool result waits for them. The turn goes on without it after that.
TOOL_RESULT_WAIT_SECONDS = 10.0

#: Everything ``fixed_text_like`` joins.
FIXED_TEXTS = frozenset({TOOL_RESULT_TRUNCATED_MARKER})


def fixed_text_like(text: str, fixed: str) -> str:
    """``fixed``, a marker these helpers write, in the kind of ``text``, ready
    to join it.

    The tool loop cuts a result after redaction (minted case text, #1998), and
    minted text joined to a plain ``str`` raises. So beside a minted result the
    fixed text is minted too, as text with no case content (``non_case_text``).

    That claim holds only for a closed set, checked here whatever ``text``
    is: :data:`FIXED_TEXTS`. Anything else raises ``ValueError``, so text with
    case content in it — a title, a note — cannot be minted here as non-case:
    it needs a real mint at its own call site.
    """
    if type(fixed) is not str or fixed not in FIXED_TEXTS:
        raise ValueError(
            "fixed_text_like joins only the truncation marker; any other text "
            "needs a real mint (case_redacted, or non_case_text at a "
            "census-declared site)"
        )
    if provenance(text) is not None:
        return non_case_text(fixed)
    return fixed
