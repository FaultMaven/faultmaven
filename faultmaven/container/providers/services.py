"""Service layer providers.

This module contains factory functions for business logic services:
- Case management services
- Investigation services
- Session services
- Knowledge services
- Data services
- Organization/Enterprise repositories (tenancy substrate; management lives in cloud)
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional, Sequence

from faultmaven.container.errors import RequiredServiceConstructionError
from faultmaven.container.providers.refusal import unbuilt_where_must_not_degrade
from faultmaven.utils.exception_name import exception_log_name

if TYPE_CHECKING:
    from faultmaven.config.settings import FaultMavenSettings
    from faultmaven.container.base import BaseDIContainer
    from faultmaven.models.interfaces import (
        AdmitParents,
        IAgentToolRegistry,
        IKnowledgeVectorStore,
    )
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        OrganizationResolver,
    )

logger = logging.getLogger(__name__)


def llm_trace_eraser(settings: FaultMavenSettings) -> Any | None:
    """The LLM trace eraser every delete that purges traces is bound to: the
    case delete (#2102), and the draft and document deletes and ``fm-reset-kb``
    (#2575).

    ``None`` when settings name no backend (``OPIK_ENABLED`` off, or neither
    ``OPIK_USE_LOCAL`` nor ``OPIK_URL_OVERRIDE``): then nothing records a trace.
    A named backend is bound by the record ``opik_sdk.configure`` wrote: on its
    project when configured, otherwise as an eraser that raises (no SDK, a
    configuration that raised, a composition that never configured), so every
    delete fails instead of skipping its traces.
    """
    from faultmaven.infrastructure.observability import opik_sdk
    from faultmaven.infrastructure.observability.trace_erasure import (
        LLMTraceEraser,
        UnavailableTraceEraser,
    )

    obs = settings.observability
    if not (obs.opik_enabled and (obs.opik_use_local or obs.opik_url_override)):
        return None
    record = opik_sdk.backend()
    if record.configured:
        return LLMTraceEraser(record.project)
    return UnavailableTraceEraser(record.reason or opik_sdk.NOT_CONFIGURED)


def _stood_in_for(
    redis_client: Any | None,
    case_vector_store: Any | None,
    settings: FaultMavenSettings,
) -> tuple[str | None, str | None]:
    """Why a case delete cannot clear Redis, and why not the case vectors: the
    client is a stand-in for a server the settings name. ``None`` for a client
    that is what they name.

    The default ``REDIS_HOST`` names no server: a plain install has it, and
    runs on the stand-in by design. A blank value names none either, and under
    ``SKIP_SERVICE_CHECKS`` no server is asked for.
    """
    from faultmaven.infrastructure.chroma_client import (
        is_external_chroma_configured,
        is_server_backed,
    )
    from faultmaven.infrastructure.redis_client import is_fakeredis

    if settings.server.skip_service_checks:
        return None, None
    why = "this process runs on a stand-in for the server {} names"
    redis = vectors = None
    if is_fakeredis(redis_client):
        db = settings.database
        if (db.redis_url or "").strip():
            redis = why.format("REDIS_URL")
        elif (db.redis_host or "").strip() and "redis_host" in db.model_fields_set:
            redis = why.format("REDIS_HOST")
    if case_vector_store is not None and is_external_chroma_configured(settings):
        if not is_server_backed(case_vector_store.client):
            vectors = why.format("CHROMADB_URL")
    return redis, vectors


def case_store_erasers(
    *,
    session_store: Any | None,
    file_storage_service: Any | None,
    case_vector_store: Any | None,
    redis_client: Any | None,
    settings: FaultMavenSettings,
) -> tuple[list[Any], tuple[str, ...]]:
    """The case delete's erasers (#1016) in the order it runs them, and the
    stores this deployment does not have.

    An :class:`UnavailableStoreEraser` goes before every other, so a delete that
    cannot succeed clears nothing. Of the others the LLM traces clear first:
    they are telemetry derived from the case, and their backend is the one store
    likely to be down, so one that is down from the start leaves the case
    untouched. The delete's gate has already refused new turns.

    Three stores can be absent by configuration: under ``SKIP_SERVICE_CHECKS``
    the case vector store, as none is built, so nothing in the process writes
    vectors, and the replayed answers, as the idempotency middleware is not
    mounted (``bootstrap/middleware.py``); and the LLM traces
    (:func:`llm_trace_eraser`). Any other missing store is a construction
    failure. It, and a store behind a stand-in (:func:`_stood_in_for`), is bound
    as an eraser that raises, so every delete fails instead of skipping it.
    """
    from faultmaven.api.middleware.idempotency import IdempotencyReplayEraser
    from faultmaven.infrastructure.persistence.database import get_db_session
    from faultmaven.infrastructure.security.case_redaction import (
        CaseRedactionRegistryEraser,
    )
    from faultmaven.modules.case.domain.services.case_erasure import (
        SessionPointerEraser,
        UnavailableStoreEraser,
    )
    from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
        RunbookConversionEraser,
    )

    no_redis, no_vectors = _stood_in_for(redis_client, case_vector_store, settings)

    def bound(
        store_name: str,
        store: Any | None,
        build=lambda store: store,
        unavailable: str | None = None,
    ) -> Any:
        if store is None:
            unavailable = "its service was not constructed"
        if unavailable:
            return UnavailableStoreEraser(store_name, unavailable)
        return build(store)

    erasers: list[Any] = []
    not_configured: tuple[str, ...] = ()
    trace_eraser = llm_trace_eraser(settings)
    if trace_eraser is None:
        not_configured += ("llm_traces",)
    else:
        erasers.append(trace_eraser)
    erasers += [
        bound("session_pointers", session_store, SessionPointerEraser, no_redis),
        RunbookConversionEraser(get_db_session),
        bound("uploads", file_storage_service),
    ]
    if case_vector_store is None and settings.server.skip_service_checks:
        not_configured += ("case_vectors",)
    else:
        erasers.append(bound("case_vectors", case_vector_store, unavailable=no_vectors))
    erasers.append(
        bound(
            "pii_redaction_registry",
            redis_client,
            CaseRedactionRegistryEraser,
            no_redis,
        )
    )
    if settings.server.skip_service_checks:
        not_configured += ("idempotency_replays",)
    else:
        erasers.append(
            bound(
                "idempotency_replays", redis_client, IdempotencyReplayEraser, no_redis
            )
        )
    erasers.sort(key=lambda e: not isinstance(e, UnavailableStoreEraser))
    return erasers, not_configured


def create_case_service(
    case_repository: Any | None,
    session_store: Any | None,
    case_vector_store: Any | None,
    settings: FaultMavenSettings,
    team_service: Any | None = None,
    share_repository: Any | None = None,
    account_reader: Any | None = None,
    file_storage_service: Any | None = None,
    redis_client: Any | None = None,
    deletion_records: Any | None = None,
) -> Any:
    """Create case service for case persistence and management.

    No case service exists without a case repository (#2548): one missing, or
    a failure to build the service or its erasers, raises
    ``RequiredServiceConstructionError``, which refuses startup in every
    environment (#2103). ``create_case_repository`` never returns None, so the
    missing-repository arm is the composition root's own invariant, not a
    mode. There is no stand-in: the in-memory one lost every case on restart,
    differed per replica, reported success for a delete that cleared nothing,
    and was held to ``ICaseService`` by nothing, so six methods the case
    routes call were missing from it.
    """
    if not case_repository:
        raise RequiredServiceConstructionError(
            "CaseService could not be constructed: no case repository"
        )

    try:
        from faultmaven.infrastructure.concurrency.inflight import CaseDeleteGate
        from faultmaven.infrastructure.persistence.database import get_db_session
        from faultmaven.modules.case.domain.services.case_service import CaseService
        from faultmaven.modules.knowledge.domain.services.conversion_service.case_erasure import (
            RunbookConversionEraser,
        )

        erasers, not_configured = case_store_erasers(
            session_store=session_store,
            file_storage_service=file_storage_service,
            case_vector_store=case_vector_store,
            redis_client=redis_client,
            settings=settings,
        )
        service = CaseService(
            case_repository=case_repository,
            session_store=session_store,
            store_erasers=erasers,
            stores_not_configured=not_configured,
            settings=settings,
            team_service=team_service,  # Team-membership resolution (None in standalone)
            share_repository=share_repository,  # Case read allowlist source (ADR-013 §D4)
            # Display names and driver candidacy (ADR-020 D4/D5).
            account_reader=account_reader,
            # The delete refuses while work on the case is in flight (#2096),
            # and fails closed without its store.
            delete_gate=CaseDeleteGate(redis_client),
            deletion_records=deletion_records,
            record_ids=RunbookConversionEraser(get_db_session).ids_of_case,
        )
    except Exception as e:
        raise RequiredServiceConstructionError(
            f"CaseService could not be constructed: {e}"
        ) from e
    logger.debug("Case service initialized with milestone-based repository")
    return service


def create_runbook_dedup_kb(
    knowledge_vector_store: IKnowledgeVectorStore | None,
    kb_chromadb_client: Any | None,
    *,
    admit: AdmitParents,
) -> Any | None:
    """Create the runbook-dedup reader, bound to the KB WRITER's collection.

    ``admit`` is the knowledge service's admission check
    (``admitted_generations``): the reader serves a chunk only when its
    parent has a complete, published row carrying its generation (#2397,
    #2388).

    ``KnowledgeService`` writes through ``knowledge_vector_store`` and nothing
    else (see the knowledge-service wiring below). The dedup reader must land
    on the SAME collection as that writer, by construction — a reader/writer
    collection split silently reinstates the empty-result dedup fm#1030
    removed:

    - Writer is ``KnowledgeVectorStore``: its ``add_documents`` targets the
      hardcoded ``KB_COLLECTION``, so the reader is built over the same KB
      client bound to that same constant
      (``RunbookKnowledgeBase.over_kb_collection``). A bare
      ``ChromaDBVectorStore`` would bind the settings-derived collection name
      instead, which diverges the moment ``CHROMADB_COLLECTION`` is
      overridden.
    - No writer (``knowledge_vector_store`` is None — ``SKIP_SERVICE_CHECKS``):
      no reader. There used to be a second pairing here, the plain
      ``ChromaDBVectorStore`` as both writer and reader, but the writer half
      was removed (#1168): that store never checks the tenant stamp, and it
      could never be selected anyway — both store factories are gated on the
      same flag, so it was None whenever ``knowledge_vector_store`` was.
    - Writer store present but its client is not (cannot happen in a
      correctly built container, but stated rather than assumed): return
      None — an honest "dedup did not run" beats a reader searching a
      collection the writer never touches.
    """
    if knowledge_vector_store is None:
        return None
    if kb_chromadb_client is None:
        logger.warning(
            "Runbook dedup disabled: KB writer present but its ChromaDB "
            "client is not — refusing to bind the dedup reader to a "
            "collection the writer may not write"
        )
        return None
    from faultmaven.infrastructure.knowledge.runbook_kb import RunbookKnowledgeBase

    return RunbookKnowledgeBase.over_kb_collection(kb_chromadb_client, admit=admit)


def create_milestone_engine(
    llm_provider: Any,
    case_repository: Any | None,
    investigation_tools: IAgentToolRegistry | None,
    da_target: Any | None = None,
    sanitizer: Any | None = None,
    redis_client: Any | None = None,
    runbook_kb: Any | None = None,
    knowledge_service: Any | None = None,
    report_service: Any | None = None,
    team_service: Any | None = None,
    share_repository: Any | None = None,
    conversion_service: Any | None = None,
) -> Any:
    """Create milestone engine for investigation workflow.

    Never ``None``: a construction failure raises
    ``RequiredServiceConstructionError``, which refuses the start in every mode
    (#3003), as a case service failure does (#2103). Its message names the
    error's class, never its text. No investigation turn can be served without
    the engine.

    Args:
        llm_provider: LLM provider (ILLMProvider interface)
        case_repository: Case persistence layer (required)
        investigation_tools: The investigation tool registry, or None when no
            tool is available (``_create_investigation_tools``)
        da_target: Resolves the dedicated DA provider and model once per
            turn (``resolve_da_target``); None sends through llm_provider.
        sanitizer: DataSanitizer for case-scoped PII redaction at LLM boundary.
        redis_client: Async Redis client for persisting redaction registries.
        runbook_kb: RunbookKnowledgeBase for terminal-turn runbook dedup
            (fm#1030). None without a KB vector store — the engine then takes
            its honest "dedup did not run" caveat.
        knowledge_service, report_service, team_service, share_repository,
        conversion_service: passed here, never assigned afterwards (#1722).
            Each is None when its service is unavailable, exactly as the
            engine saw it before.
    """
    try:
        from faultmaven.core.investigation.milestone_engine.engine import (
            MilestoneEngine,
        )

        engine = MilestoneEngine(
            llm_provider=llm_provider,
            repository=case_repository,
            investigation_tools=investigation_tools,
            da_target=da_target,
            sanitizer=sanitizer,
            redis_client=redis_client,
            runbook_kb=runbook_kb,
            knowledge_service=knowledge_service,
            report_service=report_service,
            team_service=team_service,
            share_repository=share_repository,
            conversion_service=conversion_service,
        )
        logger.debug("MilestoneEngine initialized with investigation tools")
        return engine
    except Exception as e:
        raise RequiredServiceConstructionError(
            f"MilestoneEngine could not be constructed: {exception_log_name(e)}"
        ) from e


def _create_investigation_tools(
    container: "BaseDIContainer",
    *,
    knowledge_service: Any,
) -> IAgentToolRegistry | None:
    """Create an AgentToolRegistry with investigation tools for MilestoneEngine.

    Registers tools that the LLM can call during the tool loop:
    - search_file: keyword/regex search on raw evidence files
    - deep_analysis: LLM-interpreted analysis of evidence files
    - web_search: trusted domain web search (Google CSE or Tavily)
    - kb_qa: unified knowledge base Q&A (all accessible scopes)
    - vectorize_file / case_evidence_search: case evidence indexing and its
      semantic search, given together or not at all
    - find_entity / list_top_entities: entity registry (FAULTMAVEN_ENTITY_REGISTRY)
    - reclassify_evidence: evidence reclassification (FAULTMAVEN_RECLASSIFY_ENABLED)

    The ``kb_qa`` adapter is built here, around ``container.kb_qa_tool``, with
    ``knowledge_service.admitted_generations`` bound as its admission check
    (#2397): the tool is built before the knowledge service exists, and this
    runs after it.

    Returns:
        AgentToolRegistry with investigation tools, or None if no tools available.
    """
    from faultmaven.modules.agent.tools.base import AgentToolRegistry

    registry = AgentToolRegistry()
    tool_count = 0

    search_file_tool = getattr(container, "search_file_tool", None)
    if search_file_tool:
        registry.register(search_file_tool)
        tool_count += 1

    deep_analysis_tool = getattr(container, "deep_analysis_tool", None)
    if deep_analysis_tool:
        registry.register(deep_analysis_tool)
        tool_count += 1

    web_search_tool = getattr(container, "web_search_tool", None)
    if web_search_tool:
        registry.register(web_search_tool)
        tool_count += 1

    kb_qa_tool = getattr(container, "kb_qa_tool", None)
    if kb_qa_tool:
        from faultmaven.modules.agent.tools.kb_tool_adapter import KBToolAdapter

        registry.register(
            KBToolAdapter(
                wrapped_tool=kb_qa_tool,
                admit=knowledge_service.admitted_generations,
            )
        )
        tool_count += 1
    else:
        logger.warning(
            "kb_qa tool not available — KB runbook search disabled for investigations"
        )

    # ``vectorize_file`` is given only beside ``case_evidence_search`` (#1939):
    # its results send the model to that tool to read what it indexed, and the
    # case vector store both need is the one the evidence-QA adapter is built
    # on. Constructed alone (SKIP_SERVICE_CHECKS, no case vector store) it
    # would name a tool the model is not given.
    case_evidence_qa_adapter = getattr(container, "case_evidence_qa_adapter", None)
    vectorize_file_tool = getattr(container, "vectorize_file_tool", None)
    if vectorize_file_tool and case_evidence_qa_adapter:
        registry.register(vectorize_file_tool)
        tool_count += 1

    if case_evidence_qa_adapter:
        registry.register(case_evidence_qa_adapter)
        tool_count += 1

    # Flag-gated tools: ``container/providers/tools.py`` builds the entity
    # registry tools only when FAULTMAVEN_ENTITY_REGISTRY is on, and
    # ``reclassify_evidence`` only when FAULTMAVEN_RECLASSIFY_ENABLED is on
    # (#1941), so by default each attribute is absent (None) and the registry
    # stays the six above.
    for attr in (
        "find_entity_tool",
        "list_top_entities_tool",
        "reclassify_evidence_tool",
    ):
        flag_gated_tool = getattr(container, attr, None)
        if flag_gated_tool:
            registry.register(flag_gated_tool)
            tool_count += 1

    if tool_count == 0:
        logger.warning("Investigation tools: none available, skipping")
        return None

    tool_names = [t.name for t in registry.get_all_tools()]
    logger.info(f"✅ DA tool registry: {tool_count} tools registered: {tool_names}")
    return registry


def _build_turn_cap_service():
    """Compose the per-tenant turn cap from its ports (ADR-016 D5.3).

    Here rather than beside the mechanism because this is where choosing the
    concrete adapters belongs — and because the mechanism module must not reach
    into the auth module's infrastructure to construct one (import-linter
    contract 10 forbids exactly that, transitively, for every module that
    imports it). The composition root carries the standing exemption for wiring
    auth internals; the shared module does not, and should not.
    """
    from faultmaven.infrastructure.persistence.sessionless_organization_repository import (  # noqa: E501
        SessionlessOrganizationRepository,
    )
    from faultmaven.infrastructure.protection.tenant_turn_cap import (
        CapPolicyResolver,
        SqlTurnLedger,
        TurnCapService,
    )

    return TurnCapService(
        CapPolicyResolver(SessionlessOrganizationRepository()),
        SqlTurnLedger(),
    )


def create_investigation_service(
    milestone_engine: Any | None,
    case_repository: Any | None,
    preprocessing_service: Any | None = None,
    file_storage_service: Any | None = None,
) -> Any:
    """Create investigation service for workflow orchestration.

    Never ``None``: no milestone engine, or a construction failure (the turn
    cap's included), raises ``RequiredServiceConstructionError``, which
    refuses the start in every mode (#3003), as a case service failure does
    (#2103). A construction failure's message names the error's class, never
    its text. ``create_milestone_engine`` never returns None, so the
    missing-engine arm is the composition root's own invariant, not a mode.
    """
    if not milestone_engine:
        raise RequiredServiceConstructionError(
            "InvestigationService could not be constructed: no milestone engine"
        )

    try:
        from faultmaven.modules.agent.domain.services.investigation_service.service import (
            InvestigationService,
        )

        service = InvestigationService(
            milestone_engine=milestone_engine,
            case_repository=case_repository,
            preprocessing_service=preprocessing_service,
            file_storage_service=file_storage_service,
            # The per-tenant turn cap (ADR-016 D5.3), wired here rather than
            # left to the service's lazy default so the composition root is
            # where its ports are chosen — the SSO personal-org lookup, the
            # organization repository and the SQL ledger. The lazy default
            # stays for the callers that construct the service directly.
            turn_cap=_build_turn_cap_service(),
        )
        logger.debug("InvestigationService initialized")
        return service
    except Exception as e:
        raise RequiredServiceConstructionError(
            f"InvestigationService could not be constructed: {exception_log_name(e)}"
        ) from e


def create_session_service(
    session_store: Any | None,
    settings: FaultMavenSettings,
) -> Any:
    """Create session service for session management.

    No store, or a construction failure, raises
    ``RequiredServiceConstructionError``, which refuses startup in every
    environment (#2103). Never a stand-in: the in-memory one kept sessions in
    one process, lost on restart and unseen by every other replica, and it
    fell behind the real service (#1855).
    """
    if not session_store:
        raise RequiredServiceConstructionError(
            "AuthSessionService could not be constructed: no session store"
        )

    try:
        from faultmaven.modules.auth.domain.services.auth_session_service import (
            AuthSessionService as SessionService,
        )

        service = SessionService(
            session_store=session_store,
            settings=settings,
        )
    except Exception as e:
        raise RequiredServiceConstructionError(
            f"AuthSessionService could not be constructed: {e}"
        ) from e
    logger.debug("SessionService initialized")
    return service


def create_knowledge_service(
    vector_store: IKnowledgeVectorStore | None,
    sanitizer: Any,
    tracer: Any,
    llm_provider: Any | None,
    redis_client: Any | None,
    settings: FaultMavenSettings,
    # Keyword-only: the positional tail of this signature has already shifted
    # once (#894), and a session factory landing in the share_repository slot
    # would only surface as missing team visibility at retrieval time.
    *,
    share_repository: Any | None = None,
) -> Any:
    """Create knowledge service for knowledge base operations.

    The session factory is wired here rather than taken as a parameter, and
    that is the settled seam (#899 item 2). Two properties follow from it:
    a KnowledgeService is unconstructible through this provider without a
    database, and every process — web, jobs, CLI — picks up the identical
    capability, which is what #894 broke by defaulting it to ``None``.

    The service constructor now *requires* the factory (keyword-only, no
    default), so omitting it is a ``TypeError`` at container init rather than
    an empty global KB in production.

    Rejected: threading the factory down from ``register_services``. The
    composition roots that construct collaborators directly (ConversionService
    in the web lifespan, ``bootstrap_kb`` in kb_seed) do pass it explicitly,
    but they have no provider function to own the decision — this one does,
    and it already receives ``settings``. When global-tier writes under multi
    need a sentinel-org session source (the factory is what binds
    ``app.current_enterprise_id`` per transaction), this function is where that
    choice gets made; adding an unused parameter now would only move the
    decision somewhere with less context.
    """
    from faultmaven.infrastructure.persistence.database import get_db_session
    from faultmaven.modules.knowledge.domain.services.knowledge_service import (
        KnowledgeService,
    )

    return KnowledgeService(
        sanitizer=sanitizer,
        tracer=tracer,
        vector_store=vector_store,
        redis_client=redis_client,
        settings=settings,
        llm_provider=llm_provider,
        db_session_factory=get_db_session,
        share_repository=share_repository,
        # A deleted document's conversion traces (#2575).
        trace_eraser=llm_trace_eraser(settings),
    )


def _unbuilt_under_multi(name: str, error: BaseException) -> None:
    """Refuse the start when a tenancy or sharing factory fails under multi (#2342).

    There ``None`` would read as "this deployment is not configured for it", an
    answer only configuration may give, so ``name``'s failure raises
    ``RequiredServiceConstructionError`` naming the error's class chain, never
    its text. The caller has already logged its warning (name, class, frames)
    in both modes; under single-tenant this returns, and the caller returns
    ``None`` as before.
    """
    # Unguarded: a try around this import would re-create the swallow.
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        requested_tenant_provider,
    )

    if requested_tenant_provider() == BUILTIN_MULTI:
        raise RequiredServiceConstructionError(
            f"{name} could not be constructed under TENANT_PROVIDER=multi: "
            f"{exception_log_name(error)}"
        ) from error


def create_organization_repository() -> Any | None:
    """Create the sessionless organization repository.

    The core keeps only the organization *repository* (the substrate the
    tenant factory + SingleTenantProvider need to resolve/stamp the implicit
    default org). Organization *management* (OrganizationService + routes) is
    the hosted admin composed module (ADR-010 D4), so the core does not
    construct a service here. Under multi a construction failure refuses the
    start (``_unbuilt_under_multi``).
    """
    try:
        from faultmaven.infrastructure.persistence.sessionless_organization_repository import (
            SessionlessOrganizationRepository,
        )

        repository = SessionlessOrganizationRepository()
        logger.debug("OrganizationRepository initialized (sessionless)")
        return repository
    except Exception as e:
        logger.warning(
            f"OrganizationRepository initialization failed: {exception_log_name(e)}",
            exc_info=True,
        )
        _unbuilt_under_multi("OrganizationRepository", e)
        return None


def create_billing_organization_resolver(
    organization_repository: Any,
) -> Optional[OrganizationResolver]:
    """How the token mint reads who pays for an account (ADR-017 D5).

    Returns the callable the JWT generators resolve the ``organization_id``
    claim through, or ``None`` when no organization can exist to resolve.

    **Wired exactly when an organization can exist.** That is
    ``TENANT_PROVIDER=multi`` and nothing else, and it is the *same* predicate
    ``bind_request_enterprise_context`` keys on: under anything else the binder
    unconditionally sets the request's billing organization to ``None`` (ADR-017
    D8 — a standalone deployment seeds no organization row). So under
    single-tenant a resolved claim could not survive being presented anyway, and
    resolving it would be a join per mint whose every answer is discarded. Gating
    here keeps the mint and the binder agreeing on one rule rather than two.

    ``None`` is therefore a steady state, not a degrade — and it is what makes
    the generators' un-wired path the real standalone path rather than a branch
    production never takes.

    The adapter exists to do the one thing the repository cannot do for itself:
    **bind the enterprise the read is scoped to.** No mint path is
    authenticated — ``/auth/login``, ``/auth/refresh``, the OAuth token exchange
    and the SSO exchange all arrive with no ``Authorization`` header — so by the
    time any of them mints, the global ``bind_request_enterprise_context``
    dependency has bound the NON-tenant sentinel, and a membership read under it
    matches no row PostgreSQL RLS would show. Without this, the claim would be
    resolvable in principle and never resolved in fact.

    The enterprise bound is the one going into the same token, so RLS and the
    explicit check in ``resolve_billing_organization`` agree by construction,
    and the organization named by the claim is one
    ``tenant_scope._validated_billing_organization`` will still accept when the
    token is presented. The previous binding is restored on the way out: a mint
    can happen inside a request that has one, and leaking this one would
    re-scope everything after it.

    It decides nothing. Which organization (if any) reaches the claim is
    ``resolve_billing_organization``'s call, and only its.
    """
    if organization_repository is None:
        return None

    # Deferred: both pull in settings, which must not be imported at module
    # import time here any more than in the generator module.
    from faultmaven.config.tenant_context import (
        get_current_enterprise_id,
        set_current_enterprise_id,
    )
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        requested_tenant_provider,
    )

    if requested_tenant_provider() != BUILTIN_MULTI:
        logger.debug(
            "Billing organization resolver not wired: no organization can "
            "exist under this tenancy (ADR-017 D8)"
        )
        return None

    async def resolve_organizations(user_id: str, enterprise_id: str) -> Sequence[Any]:
        previous = get_current_enterprise_id()
        set_current_enterprise_id(enterprise_id)
        try:
            return await organization_repository.list_user_organizations(user_id)
        finally:
            set_current_enterprise_id(previous)

    return resolve_organizations


def create_enterprise_repository() -> Any | None:
    """Create the sessionless enterprise repository.

    Mirrors create_organization_repository (repository only). There is no
    EnterpriseService — enterprise CRUD in the core is bootstrap-only
    (single-tenant default-enterprise seeding); enterprise management is the
    hosted admin composed module (ADR-010 D4). Under multi a construction
    failure refuses the start (``_unbuilt_under_multi``).
    """
    try:
        from faultmaven.infrastructure.persistence.sessionless_enterprise_repository import (
            SessionlessEnterpriseRepository,
        )

        repository = SessionlessEnterpriseRepository()
        logger.debug("EnterpriseRepository initialized (sessionless)")
        return repository
    except Exception as e:
        logger.warning(
            f"EnterpriseRepository initialization failed: {exception_log_name(e)}",
            exc_info=True,
        )
        _unbuilt_under_multi("EnterpriseRepository", e)
        return None


def create_team_repository() -> Any | None:
    """Create the sessionless team repository.

    Mirrors create_organization_repository (repository only). The core ships the
    team repository *substrate* — used by the single-tenant default-team
    bootstrap and by KB team-scope resolution (TeamService). Team *management*
    (create/invite from a UI) is the hosted admin composed module, which drives
    the same repository (ADR-010 D4 / ADR-013). Under multi a construction
    failure refuses the start (``_unbuilt_under_multi``).
    """
    try:
        from faultmaven.infrastructure.persistence.sessionless_team_repository import (
            SessionlessTeamRepository,
        )

        repository = SessionlessTeamRepository()
        logger.debug("TeamRepository initialized (sessionless)")
        return repository
    except Exception as e:
        logger.warning(
            f"TeamRepository initialization failed: {exception_log_name(e)}",
            exc_info=True,
        )
        _unbuilt_under_multi("TeamRepository", e)
        return None


def create_team_service(
    tenant_provider: Any | None,
    team_repository: Any | None,
    enterprise_repository: Any | None = None,
) -> Any | None:
    """Create the team service (teams, invitations, KB scope), or None.

    Gated on multi-tenant mode (ADR-013 / ADR-017 D8): teams form by consent,
    and a standalone deployment has one enterprise, one default team and one
    account — there is nobody to invite. Standalone therefore leaves
    ``team_service`` unwired, which is the single signal every consumer reads:
    agent retrieval and the KB inventory route skip team resolution (KB scope
    collapses to ``personal ∪ global``), ``GET /teams`` answers an empty list,
    ``GET /meta/capabilities`` reports team sharing off, and the team-management
    and invitation routes refuse with a reason slug.

    ``None`` means exactly one thing here: **single-tenant**, where team
    collaboration is inert by design (ADR-017 D8 — one enterprise, one default
    team, one account, nobody to invite). Every consumer reads it that way, and
    they read it for more than the consent routes: the team arm of the case read
    allowlist, KB visibility, the milestone engine and ``GET /teams`` all
    collapse to "this deployment has no team sharing" when it is ``None``.

    So under **multi**-tenant a missing dependency (team repository, tenant
    provider or enterprise repository), or a failure to construct the service,
    is **fatal**, not ``None``: it raises ``RequiredServiceConstructionError``,
    keyed on ``requested_tenant_provider()`` for the first two.
    Returning ``None`` there was a worse failure than the one it replaced: it
    did not merely disable the consent routes, it silently removed every
    team-shared case and runbook from every user's scope — quieter and wider
    than the 404 it was fixing, and indistinguishable from a correctly
    configured standalone deployment. A multi-tenant deployment that cannot
    build this service is misconfigured, and the honest response to a
    misconfiguration is to refuse to start.

    The user repository is built here rather than passed: it is sessionless and
    stateless, and the multi-tenant provider implies a persistent database, so
    there is nothing to select between.
    """
    if team_repository is None or tenant_provider is None:
        from faultmaven.providers.tenancy.factory import (
            BUILTIN_MULTI,
            requested_tenant_provider,
        )

        if requested_tenant_provider() == BUILTIN_MULTI:
            missing = [
                label
                for label, dependency in (
                    ("team repository", team_repository),
                    ("tenant provider", tenant_provider),
                )
                if dependency is None
            ]
            raise RequiredServiceConstructionError(
                "TeamService could not be constructed under TENANT_PROVIDER=multi: "
                f"no {' and no '.join(missing)}"
            )
        return None

    from faultmaven.providers.tenancy.single_tenant import SingleTenantProvider

    if isinstance(tenant_provider, SingleTenantProvider):
        logger.debug("TeamService skipped (single-tenant; team collaboration inert)")
        return None

    if enterprise_repository is None:
        raise RequiredServiceConstructionError(
            "TeamService cannot be built: no enterprise repository. Under "
            "TENANT_PROVIDER=multi this is a misconfiguration, not a degraded "
            "mode — continuing would disable team sharing across every read "
            "path (cases, knowledge, the investigation engine) while looking "
            "exactly like a correctly configured standalone deployment."
        )

    try:
        from faultmaven.infrastructure.persistence.user_repository import (
            SessionlessUserRepository,
        )
        from faultmaven.modules.auth.domain.services.team_service import TeamService

        service = TeamService(
            team_repository,
            enterprise_repository=enterprise_repository,
            user_repository=SessionlessUserRepository(),
        )
    except Exception as e:
        raise RequiredServiceConstructionError(
            "TeamService could not be constructed under TENANT_PROVIDER=multi: "
            f"{exception_log_name(e)}"
        ) from e
    logger.debug("TeamService initialized (multi-tenant)")
    return service


def create_share_repository() -> Any | None:
    """Create the sessionless resource-share repository.

    The share table (ADR-013 §D4) is the single source of truth for team
    visibility of runbooks/cases/drafts. Unlike ``team_service``, the repository
    is created in BOTH deployment modes: the read path resolves the
    "shared-to-my-teams" allowlist arm through it (empty in standalone, where a
    user resolves to no teams) and the write path creates share rows when a
    resource is published to a team. Under multi a construction failure
    refuses the start (``_unbuilt_under_multi``); under single-tenant no team
    can read through it, so ``None`` hides nothing.
    """
    try:
        from faultmaven.infrastructure.persistence.sessionless_share_repository import (
            SessionlessShareRepository,
        )

        repository = SessionlessShareRepository()
        logger.debug("ShareRepository initialized (sessionless)")
        return repository
    except Exception as e:
        logger.warning(
            f"ShareRepository initialization failed: {exception_log_name(e)}",
            exc_info=True,
        )
        _unbuilt_under_multi("ShareRepository", e)
        return None


def create_auth_service(
    revocation_store: Any | None,
    settings: FaultMavenSettings,
) -> Any:
    """Create authentication service for JWT token operations.

    Args:
        revocation_store: The deployment-wide token revocation store (#767 —
            the same instance every revoke path writes to)
        settings: Application settings

    Returns:
        AuthService instance

    A construction failure, a ``PartialKeyConfigurationError`` included,
    raises ``RequiredServiceConstructionError``, which refuses startup in
    every environment and on every container path, jobs and CLI workers
    included (#2103). Never a stand-in: the ``AuthService()`` it used to
    return had no revocation store, so a revoked or logged-out token kept
    working until it expired.
    """
    try:
        from faultmaven.modules.auth.domain.services.auth_service import AuthService

        # Load keys from settings if available
        private_key = None
        public_key = None
        if settings.security.jwt_private_key:
            private_key = settings.security.jwt_private_key.get_secret_value()
        if settings.security.jwt_public_key:
            public_key = settings.security.jwt_public_key

        service = AuthService(
            revocation_store=revocation_store,
            private_key=private_key,
            public_key=public_key,
        )
    except Exception as e:
        raise RequiredServiceConstructionError(
            f"AuthService could not be constructed: {e}"
        ) from e
    if revocation_store:
        logger.info(
            "✅ AuthService initialized with revocation store (token revocation enabled)"
        )
    else:
        logger.info(
            "✅ AuthService initialized without revocation store (token revocation disabled)"
        )
    return service


def create_user_service(
    auth_service: Any,
    token_generator: Any,
    redis_client: Any | None,
    settings: FaultMavenSettings,
) -> Any | None:
    """Create user service for user management.

    Follows Composition Root principle: UserService receives its auth_service
    and token_generator dependencies via constructor injection, not a
    service-locator lookup.

    Args:
        auth_service: Auth service for token revocation operations (REQUIRED)
        token_generator: The deployment's IJWTTokenGenerator — the one signing
            surface, used for password-reset tokens (#959). May be None when no
            signing key resolved; the reset flow then refuses and everything
            else on the service keeps working.
        redis_client: Redis client for token tracking
        settings: Application settings

    Returns:
        UserService instance, or None if the auth service is missing
    """
    if not auth_service:
        logger.warning("UserService skipped (no auth_service available)")
        return None

    if not token_generator:
        # Not a reason to skip the service — only its reset flow depends on a
        # signer, and that flow refuses for itself. See UserService.__init__.
        logger.warning(
            "UserService built without a token generator: password reset will "
            "refuse until a JWT signing key is configured"
        )

    try:
        from faultmaven.config.settings import persistent_database_configured
        from faultmaven.infrastructure.persistence.user_repository import (
            InMemoryUserRepository,
            SessionlessUserRepository,
        )
        from faultmaven.modules.auth.domain.services.user_service import UserService

        # Use the persistent database when one is configured, else InMemory.
        # The API, the jobs runner and the fm-* CLIs refuse the latter before
        # composing (fm#1647, #1659). Keyed off the ONE shared predicate
        # (fm#1128) — the user store selects with the same call, so the store
        # login writes to and the store this service reads for /auth/me cannot
        # disagree about whether a database is in play. NOT a shared session
        # handle. The sessionless repo opens a fresh session per operation
        # (Principle 5, #703 fix); it never holds a process-lifetime session
        # that could leak idle-in-transaction.
        if persistent_database_configured(settings.database.database_url):
            user_repo = SessionlessUserRepository()
            logger.debug("UserService using SessionlessUserRepository")
        else:
            user_repo = InMemoryUserRepository()
            logger.debug("UserService using InMemoryUserRepository (no database)")

        from faultmaven.infrastructure.persistence.sessionless_audit_repository import (
            SessionlessAuditRepository,
        )

        service = UserService(
            user_repo=user_repo,
            auth_service=auth_service,  # Composition Root: injected, not fetched
            token_generator=token_generator,
            redis_client=redis_client,
            # The role-change trail (fm#1050). Sessionless for the same reason
            # the user repo is: one session per operation, never a
            # process-lifetime handle. Paired with the in-memory repo too — an
            # unwired sink is the state that produced the original gap.
            audit_log=SessionlessAuditRepository(),
        )
        logger.info("✅ UserService initialized with proper DI")
        return service
    except Exception as e:
        logger.warning(f"UserService initialization failed: {exception_log_name(e)}")
        unbuilt_where_must_not_degrade("UserService", e, settings)
        return None


def create_tenant_provider(
    settings: FaultMavenSettings,
    enterprise_repository: Any | None = None,
    team_repository: Any | None = None,
) -> Any | None:
    """Create tenant provider for deployment neutrality.

    The enterprise repository is what the provider resolves through (ADR-017:
    the enterprise is the tenant), so ``multi`` refuses to build without one.
    In single-tenant mode absence is safe — the migration baseline seeds the
    default enterprise idempotently, so bootstrap simply skips the runtime
    check.

    team_repository is optional; when present (single-tenant mode), the
    SingleTenantProvider uses it to seed the default team row. Absence is safe —
    bootstrap simply skips team seeding. Under multi any construction failure
    refuses the start (``_unbuilt_under_multi``).
    """
    from faultmaven.providers.tenancy.factory import (
        BUILTIN_MULTI,
        TenancyConfigurationError,
        requested_tenant_provider,
    )
    from faultmaven.providers.tenancy.factory import create_tenant_provider as factory

    if not enterprise_repository:
        if requested_tenant_provider() == BUILTIN_MULTI:
            # Skipping here would bypass the factory's fail-closed checks and
            # leave a multi-tenant deployment without its tenant provider.
            raise TenancyConfigurationError(
                "TENANT_PROVIDER='multi' requires an enterprise repository; "
                "refusing to continue without one."
            )
        logger.debug("TenantProvider skipped (no enterprise repository)")
        return None

    try:
        provider = factory(
            enterprise_repository=enterprise_repository,
            team_repository=team_repository,
        )
        logger.debug(
            f"TenantProvider initialized (tenant_provider: {settings.providers.tenant_provider}, "
            f"enterprise_repo={'yes' if enterprise_repository else 'no'})"
        )
        return provider
    except TenancyConfigurationError:
        # Fatal misconfiguration (e.g. an unrecognized TENANT_PROVIDER value).
        # Never degrade to None — fail closed on EVERY container path (jobs/CLI
        # workers, not just the web lifespan that also runs the coherence gate).
        raise
    except Exception as e:
        logger.warning(
            f"TenantProvider initialization failed: {exception_log_name(e)}",
            exc_info=True,
        )
        _unbuilt_under_multi("TenantProvider", e)
        return None


def create_report_generation_service(
    case_repository: Any | None,
    lock_manager: Any | None,
    pii_redactor: Any | None,
    *,
    settings: FaultMavenSettings,
) -> Any | None:
    """Create report generation service for terminal summaries.

    ``None`` on a construction failure where ``settings`` may degrade;
    elsewhere that failure refuses the start (#3003).
    """
    try:
        from faultmaven.modules.report.domain.services.report_generation_service import (
            ReportGenerationService,
        )

        service = ReportGenerationService(
            case_repository=case_repository,
            lock_manager=lock_manager,
            pii_redactor=pii_redactor,
        )
        logger.debug("ReportGenerationService initialized")
        return service
    except Exception as e:
        logger.warning(
            f"ReportGenerationService initialization failed: {exception_log_name(e)}"
        )
        unbuilt_where_must_not_degrade("ReportGenerationService", e, settings)
        return None


def create_oauth_code_repository(
    settings: FaultMavenSettings,
    cache_client: Any = None,
) -> Any:
    """Create OAuth code repository based on deployment.

    Authorization codes are ephemeral (10 min) and should use cache layer only.
    Database persistence is optional for compliance/audit (write-only).

    Args:
        settings: FaultMavenSettings instance
        cache_client: Redis client for cloud, None for local (uses in-memory)

    Returns:
        OAuth code repository instance (cache layer only)
    """
    # Determine if we're in cloud or local deployment
    is_cloud = cache_client is not None

    if is_cloud:
        # Cloud deployment: Use Redis cache
        from faultmaven.modules.auth.infrastructure.repositories.oauth_code_repository import (
            RedisOAuthCodeRepository,
        )

        return RedisOAuthCodeRepository(cache_client)
    else:
        # Local deployment: Use in-memory cache
        from faultmaven.modules.auth.infrastructure.repositories.oauth_code_repository import (
            InMemoryOAuthCodeRepository,
        )

        return InMemoryOAuthCodeRepository()


def create_token_revocation_store(
    settings: FaultMavenSettings,
    cache_client: Any = None,
) -> Any:
    """Create the deployment-wide token revocation store.

    Every entry is written with a time to live: a per-jti entry for the revoked
    token's remaining life, a per-user watermark for the schema ceiling on token
    lifetime plus the mint-basis carry, whatever lifetime is configured (see
    ``token_revocation_store``'s module docstring). This is the SINGLE
    revocation store (#767): every revoke path writes to it and the
    request-path check reads from it.

    **Which implementation is a durability question** (#828). Revocation state
    that does not outlive the process is not revocation: an API restart
    resurrects every revoked-but-unexpired token for the remainder of its
    natural life — a refresh token revoked at logout for up to
    ``JWT_REFRESH_TOKEN_EXPIRY_DAYS``, and a per-user watermark (role
    downgrade, password change, admin revoke-tokens) for as long as it was
    meant to cover.

    - **Cloud** keeps ``RedisTokenRevocationStore``. Its cache is a real Redis,
      an external service that outlives the API POD, and this is the only store
      hit on the authenticated request path. Note what that does and does not
      buy: ``fakeredis_or_fail`` proves the client is not the in-process
      stand-in, NOT that Redis persists. Nothing here mandates AOF/RDB, so a
      Redis restart or a ``maxmemory`` eviction resurrects every
      revoked-but-unexpired token. Cloud durability is a known gap, not a
      property this function delivers.
    - **Standalone** gets ``SqlTokenRevocationStore``, which writes to
      ``token_revocations`` in the same database that already makes account
      deactivation survive a restart.

    **Keyed on DEPLOYMENT_MODE, not on what the cache turned out to be**
    (#828 review). Asking ``is_fakeredis(cache_client)`` looks more precise and
    is worse, because it makes the store's identity a RUNTIME property that can
    differ between two boots of the same deployment: ``get_async_redis_client``
    substitutes FakeRedis whenever real Redis fails its ping (standalone warns
    rather than raising), and ``SKIP_SERVICE_CHECKS=true`` substitutes it
    outright. A standalone deployment with real Redis would then resolve the
    SQL store for that process's life, be unable to see anything already in
    Redis, and flip back on the next healthy boot — orphaning whatever it
    wrote. Configuration cannot flap, so the store is the same one every boot.

    The cost of that choice is a standalone deployment that HAS configured real
    Redis: it now pays a database read per authenticated request instead of a
    cache read. That is the correct trade — its Redis was never required to be
    durable either (no AOF is mandated anywhere), so the previous behaviour was
    "revocation survives a restart if your Redis happened to be configured for
    it", which is not a property anything could rely on.

    Args:
        settings: FaultMavenSettings instance
        cache_client: Async Redis-compatible client. Required under cloud.

    Returns:
        A ``RedisTokenRevocationStore`` or a ``SqlTokenRevocationStore``

    Raises:
        RedisUnavailableError: Cloud with no cache client. Falling back to the
            database store there would write revocations somewhere the API pods
            do not read — the silent divergence this function exists to
            prevent — so it refuses instead. Unreachable in a real boot:
            ``create_redis_client`` already refuses under cloud, so this is the
            backstop for a composition that bypassed it.
    """
    from faultmaven.infrastructure.redis_client import RedisUnavailableError
    from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
        RedisTokenRevocationStore,
        SqlTokenRevocationStore,
    )

    if settings.is_cloud:
        if cache_client is None:
            raise RedisUnavailableError(
                "Cloud requires a Redis client for the token revocation store. "
                "Refusing to fall back to the database store: the API reads "
                "Redis here, so revocations written to token_revocations would "
                "revoke nothing while every write path reported success."
            )
        return RedisTokenRevocationStore(
            cache_client,
            key_prefix=settings.security.token_revocation_prefix,
        )

    logger.info(
        "Token revocation store: database (revocations must survive a restart; "
        "reported as token_revocation_durable on GET /admin/config/status)"
    )
    return SqlTokenRevocationStore(
        read_timeout_seconds=settings.database.revocation_read_timeout_seconds
    )


def create_signing_token_generator(
    settings: FaultMavenSettings,
    revocation_store: Any,
    auth_service: Any,
    resolve_organizations: Optional["OrganizationResolver"] = None,
) -> Any:
    """Create the generator THIS deployment signs with (mode-aware, #959).

    The one place that answers both halves of the question — which algorithm
    this deployment mints under, and which key it mints with. The key half is
    deliberately not a parameter: a caller free to supply its own pair is a
    second key authority, and this function exists so there is only one (see
    ``AuthService.signing_private_key``).

    Args:
        settings: FaultMavenSettings instance
        revocation_store: Token revocation tracking store
        auth_service: The service that resolved this deployment's RSA pair
        resolve_organizations: Membership lookup for the billing claim, from
            ``create_billing_organization_resolver``. ``None`` resolves no
            claim.

    Returns:
        An IJWTTokenGenerator (HS256 under local mode, RS256 otherwise)

    Raises:
        SigningKeyUnavailableError: The selected mode has no usable key.
        DeploymentCoherenceError: Local mode on settings the gate refuses (#2705).
    """
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        build_jwt_token_generator,
    )

    return build_jwt_token_generator(
        settings,
        revocation_store,
        private_key=auth_service.signing_private_key,
        public_key=auth_service.verification_public_key,
        resolve_organizations=resolve_organizations,
    )


def create_jwt_token_generator(
    settings: FaultMavenSettings,
    revocation_store: Any,
    auth_service: Any,
    resolve_organizations: Optional["OrganizationResolver"] = None,
) -> Any:
    """Create the RS256 JWT token generator used by the OAuth service.

    RS256 unconditionally, not by auth mode: OAuth is an asymmetric protocol and
    this call site exists only inside the ``oauth_enabled`` branch. The
    lifetime, issuer and audience plumbing is the generator module's — the same
    builder ``/auth/login`` and the UserService wiring use — so there is one
    place that knows how a generator is assembled from settings (#959).

    Keys come from ``AuthService``, the single key-resolution authority (see
    ``AuthService.signing_private_key``). Resolving them here instead would
    hand OAuth a different pair than the request path verifies with whenever
    keys come from a file path or from the development fallback.

    Args:
        settings: FaultMavenSettings instance
        revocation_store: Token revocation tracking store
        auth_service: The service that resolved this deployment's RSA pair
        resolve_organizations: Membership lookup for the billing claim, from
            ``create_billing_organization_resolver``. ``None`` resolves no
            claim.

    Returns:
        RS256JWTTokenGenerator instance

    Raises:
        SigningKeyUnavailableError: The auth service holds no complete RSA
            pair, so nothing here can sign. Callers must handle it — see
            ``register_services``, which degrades OAuth rather than aborting
            composition for services that have nothing to do with it.
    """
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        build_rs256_token_generator,
    )

    return build_rs256_token_generator(
        settings,
        revocation_store,
        private_key=auth_service.signing_private_key,
        public_key=auth_service.verification_public_key,
        resolve_organizations=resolve_organizations,
    )


def create_sso_identity_provider(
    settings: FaultMavenSettings,
) -> Any | None:
    """Create the cloud SSO identity provider, or None when SSO is unconfigured.

    Returns None unless ``auth_mode=oauth`` and WorkOS is fully configured, so
    standalone/local deployments never import the vendor SDK (the adapter is
    imported lazily only on the configured path). See ADR-015.

    Args:
        settings: FaultMavenSettings instance

    Returns:
        An ISSOIdentityProvider (WorkOS AuthKit), or None when SSO is off.
    """
    auth = settings.auth
    if not auth.sso_configured:
        return None

    from faultmaven.modules.auth.infrastructure.sso.workos_provider import (
        WorkOSIdentityProvider,
    )

    # sso_configured guarantees these are present and non-empty.
    provider = WorkOSIdentityProvider.from_config(
        api_key=auth.workos_api_key.get_secret_value(),
        client_id=auth.workos_client_id,
        redirect_uri=auth.workos_redirect_uri,
    )
    logger.info("✅ SSO identity provider initialized (WorkOS AuthKit)")
    return provider


def create_sso_login_service(
    settings: FaultMavenSettings,
    identity_provider: Any,
    redis_client: Any,
    token_generator: Any,
    session_service: Any,
    team_service: Any | None = None,
) -> Any | None:
    """Create the SSO login orchestration service, or None when SSO is off.

    Only constructed when the identity provider exists (i.e. ``sso_configured``),
    which also guarantees oauth mode. That no longer guarantees a *usable* token
    generator: when the RS256 signing key is unavailable the caller registers no
    generator and passes ``None`` here, rather than aborting composition. Hence
    the explicit refusal below — SSO cannot mint without a signer, and returning
    None leaves the route answering 503 instead of failing at exchange time.
    User lookup uses a sessionless repository (per-operation sessions), the same
    pattern the user store uses.

    Args:
        settings: FaultMavenSettings instance
        identity_provider: ISSOIdentityProvider from create_sso_identity_provider
        redis_client: Async Redis-compatible client (real Redis in cloud)
        token_generator: RS256 JWT token generator
        session_service: AuthSessionService for session creation at exchange

    Returns:
        An SSOLoginService, or None when SSO is not configured.
    """
    if identity_provider is None:
        return None
    if token_generator is None or session_service is None:
        logger.warning(
            "SSO login service skipped (missing token generator or session service)"
        )
        return None

    from faultmaven.infrastructure.persistence.sessionless_audit_repository import (
        SessionlessAuditRepository,
    )
    from faultmaven.infrastructure.persistence.sessionless_enterprise_repository import (
        SessionlessEnterpriseRepository,
    )
    from faultmaven.infrastructure.persistence.user_repository import (
        SessionlessUserRepository,
    )
    from faultmaven.modules.auth.domain.services.sso_login_service import (
        SSOLoginService,
    )
    from faultmaven.modules.auth.infrastructure.repositories.sso_org_mapping_repository import (
        SessionlessSSOOrgMappingRepository,
    )
    from faultmaven.modules.auth.infrastructure.repositories.sso_personal_enterprise_repository import (
        SessionlessSSOPersonalEnterpriseRepository,
    )
    from faultmaven.modules.auth.infrastructure.stores.sso_ephemeral_store import (
        SSOEphemeralStore,
    )

    service = SSOLoginService(
        identity_provider=identity_provider,
        ephemeral_store=SSOEphemeralStore(redis_client),
        user_repository=SessionlessUserRepository(),
        token_generator=token_generator,
        session_service=session_service,
        dashboard_url=settings.auth.dashboard_url,
        access_token_expires_in=settings.auth.jwt_access_token_expire_minutes * 60,
        audit_log=SessionlessAuditRepository(),
        # Multi-tenant tenant resolution (#869, re-aimed by ADR-017 D9): the
        # mapping lookup decides the ENTERPRISE, and the enterprise repository
        # verifies it. Both are wired unconditionally — single-tenant never
        # consults them.
        org_mapping_repository=SessionlessSSOOrgMappingRepository(),
        enterprise_repository=SessionlessEnterpriseRepository(),
        # Personal tenants (#1045). Wired unconditionally; the login path
        # consults it only on the no-IdP-organization branch and only when
        # SSO_JIT_PERSONAL_TENANT_ENABLED is on, which it is not by default.
        personal_enterprise_repository=SessionlessSSOPersonalEnterpriseRepository(),
        # Team invitations (ADR-017 D4): an offer issued to an address with no
        # account resolves on that address's first sign-in, and SSO is the only
        # sign-up path there is. ``None`` in standalone, where the service is
        # unwired and there is nobody to have invited anybody.
        team_service=team_service,
    )
    logger.info("✅ SSO login service initialized")
    return service


def create_oauth_service(
    settings: FaultMavenSettings,
    user_repository: Any,
    code_repository: Any,
    token_generator: Any,
) -> Any | None:
    """Create OAuth service based on configuration.

    Args:
        settings: FaultMavenSettings instance
        user_repository: User repository for user lookups
        code_repository: OAuth code storage (cache layer: in-memory or Redis)
        token_generator: JWT token generator (RS256)

    Returns:
        OAuthServiceImpl instance or None if OAuth disabled
    """
    from faultmaven.modules.auth.domain.services.oauth_service import OAuthServiceImpl

    # Check if OAuth enabled
    if not settings.auth.oauth_enabled:
        logger.info("OAuth service disabled (using dev-login)")
        return None

    return OAuthServiceImpl(
        code_repository=code_repository,
        user_repository=user_repository,
        token_generator=token_generator,
        settings=settings.auth,
    )


def register_services(container: BaseDIContainer) -> None:
    """Register all services with the container.

    Args:
        container: The DI container to register services with
    """
    settings = container.settings

    logger.info("🔍 Services: Registering services...")

    # Get dependencies from container. The case repository is read by its
    # registered name; the infrastructure layer registers one or refuses
    # startup (#2103), and `create_case_service` refuses a missing one with
    # `RequiredServiceConstructionError` (#2548), the one class `initialize`
    # re-raises ahead of its lenient path.
    case_repository = container.get_service("case_repository")
    session_store = container.get_service("session_store")
    case_vector_store = getattr(container, "case_vector_store", None)
    redis_client = getattr(container, "redis_client", None)

    # Token revocation store — created unconditionally (#767): both auth modes
    # revoke tokens (OAuth /revoke, refresh rotation, logout), and the
    # request-path check in AuthService must read the same store instance.
    token_revocation_store = create_token_revocation_store(
        settings,
        cache_client=redis_client,
    )
    container.token_revocation_store = token_revocation_store
    container._register_service("token_revocation_store", token_revocation_store)

    # Auth Service (JWT token operations; revocation via the shared store)
    auth_service = create_auth_service(token_revocation_store, settings)
    container.auth_service = auth_service
    container._register_service("auth_service", auth_service)

    # Organization Repository (create before the token generators, which resolve
    # the billing claim through it, and before TenantProvider, which resolves the
    # implicit org through it via constructor injection below). Org/team
    # *management* is the hosted admin composed module (ADR-010 D4); the core
    # keeps only the repository substrate.
    organization_repository = create_organization_repository()
    container.organization_repository = organization_repository
    if organization_repository:
        container._register_service("organization_repository", organization_repository)

    # How a mint learns who pays for the account (ADR-017 D5). One resolver for
    # both generators, so the two signing surfaces cannot come to disagree about
    # what an account's billing organization is. None under standalone, where no
    # organization row exists and the claim is correctly never minted.
    billing_organization_resolver = create_billing_organization_resolver(
        organization_repository
    )

    # The deployment's signing surface. Mode-aware and built once here, so the
    # answer to "which generator does this deployment sign with" has a single
    # home rather than one copy per consumer (#959).
    from faultmaven.modules.auth.domain.services.jwt_token_generator import (
        SigningKeyUnavailableError,
    )

    # Keys come from the auth service, which resolved them (value, path, or a
    # deliberately-selected development pair) — never resolved a second time.
    # Two resolutions mean two dev pairs in one process, and then the request
    # path rejects every token this generator mints.
    try:
        signing_generator = create_signing_token_generator(
            settings,
            token_revocation_store,
            auth_service,
            resolve_organizations=billing_organization_resolver,
        )
        container.signing_token_generator = signing_generator
        container._register_service("signing_token_generator", signing_generator)
    except SigningKeyUnavailableError as e:
        # (A DeploymentCoherenceError, #2705, is not caught: it ends composition.)
        # Where the deployment must not degrade this refuses the start (#3003).
        # Elsewhere the same misconfiguration breaks sign-in, which reports it
        # at the request the operator is looking at; named here so the cause
        # is in the startup log too, not only an absent service.
        logger.error("JWT signing key unavailable: %s", exception_log_name(e))
        unbuilt_where_must_not_degrade("The signing token generator", e, settings)
        signing_generator = None
        # Assigned, not left unset: every other service on this container is
        # read as an attribute somewhere, and an unset name raises
        # AttributeError where `None` reads as "absent" — the answer the
        # degrade path is trying to give. The OAuth path below assigns on both
        # branches for the same reason.
        container.signing_token_generator = None

    # User Service (Composition Root: dependencies injected via constructor).
    # Built even when there is no signing key (where the deployment may
    # degrade; elsewhere the start was refused above): user management, the admin
    # routes and registration have nothing to do with reset tokens, and taking
    # them down over a capability they never touch is the coupling this file
    # refuses for the OAuth generator a few lines below. The reset flow refuses
    # on its own, at its own entry points (#959).
    user_service = create_user_service(
        auth_service, signing_generator, redis_client, settings
    )
    container.user_service = user_service
    if user_service:
        container._register_service("user_service", user_service)

    # OAuth Service (if enabled)
    if settings.auth.oauth_enabled:
        logger.info("Registering OAuth service...")

        # Create OAuth code repository (cache layer only)
        oauth_code_repository = create_oauth_code_repository(
            settings,
            cache_client=redis_client,
        )
        container.oauth_code_repository = oauth_code_repository
        container._register_service("oauth_code_repository", oauth_code_repository)

        # Create JWT token generator (shares the deployment-wide revocation
        # store, so tokens revoked here are seen by the request-path check)
        try:
            jwt_token_generator = create_jwt_token_generator(
                settings,
                revocation_store=token_revocation_store,
                auth_service=auth_service,
                resolve_organizations=billing_organization_resolver,
            )
        except SigningKeyUnavailableError as e:
            # Where the deployment must not degrade, this refuses the start
            # (#3003). Elsewhere it is handled as the signing generator above,
            # not left to abort composition: everything registered after this
            # point — the tenant provider, the case service, the investigation
            # engine — is unrelated to OAuth, and taking the whole application down
            # with them turns one unusable auth mode into a CrashLoop. The
            # OAuth dependency answers 503 when the service is absent, which is
            # the failure the operator can act on.
            logger.error("OAuth JWT generator unavailable: %s", exception_log_name(e))
            unbuilt_where_must_not_degrade("The OAuth JWT generator", e, settings)
            jwt_token_generator = None

        container.jwt_token_generator = jwt_token_generator
        if jwt_token_generator:
            container._register_service("jwt_token_generator", jwt_token_generator)

        # Create OAuth service (uses user_store for dev-login compatibility)
        # Note: user_store is the same store used by dev-login authentication
        # This ensures OAuth can find users created via dev-login
        user_store = getattr(container, "user_store", None)
        if user_store and jwt_token_generator:
            oauth_service = create_oauth_service(
                settings,
                user_repository=user_store,  # Use user_store, not user_repo
                code_repository=oauth_code_repository,
                token_generator=jwt_token_generator,
            )
            container.oauth_service = oauth_service
            container._register_service("oauth_service", oauth_service)

            logger.info(
                "✅ OAuth service registered (cache: %s)",
                "Redis" if redis_client else "in-memory",
            )
        else:
            logger.warning(
                "OAuth service skipped (%s)",
                "no user_store available" if jwt_token_generator else "no signing key",
            )
    else:
        logger.info("OAuth service disabled (using dev-login mode)")

    # Enterprise Repository (create before TenantProvider; SingleTenantProvider
    # uses it for default-enterprise bootstrap).
    enterprise_repository = create_enterprise_repository()
    container.enterprise_repository = enterprise_repository
    if enterprise_repository:
        container._register_service("enterprise_repository", enterprise_repository)

    # Team Repository (create before TenantProvider; SingleTenantProvider uses
    # it to seed the default team row. Also the substrate for TeamService.)
    team_repository = create_team_repository()
    container.team_repository = team_repository
    if team_repository:
        container._register_service("team_repository", team_repository)

    # Tenant Provider (create after the Organization + Enterprise + Team
    # repositories, before CaseService)
    tenant_provider = create_tenant_provider(
        settings,
        enterprise_repository=enterprise_repository,
        team_repository=team_repository,
    )
    container.tenant_provider = tenant_provider
    if tenant_provider:
        container._register_service("tenant_provider", tenant_provider)

    # Team Service (KB team-scope resolution). Gated on multi-tenant mode —
    # None in standalone (team collaboration is a Cloud feature).
    team_service = create_team_service(
        tenant_provider, team_repository, enterprise_repository
    )
    container.team_service = team_service
    if team_service:
        container._register_service("team_service", team_service)

    # Share Repository (resource→scope visibility source of truth, ADR-013 §D4).
    # Created in both modes: the read allowlist resolves through it (empty in
    # standalone) and the KB write path creates share rows on team publish.
    share_repository = create_share_repository()
    container.share_repository = share_repository
    if share_repository:
        container._register_service("share_repository", share_repository)

    # Case Service. Tenant resolution is request-scoped (tenant_scope middleware
    # -> config.tenant_context contextvar), so no TenantProvider injection is
    # needed here; the service reads the bound enterprise at write time.
    case_service = create_case_service(
        case_repository,
        session_store,
        case_vector_store,
        settings,
        team_service=team_service,  # Case read allowlist: team-membership resolution
        share_repository=share_repository,  # Case read allowlist: share source (§D4)
        # The account store's directory read (ADR-020 D4/D5): driver
        # candidates and the creator/driver display names.
        account_reader=getattr(
            getattr(container, "user_store", None), "user_repository", None
        ),
        # The stores a case delete clears before the row (#1016).
        file_storage_service=container.get_service("file_storage_service"),
        redis_client=redis_client,
        deletion_records=container.get_service("deletion_records"),
    )
    container._register_service("case_service", case_service)

    # The driver releases (ADR-020 D3): leaving a team and deactivation hand a
    # driver's cases back to their creators through the case service. Bound
    # here because both services are built before it.
    if team_service is not None:
        team_service.bind_case_driver_release(case_service)
    user_service = getattr(container, "user_service", None)
    if user_service is not None:
        user_service.bind_case_driver_release(case_service)
        # An account that created cases cannot be deleted (#1923): the
        # deletion route asks the case service how many first.
        user_service.bind_case_creator_count(case_service)

    # Knowledge Service — writes through KnowledgeVectorStore and nothing else:
    # its add_documents refuses a KB chunk with no tenant stamp (#1168). With
    # no knowledge_vector_store the service indexes nothing (its no-store
    # exit).
    knowledge_vector_store = getattr(container, "knowledge_vector_store", None)
    knowledge_service = create_knowledge_service(
        knowledge_vector_store,
        container.get_service("sanitizer", required=True),
        container.get_service("tracer", required=True),
        container.get_service("llm_provider", required=False),
        redis_client,
        settings,
        share_repository=share_repository,
    )
    container._register_service("knowledge_service", knowledge_service)

    # Report Generation Service (TD-001: migrated from IReportStore to CaseRepository)
    lock_manager = getattr(container, "lock_manager", None)
    pii_redactor = getattr(container, "pii_redactor", None)
    report_generation_service = create_report_generation_service(
        case_repository=case_repository,
        lock_manager=lock_manager,
        pii_redactor=pii_redactor,
        settings=settings,
    )
    container.report_generation_service = report_generation_service
    if report_generation_service:
        container._register_service(
            "report_generation_service", report_generation_service
        )

    # Document-to-runbook conversion (#1722). Built here, before the engine
    # that calls it, instead of in the lifespan and late-bound afterwards:
    # none of its collaborators is the engine. Construction touches no I/O;
    # the lifespan still ensures its tables exist. A construction failure
    # leaves it None with the same warning the lifespan used to log, and
    # does not abort the registrations after it.
    try:
        from faultmaven.infrastructure.persistence.database import get_db_session
        from faultmaven.modules.knowledge.domain.services.conversion_service.service import (
            ConversionService,
        )

        conversion_service = ConversionService(
            llm_router=container.get_service("llm_provider"),
            db_session_factory=get_db_session,
            knowledge_service=knowledge_service,
            share_repository=share_repository,
            # Membership resolver for the team publish target (#854); absent
            # (standalone) -> team-scoped publish is refused.
            team_service=team_service,
            # The engine's sanitizer: every model call conversion makes is
            # redacted with it, as an investigation turn's is (#1901).
            sanitizer=container.get_service("sanitizer", required=True),
            # The verifier's display name for a verified runbook's
            # ``verified_by`` comes from their account row (#1924).
            account_reader=getattr(
                getattr(container, "user_store", None), "user_repository", None
            ),
            # A deleted draft's conversion traces (#2575).
            trace_eraser=llm_trace_eraser(settings),
        )
    except Exception as conv_err:
        logger.warning(
            "Document conversion service not available: "
            f"{exception_log_name(conv_err)}",
            exc_info=True,
        )
        conversion_service = None
    container.conversion_service = conversion_service
    if conversion_service:
        container._register_service("conversion_service", conversion_service)

    # Evidence service removed in storage redesign 2026-04 phase 2 (standalone path deletion).
    # Milestone Engine (with investigation tools for evidence searching).
    # Agent tools read evidence directly from case.evidence via case_repository.
    llm_provider = container.get_service("llm_provider")
    investigation_tools = _create_investigation_tools(
        container, knowledge_service=knowledge_service
    )

    # Dedicated DA provider for the directed-analysis tool loop (DA_PROVIDER),
    # resolved by the engine once per turn, never held across a reload.
    from faultmaven.container.providers.infrastructure import resolve_da_target

    # Sanitizer + Redis for case-scoped PII redaction at LLM boundary
    sanitizer = container.get_service("sanitizer", required=False)
    redis_client = getattr(container, "redis_client", None)

    # Runbook dedup KB for the engine's terminal-turn suggestion (fm#1030).
    # Injected explicitly — the engine used to probe
    # ``hasattr(knowledge_service, "runbook_kb")``, which was permanently
    # False, so dedup never ran. Bound to the collection the KB WRITER
    # writes (see create_runbook_dedup_kb); also the single instance the
    # report-recommendation route reads via ``container.runbook_kb``.
    runbook_kb = create_runbook_dedup_kb(
        knowledge_vector_store=getattr(container, "knowledge_vector_store", None),
        kb_chromadb_client=getattr(container, "kb_chromadb_client", None),
        admit=knowledge_service.admitted_generations,
    )
    container.runbook_kb = runbook_kb
    if runbook_kb:
        container._register_service("runbook_kb", runbook_kb)

    milestone_engine = create_milestone_engine(
        llm_provider,
        case_repository,
        investigation_tools=investigation_tools,
        da_target=resolve_da_target,
        sanitizer=sanitizer,
        redis_client=redis_client,
        runbook_kb=runbook_kb,
        knowledge_service=knowledge_service,
        report_service=report_generation_service,
        team_service=team_service,
        share_repository=share_repository,
        conversion_service=conversion_service,
    )
    container.milestone_engine = milestone_engine
    container._register_service("milestone_engine", milestone_engine)

    # Investigation Service
    preprocessing_service = container.get_service("preprocessing_service")
    # File storage was already constructed and registered in
    # register_infrastructure — retrieve the singleton here instead of
    # constructing a second instance. Centralizing construction in the
    # infrastructure layer ensures a single source of truth and correct
    # init ordering (Tier 2 in infrastructure.py consumes it before this
    # function runs).
    file_storage_service = container.get_service("file_storage_service")

    investigation_service = create_investigation_service(
        milestone_engine,
        case_repository,
        preprocessing_service,
        file_storage_service,
    )
    container.investigation_service = investigation_service
    container._register_service("investigation_service", investigation_service)

    # Session Service
    session_service = create_session_service(session_store, settings)
    container._register_service("session_service", session_service)

    # SSO login orchestration (cloud WorkOS AuthKit; ADR-015). Registered after
    # the session service because exchange mints a session; the JWT generator
    # was registered in the oauth block above (sso_configured implies oauth).
    sso_identity_provider = create_sso_identity_provider(settings)
    if sso_identity_provider:
        container._register_service("sso_identity_provider", sso_identity_provider)
        sso_login_service = create_sso_login_service(
            settings,
            identity_provider=sso_identity_provider,
            redis_client=redis_client,
            token_generator=container.get_service("jwt_token_generator"),
            session_service=session_service,
            # The consent side of ADR-017 D4 reaches the login path here, and
            # only here: the sign-up hook resolves the offers waiting for the
            # address that just signed in.
            team_service=team_service,
        )
        if sso_login_service:
            container._register_service("sso_login_service", sso_login_service)

    logger.info("✅ Service layer registered")
