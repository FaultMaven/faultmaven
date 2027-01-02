"""Wire-shape builders for the tool-augmented generation loop: the schema tool definition and the DA system instruction.

The assistant message that echoes a tool call back is ``model_output`` (``faultmaven.infrastructure.security.model_content``, #1998): it mints what it echoes, so the model boundary accepts it.
"""

import inspect
import logging
from typing import Any

from faultmaven.core.investigation.prompts.templates.tool_text import tools_line
from faultmaven.core.investigation.schemas import InquiryResponse
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


def _build_schema_tool(schema_model: Any, provider: Any) -> list[dict]:
    """The structured-output tool, strict-enforced where that is available.

    Returns the plain (unenforced) tool when the provider does not report
    STRICT, or when the schema has no strict representation — the four
    ``InvestigationResponse_*`` schemas carry ``Dict[str, Any]`` fields that
    OpenAI's subset cannot express, and forcing them would guarantee empty
    milestone justifications rather than merely unenforced ones. Capability
    detection failing is treated as "not strict": the unenforced tool is the
    behaviour this path has always had, so it cannot regress a turn.
    """
    from faultmaven.infrastructure.llm.structured_output_capability import (
        StructuredOutputCapability,
    )
    from faultmaven.utils.schema_converter import (
        pydantic_to_openai_tools,
        pydantic_to_strict_openai_tools,
    )

    try:
        capability = provider.get_structured_output_capability()
    except Exception as exc:
        logger.debug(
            "Structured-output capability unavailable (%s); schema tool "
            "stays unenforced",
            exception_log_name(exc),
        )
        return pydantic_to_openai_tools(schema_model)

    # The provider API is synchronous. A coroutine here means the provider
    # is a stand-in that answers everything asynchronously, which is not an
    # answer — close it so it does not surface as an un-awaited-coroutine
    # warning, and treat the capability as unknown.
    if inspect.iscoroutine(capability):
        capability.close()
        return pydantic_to_openai_tools(schema_model)

    if capability != StructuredOutputCapability.STRICT:
        return pydantic_to_openai_tools(schema_model)

    return pydantic_to_strict_openai_tools(schema_model)


#: The gathering step's own tool (#3625): it carries no answer, because the
#: answer is written by the call after it.
FINISH_GATHERING_TOOL = "finish_gathering"


