"""Generating the engine's structured LLM output: the tool-augmented investigation loop, the tool-loop token budget, and the single-shot fallback, all behind one collaborator so every caller shares the same tool-loop constants."""

import asyncio
import inspect
import json
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import Any, Callable, Mapping, NamedTuple, Optional, Sequence

from faultmaven.config.tenant_context import usable_tenant_id
from faultmaven.core.investigation.lifecycle_metrics import (
    answer_after_gathering_total,
    inference_starved_total,
    prompt_context_recovery_total,
)
from faultmaven.core.investigation.llm_error_handler import (
    OutputTruncationError,
    ProviderRefusalError,
    classify_token_limit_reason,
    deadlines_spent_into,
    is_output_truncation_error,
    is_truncated_json_error,
)
from faultmaven.core.investigation.milestone_engine.dependencies import (
    da_target,
    turn_routing,
)
from faultmaven.core.investigation.milestone_engine.errors import MilestoneEngineError
from faultmaven.core.investigation.milestone_engine.retrieval_scope import (
    case_retrieval_scope,
)
from faultmaven.core.investigation.milestone_engine.structured_output import (
    _fix_enum_violations,
    _normalize_state_updates,
    _parse_nested_json,
    _parse_schema_tool_call,
    _parse_text_as_schema,
    _synthesize_agent_response,
    _validate_with_degradation,
)
from faultmaven.core.investigation.milestone_engine.terminal_turns import (
    TERMINAL_QA_TOOLS,
)
from faultmaven.core.investigation.milestone_engine.tool_messages import (
    _build_da_system_instruction,
    _build_finish_gathering_tool,
    _build_schema_tool,
    _gathering_nudge,
    _schema_tool_nudge,
    _tool_call_nudge,
)
from faultmaven.core.investigation.prompts.templates.tool_text import (
    NO_TOOLS,
    GivenTools,
    tools_line,
)
from faultmaven.core.investigation.reliability_metrics import (
    tool_call_attempts_total,
)
from faultmaven.core.investigation.schemas import (
    BaseInteractionResponse,
)
from faultmaven.core.investigation.tool_loop_metrics import (
    tool_result_chars,
    tool_result_relayed_total,
    tool_result_truncated_total,
)
from faultmaven.core.investigation.turn_budget import (
    can_afford_next_attempt,
    clamp_to_turn_budget,
    hold_back_turn_budget,
    spendable_turn_budget,
)
from faultmaven.exceptions import (
    PROVIDER_REFUSED,
    LLMOutputFloorError,
    LLMTurnBudgetSpent,
    RawModelContentRefused,
    TruncationRetryUnaffordable,
)
from faultmaven.infrastructure.llm.dispatch import (
    route_model_call,
    send_to_model,
)
from faultmaven.infrastructure.llm.json_response import (
    json_payload_text,
)
from faultmaven.infrastructure.llm.metering import (
    active_token_tracker,
    record_investigation_call,
    record_provider_call,
)
from faultmaven.infrastructure.llm.provider_timeout import allow_call_time
from faultmaven.infrastructure.llm.providers import (
    ReasoningIntent,
    StopReason,
    normalize_stop_reason,
)
from faultmaven.infrastructure.llm.structured_output_capability import (
    StructuredOutputMode,
)
from faultmaven.infrastructure.llm.truncation import generate_with_truncation_retry
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.infrastructure.security.model_content import (
    case_redacted,
    case_redacted_head,
    model_output,
    non_case_text,
)
from faultmaven.infrastructure.security.redaction import (
    RedactionBusyError,
    RedactionLimitReached,
)
from faultmaven.infrastructure.security.secrets.reading import longest_wait
from faultmaven.modules.agent.tools.kb_configs.case_evidence_config import (
    is_empty_result,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.loggable_key import loggable_id
from faultmaven.utils.model_context import prompt_sizing_identity
from faultmaven.utils.schema_converter import omit_schema_properties

from .affordances import (
    _schema_prompt_instruction,
)
from .response_synthesis import (
    schema_answer_stop_reason,
)
from .text_budget import (
    _TOOL_LOOP_ELISION_MARKER,
    KB_QA_ANSWER_TRUNCATED_MARKER,
    KB_QA_RELAY_PREFIX,
    KB_QA_RETURN_LINES,
    TOOL_RESULT_NOT_READ,
    TOOL_RESULT_TRUNCATED_MARKER,
    TOOL_RESULT_WAIT_SECONDS,
    TOOL_RESULT_WITHHELD,
    _elide_answer_middle,
    _is_context_length_error,
    _tool_loop_message_tokens,
    _tool_payload_tokens,
    _ToolLoopBudget,
    fixed_text_like,
    kb_qa_relay_suffix,
    relay_suffix_of,
)

logger = logging.getLogger(__name__)


# Generation cap for schema-bound calls, and the ceiling the truncation ladder
# may raise it to. Investigation schemas (``_Verification`` especially) are
# large and turn 2+ carries substantial context, so the starting cap is
# generous; the ceiling bounds how much a single turn may spend chasing an
# answer that keeps overrunning. Reaching the ceiling is the signal to switch
# levers — from "give the answer more room" to "give the answer more room by
# shrinking the question" (the #662 minimal-prompt degrade).
STRUCTURED_OUTPUT_MAX_TOKENS = 8000


STRUCTURED_OUTPUT_MAX_TOKENS_CEILING = 16000


# What a refused structured call is re-issued without, once (#1770 ruling): the
# optional fields whose absence costs nothing new. The reasoning-first gate handles
# a missing ``evidence_trail``; nothing reads ``check_readings`` (#3597).
REFUSAL_OMITTED_FIELDS = frozenset({"check_readings", "evidence_trail"})


#: Rebuilds the turn's prompt for the non-tool fallback, carrying the texts
#: the tool loop's finding tools returned (#3253, ``_carried_results``). The
#: answer after a gathering step also passes ``observation_tokens``, the
#: results' own allowance beside the prompt's target, and ``sizing_provider``
#: and ``sizing_model``, the model it is sent to (#3625).
FallbackPromptBuilder = Callable[..., str]


#: The tools whose results the non-tool fallback carries (#3253): what they
#: return is a finding about the case. Not kb_qa, whose answer brings runbook
#: citations a fallback reply cannot confirm, nor vectorize_file, whose text
#: directs the loop's next tool call. reclassify_evidence is carried, its
#: failure included: it changed the turn's case, and a reply that does not know
#: could deny it (#3625). A tool
#: added here lists in ``_ADVISORY_KEYS`` any field it writes to direct the
#: loop's next call. An empty case-evidence search is not carried: it says
#: the index held nothing, and names search_file when the loop offered it.
_FALLBACK_CARRIED_TOOLS = frozenset(
    {
        "search_file",
        "deep_analysis",
        "case_evidence_search",
        "web_search",
        "find_entity",
        "list_top_entities",
        "reclassify_evidence",
    }
)

#: What a gathering step hands to its answer (#3625): the fallback's set, and
#: ``kb_qa``, whose runbooks the answer confirms (``KbCitations``).
_GATHERED_TOOLS = _FALLBACK_CARRIED_TOOLS | {"kb_qa"}

#: What a gathering step tells its answer about a call that found nothing to
#: report (#3625). The answer cannot search again, so it must not read a search
#: that failed as one that found nothing, nor as one never tried. Neither the
#: tool nor its error is quoted: the prompt gives no tool (#1939), and an error
#: tells the loop what to call next.
_FAILED_CALL_LEADS: Mapping[str, str] = MappingProxyType(
    {
        "search_file": "A file search",
        "deep_analysis": "A file analysis",
        "case_evidence_search": "A search of the case's indexed files",
        "kb_qa": "A knowledge-base search",
        "web_search": "A web search",
        "find_entity": "An entity lookup",
        "list_top_entities": "An entity lookup",
    }
)
_EMPTY_EVIDENCE_SEARCH = (
    "A search of the case's indexed files had nothing to search: no file of "
    "this case is indexed. It says nothing about what the files contain."
)

#: The time an answer after gathering is given (#3625): what the gathering step
#: leaves it of the turn, and what one call may take where the provider's base
#: timeout is shorter. Measured on gpt-6-luna-1 at low effort, 2026-12-30 and
#: 2026-12-31: 272 calls, 65 over the shipped 30 s base, six over 40 s, the
#: slowest 44 s. Two calls and the pause between them fit the shipped 120 s
#: turn when gathering was short.
ANSWER_SECONDS = 50.0

#: The fields a carried dict result loses, per tool: what the tool wrote to
#: direct the loop's next call (list_top_entities' ``note`` names
#: find_entity; search_file's ``truncation_note`` names a parameter in its
#: excerpts form, and its counts are carried in other fields;
#: reclassify_evidence's ``note`` says the new index comes next turn, and the
#: answer's prompt is built after it), not a finding (#3253). find_entity's ``note``, which says what an empty list means, is
#: carried.
_ADVISORY_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "list_top_entities": frozenset({"note"}),
        "search_file": frozenset({"truncation_note"}),
        "reclassify_evidence": frozenset({"note"}),
    }
)


def _observation_tokens() -> int:
    """The tool results' allowance beside the prompt's target."""
    from faultmaven.config.settings import get_settings

    try:
        return get_settings().prompt_budget.tool_observation_max_tokens
    except Exception:
        return 16_000


def _tool_call_ids(messages: list[dict]) -> frozenset[str]:
    """The ids of the tool results ``messages`` carries."""
    return frozenset(
        str(m["tool_call_id"])
        for m in messages
        if m.get("role") == "tool" and m.get("tool_call_id")
    )


@dataclass
class RefusalState:
    """One engine call's refusal (#1770). Once ``seen``, every later request
    is reduced, and the call takes neither the no-tools fallback nor #662."""

    seen: bool = False


@dataclass
class StarveState:
    """One engine call's starved INFERENCE call (#2802). Once ``lowered``,
    every later request of the call, #662's degrade included, is sent without
    the reasoning intent and its floor: the re-issue runs once per engine call."""

    lowered: bool = False


class ToolFinding(NamedTuple):
    """One tool result kept for a later call: the tool, its data, its call,
    and whether it failed."""

    tool: str
    data: Any
    call_id: str = ""
    failed: bool = False


@dataclass
class GatheringStep:
    """One engine call's gathering step (#3625): the tool loop calls tools and
    says when it is done, and a call without tools then writes the answer. The
    loop fills ``findings``, whichever way it ends."""

    findings: list[ToolFinding] = field(default_factory=list)


def _record_answer_reasoning(response: Any) -> None:
    """Count whether an answer after gathering was reasoned (#3625)."""
    if getattr(response, "cached", False) is True:
        return
    tokens = getattr(response, "thinking_tokens", None)
    if not isinstance(tokens, int):
        outcome = "unreported"
    else:
        outcome = "reasoned" if tokens > 0 else "unreasoned"
    answer_after_gathering_total.labels(outcome=outcome).inc()
    logger.info("Answer after gathering: %s (reasoning tokens: %s)", outcome, tokens)


def _is_refusal(response: Any, schema_model: Any) -> bool:
    """A reply the engine re-issues reduced: ``CONTENT_FILTER`` on a schema
    declaring a field to omit; any other schema would be refused again."""
    stop = normalize_stop_reason(getattr(response, "stop_reason", None))
    return stop is StopReason.CONTENT_FILTER and not REFUSAL_OMITTED_FIELDS.isdisjoint(
        getattr(schema_model, "model_fields", {})
    )


def _reissue_budget(da_provider: Any) -> Optional[float]:
    """The receiving provider's request timeout ``T`` when the turn budget fits
    one attempt of it, else ``None``: the DA provider's own (``config.timeout``),
    else that of the provider the router sends it to, ``STRUCTURED_OUTPUT_PROVIDER``
    when set, else CHAT's (#2983). Never the refused call's own duration, which
    a refusal makes short."""
    seconds = getattr(getattr(da_provider, "config", None), "timeout", None)
    if not isinstance(seconds, (int, float)):
        from faultmaven.config.role_routing import resolve_role
        from faultmaven.config.settings import get_settings
        from faultmaven.infrastructure.llm.provider_timeout import provider_timeout
        from faultmaven.infrastructure.llm.router import resolve_chat_provider_name

        settings = get_settings()
        route = resolve_role(settings.llm, "da")
        receiver = (
            route.provider if route.pinned else resolve_chat_provider_name(settings)
        )
        seconds = provider_timeout(receiver, settings)
    affords = can_afford_next_attempt(spendable_turn_budget(), 0.0, float(seconds))
    return float(seconds) if affords else None


def _crosses_turn_ceiling() -> bool:
    """Whether the active turn's metered spend is over the per-turn token
    ceiling (#611); logged when it is."""
    tracker = active_token_tracker.get()
    if tracker is None:
        return False
    try:
        from faultmaven.config.settings import get_settings

        ceiling = get_settings().prompt_budget.turn_token_ceiling
    except RawModelContentRefused:
        # A refusal is a programming error, never a fallback (#1998).
        raise
    except Exception:
        ceiling = 150000
    if tracker.spend_weighted_tokens <= ceiling:
        return False
    logger.warning(
        f"Turn spend ({tracker.spend_weighted_tokens} "
        f"cost-weighted tokens) exceeded ceiling ({ceiling}). "
        f"Forcing the tool loop to wrap up."
    )
    return True


def _refused(where: str) -> MilestoneEngineError:
    """The final refusal; never chained, so no provider error on the cause
    chain re-routes its 503 (``llm_service_error_http_exception``)."""
    return MilestoneEngineError(
        f"The provider refused the structured call ({where}).",
        error_code=PROVIDER_REFUSED,
    )


def _omitted(tools: list[dict]) -> list[dict]:
    return [omit_schema_properties(tool, REFUSAL_OMITTED_FIELDS) for tool in tools]


def _schema_answer(response: Any, schema_tool_name: str, schema_model: Any) -> Any:
    """The schema-tool answer *response* carries, parsed, or ``None``."""
    for tc in getattr(response, "tool_calls", None) or []:
        if tc.function.get("name", "") == schema_tool_name:
            try:
                return _parse_schema_tool_call(tc, schema_model)
            except RawModelContentRefused:
                raise
            except Exception:
                return None
    return None


# Visible-output floor declared with ``ReasoningIntent.INFERENCE`` on the
# tool-less single-shot diagnostic call (fm#1116). INFERENCE lifts the
# provider's starvation guards, so the router requires a floor (#1117).
# Anchor: the full Diagnosis body on the replayed case_bf484a484a77 turn 9
# measured 1,495-1,756 completion tokens at effort none and 1,641-1,8xx at
# low/medium (probe results_reasoning.jsonl); 2048 sits above every observed
# body and well under STRUCTURED_OUTPUT_MAX_TOKENS, so the floor never raises
# the cap and only forbids a starvable partition.
TOOLLESS_INFERENCE_OUTPUT_FLOOR = 2048


