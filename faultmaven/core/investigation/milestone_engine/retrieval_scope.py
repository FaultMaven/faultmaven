"""A case's knowledge-base retrieval scope: the case driver's knowledge (#1919).

Retrieval applies the knowledge of the person driving the investigation:
global ∪ the driver's personal KB ∪ the runbooks shared to the driver's teams
(owner ruling on #1919, 2026-10-10). The model's answer written from that
knowledge is the driver applying it, and is accepted disclosure to everyone who
reads the case. Stored COPIES of runbook text (a turn's ``sources``) are a
different matter: they are access-checked per viewer when they are read back
(``gate_kb_sources`` in ``modules/knowledge/contracts.py``).

The driver is the case's EFFECTIVE driver (ADR-020 D1):
``COALESCE(driver_id, user_id)`` — the creator unless the case was handed to
someone. It is keyed HERE, in this one function: ``kb_qa``, the lookup for a
user's question about the knowledge base (``kb_question_lookup``) and the
runbook dedup all take their scope from it.
"""

import logging
from typing import Any, Dict, List, Optional

from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


def retrieval_principal(case: Any) -> Optional[str]:
    """The account whose knowledge a case retrieves with: its effective driver
    (ADR-020 D1/D9)."""
    return getattr(case, "effective_driver_id", None) or getattr(case, "user_id", None)


async def investigation_scope(
    case: Any,
    *,
    team_service: Optional[Any],
    share_repository: Optional[Any],
    knowledge_service: Optional[Any],
    raise_on_failure: bool = False,
) -> Optional[Dict[str, Any]]:
    """What the case's INVESTIGATION may search: :func:`case_retrieval_scope`,
    less what the case's switches leave out (``Case.runbook_use``).

    ``None``, no scope at all, when it may search none, when the case has no
    usable enterprise (#1775), and when the built-in runbooks it leaves out
    could not be listed: each reader then refuses, and never searches more than
    the case allows. ``raise_on_failure`` raises that last one, and a failed
    team lookup, instead: a user's own question about the knowledge base must
    not hear "not found" from a search that did not run whole. The check for a
    similar runbook has its own scope (:func:`similar_runbook_scope`).
    """
    from faultmaven.config.tenant_context import usable_tenant_id
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        without_builtin_runbooks,
    )

    if case.runbook_use == "none":
        return None
    if not usable_tenant_id(getattr(case, "enterprise_id", "")):
        return None
    scope = await case_retrieval_scope(
        case,
        team_service=team_service,
        share_repository=share_repository,
        raise_on_failure=raise_on_failure,
    )
    if case.runbook_use != "own":
        return scope
    try:
        return await without_builtin_runbooks(scope, knowledge_service)
    except Exception as exc:  # noqa: BLE001
        if raise_on_failure:
            raise
        logger.warning(
            "Built-in runbooks could not be listed, so the case searches none: %s",
            exception_log_name(exc),
        )
        return None


async def similar_runbook_scope(
    case: Any,
    *,
    team_service: Optional[Any],
    share_repository: Optional[Any],
    knowledge_service: Optional[Any],
) -> Dict[str, Any]:
    """Where a runbook similar to the one this case would make is looked for.

    The driver's knowledge, less the built-in runbooks unless the case includes
    them: one it does not include is not named. A case that uses no runbooks is
    still checked against personal and team ones, so none is saved twice. Raises
    when any part cannot be read: a narrowed search would back a "nothing
    similar" it did not establish.
    """
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        without_builtin_runbooks,
    )

    scope = await case_retrieval_scope(
        case,
        team_service=team_service,
        share_repository=share_repository,
        raise_on_failure=True,
    )
    if case.runbook_use == "all":
        return scope
    return await without_builtin_runbooks(scope, knowledge_service)


