"""The dependencies of MilestoneEngine, held once and shared with its collaborators.

MilestoneEngine and every collaborator it builds read a dependency through the one
``EngineDeps`` instance the engine owns, so each dependency has exactly one
binding: replacing ``engine.deps.X`` reaches every reader. Every field
defaults to None so a test can build a holder with only what it exercises;
``MilestoneEngine.__init__`` always passes every field.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional, Tuple

if TYPE_CHECKING:
    from faultmaven.models.interfaces import IAgentToolRegistry, ILLMProvider
    from faultmaven.modules.knowledge.contracts import IKnowledgeService


@dataclass
class EngineDeps:
    """Every dependency MilestoneEngine and its collaborators read."""

    llm_provider: ILLMProvider | None = None
    repository: Any = None
    knowledge_service: IKnowledgeService | None = None
    investigation_tools: IAgentToolRegistry | None = None
    #: Resolves the dedicated DA provider and model from the installed settings
    #: and the live registry, ``(None, None)`` when the tool loop sends through
    #: the router. Called once per turn (:data:`turn_routing`), so a reload
    #: is seen by the next turn and never holds a provider across it (#3436).
    da_target: Optional[Callable[[], Tuple[Any, Optional[str]]]] = None
    sanitizer: Any | None = None
    redis_client: Any | None = None
    report_service: Any | None = None
    team_service: Any | None = None
    share_repository: Any | None = None
    runbook_kb: Any | None = None
    conversion_service: Any | None = None
    hypothesis_manager: Any = None
    state_validator: Any = None
    progress_monitor: Any = None
    llm_error_handler: Any = None


#: The turn's routing, bound when ``process_turn`` starts: its DA target
#: (``"da"``) and, once asked, its tool-calling verdict (``"supports"``). The
#: prompt's tools, the pre-check and the loop's sends then agree though a reload
#: lands mid-turn.
turn_routing: ContextVar[Optional[dict]] = ContextVar("turn_routing", default=None)


def da_target(deps: EngineDeps) -> Tuple[Any, Optional[str]]:
    """The turn's ``(da_provider, da_model)``; resolved now outside a turn."""
    bound = turn_routing.get()
    return bound["da"] if bound is not None else resolve_da_target(deps)


def resolve_da_target(deps: EngineDeps) -> Tuple[Any, Optional[str]]:
    return deps.da_target() if deps.da_target is not None else (None, None)
