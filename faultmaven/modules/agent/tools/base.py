"""Agent tool base class, context and registry.

``AgentTool`` is the base class of the tools the model can call, ``ToolContext``
the case and turn a tool runs for, and ``AgentToolRegistry`` the registry the
milestone engine looks a tool call up in and runs it through. The model is
given the tools in the registry that ``_create_investigation_tools``
(``container/providers/services.py``) builds; this module holds no registry
instance.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional

from faultmaven.exceptions import RawModelContentRefused, walk_cause_chain
from faultmaven.infrastructure.security.case_redaction import CaseRedactionContext
from faultmaven.models.interfaces import BaseTool, IAgentToolRegistry, ToolResult
from faultmaven.utils.exception_name import exception_class_name, exception_log_name

logger = logging.getLogger(__name__)

#: Said of each argument that goes through ``CaseRedactionContext.release``.
HIDDEN_ADDRESS_ARGUMENT = (
    "Pass an address shown as a placeholder (<IP_ADDRESS_…>) as it is shown: "
    "the tool looks for the address it stands for."
)


@dataclass
class Tool:
    """Tool definition for LLM function calling.

    The wire shape an ``AgentTool`` is converted into before it is handed to a
    provider. Lived in ``domain/events/execution_events.py`` until #982, as part
    of the deleted orchestrator's event vocabulary; it is here now because
    ``AgentTool.to_llm_tool`` is its only consumer.

    Attributes:
        name: Unique name of the tool
        description: Human-readable description
        parameters: JSON Schema for tool parameters
    """

    name: str
    description: str
    parameters: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for LLM API."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class KbCitations:
    """The runbook sections ``kb_qa`` found on one turn, and which the reply saw.

    Every section found gets one id for the turn (``number``), the same one
    when a later search finds it again. The tool says which of them a call
    returned whole (``show``); the tool loop ``attribute``s those to the call,
    drops any its cut removed (``keep_shown``), notes which calls' results each
    request carries (``sent``), and ``confirm``s when the reply the turn
    returns came from that request. ``in_reply`` is then what the reply could
    draw on: a section listed by title only, cut away, or in an exchange the
    loop elided was not in front of it, and a reply from any fallback confirms
    nothing. A reply cites the ids it declares among them
    (``core/investigation/kb_tool_citations.py``).
    """

    searches: int = 0
    in_reply: frozenset[str] = frozenset()
    #: The ids the prompt lists as used by earlier replies.
    pointers: frozenset[str] = frozenset()
    pointers_read: set[str] = field(default_factory=set)
    _sections: dict[str, dict[str, Any]] = field(default_factory=dict)
    _ids: dict[tuple[str, str], str] = field(default_factory=dict)
    _unattributed: set[str] = field(default_factory=set)
    _by_call: dict[str, set[str]] = field(default_factory=dict)
    _sent: frozenset[str] = frozenset()

    def number(self, chunks: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
        """``chunks`` with their ids, in the same order."""
        found = []
        for chunk in chunks:
            metadata = chunk.get("metadata") or {}
            key = (
                str(metadata.get("parent_document_id") or ""),
                str(chunk.get("content") or ""),
            )
            section_id = self._ids.setdefault(key, f"kb{len(self._ids) + 1}")
            self._sections[section_id] = chunk
            found.append((section_id, chunk))
        return found

    def section(self, section_id: str) -> Optional[dict[str, Any]]:
        """A section this turn's searches found, or ``None``."""
        return self._sections.get(section_id)

    def found(self) -> list[dict[str, Any]]:
        """Every section this turn's searches found, shown or not."""
        return list(self._sections.values())

    def best_shown(self) -> Optional[tuple[str, dict[str, Any]]]:
        """The first section, best match first, a call has shown and no loop
        has claimed: the engine's own search reads its result here."""
        return next(
            (item for item in self._sections.items() if item[0] in self._unattributed),
            None,
        )

    def show(self, section_ids: list[str]) -> None:
        self._unattributed.update(section_ids)

    def start_loop(self) -> None:
        """A loop starts: nothing an earlier attempt showed can be confirmed."""
        self._unattributed.clear()
        self._by_call.clear()
        self._sent = frozenset()

    def attribute(self, call_id: str) -> None:
        if self._unattributed:
            self._by_call.setdefault(call_id, set()).update(self._unattributed)
            self._unattributed.clear()

    def keep_shown(self, call_id: str, text: str) -> None:
        """Keep the call's sections that ``text``, its result as sent, holds."""
        if call_id in self._by_call:
            self._by_call[call_id] = {
                section_id
                for section_id in self._by_call[call_id]
                if f"\n[{section_id}] " in text
            }

    def sent(self, call_ids: frozenset[str]) -> None:
        self._sent = call_ids

    def confirm(self) -> None:
        shown = [ids for call_id, ids in self._by_call.items() if call_id in self._sent]
        self.in_reply = self.in_reply.union(*shown)
        self.start_loop()