def _build_finish_gathering_tool() -> list[dict]:
    """The argument-less tool that ends a gathering step (#3625)."""
    return [
        {
            "type": "function",
            "function": {
                "name": FINISH_GATHERING_TOOL,
                "description": (
                    "Call this, with no arguments, once you have gathered what "
                    "you need. Your answer is written in the next step."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }
    ]


def _gathering_nudge(tool_names: list[str]) -> str:
    """The user turn after a forced gathering call came back as text."""
    offered = ", ".join(f"`{name}`" for name in tool_names)
    return (
        "Do not reply with plain text — only a tool call is acceptable. Call "
        f"one of the offered tools ({offered}) to gather what you need, or "
        f"`{FINISH_GATHERING_TOOL}` once you have it."
    )


def _schema_tool_nudge(schema_tool_name: str, echoed: bool = True) -> str:
    """The user turn after a reply without a tool call; *echoed*: that reply
    is echoed just above it (a blank one is not, #1755)."""
    use_echo = "Use the text above as the `agent_response` field and fill in the "
    return (
        f"You must now produce your structured response by calling the "
        f"`{schema_tool_name}` tool. "
        + (use_echo + "remaining required fields. " if echoed else "")
        + "Do not reply with plain text — only a tool call is acceptable."
    )


def _tool_call_nudge(
    tool_names: list[str], schema_tool_name: str, echoed: bool = True
) -> str:
    """The nudge that keeps every tool offered (#1755)."""
    offered = ", ".join(f"`{name}`" for name in tool_names)
    return (
        f"Do not reply with plain text — only a tool call is acceptable. "
        f"Call one of the offered tools ({offered}) to gather what you need, "
        f"or, once you have it, call the `{schema_tool_name}` tool with your "
        "structured response"
        + (", using the text above as its `agent_response` field." if echoed else ".")
    )


#: What a terminal Q&A turn's system message says about each tool it may be
#: offered (#1964): one line per tool of ``TERMINAL_QA_TOOLS``
#: (``terminal_turns.py``, where the set and its reasons live), and only the
#: offered ones render.
_TERMINAL_TOOL_LINES = {
    "search_file": (
        "- search_file: keyword search of one of this case's uploaded files, "
        "for the exact lines it holds. It needs an evidence_id or a file_id; a "
        "call with an id that is not on this case returns the list of every "
        "file it can read, with its id."
    ),
    "case_evidence_search": (
        "- case_evidence_search: ask a question of this case's indexed "
        "evidence files and get an answer cited from them."
    ),
    "kb_qa": (
        "- kb_qa: look up runbooks and documented solutions in the knowledge "
        "base that explain what this case found."
    ),
    "find_entity": (
        "- find_entity: where one value (an IP, host, user, port, path) "
        "appears in this case's evidence, and how often."
    ),
    "list_top_entities": (
        "- list_top_entities: the values of one type (IPs, users, hosts) this "
        "case's evidence mentions most."
    ),
}


def _build_terminal_da_instruction(given: frozenset[str], schema_tool_name: str) -> str:
    """The tool-loop system message of a terminal Q&A turn (#1964).

    A resolved or closed case's record is final: the turn answers questions
    about it with read-only lookups and starts nothing new, as the terminal
    template's CANNOT list says. So this names the offered tools and what each
    reads, and none of the investigating message's routing, evidence-search
    mandates or evidence-row rules. Raises ``ValueError`` for an offered tool
    it has no line for: a terminal turn is offered only ``TERMINAL_QA_TOOLS``.
    """
    unknown = given - _TERMINAL_TOOL_LINES.keys()
    if unknown:
        raise ValueError(
            "a terminal Q&A turn is offered only read-only lookups; no terminal "
            "guidance for: " + ", ".join(sorted(unknown))
        )
    if not given:
        raise ValueError("a terminal Q&A turn with no tools sends no tool message")
    reads = []
    if given - {"kb_qa"}:
        reads.append("what this case recorded")
    if "kb_qa" in given:
        reads.append("the knowledge base")
    return (
        "This case is resolved or closed, and its record is final. You are "
        "answering the user's question about it: accept no new evidence, start "
        "no new analysis, and propose no change to the case.\n\n"
        + tools_line(given)
        + "\nRead-only lookups of "
        + " and ".join(reads)
        + ":\n"
        + "\n".join(_TERMINAL_TOOL_LINES[name] for name in sorted(given))
        + "\n\nUse one when the answer needs a detail the prompt does not "
        "hold. Ground what you say about this incident in what this case "
        "recorded; general technical knowledge may explain a concept but adds "
        "no fact about the incident. Then call "
        f"{schema_tool_name} with your answer."
    )


def _build_da_system_instruction(
    tool_names: list[str],
    schema_tool_name: str,
    *,
    terminal: bool = False,
    gathering: bool = False,
) -> str:
    """Build the system instruction that tells the LLM how to use DA tools.

    Adapts to whichever investigation tools are actually registered.
    Without this, the LLM sees tool definitions but has no guidance on
    when or why to call them, leading to non-deterministic tool usage.

    ``tool_names`` is the turn's given set (#1939): every tool this text
    names is in it, and what it says about the set is derived from the names
    present, never counted from the guidance lines.

    ``terminal``: the turn is a terminal case's Q&A, and the message is the
    read-only one (``_build_terminal_da_instruction``, #1964).

    ``gathering``: the call only gathers, and ``schema_tool_name`` is
    ``FINISH_GATHERING_TOOL`` (#3625): the message leaves out how to write the
    answer, which a later call does.
    """
    given = frozenset(tool_names)
    if terminal:
        return _build_terminal_da_instruction(given, schema_tool_name)
    has_search = "search_file" in tool_names
    has_da = "deep_analysis" in tool_names
    has_web = "web_search" in tool_names
    has_kb = "kb_qa" in tool_names
    to_answer = "" if gathering else " to produce your structured response"

    # Build tool guidance based on what's actually available
    search_mode_guidance = (
        "search_file modes:\n"
        "- keyword (DEFAULT): Splits query into tokens and finds lines "
        "containing all of them. Use for IPs, hostnames, error codes, "
        "service names, usernames. Just pass the raw value as query — "
        'e.g., query="173.234.31.186" or query="timeout connection".\n'
        "- regex: Only when keyword mode cannot express the pattern "
        "(e.g., timestamp ranges, capture groups). Regex is error-prone "
        "— prefer keyword mode unless you specifically need pattern matching."
    )

    # Core evidence tools
    tool_lines = []
    if has_search:
        tool_lines.append(
            "- search_file: keyword/regex search against raw evidence files. "
            "Use for exact matches — IPs, timestamps, error codes, service names."
        )
    if has_da:
        tool_lines.append(
            "- deep_analysis: LLM-interpreted analysis of specific evidence sections. "
            "Use for analytical questions keyword search cannot answer. "
            "Limited to 1 call per turn."
        )
    if has_kb:
        tool_lines.append(
            "- kb_qa: Search the knowledge base for runbooks, best practices, "
            "and documented solutions. Returns results from all accessible "
            "sources (global, personal, team) automatically."
        )
    if has_web:
        tool_lines.append(
            "- web_search: Search trusted technical websites (Stack Overflow, "
            "official docs) for error messages and solutions."
        )

    if tool_lines:
        # Build priority guidance
        priority_parts = []
        if has_search or has_da:
            evidence_tools = ", ".join(
                t for t in ["search_file", "deep_analysis"] if t in tool_names
            )
            priority_parts.append(
                f"1. Start with case evidence ({evidence_tools}) — "
                "ground your analysis in THIS case's data first."
            )
        if has_kb:
            priority_parts.append(
                "2. Search the knowledge base (kb_qa) when a runbook could change "
                "your next step, and again when the leading cause changes."
            )
        if has_web:
            priority_parts.append(
                "3. Use web_search as a last resort when evidence and KB "
                "have no answers — e.g., unfamiliar error messages or "
                "technology-specific issues."
            )

        tool_guidance = (
            tools_line(given)
            + "\n"
            + "\n".join(tool_lines)
            + "\n\nTool priority:\n"
            + "\n".join(priority_parts)
        )
        if has_search:
            tool_guidance += f"\n\n{search_mode_guidance}"
    else:
        tool_guidance = tools_line(given)

    # Knowledge-routing text names kb_qa / web_search only when the model is
    # given them (#1934): an instruction to call an absent tool is a name the
    # model cannot satisfy.
    knowledge_tools = [
        t for t, on in (("kb_qa", has_kb), ("web_search", has_web)) if on
    ]
    if has_kb:
        type_b_route = (
            "→ You MUST search kb_qa first for documented solutions, runbooks, "
            "or best practices. If kb_qa returns relevant results, ground your "
            "answer in them. If no relevant results, answer "
            "from your own knowledge (do not mention the failed search). "
        )
        if has_web:
            type_b_route += "Optionally use web_search for supplementary detail. "
    elif has_web:
        type_b_route = (
            "→ Use web_search for documented solutions or best practices; "
            "if it returns nothing relevant, answer from your own knowledge "
            "(do not mention the failed search). "
        )
    else:
        type_b_route = "→ Answer from your own knowledge. "
    type_c_baseline = (
        ", ".join(["your knowledge", *knowledge_tools[:-1]])
        + f", or {knowledge_tools[-1]}"
        if len(knowledge_tools) > 1
        else " or ".join(["your knowledge", *knowledge_tools])
    )
    knowledge_sources = "".join(f"{t}, " for t in knowledge_tools) + (
        "or your own training data" if knowledge_tools else "your own training data"
    )
    knowledge_results = "".join(f"{t} results, " for t in knowledge_tools) + (
        "or your own knowledge" if knowledge_tools else "your own knowledge"
    )

    evidence_readers = [t for t in ["search_file", "deep_analysis"] if t in tool_names]
    opener = (
        "You have investigation tools available to search and analyze "
        "the raw evidence files attached to this case.\n\n"
        if evidence_readers
        else ""
    )
    type_a_route = (
        f"→ You MUST search the evidence ({', '.join(evidence_readers)}) before "
        "responding. The structural indexes are summaries — they lack the "
        "specific values needed for grounded analysis. After searching, call "
        f"{schema_tool_name}{to_answer}.\n\n"
        if evidence_readers
        else "→ You MUST read the evidence in <evidence_collected> before "
        f"responding, then call {schema_tool_name}{to_answer}.\n\n"
    )
    search_rules = (
        "IMPORTANT — Search for the specific entity, not the event type:\n"
        "When the user asks about a specific IP, hostname, username, error "
        "code, or timestamp, search for THAT value directly — e.g., "
        'query="173.234.31.186", not query="Failed password". Searching '
        "for event types returns results for ALL entities and buries the "
        "relevant lines.\n\n"
        "IMPORTANT — PII tokens vs raw data:\n"
        "The <evidence_collected> summaries use PII placeholders "
        "(e.g., <IP_ADDRESS_1>). The raw files contain ORIGINAL values. "
        "When calling search_file, use ORIGINAL values from the user's "
        "message, NOT PII tokens.\n\n"
        "FILE-BACKED EVIDENCE — search_file searches stored files. For an "
        'item marked file_backed="true" in <evidence_collected>, pass its id: '
        "the id of an <evidence> block, or the file_id of an <uploaded_file> "
        "block. Take its label from the same item. An <evidence> or "
        "<uploaded_file> item WITHOUT this attribute has no file to search.\n\n"
        if has_search
        else ""
    )

    if gathering:
        opener = (
            "THIS STEP ONLY GATHERS. Use the tools to find what the answer "
            f"needs, then call {schema_tool_name}. Write no answer here: the "
            "next step writes it, from this prompt and what your tools return.\n\n"
            + opener
        )

    routing = (
        opener + f"{tool_guidance}\n\n"
        "QUESTION ROUTING — Decide which type of question the user is asking:\n\n"
        "TYPE A — CASE QUESTION (about THIS case's evidence):\n"
        "Questions about specific data in the submitted files — IPs, errors, "
        "timestamps, patterns, configurations, or anything that requires "
        "examining the evidence. Examples: 'What IPs failed auth?', "
        "'What happened at 14:00?', 'Is there a pattern in the errors?'\n"
        + type_a_route
        + "TYPE B — KNOWLEDGE QUESTION (general technical knowledge):\n"
        "Questions about technologies, concepts, best practices, or setup "
        "procedures that are NOT answerable from case evidence. Examples: "
        "'What is Opik?', 'How to set up Redis clustering?', "
        "'Common causes of OOM kills?'\n"
        f"{type_b_route}Connect your "
        f"answer to the case context when relevant, then call {schema_tool_name}.\n\n"
        "TYPE C — HYBRID (needs both evidence AND knowledge):\n"
        "Questions that bridge case data and external knowledge. Examples: "
        "'Is our Redis config following best practices?', "
        "'Are these SSH settings secure?'\n"
        "→ Search evidence first to understand the current state, then use "
        f"{type_c_baseline} for the reference baseline.\n\n"
        "TYPE D — ABOUT FAULTMAVEN (the assistant itself):\n"
        "Questions about YOU — which model or provider generates these "
        "responses, how you retrieve runbooks, who built you, what you can "
        "do. Examples: 'What LLM are you running on?', 'How do you work "
        "under the hood?'\n"
        "→ For that part, do NOT search the evidence or the knowledge base: "
        "FaultMaven is not the system under investigation and nothing about "
        "it is in the case. Answer it briefly from the self-reference "
        "guidance in your instructions and never request FaultMaven's own "
        "configuration as evidence. If the same message ALSO delivers or "
        "asks about case data, that part is Type A/B/C — search it first, "
        "then answer the FaultMaven part alongside — before calling "
        f"{schema_tool_name}.\n\n"
        "DEFAULT: When uncertain between Types A–C, treat it as Type A "
        "(case question) — evidence search is always safe. Only skip "
        "evidence search when the question clearly cannot be answered from "
        "log files, configs, or other submitted data.\n\n" + search_rules
    )
    if gathering:
        return routing.rstrip()
    # INQUIRY's schema has no evidence_to_add.
    records_rows = schema_tool_name != InquiryResponse.__name__
    return (
        routing
        + "EVIDENCE vs KNOWLEDGE — These are fundamentally different data types:\n"
        "- EVIDENCE is case-specific data submitted by the user: log files, "
        "metrics, configs, pasted text, screenshots. What the user writes in "
        "their message is their account, never evidence, and an evidence row "
        "names the uploaded file its extract came from."
        + (" Only user-submitted data goes in evidence_to_add." if records_rows else "")
        + "\n"
        f"- KNOWLEDGE is pre-built reference material from {knowledge_sources}. "
        "Knowledge informs your analysis but is "
        "NEVER recorded as evidence."
        + (
            f" Do NOT create evidence_to_add entries from {knowledge_results}."
            if records_rows
            else ""
        )
        + "\n\n"
        "RESPONSE FORMAT — Ground your response in evidence:\n"
        "- Every item in <evidence_collected> carries a label attribute. "
        "That label is its name — use it verbatim and use nothing else. "
        "Not every item is a file the user named: text they pasted is "
        'labelled like "pasted text (turn 3)", and that IS its name. '
        "Never invent a filename for one, and never reach for a "
        "file-looking name from inside a file's contents.\n"
        "- For case questions, cite the label and line numbers from "
        "search results (e.g., 'In data_6-1.log, line 42: ...' or "
        "'In pasted text (turn 3), line 42: ...') and explain the "
        "significance using causal language.\n"
        "- For knowledge questions, state the relevant facts and relate "
        "them to the user's investigation context when possible.\n"
        "- Reference evidence by its label or by description, never by "
        "ev_ IDs."
    )