# A starved INFERENCE call (#2802): hidden reasoning took the whole cap. It
# surfaces three ways, all read as one signal (``LLMOutputFloorError``) while the
# intent is on: the router's floor check, a provider that reports the cut itself
# (Gemini raises on finishReason=MAX_TOKENS before the router sees a body), and
# a returned body cut at the cap. Instead of doubling the cap, the call is
# re-issued once per engine call without the intent, at the provider's default
# for a structured call ("low" effort on the OpenAI reasoning families, the
# capped thinkingLevel on Gemini 3.x), when the turn budget affords this
# fraction of the starved attempt's own duration. Measured 2026-11-14 on Azure
# gpt-6-luna-1 over three replayed single-shot turns: a starved attempt took
# 52-63 s, and the same turns at "low" took at most 32 s and never starved (48
# calls). The estimate only decides whether to try: the routed attempt is
# clamped to what is left. Not the retry ladder's own rule (the worst attempt
# observed, i.e. the starved one): the lowered attempt is cheaper by
# construction, and that rule would refuse nearly every re-issue in a 120 s
# turn. Not a bigger cap: at ~140 output tokens/s a doubled 16,000-token attempt
# takes about the whole 120 s turn budget.
STARVED_INFERENCE_RETRY_COST_FRACTION = 0.6


def _reads_as_cut(text: str) -> bool:
    """Whether *text*, parsed as JSON, ran out (``is_truncated_json_error``)."""
    try:
        json.loads(text, strict=False)
    except json.JSONDecodeError as exc:
        return is_truncated_json_error(exc, text)
    return False


