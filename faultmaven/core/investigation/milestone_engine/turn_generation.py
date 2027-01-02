"""Generating the LLM (or single-shot) response for a turn."""

import logging
from typing import Optional, Sequence

from faultmaven.core.investigation.kb_prompt import PromptSection
from faultmaven.core.investigation.kb_tool_citations import settle_reply_sources
from faultmaven.core.investigation.milestone_engine.generation import (
    TOOLLESS_INFERENCE_OUTPUT_FLOOR,
)
from faultmaven.core.investigation.offers import open_terminal_offer
from faultmaven.core.investigation.prompts.context_builder.evidence import (
    prepare_paste_ends,
)
from faultmaven.core.investigation.prompts.templates.assembly import get_prompt_for_case
from faultmaven.core.investigation.prompts.templates.tool_text import (
    NO_TOOLS,
    GivenTools,
    has,
)
from faultmaven.core.investigation.schemas import (
    InquiryResponse,
    TerminalResponse,
    get_schema_for_stage,
)
from faultmaven.infrastructure.llm.providers import ReasoningIntent
from faultmaven.modules.case.contracts import (
    CaseState,
    InvestigationStage,
    TurnRunbooks,
)
from faultmaven.utils.exception_name import exception_log_name
from faultmaven.utils.model_context import prompt_sizing_identity

from .kb_pointers import find_pointers, used_sections
from .kb_turn_search import search_for_toolless_turn
from .stage_gates import (
    _route_toolless_turn_single_shot,
    _should_force_tools,
)

logger = logging.getLogger(__name__)