@dataclass
class ToolContext:
    """Context passed to tool execution.

    Contains all the information a tool needs to perform its operation
    within the scope of one case's turn.

    Attributes:
        session_id: The engine passes the case id here
        case_id: Case ID the turn belongs to
        enterprise_id: Enterprise the request is isolated to (ADR-017 D1)
        user_id: User ID making the request
        case_repository: Case repository for loading case + embedded evidence
            (Optional[Any] to avoid an import-linter violation against the
            case module's infrastructure layer; the orchestrator passes its
            ICaseRepository in directly).
        execution_id: Current agent execution ID
        metadata: Additional context metadata
        in_memory_case: **The live case aggregate this turn is holding** —
            the very object ``process_turn`` saves when the turn ends, not a
            snapshot. Most tools only READ it (avoiding a re-fetch, and
            avoiding races where evidence persisted earlier this turn is not
            yet visible to a fresh repository read), but a write applied to
            it IS durable: it is committed by the turn's own aggregate save.
            ``reclassify_evidence`` relies on exactly that (#1465), where
            writing a separately-loaded copy was silently overwritten by that
            save. So: do not cache it across turns, and do not copy it and
            expect a write to the copy to survive.
        redaction_ctx: The turn's case redaction context (#1956). A tool
            that sends case content to a model itself sends it through this
            context, so the values enter the case registry and the
            placeholders in its answer can be reversed in the reply the user
            reads. A tool that searches this deployment's own stores finds the
            address a placeholder in its argument stands for through
            ``release``; any other tool gets the placeholder. Required, by
            keyword, with no default (#1998): a context built without it could
            not mint what its tools send.
        given_tools: The tool names this turn gives the model (#1939): the
            same set every prompt of the turn names tools from. A tool that
            points the model at another tool in its RESULT (``case_evidence_search``
            on an empty search points at ``search_file``) names it only when it
            is in this set. Empty (a tool-less turn, or a context built without
            a turn) means name none.
        kb_citations: What ``kb_qa`` found on this turn, for the turn's
            ``sources`` (``KbCitations``). One object per turn, shared by
            every copy of the context.

    No KB context metadata (#1880). The reranker's metadata signal reads a
    runbook's ``service``, which is the technology; the case records no
    technology, and the field this used to carry was the user's own service,
    which never matched one. The source the retrieval design names — the
    copilot's page context — is not built, and when it is it wires this path
    then.
    """

    session_id: str
    case_id: str
    enterprise_id: str
    user_id: str
    # The KB read filter for this case (``case_retrieval_scope``, #1919): the
    # case driver's knowledge, keyed on the case rather than on this turn's
    # user (on a turn they coincide: only the driver submits one, ADR-020). Built by the orchestrator;
    # ``None`` means no scope was resolved, and kb_qa then refuses to search.
    kb_scope_filter: Optional[Dict[str, Any]] = None
    case_repository: Optional[Any] = None
    execution_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    in_memory_case: Optional[Any] = None
    given_tools: frozenset[str] = frozenset()
    kb_citations: KbCitations = field(default_factory=KbCitations)
    redaction_ctx: CaseRedactionContext = field(kw_only=True)

    def with_execution_id(self, execution_id: str) -> "ToolContext":
        """Create a new context with the execution ID set; every other field,
        the turn's shared ``kb_citations`` included, is the same object."""
        return replace(self, execution_id=execution_id)