class StructuredOutputGenerator:
    """Drives the tool-augmented and single-shot structured-output generation paths, holding the class constants (MAX_TOOL_ITERATIONS, TOOL_RESULT_MAX_CHARS, MAX_DEEP_ANALYSIS) that bound them."""

    # Constants for tool-augmented generation
    #
    # What bounds a turn's tool loop (#611, #614). The loop makes
    # MAX_TOOL_ITERATIONS + 1 iterations: 0..MAX_TOOL_ITERATIONS-1 may call
    # tools, the last is schema-only. Each is one call, plus one truncation
    # retry when it is cut, and a refused one is re-issued once per engine
    # call (#1770): at most 2 x (MAX_TOOL_ITERATIONS + 1) + 1 calls.
    #
    # The MESSAGE bound is structural. _bound_tool_loop_messages trims the
    # ``messages`` of every call to the SOFT cap from _resolve_tool_loop_budget:
    #
    #     soft = PROMPT_TARGET_TOKENS + PROMPT_TOOL_OBSERVATION_MAX_TOKENS
    #          = 32,000 + 16,000 = 48,000 with shipped defaults.
    #
    # That is a bound on ``messages`` only, in ESTIMATED tokens: providers with
    # no local tokenizer (gemini, and the router, whose name is not a provider)
    # are estimated at len // 4, which read 1.5-1.7x under cl100k on two log
    # samples. It does not count the ``tools=`` payload (measured sizes:
    # prompt-sizing-optimization.md §4.3), which only the WINDOW bounds (#614):
    # when the resolver knows the receiving model's context window, the HARD
    # cap holds messages plus that call's tools= payload (the schema tool alone
    # on the final iteration) to what the window leaves beside the completion
    # the call asks for — its max_tokens (8,000; 16,000 on a truncation retry,
    # which is bounded again), or the registry's reserve if larger.
    # _fit_tool_loop_base fits the base to that before the first call,
    # re-assembling it for the receiving model, or refusing the loop, when it
    # does not fit; with the window unknown it never touches the base. Through
    # the router, the receiving model is the route the engine asks it for
    # (``prompt_sizing_identity``, #3418). With no window known or a large one,
    # the loop sends and elides exactly what it did before.
    #
    # PROMPT_TURN_TOKEN_CEILING (150,000) is a separate, METERED net: after each
    # non-final call it compares the turn's spend_weighted_tokens — real
    # provider tokens of every metered call in the turn (messages, tools
    # payload, output, truncation retries, fallback attempts, LLM calls made by
    # tools), cache reads weighted 0.25 — and once over, every remaining
    # iteration is schema-only. It can change the loop only when crossed within
    # the first MAX_TOOL_ITERATIONS - 1 calls (after that, the next iteration is
    # final anyway), i.e. when those calls average more than 50,000 each with
    # defaults. That is NOT excluded by the message bound. On an uncached turn
    # with a full-size base and the Diagnosis schema, the base, system
    # instruction and tools alone take most of the ceiling (the sum is in
    # prompt-sizing-optimization.md §4.3); the observation allowance, outputs,
    # or a len // 4 undercount carries it past 150,000, and the ceiling removes
    # the last tool round.
    # Where the provider serves the repeated prefix from its prompt cache on
    # calls after the first, that prefix counts at 0.25 and the ceiling stays
    # out of normal turns.
    #
    # Raising PROMPT_TARGET_TOKENS or PROMPT_TOOL_OBSERVATION_MAX_TOKENS moves
    # the metered spend toward the ceiling; raise the ceiling with them. Pinned
    # by TestToolLoopSpendBound in test_milestone_engine_tool_loop.py, and what
    # each cap counts by TestToolLoopBoundSplitsSoftAndHardCaps /
    # TestToolLoopBaseFitsTheReceivingModel.
    MAX_TOOL_ITERATIONS = 4
    TOOL_RESULT_MAX_CHARS = 8000
    MAX_DEEP_ANALYSIS = 1

    def __init__(self, *, deps, vectorizer) -> None:
        self.deps = deps
        self.vectorizer = vectorizer

    def _resolve_tool_loop_budget(
        self, provider_name: Optional[str], *, model_name: Optional[str]
    ) -> _ToolLoopBudget:
        """The two caps on every tool-loop call (#614). The SOFT cap is
        ``prompt_target + a bounded observation scratchpad`` on ``messages``
        alone — the base task fits the jar, the accumulated tool observations get
        a bounded allowance. The HARD cap comes from the model's window when
        known: no call's prompt — messages plus the tools payload it carries —
        plus the completion it asks for may exceed it (``_ToolLoopBudget.hard``).
        """
        from faultmaven.utils.model_context import resolve_model_budget

        obs = _observation_tokens()
        try:
            pn = provider_name if isinstance(provider_name, str) else None
            resolved = resolve_model_budget(pn, model_name)
            return _ToolLoopBudget(
                soft=resolved.prompt_target + obs,
                window=resolved.context_window,  # None: unknown, trust the target
                response_reserve=resolved.response_reserve or 0,
            )
        except Exception:
            # Best-effort — never let budget resolution break a turn.
            return _ToolLoopBudget(soft=32_000 + obs, window=None)

    def _bound_tool_loop_messages(
        self,
        messages: list[dict],
        budget_tokens: int,
        provider_name: Optional[str],
        token_cache: Optional[dict] = None,
        *,
        model_name: Optional[str],
        tools: Optional[list[dict]],
        window_tokens: Optional[int],
    ) -> list[dict]:
        """Keep one tool-loop call within its two caps by eliding the OLDEST
        tool-exchange groups (an assistant tool-call message plus its tool
        results), preserving the system + base task messages and the
        most-recent exchanges. This bounds the ACCUMULATED tool observations so
        the request cannot grow unbounded across iterations.

        - ``budget_tokens`` is the SOFT cap: ``messages`` alone, a size/cost
          target. The ``tools=`` payload is not counted against it, so where no
          window is known the bound is exactly what it was before #614.
        - ``window_tokens`` is the HARD cap: the prompt tokens the receiving
          model's window leaves beside THIS call's completion
          (``_ToolLoopBudget.hard(max_tokens)``), or ``None`` when the window is
          unknown. ``messages`` PLUS ``tools`` — the list sent as ``tools=`` on
          this call, the schema tool alone on the final iteration — must fit it
          (#614). A request that would still exceed it is refused with
          ``ToolCallingUnsupportedError`` (the caller takes the non-tool path),
          never returned; ``_fit_tool_loop_base`` makes that unreachable for the
          head it has fitted, at the first attempt's completion cap.

        Both are REQUIRED keywords, so no call site can bound a request while
        silently skipping the window or leaving its tools uncounted: ``None``
        states "no tools" / "window unknown".

        Invariants: the elided span is replaced by a single marker (INV-4 — never
        a silent drop; the agent can re-run a search), and whole assistant/tool
        groups are elided together so tool_call ↔ tool_result pairing stays valid
        (providers reject an orphan tool result).
        """

        def _tok(m: dict) -> int:
            return _tool_loop_message_tokens(m, provider_name, model_name, token_cache)

        msg_cap = budget_tokens
        tools_tokens = 0
        if window_tokens is not None:
            tools_tokens = _tool_payload_tokens(
                tools, provider_name, model_name, token_cache
            )
            msg_cap = min(msg_cap, window_tokens - tools_tokens)
        total = sum(_tok(m) for m in messages)
        if total <= msg_cap:
            return messages

        head = messages[:2]  # system + base task (always kept)
        rest = messages[2:]
        groups: list[list[dict]] = []
        for m in rest:
            if m.get("role") == "assistant" or not groups:
                groups.append([m])
            else:
                groups[-1].append(m)

        # Fixed text, no case content: minted as such (#1998).
        marker = {"role": "user", "content": non_case_text(_TOOL_LOOP_ELISION_MARKER)}
        # Counted WITHOUT the by-id cache: the marker is not held in `messages`,
        # so once the returned list is dropped its address can be reused by a
        # later message dict — which would then read the marker's count from the
        # cache and be under-counted (#614).
        marker_tokens = _tool_loop_message_tokens(marker, provider_name, model_name)
        head_tokens = sum(_tok(m) for m in head)
        avail = msg_cap - head_tokens - marker_tokens
        kept: list[list[dict]] = []
        for g in reversed(groups):
            gt = sum(_tok(m) for m in g)
            if gt <= avail:
                kept.insert(0, g)
                avail -= gt
            else:
                break
        if len(kept) == len(groups):
            out, sent = messages, total  # nothing to elide (head near the cap)
        else:
            logger.warning(
                "tool_loop_context_bounded: elided %d of %d tool-exchange group(s) "
                "to fit the %d-token budget",
                len(groups) - len(kept),
                len(groups),
                msg_cap,
            )
            out = list(head) + [marker]
            for g in kept:
                out.extend(g)
            sent = msg_cap - avail
        if window_tokens is not None and sent + tools_tokens > window_tokens:
            from faultmaven.exceptions import ToolCallingUnsupportedError

            raise ToolCallingUnsupportedError(
                message=(
                    f"Tool-loop head plus tools payload exceeds the "
                    f"{window_tokens}-token window budget; not sending."
                ),
                provider=provider_name if isinstance(provider_name, str) else None,
                model=model_name,
            )
        return out

    async def _fit_tool_loop_base(
        self,
        messages: list[dict],
        tools: list[dict],
        budget: _ToolLoopBudget,
        provider_name: Optional[str],
        max_tokens: int,
        base_prompt_builder: Optional[Callable[..., str]] = None,
        token_cache: Optional[dict] = None,
        *,
        model_name: Optional[str],
        redaction_ctx: CaseRedactionContext,
    ) -> list[dict]:
        """Return the loop's opening ``[system, base task]`` messages with the
        base sized to the WINDOW of the model that receives the tool loop
        (#614), or refuse the loop.

        The base arrives assembled for the router's route
        (``prompt_sizing_identity``), but the loop sends it to ``provider_name``
        / ``model_name`` — with ``DA_PROVIDER``, a dedicated model whose window
        can be too small for it — beside a system instruction and a ``tools=``
        payload the assembly never saw. When that window is known, the head must fit
        ``budget.hard(max_tokens)`` — the window less the completion the first
        attempt asks for — beside the largest ``tools`` list the loop offers and
        the elision marker, or no iteration's request can.

        Only the window. When it is unknown, or the head fits it, the base is
        sent as assembled, exactly as before #614: the SOFT cap governs
        observation elision, not the base, and shrinking the base to it would
        send less case context to buy observation room nobody was short of.

        When it does not fit, it is RE-ASSEMBLED through the same allocator at
        the room that is left (``base_prompt_builder(target_tokens=...,
        provider_name=..., model_name=...)`` → ``get_prompt_for_case``), which
        drops content by the assembly's own priority rules and, if even that
        cannot fit, takes the minimal fallback prompt. The rebuilt text is raw
        case content, so it is redacted like the original, and it goes in a NEW
        message dict; the dropped one's count leaves the by-id ``token_cache``
        with it, so a later dict reusing its address cannot read it. A base that
        still does not fit — or no builder — raises
        ``ToolCallingUnsupportedError``: nothing is sent, and the caller takes
        the non-tool path through the router the original base was sized for.

        Counted through ``token_cache`` on the loop's own message dicts, so the
        head is tokenized once per turn here, and the bound reuses the counts.
        """
        from faultmaven.exceptions import ToolCallingUnsupportedError

        limit = budget.hard(max_tokens)
        if limit is None:
            return messages  # window unknown: nothing to overflow, send as main

        def _tok(m: dict) -> int:
            return _tool_loop_message_tokens(m, provider_name, model_name, token_cache)

        system_msg, base_msg = messages[0], messages[1]
        tools_tokens = _tool_payload_tokens(
            tools, provider_name, model_name, token_cache
        )
        fixed = (
            _tok(system_msg)
            + _tool_loop_message_tokens(
                {"content": _TOOL_LOOP_ELISION_MARKER},
                provider_name,
                model_name,
            )
            + tools_tokens
        )
        room = limit - fixed
        base_tokens = _tok(base_msg)
        if base_tokens <= room:
            return messages

        # What the base is re-assembled FOR: the name and model the tool loop
        # sends to, so the allocator counts with this estimator and clamps to
        # this model's window.
        sizing_provider = provider_name if isinstance(provider_name, str) else None
        model = model_name if isinstance(model_name, str) else None
        logger.warning(
            "tool_loop_base_resized: base task prompt (%d tokens) does not fit the "
            "%d-token window of provider %s (model %s) beside a %d-token "
            "completion and %d tokens of system instruction, tools payload and "
            "elision marker; re-assembling it at %d tokens",
            base_tokens,
            budget.window,
            provider_name,
            model,
            budget.window - limit,
            fixed,
            room,
        )
        resized: Optional[str] = None
        if base_prompt_builder is not None and room > 0:
            try:
                resized = await case_redacted(
                    base_prompt_builder(
                        target_tokens=room,
                        provider_name=sizing_provider,
                        model_name=model,
                    ),
                    redaction_ctx,
                )
            except Exception as exc:  # never break the turn on a rebuild
                logger.warning(
                    "tool-loop base re-assembly failed: %s", exception_log_name(exc)
                )
                resized = None
        if resized:
            resized_msg = {**base_msg, "content": resized}
            if _tok(resized_msg) <= room:
                if token_cache is not None:
                    token_cache.pop(id(base_msg), None)
                return [system_msg, resized_msg, *messages[2:]]
        raise ToolCallingUnsupportedError(
            message=(
                f"The base task prompt cannot fit the {budget.window}-token window "
                f"of provider {provider_name} (model {model}) beside a "
                f"{budget.window - limit}-token completion and {fixed} tokens of "
                f"system instruction, tools payload and elision marker; not "
                f"sending the tool loop."
            ),
            provider=provider_name if isinstance(provider_name, str) else None,
            model=model_name,
        )

    async def _tool_augmented_generate(
        self,
        prompt: str,
        schema_model: Any,
        investigation_tools: list[dict],
        tool_context: Any,
        max_tokens: int = 8000,
        case: Any | None = None,
        force_tool_use: bool = False,
        base_prompt_builder: Optional[Callable[..., str]] = None,
        *,
        redaction_ctx: CaseRedactionContext,
        refusal: Optional[RefusalState] = None,
        gathering: Optional[GatheringStep] = None,
    ) -> Optional[BaseInteractionResponse]:
        """Run a bounded tool-calling loop with investigation tools.

        The LLM gets real investigation tools (search_file, deep_analysis,
        kb_qa, web_search) alongside the response schema tool.

        Algorithm:
        1. Build schema tool from Pydantic model (reuses existing converter)
        2. Combine: all_tools = investigation_tools + schema_tools
        3. Loop with tool_choice per force_tool_use:
           - force_tool_use=True (DA turns): "required" — LLM must call a tool
           - force_tool_use=False (other turns): "auto" — LLM may respond directly
        4. When LLM calls schema tool → parse and return structured output
        5. After max iterations → force schema with only schema tools available

        Only offered tools run: a call naming a tool not in
        ``investigation_tools`` gets a tool error naming the offered set, and
        nothing executes (#1964).

        Vectorization (v5.2):
        - Proactive: starts background vectorization for large evidence files
          at loop entry. Runs concurrently with tool calls.
        - Reactive: tracks per-evidence DA failure signals (empty searches,
          timeouts, low confidence). Triggers vectorization as fallback.
          Never on a terminal case's turn (#1964), whose record is final.

        Terminal case (``case.is_terminal``): the offered tools must be within
        ``TERMINAL_QA_TOOLS`` (a ``MilestoneEngineError`` otherwise), and the
        system message is the read-only terminal one.

        Args:
            prompt: Full investigation prompt
            schema_model: Pydantic model class for structured output
            investigation_tools: OpenAI-format tool defs for search/analysis
            tool_context: ToolContext for tool execution
            max_tokens: Max tokens for LLM calls
            case: Case object for evidence access and DA count persistence
            base_prompt_builder: Re-assembles the base task prompt for the model
                that receives this loop, called as ``(target_tokens=...,
                provider_name=..., model_name=...)`` only when ``prompt`` does
                not fit a KNOWN window beside the completion, the system
                instruction and the tools (see ``_fit_tool_loop_base``).
                ``None``: a base that does not fit is refused instead.
            gathering: Set, the loop only gathers (#3625): the schema tool is
                replaced by ``FINISH_GATHERING_TOOL``, no reply is read as an
                answer, and the loop ends without the forced last call. What
                the tools returned is in ``gathering.findings``.

        Returns:
            Instantiated Pydantic model (BaseInteractionResponse); ``None``
            from a gathering loop, which never answers.
        """
        # Use dedicated DA provider (DA_PROVIDER from .env) if available,
        # otherwise fall back to the default router
        refusal = refusal or RefusalState()
        da_provider, da_model = da_target(self.deps)
        provider = da_provider or self.deps.llm_provider
        provider_name = getattr(provider, "provider_name", type(provider).__name__)
        model_info = f", model: {da_model}" if da_model else ""
        logger.info(
            f"Tool-augmented generate using provider: {provider_name}{model_info}"
        )
        # What every count and cap of this loop is sized for (#3418): the DA
        # provider and its model when the loop sends to one, else the route the
        # engine asks the router for, the identity the base was built for.
        # ``provider_name`` above stays the log label.
        size_provider, size_model = self._tool_loop_sizing()
        # Per-call caps: messages within the soft cap (prompt_target +
        # observations), and — when the model's window is known — messages plus
        # that call's tools= payload within what the window leaves beside that
        # call's completion, so no request is sent whose ESTIMATED prompt plus
        # requested completion exceeds the window (the base is fitted before the
        # loop, accumulated observations compact to fit — see
        # _fit_tool_loop_base / _bound_tool_loop_messages /
        # _resolve_tool_loop_budget).
        tool_loop_budget = self._resolve_tool_loop_budget(
            size_provider, model_name=size_model
        )
        kb_citations = getattr(tool_context, "kb_citations", None)
        if kb_citations is not None:
            kb_citations.start_loop()
        # What this call OFFERED: the dispatch gate below runs no other name
        # (#1964), and it is the label vocabulary for the tool-result budget
        # metrics. The tool name on a tool call is MODEL-SUPPLIED, so it is
        # unbounded: a name the call did not offer comes back as a short
        # "not available on this turn" error that is still relayed -- and a
        # model that invents names freely would mint a Prometheus label per
        # invention. Anything not offered is by definition not a tool of this
        # call and folds into `unknown`.
        offered_tool_names = frozenset(
            (t.get("function") or {}).get("name") or ""
            for t in investigation_tools
            if isinstance(t, dict)
        ) - {""}
        # Per-message token-count cache (by id) reused across iterations so the
        # large stable head isn't re-tokenized every loop — see
        # _bound_tool_loop_messages.
        _msg_token_cache: dict = {}

        # Build the schema tool, asking for NATIVE ENFORCEMENT when the provider
        # can give it (fm#1051).
        #
        # This path used to deliver the response schema as a plain function with
        # no `strict` key, and never consulted the provider's capability at all —
        # only the single-shot branch below did. So on a provider documented as
        # STRICT, every turn that had tools available (which is every turn with a
        # tool registry, not just Directed Analysis) got unenforced function
        # calling: BEST_EFFORT semantics. The model could omit a required field,
        # the engine dropped the whole `state_updates` payload, and the turn
        # advanced nothing — observed on the first live cloud turn after #819 as
        # a missing `state_updates.knowledge_match.match_type` (a field since
        # removed as never read, #2800).
        #
        # Scoped to the SCHEMA tool. The investigation tools keep their existing
        # non-strict definitions: several take optional parameters, and strict
        # mode has no optional keys, so enforcing them would force the model to
        # emit explicit nulls and change directed-analysis behaviour — a
        # regression risk with no bearing on the bug being fixed.
        #
        # Marked from the primary provider's capability. On a mid-chain fallback
        # the request can still land elsewhere carrying `strict: true`; that is
        # valid OpenAI-spec (Anthropic and Gemini rebuild tool definitions and
        # drop it), and the alternative — marking nothing — is the bug itself.
        schema_tools = (
            _build_schema_tool(schema_model, provider)
            if gathering is None
            else _build_finish_gathering_tool()
        )
        schema_tool_name = schema_tools[0]["function"]["name"]

        # Combine investigation tools + schema tool
        all_tools = investigation_tools + schema_tools

        # Build tool name list for the DA system instruction
        tool_names = [t["function"]["name"] for t in investigation_tools]

        # A terminal Q&A turn (#1964) is offered only TERMINAL_QA_TOOLS: its
        # caller filters the registry, and an offer outside the set is a
        # caller bug, refused before any call is made. Such a turn also gets
        # the read-only system message and runs no reactive vectorization
        # (below). ``is True``: the property is a bool, and a stand-in case
        # whose attribute is merely truthy stays on the investigating path.
        terminal = getattr(case, "is_terminal", False) is True
        if terminal and not offered_tool_names <= TERMINAL_QA_TOOLS:
            raise MilestoneEngineError(
                "A terminal Q&A turn was offered tools outside "
                "TERMINAL_QA_TOOLS: "
                + ", ".join(sorted(offered_tool_names - TERMINAL_QA_TOOLS))
            )

        # Initialize conversation with DA system instruction + user prompt
        da_system_instruction = _build_da_system_instruction(
            tool_names,
            schema_tool_name,
            terminal=terminal,
            gathering=gathering is not None,
        )
        # Size the base to the WINDOW of the model that receives it (#614): when
        # the window is known, the head must fit it beside the first attempt's
        # completion, the largest tools= payload (all_tools) and the elision
        # marker — or no call can. With the window unknown it is sent as
        # assembled. Raises ToolCallingUnsupportedError (→ the non-tool path)
        # when it cannot fit.
        messages = await self._fit_tool_loop_base(
            [
                # Built from the offered tool names and the schema's: no case
                # content (#1998). ``prompt`` arrives minted, redacted once at
                # the top of ``_generate_structured_output_inner``.
                {"role": "system", "content": non_case_text(da_system_instruction)},
                {"role": "user", "content": prompt},
            ],
            all_tools,
            tool_loop_budget,
            size_provider,
            max_tokens,
            base_prompt_builder=base_prompt_builder,
            model_name=size_model,
            redaction_ctx=redaction_ctx,
            token_cache=_msg_token_cache,
        )
        deep_analysis_count = 0
        # What the finding tools returned, for the non-tool fallback (#3253):
        # each tool's data, before the loop's advisories, uncut by the loop's
        # message bound; made into text only if the loop fails.
        gathered = gathering.findings if gathering is not None else []
        carried_tools = (
            _FALLBACK_CARRIED_TOOLS if gathering is None else _GATHERED_TOOLS
        )

        # Per-evidence DA failure tracking for auto-vectorization (v5.2)
        # Same pattern as deep_analysis_count above — mechanical counters
        # that trigger system actions when thresholds are met.
        # "Already vectorized" is sourced from the persistent
        # Evidence.vectorized flag (set + saved by _vectorize_evidence on
        # success) so dedup holds both within a turn and across turns.
        da_empty_search_counts: dict[str, int] = {}  # evidence_id → consecutive empties

        # Proactive vectorization: start background tasks for large evidence
        # files before the tool loop begins. Runs concurrently so semantic
        # search is available by the time the agent needs it.
        # Gated on force_tool_use=True (Directed Analysis). Triage and
        # Knowledge Query turns don't consult case evidence via semantic
        # search, so preemptive embedding would be wasted work — and on a
        # cold-cached model it can dominate the turn budget. See
        # data-preprocessing-design-specification.md §5 (vectorization is
        # scoped to DA-mode turns).
        proactive_tasks: dict[str, asyncio.Task] = {}
        if case and force_tool_use:
            proactive_tasks = await self.vectorizer.start_proactive_vectorization(
                case, tool_context
            )

        force_schema_next = False
        # Sticky: once the per-turn token ceiling is crossed we must wrap up on
        # every subsequent iteration. Unlike force_schema_next (reset to False on
        # each successful tool response, ~line "Reset the flag on successful tool
        # usage"), this is NEVER cleared — otherwise the ceiling would be a no-op
        # exactly when it matters (the crossing response usually contains tool
        # calls, which would immediately reset force_schema_next).
        ceiling_reached = False
        prose_nudged = False  # keep_tools spent (#1755); reset on a tool call
        # The deadlines the last send spent, by send key, while it is the
        # send that failed: emptied when a send starts and when one answers.
        failed_send: dict[str, int] = {}

        for iteration in range(self.MAX_TOOL_ITERATIONS + 1):
            is_final = iteration == self.MAX_TOOL_ITERATIONS
            if gathering is not None and (
                is_final or force_schema_next or ceiling_reached
            ):
                # Where the loop would force the answer, gathering is over.
                return None

            # Tool availability per iteration:
            # - Iteration 0..N-1: all tools (investigation + schema)
            # - Final iteration / force_schema / ceiling reached: schema tools ONLY
            if is_final or force_schema_next or ceiling_reached:
                tools_for_call = schema_tools
            else:
                tools_for_call = all_tools

            # DA turns: "required" — LLM must call a tool (an evidence tool or
            #   the schema tool, which can end the loop at any iteration)
            # Other turns: "auto" — LLM decides whether to use tools
            # Final/force-schema/ceiling iterations always use "required" (schema only)
            if is_final or force_schema_next or ceiling_reached:
                choice = "required"
            elif force_tool_use:
                choice = "required"
            else:
                choice = "auto"

            logger.info(
                f"Tool loop iteration {iteration}/{self.MAX_TOOL_ITERATIONS} "
                f"(is_final={is_final}, force_schema={force_schema_next}, tool_choice={choice})"
            )

            # Pass da_model when using dedicated provider
            # Bound EVERY tool-loop call: messages within the soft cap, and
            # messages plus THIS call's tools= payload within what the window
            # leaves beside its completion, when the window is known (#614 — the
            # schema tool alone on the final iteration).
            # The full `messages` history is kept for accumulation; only a
            # bounded, most-recent view is sent.
            bounded_messages = self._bound_tool_loop_messages(
                messages,
                tool_loop_budget.soft,
                size_provider,
                token_cache=_msg_token_cache,
                model_name=size_model,
                tools=tools_for_call,
                window_tokens=tool_loop_budget.hard(max_tokens),
            )
            # A dedicated DA provider is a CONCRETE provider (not the router),
            # sent to directly through the model dispatch. The router-level
            # knobs ``case_id`` (the router's cache key) and ``provider_override``
            # (the router's fallback-chain pick) mean nothing to it and would
            # otherwise land in its request body (#2002), so they are set on
            # the router path only. ``cache_prompt`` stays on both: Anthropic,
            # OpenAI GPT-5.6+ and llama.cpp act on it; the rest discard it.
            direct_provider = da_provider is not None
            # No ``prompt``: the loop sends ``messages`` alone. (The router
            # dropped the ``prompt=""`` this used to pass, and the model
            # boundary would read it as raw text, #1998.)
            generate_kwargs = dict(
                messages=bounded_messages,
                tools=tools_for_call,
                tool_choice=choice,
                max_tokens=max_tokens,
                temperature=0.2,
                # Ask for the request to be cached, so the next call that
                # re-sends it reads it back: the next iteration, a truncation
                # retry, the next turn's prefix. Anthropic marks breakpoints
                # (the end of the request only when it offers more than one
                # tool, so a schema-only call caches just its prefix, which
                # the next turn's schema-only call reads); OpenAI GPT-5.6+
                # marks one at the durable prefix's end; llama.cpp reuses its
                # KV cache; every other provider pops it.
                cache_prompt=True,
            )
            if direct_provider:
                if da_model:
                    generate_kwargs["model"] = da_model
            else:
                generate_kwargs["case_id"] = case.case_id if case is not None else None

            # Tier 2 — apply STRUCTURED_OUTPUT_PROVIDER override on the
            # tool-augmented path too. Tool-call iterations land Pydantic
            # schemas back through schema_model.model_validate_json (see
            # _parse_schema_tool_call), so the same routing rationale
            # applies: force the LLM call onto a known-STRICT provider
            # when the operator has configured one. The override is only
            # applied on the router path: a dedicated DA provider gets first
            # dibs, and ``provider_override`` is a router knob in any case.
            if not direct_provider:
                try:
                    from faultmaven.config.role_routing import resolve_role
                    from faultmaven.config.settings import get_settings

                    # The tool loop's route is da's: structured output's
                    # whole when neither DA variable is set (#2142, #3436).
                    generate_kwargs.update(
                        resolve_role(get_settings().llm, "da").route_kwargs()
                    )
                except RawModelContentRefused:
                    # A refusal is a programming error, never a fallback (#1998).
                    raise
                except Exception:
                    pass

            # Each cap's first send in this iteration, measured.
            send_seconds: dict[int, float] = {}

            async def _tool_loop_call(cap: int):
                """One tool-loop generation at *cap*, metered.

                Metering lives INSIDE the retry closure, not after it: a
                truncation retry is a second real API call, billed like the
                first. Counting only the winner would make DA-turn spend
                under-report exactly on the turns that cost the most.
                """
                generate_kwargs["max_tokens"] = cap  # a refusal's re-issue cap
                call_kwargs = dict(generate_kwargs, max_tokens=cap)
                if cap != max_tokens and tool_loop_budget.window is not None:
                    # A truncation retry asks for a bigger completion: bound the
                    # prompt again for THIS cap, so prompt plus completion still
                    # fits the window (#614). Refuses rather than sends if even
                    # the head cannot fit beside it.
                    call_kwargs["messages"] = self._bound_tool_loop_messages(
                        messages,
                        tool_loop_budget.soft,
                        size_provider,
                        token_cache=_msg_token_cache,
                        model_name=size_model,
                        tools=tools_for_call,
                        window_tokens=tool_loop_budget.hard(cap),
                    )
                if kb_citations is not None:
                    # Which kb_qa results this request carries: one an elided
                    # exchange held is not in front of the reply.
                    kb_citations.sent(_tool_call_ids(call_kwargs["messages"]))
                failed_send.clear()
                sent_at = time.monotonic()
                # Bound around the send only, never the tools (#2319).
                with deadlines_spent_into(failed_send):
                    if direct_provider:
                        # A concrete provider: the dispatch checks the call and
                        # hands its ``_generate`` plain values (#1998). A routed
                        # attempt clamps its own deadline; this one's is
                        # clamped here while gathering, whose turn time ends
                        # before the answer's begins (#3625).
                        left = (
                            spendable_turn_budget() if gathering is not None else None
                        )
                        if left is not None and left <= 0:
                            raise LLMTurnBudgetSpent()
                        async with asyncio.timeout(left):
                            result = await send_to_model(provider, **call_kwargs)
                    else:
                        result = await route_model_call(provider, **call_kwargs)
                failed_send.clear()
                send_seconds.setdefault(cap, time.monotonic() - sent_at)
                record_investigation_call(
                    result,
                    path="tool_loop",
                    position="first" if iteration == 0 else "later",
                    model=call_kwargs.get("model"),
                )
                if da_provider is not None:
                    # A dedicated DA provider is a concrete provider instance,
                    # so this call bypassed the registry metering chokepoint.
                    # Meter it here so DA-turn spend is still counted. (When no
                    # DA provider is set, `provider` is the router and the
                    # registry already metered the underlying call.)
                    record_provider_call(
                        getattr(provider, "provider_name", "unknown"),
                        call_kwargs.get("model")
                        or getattr(result, "model", None)
                        or "unknown",
                        result,
                        getattr(result, "response_time_ms", 0),
                    )
                return result

            try:
                # Same ladder the non-tool structured path has had since #513:
                # a cut body means the response is unusable, and the first
                # remedy is more room. This path never had it — `max_tokens` was
                # a fixed 8000 and the schema-tool arguments were parsed
                # unguarded, so a truncated tool call went into
                # `_parse_schema_tool_call`, where the partial-repair machinery
                # (nested-JSON parsing, the state_updates → {} coercion,
                # validation degradation) could turn it into a structurally
                # valid response whose state updates were then APPLIED to the
                # case. Raising the cap first is what stops that (#1094).
                #
                # Escalation only; the escalate-to-degrade tail stays on the
                # non-tool path, which owns the case context that drives it. If
                # the retry is also cut, behaviour is what it was before: parse
                # what came back, and let the existing failure handling below
                # take it if the parse fails. A retry the turn cannot afford is
                # not sent: it fails the iteration (#3238).
                response = await generate_with_truncation_retry(
                    _tool_loop_call,
                    max_tokens=max_tokens,
                    ceiling=STRUCTURED_OUTPUT_MAX_TOKENS_CEILING,
                    label=f"tool loop iteration {iteration}",
                    raise_if_unaffordable=True,
                )
                # Per-turn ceiling: the call is now metered into the active turn
                # tracker (record_provider_call above for a dedicated DA provider,
                # or the registry chokepoint for the router), so its running total
                # reflects this call — force the loop to wrap up if it is over.
                # A net, not the primary bound: see MAX_TOOL_ITERATIONS (#611).
                if not is_final and not ceiling_reached and _crosses_turn_ceiling():
                    # Sticky (never reset) so the next iteration forces the
                    # schema even though the current response's tool calls will
                    # clear force_schema_next below. We already spent this
                    # generation; the ceiling stops the NEXT round of tools.
                    ceiling_reached = True
            except RawModelContentRefused:
                # A refusal is a programming error, never a fallback (#1998).
                raise
            except Exception as e:
                # Any iteration failure (timeout, provider error, transient
                # issue) raises ToolCallingUnsupportedError so the caller
                # (_generate_structured_output) falls back to the non-tool
                # structured-output path. Iteration 0 typically indicates
                # provider/model incompatibility; iteration 1+ typically
                # indicates a provider can't satisfy tool_choice=required
                # under FaultMaven's schema sizes (e.g., MiniMax M2P7 on
                # Fireworks hangs when forced to use tools, timing out at
                # the 180s LLM_PROVIDER_TIMEOUT_OVERRIDES limit). Either
                # way, the caller's non-tool path is the right recovery —
                # without this, iter-1+ failures killed the turn entirely
                # and subsequent turns operated against a hole in
                # conversation history.
                from faultmaven.exceptions import ToolCallingUnsupportedError

                logger.warning(
                    "Tool loop: generate failed at iteration %d "
                    "(provider=%s, model=%s): %s. "
                    "Raising ToolCallingUnsupportedError for fallback.",
                    iteration,
                    provider_name,
                    model_info,
                    exception_log_name(e),
                    exc_info=e,
                )
                raise ToolCallingUnsupportedError(
                    message=(
                        f"Tool calling failed at iteration {iteration}: {e}. "
                        f"Falling back to non-tool path."
                    ),
                    provider=provider_name,
                    model=da_model,
                    deadlines_spent=failed_send,
                    unaffordable_seconds=(
                        e.attempt_seconds
                        if isinstance(e, TruncationRetryUnaffordable)
                        else None
                    ),
                    gathered=await self._carried_results(gathered, redaction_ctx),
                ) from e

            # A refusal (#1770), before any tool runs: a CONTENT_FILTER reply
            # with no parseable schema answer, whatever else it carries (one
            # that parses keeps #1442's path). Re-issued once, inline: the
            # refused request (its messages, and its tools and tool_choice
            # from before metering) without the omitted fields, on this
            # provider, at the refused call's own cap, bounded to the turn
            # budget, metered and held to the turn ceiling like any other call.
            # Anything but an answer to it is final.
            # A gathering call has no answer to re-issue: the answer call
            # that follows has this handling of its own.
            while gathering is None and _is_refusal(response, schema_model):
                answer = _schema_answer(response, schema_tool_name, schema_model)
                if answer is not None:
                    return _synthesize_agent_response(answer, StopReason.CONTENT_FILTER)
                seconds = _reissue_budget(da_provider)
                if refusal.seen or seconds is None:
                    raise _refused(f"tool-loop iteration {iteration}")
                refusal.seen = True
                schema_tools = _omitted(schema_tools)
                all_tools = investigation_tools + schema_tools
                tools_for_call = generate_kwargs["tools"] = _omitted(tools_for_call)
                logger.warning("Tool loop: refused; re-issuing it reduced (#1770)")
                call = _tool_loop_call(generate_kwargs["max_tokens"])
                try:
                    # A routed attempt clamps its own deadline; a DA provider's is not.
                    response = await (
                        asyncio.wait_for(call, clamp_to_turn_budget(seconds))
                        if direct_provider
                        else call
                    )
                except RawModelContentRefused:
                    raise
                except Exception as exc:
                    failure = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "Tool loop: the re-issue failed: %s",
                        exception_log_name(exc),
                        exc_info=exc,
                    )
                    raise _refused(f"re-issue failed: {failure}") from None
                if not is_final and not ceiling_reached and _crosses_turn_ceiling():
                    ceiling_reached = True
                if getattr(response, "is_truncated", False):
                    raise _refused(f"re-issue cut at iteration {iteration}")

            # Check for tool calls in response
            if not hasattr(response, "tool_calls") or not response.tool_calls:
                # No tool calls. Two scenarios:
                # 1. Recoverable (force_schema_next=False): the LLM emitted text
                #    instead of calling a tool. Append the text plus a user-role
                #    nudge directing the schema-tool call, then retry with only
                #    schema tools. The nudge is what makes the next turn coherent
                #    — without it, the LLM "already answered" and won't act.
                # 2. Unrecoverable (force_schema_next=True or is_final): we already
                #    nudged once and the LLM still won't call the schema tool. Try
                #    parsing the text as schema JSON; if that fails, raise
                #    ToolCallingUnsupportedError so _generate_structured_output's
                #    fallback path retries via the non-tool structured-output route.
                if is_final or force_schema_next:
                    from faultmaven.exceptions import ToolCallingUnsupportedError

                    text = (response.content or "").strip()
                    if text:
                        try:
                            return _parse_text_as_schema(
                                text,
                                schema_model,
                                cut=schema_answer_stop_reason(response)
                                is StopReason.MAX_TOKENS,
                            )
                        except RawModelContentRefused:
                            # A refusal is a programming error, never a fallback (#1998).
                            raise
                        except Exception as parse_err:
                            logger.warning(
                                "Tool loop: text content after forced-schema "
                                "iteration not parseable as schema (%s)",
                                exception_log_name(parse_err),
                            )
                    logger.warning(
                        "Tool loop: provider %s ignored tool_choice=required "
                        "with only the schema tool exposed; escalating to "
                        "non-tool fallback path",
                        provider_name,
                    )
                    raise ToolCallingUnsupportedError(
                        message=(
                            f"Provider {provider_name} returned no tool calls "
                            f"under tool_choice=required with the schema tool "
                            f"as the only option. Falling back to non-tool path."
                        ),
                        provider=provider_name,
                        model=da_model,
                        gathered=await self._carried_results(gathered, redaction_ctx),
                    )

                # A forced call's reply with no tool call, neither cut nor
                # refused: forcing did not hold, whatever answered (#1755). The
                # first keeps every tool unless the next iteration is final.
                stop = normalize_stop_reason(getattr(response, "stop_reason", None))
                keep_tools = (
                    choice == "required"
                    and not ceiling_reached
                    and not prose_nudged
                    and iteration + 1 < self.MAX_TOOL_ITERATIONS
                    and stop not in (StopReason.MAX_TOKENS, StopReason.CONTENT_FILTER)
                    and not (
                        stop is StopReason.UNKNOWN
                        and _reads_as_cut(json_payload_text(response.content or ""))
                    )
                )
                logger.warning(
                    "Tool loop: LLM returned no tool calls at iteration %d, "
                    "will %s on next iteration",
                    iteration,
                    "offer every tool again" if keep_tools else "force schema",
                )

                # Append the plain text response so the LLM knows what it said.
                #
                # Reasoning artifacts (response.provider_metadata — Anthropic
                # thinking blocks, Gemini assistant_parts) are DELIBERATELY
                # dropped here, unlike the tool-call echo below
                # (``model_output``), which round-trips them: only the
                # content is kept. This is a recovery re-prompt, not a
                # continuation: the point is to re-ask with a fresh
                # instruction after the model failed to call a tool, and
                # replaying signed reasoning blocks across a state the
                # provider may not accept them in is rejected outright
                # (Anthropic 400s on thinking blocks echoed when thinking is
                # not enabled for that call). Re-prompting without the prior
                # reasoning is the safe direction and is the intended
                # behaviour, not an oversight (#1116).
                # The model's own text, echoed (#1998); a blank one is not.
                echo = model_output(response)["content"]
                echoed = bool(echo.strip())
                if echoed:
                    messages.append({"role": "assistant", "content": echo})
                # Then a user nudge directing the tool call: without a fresh
                # user instruction most models read "already answered".
                messages.append(
                    {
                        "role": "user",
                        # Fixed text naming the offered tools: no case content.
                        "content": non_case_text(
                            _gathering_nudge(tool_names)
                            if gathering is not None
                            else (
                                _tool_call_nudge(tool_names, schema_tool_name, echoed)
                                if keep_tools
                                else _schema_tool_nudge(schema_tool_name, echoed)
                            )
                        ),
                    }
                )

                prose_nudged = keep_tools
                force_schema_next = not keep_tools
                continue

            # Reset the flags on successful tool usage
            force_schema_next = False
            prose_nudged = False

            tool_calls = response.tool_calls
            finished = False
            if gathering is not None:
                # Tools called beside the finish call still run.
                tool_calls = [
                    tc
                    for tc in response.tool_calls
                    if tc.function.get("name", "") != schema_tool_name
                ]
                finished = len(tool_calls) < len(response.tool_calls)
                if not tool_calls:
                    return None

            # Check if LLM called the schema tool (termination signal)
            for tc in tool_calls:
                func_name = tc.function.get("name", "")
                if func_name == schema_tool_name:
                    logger.info(
                        "Tool loop: schema tool called at iteration %d, "
                        "parsing structured output",
                        iteration,
                    )
                    try:
                        parsed = _parse_schema_tool_call(
                            tc,
                            schema_model,
                            cut=schema_answer_stop_reason(response)
                            is StopReason.MAX_TOKENS,
                        )
                    except RawModelContentRefused:
                        # A refusal is a programming error, never a fallback (#1998).
                        raise
                    except Exception as parse_err:
                        if (
                            schema_answer_stop_reason(response)
                            is StopReason.CONTENT_FILTER
                        ):
                            # Refused, with no field to omit: final (#3609).
                            raise _refused(f"tool-loop iteration {iteration}") from None
                        # Cut or malformed: the non-tool path asks again (#3609).
                        # Class name only: a ValidationError quotes the answer.
                        from faultmaven.exceptions import ToolCallingUnsupportedError

                        logger.warning(
                            "Tool loop: schema tool arguments at iteration %d "
                            "not parseable as schema (%s); escalating to "
                            "non-tool fallback path",
                            iteration,
                            exception_log_name(parse_err),
                        )
                        raise ToolCallingUnsupportedError(
                            message=(
                                f"Schema tool arguments at iteration {iteration} "
                                f"did not parse ({exception_log_name(parse_err)}). "
                                f"Falling back to non-tool path."
                            ),
                            provider=provider_name,
                            model=da_model,
                            unaffordable_seconds=send_seconds.get(max_tokens),
                            gathered=await self._carried_results(
                                gathered, redaction_ctx
                            ),
                        ) from parse_err
                    return _synthesize_agent_response(
                        parsed, schema_answer_stop_reason(response)
                    )

            # The model's own reply, tool calls and reasoning artifacts
            # included, echoed back minted as model output (#1998).
            messages.append(model_output(response))

            # Execute each investigation tool call
            for tc in tool_calls:
                func_name = tc.function.get("name", "")
                args_str = tc.function.get("arguments", "{}")
                # The tool's name once resolved, for every metric's label and for
                # the line: a hallucinated name folds into "unknown", so an
                # inventive model can't mint a label per invention.
                metric_tool = (
                    func_name if func_name in offered_tool_names else "unknown"
                )
                logger.info(
                    "Tool loop iter %d: LLM called tool=%s (call %s) args_len=%d",
                    iteration,
                    metric_tool,
                    loggable_id(tc.id),
                    len(args_str if isinstance(args_str, str) else str(args_str)),
                )

                args_well_formed = True
                try:
                    args = (
                        json.loads(args_str) if isinstance(args_str, str) else args_str
                    )
                except RawModelContentRefused:
                    # A refusal is a programming error, never a fallback (#1998).
                    raise
                except (json.JSONDecodeError, TypeError):
                    args = {}
                    args_well_formed = False

                # Reliability metric (read-only): did the MODEL hold up the
                # invocation contract?
                # execution_error is applied by the dispatch below, which
                # always records the attempt (see the try/finally).
                if func_name not in offered_tool_names:
                    _attempt_outcome = "unknown_tool"
                elif not args_well_formed:
                    _attempt_outcome = "invalid_args"
                else:
                    _attempt_outcome = "ok"

                # Counted no matter how the dispatch below ends. The
                # increment used to sit AFTER it, so an exception from
                # execute_tool or _track_da_result dropped the invocation
                # from both the numerator and the denominator — the
                # well-formed-invocation rate then reads cleaner the more
                # the infrastructure fails, which is exactly backwards. A
                # raise is a tool-side failure, the same class as a tool
                # returning success=False, so it folds into
                # execution_error instead of minting a new label — and
                # only from "ok", because a model that named a tool that
                # does not exist failed the contract first.
                try:
                    # The dispatch gate (#1964): a name this call did not
                    # offer is not run, whatever the registry holds. The
                    # registry's own "not found" covered only names it lacks;
                    # a registered tool the turn withheld (deep_analysis on a
                    # terminal turn) would otherwise run when named.
                    if func_name not in offered_tool_names:
                        result_text = (
                            f"Error: Tool '{func_name}' is not available on "
                            f"this turn. " + tools_line(offered_tool_names)
                        )
                    # Enforce deep_analysis limit
                    elif (
                        func_name == "deep_analysis"
                        and deep_analysis_count >= self.MAX_DEEP_ANALYSIS
                    ):
                        result_text = "deep_analysis is limited to 1 call per turn." + (
                            " Use search_file for additional searches."
                            if "search_file" in offered_tool_names
                            else ""
                        )
                    else:
                        tool_result = await self.deps.investigation_tools.execute_tool(
                            func_name,
                            args,
                            tool_context,
                        )
                        if kb_citations is not None:
                            kb_citations.attribute(tc.id)
                        if func_name == "deep_analysis":
                            deep_analysis_count += 1
                        if _attempt_outcome == "ok" and not getattr(
                            tool_result, "success", True
                        ):
                            # Well-formed call, tool-side failure: infrastructure
                            # noise, not the model failing the contract.
                            _attempt_outcome = "execution_error"

                        result_text = self._format_tool_result(
                            tool_result, tool_name=func_name
                        )
                        if (
                            func_name in carried_tools
                            and getattr(tool_result, "success", True)
                            and tool_result.data is not None
                        ):
                            gathered.append(
                                ToolFinding(func_name, tool_result.data, tc.id)
                            )
                        elif (
                            func_name in carried_tools
                            and not getattr(tool_result, "success", True)
                            and (
                                gathering is not None
                                or func_name == "reclassify_evidence"
                            )
                        ):
                            # The answer cannot try it again, so it must know
                            # it was tried; the user asked for a
                            # reclassification, so any reply must (#3625).
                            gathered.append(
                                ToolFinding(
                                    func_name,
                                    None,
                                    tc.id,
                                    failed=True,
                                )
                            )

                        # --- Per-evidence DA failure tracking (v5.2) ---
                        # Track search_file empty results and check vectorization
                        # triggers. Same pattern as deep_analysis_count above.
                        # Not on a terminal turn (#1964): the reactive
                        # vectorization it can start writes the case's vectors
                        # and its Evidence.vectorized flag, and a terminal
                        # case's record is final.
                        evidence_id = args.get("evidence_id", "")
                        if (
                            evidence_id
                            and func_name in ("search_file", "deep_analysis")
                            and not terminal
                        ):
                            result_text = await self.vectorizer.track_da_result(
                                func_name=func_name,
                                evidence_id=evidence_id,
                                tool_result=tool_result,
                                result_text=result_text,
                                case=case,
                                tool_context=tool_context,
                                da_empty_search_counts=da_empty_search_counts,
                                proactive_tasks=proactive_tasks,
                                given_tools=offered_tool_names,
                            )

                except Exception:
                    if _attempt_outcome == "ok":
                        _attempt_outcome = "execution_error"
                    raise
                finally:
                    tool_call_attempts_total.labels(
                        tool=metric_tool, outcome=_attempt_outcome
                    ).inc()

                # Redact PII in tool results before sending to LLM.
                # Tool results contain raw file content (search_file,
                # deep_analysis) which bypasses prompt-level redaction.
                # Off the event loop via the async boundary (#654). From here
                # the result is minted case text (#1998): the cut below keeps
                # it minted.
                result_text, unread_chars = await self._redact_tool_result(
                    result_text, redaction_ctx
                )

                # Truncate long results.
                #
                # This is the point where a tool result stops being what the
                # tool produced and becomes what the model sees, and until
                # #1088 it was silent: no log line, no counter, nothing
                # recorded that it had fired. "We don't know what this costs
                # us" was therefore a property of the implementation, not a
                # gap in the sample -- the only available estimate came from
                # arithmetic across two unrelated log lines, for one tool, on
                # one run.
                #
                # Record it before deciding the ceiling. The cap is a single
                # global constant shared by tools that are not alike, so the
                # measurement is per tool.
                #
                # Measured here rather than at the tool: after redaction and
                # after per-tool formatting is the string that actually enters
                # the context. The ONE exception is a kb_qa answer the
                # formatter already trimmed -- see below.
                original_chars = len(result_text) + unread_chars
                # ``metric_tool`` is the same bounded label computed once for
                # this tool call, above — both counters must agree on which
                # tool an invocation belongs to, and two copies of the folding
                # rule is how they stop agreeing.
                tool_result_relayed_total.labels(tool=metric_tool).inc()

                # #1086 gave kb_qa a SECOND, earlier cut: _format_tool_result
                # trims the answer to fit the wrapper so the relay instructions
                # survive, which means an oversized kb_qa answer usually lands
                # at or under the cap by the time it reaches this line. Measured
                # only here, kb_qa -- the tool this issue was opened about --
                # would report a clip rate near zero while still being clipped,
                # which is worse than not measuring it: the number looks honest
                # and is wrong. The formatter therefore records its own trim
                # into these same counters, against the TRUE pre-trim size, and
                # this site steps aside for that result so the observation is
                # made exactly once, at whichever site last saw the whole
                # string.
                # Anchored to the END rather than a substring search. The
                # formatter emits `... + marker + suffix`, and both are static
                # instruction text carrying no entity the redactor rewrites, so
                # that tail survives sanitisation intact. A plain `in` test
                # would also match an answer that merely QUOTES the marker --
                # costing that result its histogram sample, and, if redaction
                # then expanded it past the cap, its truncation count too. An
                # answer would now have to END on the marker to be misread.
                formatter_trimmed = func_name == "kb_qa" and result_text.endswith(
                    KB_QA_ANSWER_TRUNCATED_MARKER + relay_suffix_of(result_text)
                )
                if not formatter_trimmed:
                    tool_result_chars.labels(tool=metric_tool).observe(original_chars)

                if original_chars > self.TOOL_RESULT_MAX_CHARS:
                    # A kb_qa result can reach here already trimmed and STILL be
                    # oversized, because redaction runs in between and expands
                    # text (an IPv4 becomes a 29-char placeholder). That is a
                    # second cut on one result, worth a log line but not a
                    # second increment -- the clip rate must stay a rate.
                    if not formatter_trimmed:
                        tool_result_truncated_total.labels(tool=metric_tool).inc()
                    # Cut FIRST, then report, so the count is what the cut
                    # actually destroyed rather than the overflow it started
                    # from. Those diverged once kb_qa began eliding: the elide
                    # spends markers and paragraph realignment on top of the
                    # overflow. Both sites now report the same thing -- source
                    # characters destroyed -- so the two can be summed.
                    result_text, dropped_chars = self._truncate_tool_result(
                        result_text, func_name
                    )
                    # WARNING, not INFO: this discards content the model was
                    # meant to reason over, and the counters are no-ops unless
                    # ENABLE_METRICS -- which a standalone run does not set. The
                    # log line is what makes the clip observable there at all.
                    logger.warning(
                        "tool_result_truncated",
                        extra={
                            "tool": metric_tool,
                            "original_chars": original_chars,
                            "cap_chars": self.TOOL_RESULT_MAX_CHARS,
                            "dropped_chars": dropped_chars + unread_chars,
                            "at": "tool_loop",
                            # True means this result was ALREADY cut and counted
                            # at the formatter, and redaction pushed it back
                            # over the cap. One physical clip, two records: any
                            # aggregation that counts clips must drop these or
                            # it double-counts exactly the tool the ceiling
                            # question is about (#1088).
                            "after_formatter_trim": formatter_trimmed,
                        },
                    )

                # Append tool result message
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": func_name,
                        "content": result_text,
                    }
                )

            if finished:
                return None

        # Should not reach here (final iteration forces schema)
        raise MilestoneEngineError(
            "Tool loop exhausted without producing structured output"
        )

    def _tool_loop_sizing(self) -> tuple[Optional[str], Optional[str]]:
        """The (provider, model) a tool loop's messages, and the answer after a
        gathering step, are sized for: the DA provider and its model when the
        loop sends to one, else the route the engine asks the router for."""
        da_provider, da_model = da_target(self.deps)
        if da_provider is None:
            return prompt_sizing_identity(self.deps.llm_provider, role="da")
        name = getattr(da_provider, "provider_name", type(da_provider).__name__)
        return name, da_model

    def _tool_receiver(self) -> tuple[Any, Optional[str]]:
        """The provider and model the tool loop sends to this turn: the DA
        provider; else the da route's pin the router built (structured
        output's when no DA variable is set), on its model; else the router,
        on ``DA_MODEL`` when that alone is set (#3436)."""
        da_provider, da_model = da_target(self.deps)
        if da_provider is not None:
            return da_provider, da_model
        router = self.deps.llm_provider
        from faultmaven.config.role_routing import resolve_role
        from faultmaven.config.settings import get_settings

        try:
            route = resolve_role(get_settings().llm, "da")
            registry = getattr(router, "registry", None)
            pinned = registry.get_provider(route.provider) if route.pinned else None
        except Exception:  # the router's own answer, as before the pin was read
            return router, None
        if pinned is not None:
            return pinned, route.model or None
        return router, (route.model if route.own_model else None)

    def _da_provider_supports_tools(self) -> bool:
        """Whether the tool loop's receiver (``_tool_receiver``) can do tool
        calling.

        Single source of truth for the tool-calling capability check, shared by
        ``given_tools`` (the set every prompt names tools from) and
        the Layer-1 pre-check in ``_generate_structured_output_inner`` so the two
        cannot drift. Absent capability info → assume capable (the runtime path
        then catches an actual failure and falls back). Asked once per turn
        (``turn_routing``), so a reload between the two cannot split them.
        """
        memo = turn_routing.get()
        if memo is None:
            return self._receiver_supports_tools()
        if "supports" not in memo:
            memo["supports"] = self._receiver_supports_tools()
        return memo["supports"]

    def _answers_after_gathering(self, case: Any) -> bool:
        """Whether this turn's tool loop only gathers and a call without tools
        writes the answer (#3625): where the loop's receiver stops reasoning
        once it is sent tools, the conclusion would otherwise be written
        without reasoning. Not on a terminal case's Q&A, which concludes
        nothing. Asked once per turn, like ``_da_provider_supports_tools``."""
        if getattr(case, "is_terminal", False) is True:
            return False
        memo = turn_routing.get()
        if memo is None:
            return self._tools_disable_reasoning()
        if "gathers" not in memo:
            memo["gathers"] = self._tools_disable_reasoning()
        return memo["gathers"]

    def _tools_disable_reasoning(self) -> bool:
        provider, model = self._tool_receiver()
        asks = getattr(provider, "tools_disable_reasoning", None)
        if asks is None or inspect.iscoroutinefunction(asks):
            return False
        try:
            return asks(model) is True
        except Exception:
            return False

    def _receiver_supports_tools(self) -> bool:
        provider, model = self._tool_receiver()
        supports = getattr(provider, "supports_tool_calling", None)
        if supports is None:
            return True
        try:
            return bool(supports(model))
        except Exception:
            return False

    def given_tools(self, allowed: Optional[GivenTools] = None) -> GivenTools:
        """The tool names a tool-loop turn gives the model (#1939).

        The names of ``build_da_tool_schemas(allowed=allowed)`` (the ``tools=``
        the loop sends) when the resolved provider/model can call tools, else
        ``NO_TOOLS``: the Layer-1 pre-check would take the non-tool path, so
        nothing would run. Every tool a prompt names comes from this set, and
        so does the directed-analysis evidence index+stub elision: an extract
        is dropped (telling the agent to ``search_file`` for specifics) only
        when ``search_file`` will actually run, or the turn would be stranded
        with neither the data nor a working tool — the premature-conclusion
        failure FaultMaven guards against. A single-shot turn passes
        ``NO_TOOLS`` instead of calling this; so do the fallbacks that drop
        the tools. ``allowed`` narrows the registry to a turn's own set (the
        terminal Q&A turn's ``TERMINAL_QA_TOOLS``, #1964); ``None`` is all of it.
        """
        if not self._da_provider_supports_tools():
            return NO_TOOLS
        names = frozenset(
            schema["function"]["name"] for schema in self.build_da_tool_schemas()
        )
        return names if allowed is None else names & allowed

    def build_da_tool_schemas(self, allowed: Optional[GivenTools] = None) -> list[dict]:
        """Build OpenAI-format tool definitions for DA investigation tools.

        Every registered tool, or with ``allowed`` only the registered tools
        named in it.
        """
        if not self.deps.investigation_tools:
            return []

        tools = []
        for agent_tool in self.deps.investigation_tools.get_all_tools():
            schema = agent_tool.get_schema()
            if allowed is not None and schema["name"] not in allowed:
                continue
            tools.append(
                {
                    "type": "function",
                    "function": schema,
                }
            )
        return tools

    async def build_tool_context(
        self,
        case: Any,
        user_id: str | None = None,
        *,
        redaction_ctx: Any,
        given_tools: GivenTools,
    ) -> Any:
        """Build ToolContext for tool execution during DA turns.

        ``user_id`` is the turn's authenticated principal, threaded down from
        ``process_turn``, for the tools that record who acted (evidence
        reclassification). It is the *only* source: it previously came off
        ``intent_data``, which no caller populates, so every live turn resolved
        to ``"system"``. Reading it from the intent payload would also make the
        principal client-settable; the parameter comes from
        ``current_user.user_id``.

        ``None`` (engine-internal turn, no principal) keeps the historical
        ``"system"`` sentinel.

        The KB scope ``kb_qa`` reads is keyed on the CASE, not on this
        principal: the case driver's knowledge (``case_retrieval_scope``,
        #1919), the same scope the pre-fetch and the runbook dedup use. The
        driver is the case's effective driver (ADR-020), the only user who may
        submit a turn, so on a turn the two coincide.

        ``redaction_ctx`` is the turn's case redaction context (#1956). A tool
        that calls a model itself (``kb_qa``, ``case_evidence_search``,
        ``deep_analysis``) sends through it, so the values it redacts enter the
        case registry and the placeholders in its answer can be reversed in the
        reply the user reads.

        ``given_tools`` is the turn's given set (#1939), the one its prompt was
        built from. A tool whose result points the model at another tool
        (``case_evidence_search`` on an empty search) names it only when it is
        in this set. Required: a caller that left it out would silently make
        every such pointer vanish.
        """
        from faultmaven.modules.agent.tools.base import ToolContext

        user_id = user_id or "system"
        enterprise_id = getattr(case, "enterprise_id", "")

        # Extract current investigation stage for tool context enrichment
        metadata: dict[str, Any] = {}
        progress = getattr(case, "progress", None)
        if progress:
            current_stage = getattr(progress, "current_stage", None)
            if current_stage:
                stage_value = (
                    current_stage.value
                    if hasattr(current_stage, "value")
                    else str(current_stage)
                )
                metadata["stage"] = stage_value.upper()

        return ToolContext(
            session_id=case.case_id,
            case_id=case.case_id,
            enterprise_id=enterprise_id,
            user_id=user_id,
            # No usable enterprise: no scope at all, so ``kb_qa`` refuses
            # rather than answer from the platform tier as if it were the
            # driver's knowledge (#1775). The pre-fetch keeps that degrade.
            kb_scope_filter=(
                await case_retrieval_scope(
                    case,
                    team_service=self.deps.team_service,
                    share_repository=self.deps.share_repository,
                )
                if usable_tenant_id(enterprise_id)
                else None
            ),
            case_repository=self.deps.repository,
            metadata=metadata,
            in_memory_case=case,
            redaction_ctx=redaction_ctx,
            given_tools=given_tools,
        )

    @classmethod
    def _truncate_tool_result(cls, text: str, tool_name: str) -> tuple[str, int]:
        """Cut an oversized tool result to the cap, protecting a tail if it has one.

        Returns the cut text and the number of *text* characters destroyed --
        the same meaning the formatter's cut reports, so the two sites can be
        aggregated into one number (#1088).

        This runs AFTER PII redaction, and that ordering is why the protection
        cannot live in the formatter alone. Redaction *expands* text: every
        entity becomes a ``<TYPE_digest>`` placeholder, so an IPv4 address grows
        from 8 characters to 29. A reservation computed while wrapping is
        therefore no longer true by the time the cap is applied, and a kb_qa
        answer sized exactly to the budget re-crosses it once its entities are
        replaced.

        For kb_qa the tail is instructions rather than prose, so cutting
        head-first would delete how the model is told to answer while keeping
        the answer it is meant to relay. The suffix it ends with
        (``relay_suffix_of``) is preserved verbatim: that block is static
        instruction text
        containing no entity the redactor rewrites, so its length survives
        sanitisation and the slice still lands on the suffix.

        Preserving the suffix is necessary and not sufficient. Everything
        between the head and that suffix is the ANSWER, and cutting it
        head-first here would undo the whole point of eliding its middle in the
        formatter: the remediation steps and the ``Sources:`` line would go,
        leaving a suffix that instructs the model to cite "only title(s) from
        the content above" with the source line gone -- the exact
        failure #1088 fixed one step earlier. This path is not hypothetical: the
        formatter sizes the answer to a budget that redaction then invalidates by
        expanding it. So the answer between the wrapper is elided in the middle
        here too, by the same helper, and only genuinely tail-less results (every
        other tool) take the plain head-first cut.
        """
        cap = cls.TOOL_RESULT_MAX_CHARS
        marker = TOOL_RESULT_TRUNCATED_MARKER

        protected = len(relay_suffix_of(text)) if tool_name == "kb_qa" else 0
        if protected and len(text) > protected + len(marker):
            body = text[:-protected]
            suffix = text[-protected:]
            elided, dropped = _elide_answer_middle(body, cap - protected)
            return elided + suffix, dropped

        # NOTE: this branch returns cap + len(marker) characters, i.e. 12 over
        # the cap, while the kb_qa branch above fits inside it. That asymmetry
        # is real and pre-dates this change -- ``test_milestone_engine_tool_loop``
        # pins the looser bound explicitly, and #1090 pins this string
        # byte-identical as its behaviour-unchanged guarantee. Tightening it
        # would change what the model sees for every non-kb_qa tool, which is
        # a behaviour change to paths this issue never measured; kb_qa is
        # stricter because its formatter has to reserve the relay wrapper, not
        # because the cap means something different here. Left alone
        # deliberately (#1088).
        return text[:cap] + fixed_text_like(text, marker), max(0, len(text) - cap)

    @staticmethod
    async def _redact_tool_result(text: str, redaction_ctx: Any) -> tuple[Any, int]:
        """A tool result redacted for the cut that follows, and how many of its
        characters were left out unread. One too costly to read for secrets, or
        that waited too long to be read, is withheld alone, and the model told
        so: the turn goes on without it."""
        try:
            with longest_wait(TOOL_RESULT_WAIT_SECONDS):
                return await case_redacted_head(text, redaction_ctx)
        except RedactionLimitReached:
            return non_case_text(TOOL_RESULT_WITHHELD), 0
        except RedactionBusyError:
            return non_case_text(TOOL_RESULT_NOT_READ), 0

    async def _carried_results(
        self, gathered: list[ToolFinding], redaction_ctx: Any
    ) -> tuple[str, ...]:
        """The texts of ``_carried_findings``."""
        return tuple(
            text for _, text in await self._carried_findings(gathered, redaction_ctx)
        )

    async def _carried_findings(
        self,
        gathered: list[ToolFinding],
        redaction_ctx: Any,
        *,
        attempts: bool = False,
    ) -> tuple[tuple[ToolFinding, str], ...]:
        """The texts the non-tool fallback carries (#3253): each finding tool's
        data as the loop formats it, without the tool's advisory fields
        (``_ADVISORY_KEYS``), redacted, then cut to the per-result cap, so no
        cut splits a secret before the redactor sees it. ``attempts``: also say
        what a failed or empty search was (#3625); without it an empty
        case-evidence search is no finding and is not carried. A
        reclassification comes last, which the prompt lists first, so the
        prompt's cut reaches it last. Never fails: on an error the
        fallback runs without them."""
        try:
            carried = []
            for finding in sorted(
                gathered, key=lambda f: f.tool == "reclassify_evidence"
            ):
                tool_name, data = finding.tool, finding.data
                if isinstance(data, dict):
                    advisory = _ADVISORY_KEYS.get(tool_name, frozenset())
                    data = {k: v for k, v in data.items() if k not in advisory}
                elif tool_name == "case_evidence_search" and is_empty_result(str(data)):
                    if not attempts:
                        continue
                    data = _EMPTY_EVIDENCE_SEARCH
                if not finding.failed:
                    text = self._format_tool_result(
                        SimpleNamespace(success=True, data=data, error=None),
                        tool_name=tool_name,
                    )
                elif tool_name == "reclassify_evidence":
                    text = "The file was not reclassified: the attempt failed."
                else:
                    text = (
                        f"{_FAILED_CALL_LEADS[tool_name]} failed, so it shows "
                        "nothing either way."
                    )
                redacted, _ = await self._redact_tool_result(text, redaction_ctx)
                text = str.__str__(redacted)
                if len(text) > self.TOOL_RESULT_MAX_CHARS:
                    text = self._truncate_tool_result(text, tool_name)[0]
                # The answer that reads it has no schema tool to call.
                text = text.removesuffix(KB_QA_RETURN_LINES).rstrip()
                if text:
                    carried.append((finding, text))
            return tuple(carried)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as exc:  # never break the fallback
            logger.warning(
                "fallback tool results not carried (non-fatal): %s",
                exception_log_name(exc),
            )
            return ()

    @staticmethod
    def _format_tool_result(result: Any, tool_name: str = "") -> str:
        """Format a ToolResult into a string for the LLM."""
        if not result.success:
            return f"Error: {result.error or 'Unknown error'}"

        if result.data is None:
            return "Success (no data returned)"

        # KB results: wrap with relay instruction and source citation guidance.
        # Note: _arun returns a pre-formatted string (via KBConfig.format_response),
        # not a dict. The string ends with "Sources: ..." when the answer drew
        # on a runbook, and only then is a source line asked for (#3650).
        if tool_name == "kb_qa" and result.data:
            content = (
                result.data if isinstance(result.data, str) else json.dumps(result.data)
            )
            logger.info(f"kb_qa result: {len(content)} chars")
            prefix = KB_QA_RELAY_PREFIX
            suffix = kb_qa_relay_suffix(content)
            # Reserve the wrapper before the generic cap can reach it. That
            # cap keeps the HEAD of whatever it is given, so an oversized
            # result loses its TAIL — and the tail here is not prose, it is the
            # citation format plus "return via the schema tool, do not reply
            # with plain text". A long KB answer would therefore silently strip
            # the instructions that tell the model how to answer at all, which
            # is the opposite of the intended failure. Reserving the wrapper
            # and trimming the ANSWER keeps both instructions intact. How the
            # answer itself is trimmed is a separate question, answered by
            # _elide_answer_middle below: not head-first either.
            budget = (
                StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS
                - len(prefix)
                - len(suffix)
            )
            if len(content) > budget:
                # Elide FIRST, then report. ``len(content) - budget`` was the
                # true drop while the cut was a plain slice to the budget; the
                # middle-elide also spends its two markers and its paragraph
                # realignment, so that expression under-reports. So does a
                # before/after length difference, which nets the inserted
                # markers off the loss. The helper returns the count instead:
                # ANSWER characters destroyed, the same meaning the loop's cut
                # site reports, because ``dropped_chars`` is what the ceiling
                # gets sized from (#1090) and it has to mean one thing.
                original_chars_answer = len(content)
                content, dropped_chars = _elide_answer_middle(content, budget)
                logger.info(
                    "kb_qa answer trimmed to fit the tool-result budget",
                    extra={
                        "original_chars": original_chars_answer,
                        "budget_chars": budget,
                        "dropped_chars": dropped_chars,
                    },
                )
                # Feed this cut into the SAME counters the tool loop uses
                # (#1088). This trim is the one that actually clips kb_qa in
                # practice -- the loop's cap rarely sees an oversized kb_qa
                # result because this ran first -- so leaving it out would make
                # kb_qa report the lowest clip rate in the system while being
                # the tool the ceiling question is about. Sized on the WRAPPED
                # string, so the number is comparable with every other tool's,
                # which is also measured wrapped and pre-cut.
                wrapped_chars = len(prefix) + original_chars_answer + len(suffix)
                tool_result_chars.labels(tool="kb_qa").observe(wrapped_chars)
                tool_result_truncated_total.labels(tool="kb_qa").inc()
                logger.warning(
                    "tool_result_truncated",
                    extra={
                        "tool": "kb_qa",
                        "original_chars": wrapped_chars,
                        "cap_chars": StructuredOutputGenerator.TOOL_RESULT_MAX_CHARS,
                        "dropped_chars": dropped_chars,
                        "at": "formatter",
                    },
                )
            return prefix + content + suffix

        # search_file results: append citation guidance so the LLM cites
        # the source and line numbers in its response.
        #
        # #666: this instruction is the mechanism that put
        # "pasted-content-20260709T105531.txt (line 20)" in front of Beta
        # users — it tells the model to cite a name and hands it one. The
        # tool supplies ``UploadedFile.display_name`` under that key, which
        # is the same string the item's ``label`` attribute carries in
        # <evidence_collected>, so the name the model is told to cite here
        # designates something it can also see there. "source", not
        # "filename": a paste has no filename to cite.
        if tool_name == "search_file" and isinstance(result.data, dict):
            source_name = result.data.get("label", "unknown")
            results_count = result.data.get("results_count", 0)
            content = json.dumps(result.data)
            if results_count > 0:
                # HEAD, not tail. ``_truncate_tool_result`` protects a tail
                # only for kb_qa (#1088); every other tool takes a plain
                # ``text[:cap] + marker``, which is head-first. A search_file
                # excerpts result over a large paste routinely exceeds the cap,
                # so a tail-appended instruction is deleted exactly on the
                # results big enough to need it — and this is the one line that
                # hands the model the correct name to cite. Leading it also
                # reads better: the rule arrives before the data it governs.
                content = (
                    f"CITATION: When referencing these results, cite the source "
                    f'and line numbers exactly as named here (e.g., "In '
                    f'{source_name}, line 42: ...").\n\n' + content
                )
            return content

        if isinstance(result.data, str):
            return result.data
        return json.dumps(result.data)

    async def _answer_prompt(
        self,
        prompt: str,
        gathering: GatheringStep,
        build: FallbackPromptBuilder,
        kb_citations: Any,
        redaction_ctx: CaseRedactionContext,
    ) -> str:
        """The prompt the answer after a gathering step is asked with (#3625):
        built for no tools, carrying what the tools returned, redacted like
        every rebuild (#1949). Notes which ``kb_qa`` results it holds whole, so
        only runbooks the answer was shown are cited. ``prompt``, already
        redacted, when the build fails."""
        if kb_citations is not None:
            # Until the rebuilt prompt is known to hold them: ``prompt`` holds
            # none, whatever the last gathering request carried.
            kb_citations.sent(frozenset())
        carried = await self._carried_findings(
            gathering.findings, redaction_ctx, attempts=True
        )
        try:
            # Sized for the model that writes it, the loop's own.
            sizing_provider, sizing_model = self._tool_loop_sizing()
            built = build(
                tuple(text for _, text in carried),
                observation_tokens=_observation_tokens(),
                sizing_provider=sizing_provider,
                sizing_model=sizing_model,
            )
            answer_prompt = await case_redacted(built, redaction_ctx)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as exc:  # never break the turn
            logger.warning(
                "answer prompt not rebuilt (non-fatal): %s", exception_log_name(exc)
            )
            return prompt
        if kb_citations is not None:
            kb_citations.sent(
                frozenset(f.call_id for f, text in carried if text in built)
            )
        return answer_prompt

    async def generate_structured_output(
        self,
        prompt: str,
        schema_model: Any,
        investigation_tools: list[dict] | None = None,
        tool_context: Any | None = None,
        force_tool_use: bool = False,
        case: Any | None = None,
        user_message: Optional[str] = None,
        fallback_prompt_builder: Optional[FallbackPromptBuilder] = None,
        reasoning_intent: Optional[Any] = None,
        min_output_tokens: Optional[int] = None,
        base_prompt_builder: Optional[Callable[..., str]] = None,
        *,
        redaction_ctx: CaseRedactionContext,
        kb_lookup: Optional[Any] = None,
        kb_rendered: Optional[list] = None,
        prompt_report: Optional[Any] = None,
    ) -> BaseInteractionResponse:
        """Structured-output generation with runtime context-length recovery.

        Wraps the provider call so that a context-length rejection from the LLM
        gateway (which can enforce a smaller window than our registry estimate —
        e.g. a corporate proxy or aggregator) does NOT permanently block the
        case. On such an error it recompiles the turn with the minimal
        ``FALLBACK_*`` prompt and retries once. See the context-management design
        doc §7.1. ``user_message`` is required to build the fallback; when it is
        not supplied the recovery is skipped and the error propagates.
        ``kb_lookup`` is the turn's knowledge-base question lookup, whose
        verdict the fallback carries (§5.6 of ``orchestration-capabilities.md``).
        ``kb_rendered`` is the turn's report of the KB entries its prompt
        carried; the fallback carries only the lookup's, so the retry narrows
        the report to them, as the budget fallback does. ``prompt_report``
        (``assembly.PromptReport``) is marked with the ``context_length``
        fallback reason when the retry answers, as the budget fallback marks
        its own.
        """
        refusal = RefusalState()  # one per engine call (#1770)
        starve = StarveState()  # one per engine call (#2802)
        try:
            return await self._generate_structured_output_inner(
                prompt,
                schema_model,
                investigation_tools=investigation_tools,
                tool_context=tool_context,
                force_tool_use=force_tool_use,
                redaction_ctx=redaction_ctx,
                case=case,
                fallback_prompt_builder=fallback_prompt_builder,
                reasoning_intent=reasoning_intent,
                min_output_tokens=min_output_tokens,
                base_prompt_builder=base_prompt_builder,
                refusal=refusal,
                starve=starve,
            )
        except Exception as exc:
            if (
                not refusal.seen  # never the degrade after a refusal (#1770)
                and user_message is not None
                and case is not None
                and _is_context_length_error(exc)
            ):
                from faultmaven.core.investigation.kb_question import (
                    lookup_entries_only,
                )
                from faultmaven.core.investigation.prompts.templates.fallback import (
                    DEGRADED_NO_TOOLS_NOTICE,
                    get_fallback_prompt_for_case,
                )

                reason = classify_token_limit_reason(exc)
                logger.warning(
                    "prompt_context_error_recovered: provider rejected prompt as "
                    "too long (case %s, reason %s); retrying once with the minimal "
                    "fallback prompt. Original error: %s",
                    getattr(case, "case_id", "?"),
                    reason,
                    exception_log_name(exc),
                )
                # Observability half of the degrade: the log line carries the case
                # id, this carries the rate. A SUSTAINED rate means turns are
                # routinely over the window — a prompt-sizing problem, not a
                # recovery problem.
                prompt_context_recovery_total.labels(reason=reason).inc()
                # This retry drops the tools, so the body is rendered for none
                # (#1939) and the notice says why the files it lists cannot be
                # searched, so the user can tell a context-starved answer from
                # a normal one.
                fb_prompt = get_fallback_prompt_for_case(
                    case, user_message, given_tools=NO_TOOLS, kb_lookup=kb_lookup
                )
                fb_prompt += DEGRADED_NO_TOOLS_NOTICE
                # Minimal retry: drop tools to shrink the request further.
                degraded = await self._generate_structured_output_inner(
                    fb_prompt,
                    schema_model,
                    investigation_tools=None,
                    tool_context=None,
                    force_tool_use=False,
                    redaction_ctx=redaction_ctx,
                    case=case,
                    reasoning_intent=reasoning_intent,
                    min_output_tokens=min_output_tokens,
                    refusal=refusal,
                    starve=starve,
                )
                if kb_rendered is not None:
                    # The reply came from the minimal prompt, which carries no
                    # pushed runbook; citing one it was not shown is worse
                    # than citing none.
                    kb_rendered[:] = lookup_entries_only(kb_rendered)
                if prompt_report is not None:
                    prompt_report.fallback_reason = "context_length"
                return degraded
            raise

    async def _generate_structured_output_inner(
        self,
        prompt: str,
        schema_model: Any,
        investigation_tools: list[dict] | None = None,
        tool_context: Any | None = None,
        force_tool_use: bool = False,
        case: Any | None = None,
        fallback_prompt_builder: Optional[FallbackPromptBuilder] = None,
        reasoning_intent: Optional[Any] = None,
        min_output_tokens: Optional[int] = None,
        base_prompt_builder: Optional[Callable[..., str]] = None,
        *,
        redaction_ctx: CaseRedactionContext,
        refusal: Optional[RefusalState] = None,
        starve: Optional[StarveState] = None,
    ) -> BaseInteractionResponse:
        """
        Generate structured output from LLM using provider-agnostic capability system.

        This method automatically detects the provider's structured output capabilities
        and adjusts the prompt and response format accordingly:
        - STRICT mode: Uses json_schema with strict:true (OpenAI GPT-4o, Groq gpt-oss)
        - BEST_EFFORT mode: Uses json_object with schema in prompt (most models)
        - FUNCTION_CALLING mode: Uses tool calling pattern (Anthropic Claude)
        - NONE mode: Schema only in prompt, no API support (legacy models)

        When investigation_tools and tool_context are provided, routes through
        _tool_augmented_generate for a bounded tool-calling loop.

        Args:
            prompt: User prompt
            schema_model: Pydantic model class for expected output
            investigation_tools: OpenAI-format tool defs for investigation tools
            tool_context: ToolContext for tool execution
            force_tool_use: If True, tool_choice="required" (DA turns).
                If False, tool_choice="auto" (LLM decides).
            redaction_ctx: Case-scoped redaction context for PII sanitization
            base_prompt_builder: Re-assembles the base for the model the tool
                loop sends to, when ``prompt`` does not fit there (#614); see
                ``_tool_augmented_generate``. Unused on the non-tool path.

        Returns:
            Instantiated Pydantic model
        """
        refusal = refusal or RefusalState()
        # Apply case-scoped PII redaction to the prompt before any LLM call.
        # This covers both the tool-augmented (DA) and single-shot paths.
        # Off the event loop via the async boundary (#654).
        prompt = await case_redacted(prompt, redaction_ctx)
        # Branch to tool-augmented generation for DA turns with tools.
        # Two layers of protection:
        # 1. Pre-check: skip known-incompatible providers (avoids wasted API call)
        # 2. Runtime fallback: if tool calling fails on first attempt, catch
        #    ToolCallingUnsupportedError and fall through to non-tool path
        # The deadlines the tool loop's failing send spent, handed to both
        # fallback ladders below (#2319); empty on every other path.
        tool_loop_deadlines: Mapping[str, int] = MappingProxyType({})
        # The cost of the first send of the iteration whose retry did not fit
        # (#3238) or whose schema-tool arguments did not parse (#3609), and the
        # failure that carried it: the fallback's first attempt must fit it, and
        # a ladder that does not start names it.
        da_provider, _ = da_target(self.deps)
        tool_loop_unaffordable: Optional[float] = None
        tool_loop_failure: Optional[BaseException] = None
        # Set when this call's tool loop only gathers (#3625). It needs the
        # caller's builder: the answer is asked from a prompt for no tools
        # that carries what the tools returned.
        gathering: Optional[GatheringStep] = None
        if investigation_tools and tool_context:
            from faultmaven.exceptions import ToolCallingUnsupportedError

            # Layer 1: Pre-check for known-incompatible providers/models
            # (shared capability check with the elision gate — see
            # _da_provider_supports_tools).
            if not self._da_provider_supports_tools():
                provider, model = self._tool_receiver()
                logger.warning(
                    "Provider %s (model: %s) does not support tool calling. "
                    "Falling back to non-tool structured output path.",
                    getattr(provider, "provider_name", type(provider).__name__),
                    model or "default",
                )
            elif fallback_prompt_builder is not None and self._answers_after_gathering(
                case
            ):
                gathering = GatheringStep()
                try:
                    # The answer's time is held back from every send in here.
                    with hold_back_turn_budget(ANSWER_SECONDS):
                        await self._tool_augmented_generate(
                            prompt,
                            schema_model,
                            investigation_tools,
                            tool_context,
                            force_tool_use=force_tool_use,
                            redaction_ctx=redaction_ctx,
                            case=case,
                            base_prompt_builder=base_prompt_builder,
                            refusal=refusal,
                            gathering=gathering,
                        )
                except ToolCallingUnsupportedError as e:
                    # The answer is asked all the same, from what was gathered.
                    # Its ladder counts the deadlines this send spent (#2319).
                    logger.warning(
                        "Gathering stopped early: %s. Answering from what was "
                        "gathered.",
                        exception_log_name(e),
                    )
                    tool_loop_deadlines = MappingProxyType(dict(e.deadlines_spent))
                prompt = await self._answer_prompt(
                    prompt,
                    gathering,
                    fallback_prompt_builder,
                    getattr(tool_context, "kb_citations", None),
                    redaction_ctx,
                )
            else:
                # Layer 2: Runtime fallback for unknown incompatibilities
                try:
                    response = await self._tool_augmented_generate(
                        prompt,
                        schema_model,
                        investigation_tools,
                        tool_context,
                        force_tool_use=force_tool_use,
                        redaction_ctx=redaction_ctx,
                        case=case,
                        base_prompt_builder=base_prompt_builder,
                        refusal=refusal,
                    )
                    # This reply saw the loop's tool results, so what kb_qa
                    # answered from is cited; a reply from any fallback below
                    # or above never confirms them (kb_tool_citations.py).
                    citations = getattr(tool_context, "kb_citations", None)
                    if citations is not None:
                        citations.confirm()
                    return response
                except ToolCallingUnsupportedError as e:
                    if refusal.seen:  # no no-tools fallback after it (#1770)
                        raise _refused(f"tool loop: {e}") from None
                    logger.warning(
                        "Tool calling failed at runtime: %s. "
                        "Falling back to non-tool structured output path.",
                        exception_log_name(e),
                    )
                    # The tool loop's send was paid outside any ladder: the
                    # fallback ladders count the deadlines it spent, per
                    # provider configuration (``with_retry``'s
                    # ``prior_deadlines``, #2319).
                    tool_loop_deadlines = MappingProxyType(dict(e.deadlines_spent))
                    # Only where the fallback asks the same receiver: the tool
                    # loop's send went through the router, as the fallback's
                    # does. A dedicated DA provider's cost says nothing about
                    # the router's chat or structured-output model.
                    if da_provider is None:
                        tool_loop_unaffordable = e.unaffordable_seconds
                        tool_loop_failure = e
                    # The prompt names the tools the turn gave and may have
                    # elided historical evidence on the assumption search_file
                    # would run (directed-analysis index+stub). On the non-tool
                    # path no tool runs, so the caller's builder rebuilds it for
                    # no tools (#1939) — otherwise the agent would be told to
                    # call tools it lacks, and stranded with elided evidence
                    # and no tool to recover it.
                    # The rebuild is raw case content assembled AFTER the
                    # redaction above, so it is redacted again (#1949). A
                    # failure here keeps the already-redacted ``prompt``.
                    # It carries what the loop's tools returned, so a cause
                    # they found survives the loop (#3253).
                    if fallback_prompt_builder is not None:
                        try:
                            prompt = await case_redacted(
                                fallback_prompt_builder(e.gathered), redaction_ctx
                            )
                        except RawModelContentRefused:
                            # A refusal is a programming error, never a fallback (#1998).
                            raise
                        except Exception as rebuild_exc:  # never break the fallback
                            logger.warning(
                                "fallback_prompt_builder failed (non-fatal): %s",
                                exception_log_name(rebuild_exc),
                            )

        schema = schema_model.model_json_schema()

        def _request_shape(reduced: bool) -> tuple[Any, Any]:
            """The strategy and prompt for the full schema, or for the schema
            reduced after a refusal (#1770): reduced BEFORE the strategy and
            the prompt-schema instruction read it, so neither carries it."""
            shape_schema = (
                omit_schema_properties(schema, REFUSAL_OMITTED_FIELDS)
                if reduced
                else schema
            )
            # Get provider-specific structured output strategy
            if gathering is None:
                strategy = self.deps.llm_provider.get_structured_output_strategy(
                    shape_schema
                )
            else:
                # The answer goes to the loop's receiver, so its shape is that
                # one's: the chat provider's could be a forced tool, which
                # switches the reasoning off again (#3625).
                receiver, receiver_model = self._tool_receiver()
                strategy = receiver.get_structured_output_strategy(
                    shape_schema, receiver_model
                )
            if not strategy.include_schema_in_prompt:
                # Provider supports strict json_schema - no schema in prompt
                return strategy, prompt
            # Provider requires schema in prompt text (json_object or prompt_only
            # modes). SCHEMA_INSTRUCTIONS is gated on the schema's shape inside
            # the helper — see _schema_prompt_instruction. The case prompt,
            # minted above, plus the schema instruction, fixed text built from
            # the response schema (#1998).
            return strategy, prompt + non_case_text(
                _schema_prompt_instruction(shape_schema)
            )

        # The reduced shape is built only when a reduced attempt runs.
        shapes = {False: _request_shape(False)}

        # Track the generation cap across retries. ``bumped`` is what tells the
        # next attempt it must not be answered from cache: the cache is keyed on
        # (case, prompt, model) and max_tokens is not part of that key, so the
        # truncated body the first attempt stored would otherwise be served back
        # instantly and the raised cap would never reach the provider (#513).
        max_tokens_state = {"value": STRUCTURED_OUTPUT_MAX_TOKENS, "bumped": False}
        # One re-ask per structured call (#1755), across every attempt below;
        # #662's minimal-prompt degrade is a call of its own.
        reask_state = {"used": False}

        def _on_truncation(exc: Exception) -> Exception:
            """Raise the cap for the next attempt and return the typed signal.

            Both truncation sites — the provider reporting the cut, and the
            parse of a body that ran out — funnel through here, so the cap moves
            exactly once per failed attempt whichever site saw it, and the
            ladder (raise the cap, then degrade the prompt) has a single owner.

            The message is written to be self-describing rather than passing the
            original through unchanged: the JSON decoder's wording ("Expecting
            ',' delimiter") carries no hint that this was a truncation, and the
            recovery metric downstream reads exactly this text to attribute the
            degrade.
            """
            if _inference_on():
                # Reasoning starved the answer (#2802): lower it, not the cap.
                return LLMOutputFloorError(
                    f"INFERENCE call cut at max_tokens={max_tokens_state['value']}: "
                    f"{exc}"
                )
            old_max = max_tokens_state["value"]
            new_max = min(old_max * 2, STRUCTURED_OUTPUT_MAX_TOKENS_CEILING)
            if new_max <= old_max:
                logger.warning(
                    "JSON truncation at the max_tokens ceiling (%s); handing off "
                    "to the minimal-prompt degrade instead of retrying at the "
                    "same size. Underlying error: %s",
                    old_max,
                    exception_log_name(exc),
                )
                return OutputTruncationError(
                    f"Response truncated at the max_tokens ceiling ({old_max}): {exc}",
                    cap_reached=True,
                )
            max_tokens_state["value"] = new_max
            max_tokens_state["bumped"] = True
            logger.warning(
                "JSON truncation detected, increasing max_tokens: %s → %s",
                old_max,
                new_max,
            )
            return OutputTruncationError(
                f"Response truncated at max_tokens={old_max}: {exc}",
                cap_reached=False,
            )

        starve = starve or StarveState()
        last_attempt = {"seconds": 0.0}

        def _inference_on() -> bool:
            return reasoning_intent is ReasoningIntent.INFERENCE and not starve.lowered

        # Define the LLM operation for retry; ``reask_of``: a re-ask (#1755).
        # ``reissue``: the one reduced re-issue of a refused call (#1770).
        async def llm_operation(reask_of: Any = None, reissue: bool = False):
            if refusal.seen and not reissue:  # a ladder retry after it
                raise ProviderRefusalError("the reduced re-issue failed")
            reduced = refusal.seen
            if reduced not in shapes:
                shapes[reduced] = _request_shape(reduced)
            strategy, final_prompt = shapes[reduced]
            # Build generate parameters based on strategy mode
            current_max_tokens = max_tokens_state["value"]
            generate_params = {
                "prompt": final_prompt,
                "max_tokens": current_max_tokens,
                "temperature": 0.2,  # Lower temperature for structured output
                "case_id": case.case_id if case is not None else None,
                # Never answered from cache after a refusal (#1770) either.
                "bypass_cache": max_tokens_state["bumped"] or reduced,
                # The provider's prompt cache, not the response cache above:
                # the next single-shot turn on this route re-sends the same
                # standing prefix (#613). Anthropic marks it; others pop it.
                "cache_prompt": True,
            }
            if reduced:  # nor stored, to be served to a full-schema call
                generate_params["store_in_cache"] = False
            # fm#1116: the tool-less diagnostic call declares its reasoning
            # intent and output floor (#1117/#1118). Only ever set on the
            # single-shot path — the tool loop cannot carry effort on gpt-5.x.
            # A starved call's re-issue (#2802) drops both: the floor exists
            # to buy the INFERENCE lift, and is never cached or served.
            if starve.lowered and reasoning_intent is not None:
                generate_params["bypass_cache"] = True
                generate_params["store_in_cache"] = False
            else:
                if reasoning_intent is not None:
                    generate_params["reasoning_intent"] = reasoning_intent
                if min_output_tokens is not None:
                    generate_params["min_output_tokens"] = min_output_tokens

            # Tier 2 — route schema-bound calls to STRUCTURED_OUTPUT_PROVIDER
            # when set, so operators running a weak-structured-output
            # CHAT_PROVIDER can keep that provider for chat/synthesis but
            # force schema-bound calls onto a known-STRICT provider.
            # Companion to the capability-routing fix (Tier 1):
            # capability detection only helps if the call also LANDS on the
            # provider that has the capability.
            try:
                from faultmaven.config.role_routing import resolve_role
                from faultmaven.config.settings import get_settings

                # The answer after gathering is the tool loop's, so it goes to
                # the loop's model (da's route, which is structured output's
                # when no DA variable is set).
                role = "structured_output" if gathering is None else "da"
                generate_params.update(
                    resolve_role(get_settings().llm, role).route_kwargs()
                )
            except RawModelContentRefused:
                # A refusal is a programming error, never a fallback (#1998).
                raise
            except Exception:
                # Settings unavailable (rare; test setup) — proceed with
                # the default routing rather than failing the turn.
                pass

            logger.debug(
                f"Structured output generation attempt with max_tokens={current_max_tokens}"
            )

            # Apply strategy-specific parameters
            if strategy.mode == StructuredOutputMode.FUNCTION_CALLING:
                # Use tools/function calling for structured output (Anthropic, etc.)
                from faultmaven.utils.schema_converter import pydantic_to_openai_tools

                generate_params["tools"] = [
                    (
                        omit_schema_properties(tool, REFUSAL_OMITTED_FIELDS)
                        if reduced
                        else tool
                    )
                    for tool in pydantic_to_openai_tools(schema_model)
                ]
                generate_params["tool_choice"] = "required"  # Force tool use
                # Don't include response_format for function calling
            else:
                # Use response_format for JSON modes (STRICT, BEST_EFFORT, NONE)
                if strategy.response_format:
                    generate_params["response_format"] = strategy.response_format

            if reask_of is not None:
                # The re-ask (#1755), a ``messages`` call the cache never answers:
                # the reply echoed, bounded like a tool result, then the nudge.
                # A blank reply is not echoed: the nudge joins the prompt.
                echo = model_output(reask_of)["content"]
                if not echo.strip():
                    echo = None
                elif len(echo) > self.TOOL_RESULT_MAX_CHARS:
                    echo = echo[: self.TOOL_RESULT_MAX_CHARS] + fixed_text_like(
                        echo, TOOL_RESULT_TRUNCATED_MARKER
                    )
                schema_tool = generate_params["tools"][0]["function"]["name"]
                nudge = non_case_text(
                    ("" if echo else "\n\n")
                    + _schema_tool_nudge(schema_tool, bool(echo))
                )
                del generate_params["prompt"]
                generate_params["messages"] = (
                    [
                        {"role": "user", "content": final_prompt},
                        {"role": "assistant", "content": echo},
                        {"role": "user", "content": nudge},
                    ]
                    if echo
                    else [{"role": "user", "content": final_prompt + nudge}]
                )

            sent_at = time.monotonic()
            try:
                with (
                    allow_call_time(ANSWER_SECONDS)
                    if gathering is not None
                    else nullcontext()
                ):
                    response = await route_model_call(
                        self.deps.llm_provider, **generate_params
                    )
                record_investigation_call(
                    response,
                    path="single_shot",
                    position="first",
                    model=generate_params.get("model"),
                )
                if gathering is not None:
                    _record_answer_reasoning(response)
            except RawModelContentRefused:
                # A refusal is a programming error, never a fallback (#1998).
                raise
            except Exception as gen_exc:
                # Some providers can see the cut themselves and raise before
                # there is any body to parse — Gemini does this on
                # finishReason=MAX_TOKENS. That path never reaches the parse
                # block below, so without this the cap was never raised and the
                # retry repeated the identical full-size call until the attempts
                # ran out (#513).
                if is_output_truncation_error(gen_exc):
                    raise _on_truncation(gen_exc) from None
                raise
            finally:
                last_attempt["seconds"] = time.monotonic() - sent_at

            # The provider's own truncation signal, kept for the parse block
            # below rather than acted on here.
            #
            # Deliberately NOT a pre-parse gate. A cut is only a problem if it
            # cost us the ANSWER, and on the prompt-only/BEST_EFFORT modes the
            # answer is not the whole body: those models routinely emit a
            # complete ```json block and then keep talking, which is why the
            # extractor below handles "Some text\n```json\n{...}\n```\nMore
            # text". When the cap lands in that trailing prose the JSON is
            # whole and validates, and raising on the stop reason alone would
            # discard a good response, spend a second full-size generation, and
            # on a second trailing-off hand the turn to the minimal-prompt
            # degrade — throwing away the prompt context too.
            #
            # So: try to parse first, and let the stop reason decide only once
            # something has actually failed.
            provider_reported_cut = not isinstance(response, str) and getattr(
                response, "is_truncated", False
            )

            content = response if isinstance(response, str) else response.content
            # Only tool input the provider built can be partial and still parse.
            from_tool_input = False

            # For function calling, extract from tool_calls
            if strategy.mode == StructuredOutputMode.FUNCTION_CALLING:
                # Parse response to handle tool_calls format
                if hasattr(response, "tool_calls") and response.tool_calls:
                    # Extract arguments from first tool call
                    args = response.tool_calls[0].function.get("arguments", "{}")
                    from_tool_input = True

                    # arguments may be a string (most providers) or dict (some providers)
                    if isinstance(args, dict):
                        # Convert dict to JSON string for model_validate_json
                        content = json.dumps(args)
                    else:
                        # Already a string
                        content = args
            try:
                # First, try to load content as JSON if it's a string.
                #
                # ``content`` is REASSIGNED to whatever actually parsed, which is
                # load-bearing rather than tidiness: ``is_truncated_json_error``
                # below measures a ``JSONDecodeError.pos`` against
                # ``len(content)`` to decide whether the body was cut and the
                # ``max_tokens`` ladder should re-run (#513). Parsing a
                # de-fenced copy while leaving ``content`` fenced makes that
                # comparison read an offset from one string against the length
                # of a longer one, so the guard answers False and the ladder
                # silently stops engaging on any fenced truncated response.
                if isinstance(content, str):
                    content = json_payload_text(content)
                    content_obj = json.loads(content, strict=False)
                else:
                    content_obj = content

                # Parse any nested JSON strings (reuse class static method)
                content_obj = _parse_nested_json(content_obj, schema_model)

                # Recover the leaked parameter form, or coerce an unresolvable
                # state_updates to {} so Pydantic defaults apply (counted). A
                # body the provider reported cut is never recovered.
                content_obj, pre_drop = _normalize_state_updates(
                    content_obj,
                    schema_model,
                    cut=provider_reported_cut,
                    cut_may_truncate=provider_reported_cut and from_tool_input,
                )

                # Fix any hallucinated enum values (reuse class static method)
                schema_dict = schema_model.model_json_schema()
                content_obj = _fix_enum_violations(
                    content_obj, schema_dict, root_defs=schema_dict.get("$defs")
                )

                # Convert back to JSON string for Pydantic validation
                content = json.dumps(content_obj)

                # Counted here too, not only in the degradation ladder: this
                # path validates DIRECTLY, so leaving it out made
                # ``schema_validation_total`` a partial population — the A/B
                # schema-validity rate would be read over a denominator that
                # excludes every body the non-tool structured path served (a
                # tool-incapable model, the ToolCallingUnsupportedError
                # fallback, a FUNCTION_CALLING single shot), reporting a rate
                # for a path it never observed. One increment per BODY, so a
                # retried generation contributes one per attempt — the same
                # unit the ladder counts in.
                # Same never-500 backstop the tool-loop path has had
                # (``_parse_schema_tool_call``): a parse-time cross-field
                # validator rejecting ONE list entry (a ``suggested_follow_ups``
                # item carrying ``evidence_need_id`` with the wrong action_type,
                # an ``evidence_to_add`` row without its file id) used to fail
                # the WHOLE turn here, while the tool path pruned the entry and
                # kept the turn. fm#1116 routes tool-less turns to this path,
                # so it must degrade the same way. The helper records the
                # validation outcome itself (one increment per body, as before)
                # and re-raises only when nothing survives, which the
                # truncation check below still sees.
                parsed = _validate_with_degradation(
                    content_obj, schema_model, pre_drop=pre_drop
                )
                return _synthesize_agent_response(
                    parsed, schema_answer_stop_reason(response)
                )
            except RawModelContentRefused:
                # A refusal is a programming error, never a fallback (#1998).
                raise
            except Exception as validation_error:
                # A forced call came back without the tool call, neither cut nor
                # refused: forcing did not hold, whatever answered (#1755). One
                # re-ask, before the truncation checks; with no stop reason, a
                # body that reads as cut is left to them.
                stop = normalize_stop_reason(getattr(response, "stop_reason", None))
                # A refusal (#1770), before the re-ask and the truncation
                # checks: re-issued once, reduced, as the refused request (a
                # re-ask stays one), when the budget affords it. Whatever the
                # re-issue returns but an answer is final: no cap raise, no
                # re-ask, no ladder retry.
                if reissue:
                    raise ProviderRefusalError(
                        f"the re-issue was not answered: "
                        f"{type(validation_error).__name__}: {validation_error}"
                    ) from None
                if _is_refusal(response, schema_model):
                    if _reissue_budget(None) is None:
                        raise ProviderRefusalError("unaffordable re-issue") from None
                    refusal.seen = True
                    logger.warning("Structured output: refused; re-issuing reduced")
                    try:
                        return await llm_operation(reask_of, reissue=True)
                    except RawModelContentRefused:
                        raise
                    except Exception as exc:
                        failure = f"{type(exc).__name__}: {exc}"
                        logger.warning(
                            "Structured output: re-issue failed: %s",
                            exception_log_name(exc),
                            exc_info=exc,
                        )
                        if isinstance(exc, ProviderRefusalError):
                            raise
                        raise ProviderRefusalError(
                            f"re-issue failed: {failure}"
                        ) from None
                should_reask = (
                    not reask_state["used"]
                    and strategy.mode == StructuredOutputMode.FUNCTION_CALLING
                    and not isinstance(response, str)
                    and not getattr(response, "tool_calls", None)
                    and stop not in (StopReason.MAX_TOKENS, StopReason.CONTENT_FILTER)
                    and not (
                        stop is StopReason.UNKNOWN
                        and is_truncated_json_error(validation_error, content)
                    )
                )
                if should_reask:
                    reask_state["used"] = True
                    logger.warning(
                        "Structured output: a forced call returned no schema "
                        "tool call; re-asking once with the instruction (#1755)"
                    )
                    return await llm_operation(reask_of=response)

                # A body that ran out is the recoverable case: raise the cap and
                # retry. Decided POSITIONALLY against the content we just tried
                # to parse, not by matching words in the message — CPython's
                # decoder says "Expecting ',' delimiter" or "Unterminated string
                # starting at" for a cut-off body and never "truncated" or "EOF
                # while parsing", so the phrase test that used to guard this
                # matched nothing the decoder actually emits (#513).
                #
                # ``content`` is the raw body while json.loads is what failed; by
                # the time model_validate_json runs it has been re-serialized
                # from a successfully parsed object, so a schema violation there
                # is a ValidationError and correctly falls through untouched.
                if is_truncated_json_error(validation_error, content):
                    raise _on_truncation(validation_error) from None

                # The provider said it hit the cap and the body did not survive
                # parsing. The positional test above misses two shapes of that:
                # a body cut in a way that leaves it malformed in the MIDDLE
                # (correctly not truncation on its own — a bigger cap cannot fix
                # a stray token — but with the provider confirming a cut, more
                # room is the right remedy), and a ValidationError from a body
                # that parsed but lost a required field to the cut, which
                # ``is_truncated_json_error`` deliberately declines to claim
                # because it cannot tell that case from a schema violation.
                # The stop reason can (#1094).
                if provider_reported_cut:
                    raise _on_truncation(
                        RuntimeError(
                            f"provider {getattr(response, 'provider', '?')} "
                            f"reported stop_reason=max_tokens and the body did "
                            f"not parse: {validation_error}"
                        )
                    ) from None
                # Re-raise to trigger retry
                raise

        # Execute with retry and error handling
        result, error_result = await self.deps.llm_error_handler.with_retry(
            operation=llm_operation,
            prior_deadlines=tool_loop_deadlines,
            first_attempt_seconds=tool_loop_unaffordable,
        )

        if result is not None:
            if gathering is not None:
                # The answer was shown the kb_qa results its prompt holds.
                citations = getattr(tool_context, "kb_citations", None)
                if citations is not None:
                    citations.confirm()
            return result
        if (
            error_result is not None
            and error_result.original_exception is None
            and tool_loop_failure is not None
        ):
            # The ladder refused its first attempt on the failed tool-loop
            # call's cost: that call is the cause the error and its log line name.
            error_result.original_exception = tool_loop_failure

        starved = (
            error_result.original_exception
            if error_result is not None
            and isinstance(error_result.original_exception, LLMOutputFloorError)
            and reasoning_intent is ReasoningIntent.INFERENCE
            and not starve.lowered
            and not refusal.seen
            else None
        )
        if starved is not None:
            cost = last_attempt["seconds"] * STARVED_INFERENCE_RETRY_COST_FRACTION
            if not can_afford_next_attempt(spendable_turn_budget(), 0.0, cost):
                inference_starved_total.labels(outcome="unaffordable").inc()
            else:
                inference_starved_total.labels(outcome="reissued").inc()
                logger.warning(
                    "Structured output: reasoning starved the answer (%s); "
                    "re-issuing once without the reasoning intent (#2802)",
                    exception_log_name(starved),
                )
                starve.lowered = True
                result, error_result = await self.deps.llm_error_handler.with_retry(
                    operation=llm_operation, prior_deadlines=tool_loop_deadlines
                )
                if result is not None:
                    inference_starved_total.labels(outcome="recovered").inc()
                    return result
                inference_starved_total.labels(outcome="failed").inc()

        # All retries exhausted or non-retryable error
        if error_result:
            error_msg = error_result.message
            # Fold the triggering provider wording into the message text (e.g.
            # "prompt is too long: 250000 > 200000") so diagnostics keep it — the
            # ErrorResult's own message is the generic classifier string. We do
            # NOT chain via ``raise ... from``: that would put the provider's
            # LLMException (a context overflow is HTTP 400) on the __cause__ chain,
            # and llm_service_error_http_exception reads a provider status BEFORE
            # the engine error_code, silently re-routing the documented
            # TOKEN_LIMIT -> 503 to a 4xx -> 502. The engine error_code stays the
            # authoritative signal for this failure.
            orig = error_result.original_exception
            detail = f"{error_msg} ({orig})" if orig is not None else error_msg
            after_starved = starved is not None and orig is not starved
            if after_starved:
                detail += f"; after the INFERENCE attempt starved ({starved})"
            # The log line names classes and the code, never ``detail``: it
            # holds the exceptions' text (principles §7 rule 1, #2889).
            logger.error(
                "Structured generation failed after retries: %s (error_code=%s)%s",
                exception_log_name(orig) if orig is not None else "none",
                error_result.error_code,
                (
                    f"; after the INFERENCE attempt starved "
                    f"({exception_log_name(starved)})"
                    if after_starved
                    else ""
                ),
            )
            raise MilestoneEngineError(
                f"Structured output generation failed: {detail}",
                error_code=error_result.error_code,
                category=error_result.category,
            )
        else:
            raise MilestoneEngineError(
                "Structured output generation failed with unknown error"
            )