async def _generate_turn_response(
    investigation_tools,
    llm_provider,
    repository,
    generator,
    *,
    case,
    redaction_ctx,
    intent_data,
    user_id,
    user_message,
    bare_resolve_decline,
    kb_rendered=None,
    kb_lookup=None,
    prompt_report=None,
    runbooks=None,
):
    """Generate the LLM (or single-shot) response for this turn.

    ``bare_resolve_decline`` is whether the offer gate recorded a resolve
    decline from a bare message on this turn (not substantive, no upload):
    the turn #2223 routes to the model, which never forces tools.

    ``redaction_ctx`` is the turn's case redaction context, loaded once per
    turn by the investigation service (or by the engine on a direct call),
    never here (#1956): two contexts on one case key would each save a
    snapshot of the registry, and the later save would drop the other's
    entries.

    ``kb_rendered`` is refilled by every prompt build with the KB entries that
    prompt carries; the last build is the prompt the model answered from.

    ``kb_lookup`` is the turn's knowledge-base question lookup, run once by the
    engine before this call; every build of this turn's prompt renders it.

    ``prompt_report`` (``assembly.PromptReport``) is set by every prompt build
    and by the context-length retry: whether the model answered from the
    minimal fallback prompt (#2811 S2c-3b).

    ``runbooks`` is the turn's ``TurnRunbooks``, filled in here.
    """
    runbooks = runbooks or TurnRunbooks()

    # Build prompt using the adaptive template system
    # Gap #6: Pass provider info for dynamic token budget calculation
    provider_name, model_name = prompt_sizing_identity(llm_provider)

    # Processing mode for prompt framing (structural-index role
    # tagging). Prefer the authoritative query_mode the service already
    # computed — it factors in a fresh evidence-bearing attachment and
    # re-routes a generic cover message to DIRECTED_ANALYSIS (#708).
    # Fall back to a local text classification for engine entry points
    # that don't thread query_mode (tests, direct calls). Keeping the
    # prompt mode and the force_tools mode in sync avoids framing the
    # turn as TRIAGE while tools are forced for DIRECTED_ANALYSIS.
    processing_mode = (intent_data or {}).get("query_mode")
    if not processing_mode:
        from faultmaven.modules.agent.domain.services.query_classifier import (
            classify_query,
        )

        processing_mode = classify_query(
            user_message, has_attachments=bool(case.evidence)
        ).mode.value

    # Phase 4c — prefetch entity highlight ROWS from the Phase 4
    # ``case_entities`` registry when the feature is on. When
    # the flag is off (or the producer wrote no entities),
    # ``fetch_entity_highlights`` returns [] and the template
    # slot renders empty. Rows rather than a formatted block: the
    # values come out of file content, so the block is fenced, and
    # the fence re-renders on a token collision — which it cannot do
    # around an awaited query (#1228). Formatting happens inside the
    # fenced assembly in ``build_investigation_context``.
    entity_highlight_groups: list = []
    try:
        from faultmaven.config.settings import get_settings
        from faultmaven.core.investigation.prompts.context_builder.entity_highlights import (
            fetch_entity_highlights,
        )

        if get_settings().preprocessing.entity_registry_enabled:
            entity_highlight_groups = await fetch_entity_highlights(
                repository, case.case_id
            )
    except Exception as exc:
        logger.warning(
            "Entity highlights prefetch failed for case %s (non-fatal): %s",
            case.case_id,
            exception_log_name(exc),
        )

    # Which pastes may show their end (#3595): read for secrets here, off the
    # event loop, because the prompt builds below only look the answers up.
    await prepare_paste_ends(case)

    kb_sections: list[PromptSection] = []

    # Build the prompt for the tools this turn gives the model (#1939): every
    # tool the prompt names is in ``given``, and in directed-analysis turns
    # with search_file given, historical evidence is rendered as index+stub
    # (the agent will search_file). If tools then fail at RUNTIME and we fall
    # through to the non-tool path, that prompt would name tools the model no
    # longer has and strand it on elided evidence, so keep a builder that
    # reconstructs the prompt for no tools for that fallback.
    def _build_prompt(
        given: GivenTools,
        *,
        target_tokens: Optional[int] = None,
        sizing_provider: Optional[str] = provider_name,
        sizing_model: Optional[str] = model_name,
        gathered_results: Sequence[str] = (),
        observation_tokens: int = 0,
        files_room: int = 0,
    ) -> str:
        return get_prompt_for_case(
            case,
            user_message,
            # A pointer is read with ``kb_qa``, so a rebuild without it has none.
            kb_results=[
                s for s in kb_sections if s.chunk is not None or has(given, "kb_qa")
            ],
            provider_name=sizing_provider,
            model_name=sizing_model,
            processing_mode=processing_mode,
            entity_highlight_groups=entity_highlight_groups,
            given_tools=given,
            target_tokens=target_tokens,
            kb_rendered=kb_rendered,
            kb_lookup=kb_lookup,
            prompt_report=prompt_report,
            gathered_results=gathered_results,
            observation_tokens=observation_tokens,
            files_room=files_room,
            runbooks=bool(investigation_tools) and not runbooks.withheld,
        )

    def _build_tool_loop_base(
        *,
        target_tokens: int,
        provider_name: Optional[str],
        model_name: Optional[str],
    ) -> str:
        # #614: the same prompt, re-assembled for the model the tool
        # loop sends to, when the chat-sized one does not fit there — for the
        # SAME given set, so its cached prefix is the first build's.
        return _build_prompt(
            given,
            target_tokens=target_tokens,
            sizing_provider=provider_name,
            sizing_model=model_name,
        )

    # fm#1116: decide the generation route BEFORE the single prompt
    # build. A tool-less turn with nothing to search takes the
    # single-shot structured path (reasoning declared) and must get the
    # un-elided prompt — no search_file will run to recover an extract
    # replaced by an index stub. Pure over case state; computed once.
    # A bare resolve decline counts as pending (#2223): the model answers it,
    # and there is nothing new to search. No other turn that answered an offer
    # (a withdrawal, a substantive answer, an upload) is exempted.
    has_pending = open_terminal_offer(case) is not None or bare_resolve_decline
    force_tools = (
        _should_force_tools(processing_mode, case, has_pending)
        if investigation_tools
        else False
    )
    route_single_shot = bool(investigation_tools) and _route_toolless_turn_single_shot(
        processing_mode, case, force_tools
    )
    if investigation_tools:
        runbooks.withheld = await generator.why_no_runbook_search(case)
        allowed = generator.allowed_tools(runbooks.withheld)
    # The turn's given set, computed ONCE: the first build, the #614 resize
    # and the tool loop's ``tools=`` all derive from the same registry, and a
    # single-shot turn is given nothing.
    given = (
        NO_TOOLS
        if route_single_shot or not investigation_tools
        else generator.given_tools(allowed=allowed)
    )
    runbooks.offered = has(given, "kb_qa")

    # A turn that can search is pointed to the sections earlier replies used
    # (``kb_pointers.py``). One that cannot gets the engine's own search, in this
    # prompt alone (``kb_turn_search.py``). Neither beside a question lookup,
    # which already shows what the knowledge base holds, nor for a question about
    # the assistant itself, nor when the case has no runbook to search.
    tool_context = None
    if (
        investigation_tools
        and not runbooks.withheld
        and kb_lookup is None
        and processing_mode != "agent_meta"
    ):
        can_search = has(given, "kb_qa")
        used = used_sections(case) if can_search else []
        if used or not can_search:
            tool_context = await generator.build_tool_context(
                case, user_id=user_id, redaction_ctx=redaction_ctx, given_tools=given
            )
        if used:
            kb_sections += await find_pointers(investigation_tools, used, tool_context)
            runbooks.pointers_listed = len(kb_sections)
        elif not can_search:
            section = await search_for_toolless_turn(
                investigation_tools, case, tool_context
            )
            runbooks.engine_searched = tool_context.kb_citations.searches > 0
            if section is not None:
                kb_sections.append(section)

    prompt = _build_prompt(given)

    # Determine schema based on status/stage. A turn whose Gate 1 section 0c
    # committed is INVESTIGATING here: the engine transitioned it before the
    # prompt (#3048). Only a Gate 1 the model's own flag commits is answered
    # on ``InquiryResponse``, and transitions after the response.
    if case.state == CaseState.INQUIRY:
        schema_model = InquiryResponse
        logger.info(
            f"Turn {case.current_turn} schema selection: "
            f"state={case.state.value}, schema=InquiryResponse"
        )
    elif case.state in [CaseState.RESOLVED, CaseState.CLOSED]:
        schema_model = TerminalResponse
        logger.info(
            f"Turn {case.current_turn} schema selection: "
            f"state={case.state.value}, schema=TerminalResponse"
        )
    else:
        schema_model = get_schema_for_stage(
            case.current_stage or InvestigationStage.DIAGNOSIS
        )
        logger.info(
            f"Turn {case.current_turn} schema selection: "
            f"state={case.state.value}, stage={case.current_stage}, "
            f"schema={schema_model.__name__}"
        )

    # 2. Invoke LLM with structured output
    # Tool availability: all turns get tools when tools are registered.
    # The LLM decides which tool to invoke based on the user's question.
    #
    # tool_choice varies by query mode:
    # - directed_analysis + a file a tool can read: "required" — LLM must
    #   search evidence
    # - all other turns: "auto" — LLM decides whether to use tools
    #
    # The file is an Evidence row whose file is stored OR an upload with a
    # stored raw file and a rendering structural index (post-010, a delivering
    # turn has only an UploadedFile, not yet an Evidence row —
    # ``bool(case.evidence)`` alone would leave the evidence-delivering turn on
    # tool_choice=auto and let the agent skip analysis, #708; nothing stored is
    # no target, #2375).
    # ``_has_readable_material`` guarantees a real search target so forcing
    # tools cannot crash the loop.
    #
    # Safety net: when a resolve or close offer is open, or the gate recorded
    # a bare resolve decline on this turn, the user is in a confirmation flow.
    # Don't force tool_choice=required — the user's message is a
    # confirmation/decline that may have fallen through pattern matching
    # (typed instead of clicked), or a bare decline the model answers (#2223).
    # Forcing tools crashes the tool loop when the LLM has nothing to search
    # for.
    if route_single_shot:
        # fm#1116: nothing to search on this turn — take the single-shot
        # structured path with reasoning declared, instead of a tool
        # loop that would pin reasoning to "none" for tools it cannot
        # use. ``prompt`` was built un-elided above for this route.
        logger.info(
            f"Turn {case.current_turn}: no searchable material and tools "
            f"not forced (mode={processing_mode}) — single-shot "
            f"structured path with reasoning_intent=INFERENCE"
        )
        response_obj = await generator.generate_structured_output(
            prompt,
            schema_model,
            redaction_ctx=redaction_ctx,
            case=case,
            user_message=user_message,
            kb_lookup=kb_lookup,
            kb_rendered=kb_rendered,
            prompt_report=prompt_report,
            reasoning_intent=ReasoningIntent.INFERENCE,
            min_output_tokens=TOOLLESS_INFERENCE_OUTPUT_FLOOR,
        )
    elif investigation_tools:
        da_tools = generator.build_da_tool_schemas(allowed=allowed)
        if tool_context is None:
            tool_context = await generator.build_tool_context(
                case, user_id=user_id, redaction_ctx=redaction_ctx, given_tools=given
            )
        response_obj = await generator.generate_structured_output(
            prompt,
            schema_model,
            investigation_tools=da_tools,
            tool_context=tool_context,
            force_tool_use=force_tools,
            redaction_ctx=redaction_ctx,
            case=case,
            user_message=user_message,
            kb_lookup=kb_lookup,
            kb_rendered=kb_rendered,
            prompt_report=prompt_report,
            # A call without tools rebuilds for no tools: no tool names, full
            # evidence, and what the tools returned. It is the non-tool
            # fallback (#3253), and the answer after a gathering step (#3625).
            # Nothing to rebuild when nothing was given.
            fallback_prompt_builder=(
                (
                    lambda gathered, **answer: _build_prompt(
                        NO_TOOLS, gathered_results=gathered, **answer
                    )
                )
                if given
                else None
            ),
            base_prompt_builder=_build_tool_loop_base,
        )
    else:
        response_obj = await generator.generate_structured_output(
            prompt,
            schema_model,
            redaction_ctx=redaction_ctx,
            case=case,
            user_message=user_message,
            kb_lookup=kb_lookup,
            kb_rendered=kb_rendered,
            prompt_report=prompt_report,
        )

    citations = tool_context.kb_citations if tool_context is not None else None
    if citations is not None:
        runbooks.searches = citations.searches
        runbooks.pointers_read = len(citations.pointers_read)
    settle_reply_sources(response_obj, kb_rendered, citations, runbooks)

    # Debug: Log what type was actually returned
    logger.info(
        f"Turn {case.current_turn} response type: {type(response_obj).__name__}"
    )
    return response_obj