async def why_no_search(
    case: Any,
    *,
    team_service: Optional[Any],
    share_repository: Optional[Any],
    knowledge_service: Optional[Any],
) -> str:
    """Why the case's investigation has no runbook to search, or ``""``.

    ``off``: the case uses none. ``empty``: it leaves the built-in ones out and
    its driver can read no other, as on a new account. ``unread``: whether there
    is one could not be read, or the case has no usable enterprise. The turn then
    gets no ``kb_qa`` and the engine runs no search, so neither spends a step on
    a search that can find nothing.
    """
    if case.runbook_use != "own":
        return "off" if case.runbook_use == "none" else ""
    scope = await investigation_scope(
        case,
        team_service=team_service,
        share_repository=share_repository,
        knowledge_service=knowledge_service,
    )
    if scope is None:
        return "unread"
    try:
        return "" if await knowledge_service.holds_any(scope) else "empty"
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "The case's runbooks could not be read, so it searches none: %s",
            exception_log_name(exc),
        )
        return "unread"


async def case_retrieval_scope(
    case: Any,
    *,
    team_service: Optional[Any],
    share_repository: Optional[Any],
    raise_on_failure: bool = False,
) -> Dict[str, Any]:
    """The vector-store ``where`` filter for the case driver's knowledge.

    The driver is :func:`retrieval_principal`. ``team_service`` is ``None``
    only in standalone, where team collaboration is off
    (``create_team_service``): the scope is then global ∪ the driver's personal
    KB. A case with no driver (no assigned driver, and ``cases.user_id`` set
    NULL when the creator's account was deleted) reads global only.

    The team arm comes from ``list_all_user_team_ids``, which joins through
    ``teams`` and excludes retired ones, so a runbook shared only to a retired
    team is not in it.

    Every arm is conjuncted with the case's own enterprise (#1775). A case
    with no usable enterprise (``usable_tenant_id``) reads the platform tier
    alone, decided before any team or share lookup runs.

    A failed team lookup narrows the scope to global ∪ the driver's personal
    KB; it never widens it. ``raise_on_failure`` re-raises instead, and also
    refuses a team service with no share repository, which would narrow it the
    same way. The runbook dedup and the knowledge-base question lookup set it:
    a narrowed search would back a "checked, nothing similar" or "no runbook
    found" claim it did not establish, so each caller reports that it could not
    check instead.

    For a case with no usable enterprise, ``raise_on_failure`` is only the
    backstop: no caller reaches that refusal. Each checks ``usable_tenant_id``
    first — the engine's runbook dedup skips ("did not run"), the
    knowledge-base question lookup answers ``NOT_SEARCHABLE`` before it builds
    a scope, and ``kb_qa`` refuses through a ``None`` scope on its tool
    context.
    """
    from faultmaven.config.tenant_context import usable_tenant_id
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        build_kb_scope_filter,
        resolve_shared_kb_ids,
    )

    driver_id = retrieval_principal(case)
    enterprise_id = getattr(case, "enterprise_id", None)
    if usable_tenant_id(enterprise_id) is None:
        # Every arm needs the enterprise: the builder degrades to the platform
        # tier or refuses, and a team lookup would be thrown away.
        return build_kb_scope_filter(
            driver_id,
            [],
            enterprise_id=enterprise_id,
            refuse_unusable=raise_on_failure,
        )
    shared_kb_ids: List[str] = []
    if raise_on_failure and team_service is not None and share_repository is None:
        # Teams exist here but their shares cannot be read: the scope would be
        # narrowed exactly as a failed team lookup narrows it.
        raise RuntimeError(
            "case_retrieval_scope: a team service with no share repository "
            "cannot resolve the team arm of the scope"
        )
    if driver_id and team_service is not None and share_repository is not None:
        try:
            team_ids = await team_service.list_all_user_team_ids(driver_id)
            shared_kb_ids = await resolve_shared_kb_ids(
                share_repository, team_ids, enterprise_id
            )
        except Exception:  # noqa: BLE001
            if raise_on_failure:
                raise
            logger.warning(
                "driver_team_kb_resolution_failed: KB retrieval scope narrowed "
                "to global and the driver's personal KB, in the case's "
                "enterprise",
                extra={"case_id": getattr(case, "case_id", None)},
                exc_info=True,
            )
            shared_kb_ids = []
    return build_kb_scope_filter(
        driver_id,
        shared_kb_ids,
        enterprise_id=enterprise_id,
        refuse_unusable=raise_on_failure,
    )