class AgentTool(BaseTool, ABC):
    """Base class for agent tools.

    Extends BaseTool with additional methods and properties specific
    to agent tool execution, including context-aware execution and
    LLM-friendly schema generation.

    Subclasses must implement:
    - name: Tool name for LLM function calling
    - description: Human-readable description
    - parameters_schema: JSON Schema for parameters
    - execute(): Async execution method
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique name of the tool for LLM function calling."""
        pass

    @property
    @abstractmethod
    def description(self) -> str:
        """Human-readable description for the LLM."""
        pass

    @property
    @abstractmethod
    def parameters_schema(self) -> Dict[str, Any]:
        """JSON Schema for tool parameters."""
        pass

    async def execute(self, params: Dict[str, Any]) -> ToolResult:
        """Default ``execute`` implementation required by ``BaseTool``.

        ``AgentTool`` subclasses run via ``execute_with_context``; calling
        the no-context form returns a clear error instead of silently
        executing without the tool context.
        """
        return ToolResult(
            success=False,
            data=None,
            error="Tool requires context. Use execute_with_context instead.",
        )

    @abstractmethod
    async def execute_with_context(
        self,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        """Execute the tool with context.

        Args:
            params: Tool parameters from LLM
            context: Execution context with services and metadata

        Returns:
            ToolResult with success status and data/error
        """
        pass

    def get_schema(self) -> Dict[str, Any]:
        """Get the tool's schema for LLM function calling."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    def to_tool(self) -> Tool:
        """Convert to domain Tool object for LLM API."""
        return Tool(
            name=self.name,
            description=self.description,
            parameters=self.parameters_schema,
        )

    def validate_params(self, params: Dict[str, Any]) -> Optional[str]:
        """Validate parameters against schema.

        Returns error message if invalid, None if valid.
        """
        schema = self.parameters_schema
        required = schema.get("required", [])

        for param in required:
            if param not in params:
                return f"Missing required parameter: {param}"

        properties = schema.get("properties", {})
        for param_name, param_value in params.items():
            if param_name not in properties:
                continue  # Allow extra params

            expected_type = properties[param_name].get("type")
            if expected_type:
                if not self._check_type(param_value, expected_type):
                    return (
                        f"Parameter '{param_name}' has wrong type. "
                        f"Expected {expected_type}."
                    )

        return None

    def _check_type(self, value: Any, expected_type: str) -> bool:
        """Check if value matches expected JSON Schema type."""
        type_mapping = {
            "string": str,
            "integer": int,
            "number": (int, float),
            "boolean": bool,
            "array": list,
            "object": dict,
        }
        expected = type_mapping.get(expected_type)
        if expected is None:
            return True  # Unknown type, accept
        return isinstance(value, expected)


#: Timeouts that subclass no builtin ``TimeoutError``: the S3 storage
#: backend's (botocore is an optional install, so they are named, not imported).
_LIBRARY_TIMEOUTS = frozenset(
    {"botocore.exceptions.ReadTimeoutError", "botocore.exceptions.ConnectTimeoutError"}
)


def _timed_out(exc: BaseException) -> bool:
    """Is ``exc``, or an exception it was raised ``from``, a timeout?

    By class, never by message. The chain matters because a storage timeout
    reaches a tool wrapped: ``FileStorageService.retrieve_file`` raises
    ``ServiceError`` from the backend's error. ``TimeoutError`` covers
    ``asyncio.TimeoutError``, ``socket.timeout`` and
    ``concurrent.futures.TimeoutError`` (aliases of it since Python 3.11), and
    ``DatabaseTimeout`` and ``ExternalCallTimeout``.
    """
    return any(
        isinstance(link, TimeoutError)
        or f"{type(link).__module__}.{type(link).__qualname__}" in _LIBRARY_TIMEOUTS
        for link in walk_cause_chain(exc)
    )


def tool_failure(reason: str, exc: BaseException, *, guidance: str = "") -> ToolResult:
    """A failed result naming ``exc``'s class, never its text (#2332).

    A tool's result goes into the model's context, and the model can repeat it
    into the stored answer every reader of the case is served. An exception's
    text can carry a connection URI, SQL with its values, or an internal host or
    storage key, so the model is told the failure, the exception's class and
    what it may conclude (``guidance``). The caller logs the text. Whether the
    failure was a timeout is recorded as ``timed_out``, for code that reacts to
    one.
    """
    error = f"{reason} ({exception_class_name(exc)})."
    if guidance:
        error = f"{error} {guidance}"
    return ToolResult(success=False, data=None, error=error, timed_out=_timed_out(exc))


class AgentToolRegistry(IAgentToolRegistry):
    """Registry for agent tools: lookup by name, schema generation and
    execution.

    ``_create_investigation_tools`` builds the instance the milestone engine
    gives the model and runs its tool calls through.
    """

    def __init__(self) -> None:
        """Initialize the agent tool registry."""
        self._tools: Dict[str, AgentTool] = {}

    def register(self, tool: AgentTool) -> None:
        """Register an agent tool.

        Args:
            tool: Tool instance to register

        Raises:
            ValueError: If tool with same name already registered
        """
        if tool.name in self._tools:
            raise ValueError(f"Tool '{tool.name}' is already registered")
        self._tools[tool.name] = tool
        logger.debug(f"Registered agent tool: {tool.name}")

    def get(self, name: str) -> Optional[AgentTool]:
        """Get a tool by name.

        Args:
            name: Tool name

        Returns:
            Tool instance or None if not found
        """
        return self._tools.get(name)

    def list_tools(self) -> List[str]:
        """List all registered tool names."""
        return list(self._tools.keys())

    def get_all_tools(self) -> List[AgentTool]:
        """Get all registered tools."""
        return list(self._tools.values())

    def get_all_schemas(self) -> List[Dict[str, Any]]:
        """Get schemas for all registered tools."""
        return [tool.get_schema() for tool in self._tools.values()]

    def get_all_domain_tools(self) -> List[Tool]:
        """Get domain Tool objects for all registered tools."""
        return [tool.to_tool() for tool in self._tools.values()]

    async def execute_tool(
        self,
        tool_name: str,
        params: Dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        """Execute a tool by name.

        Args:
            tool_name: Name of the tool to execute
            params: Parameters to pass to the tool
            context: Execution context

        Returns:
            ToolResult from tool execution
        """
        tool = self.get(tool_name)
        if not tool:
            return ToolResult(
                success=False,
                data=None,
                error=f"Tool '{tool_name}' not found",
            )

        # Validate parameters
        validation_error = tool.validate_params(params)
        if validation_error:
            return ToolResult(
                success=False,
                data=None,
                error=validation_error,
            )

        try:
            return await tool.execute_with_context(params, context)
        except RawModelContentRefused:
            # A refusal is a programming error, never a fallback (#1998).
            raise
        except Exception as e:
            logger.exception(
                f"Tool '{tool_name}' execution failed: {exception_log_name(e)}"
            )
            return tool_failure("Tool execution failed", e)

    def clear(self) -> None:
        """Clear all registered tools (useful for testing)."""
        self._tools.clear()
