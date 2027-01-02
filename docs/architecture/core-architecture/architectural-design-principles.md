# FaultMaven Architectural Design Principles

**Version**: 2.18
**Date**: 2026-11-16
**Status**: Active
**Related Documents**:

- [ADR-001: Monolith Evolution Strategy](../decisions/adr-001-monolith-evolution-strategy.md)
- [Module Organization Design](module-organization-design.md)

---

## Executive Summary

This document defines the **core architectural design principles** that guide FaultMaven's evolution from a battle-tested monolith to a modern, modular architecture.

### Core Philosophy

> **"Enforce what matters. Escape what you must. Sunset what you escape."**

These principles optimize for a small team (<15) building an AI-powered SRE tool. They prioritize debuggability over abstraction, and measurable outcomes over theoretical purity.

### The 14 Principles

| # | Principle | One-Line Rule |
|---|-----------|---------------|
| 1 | Deployment Agnostic | Infrastructure choices are deployment-time decisions, not code-time |
| 2 | Vertical Modules | Organize by domain; modules communicate via explicit contracts |
| 3 | Database Boundaries | Modules own their tables; no cross-module JOINs |
| 4 | Interface-Based Design | Protocols for swappable boundaries; concrete classes internally |
| 5 | Composition Root | All DI wiring in `bootstrap/composition.py`; services never touch container |
| 6 | Errors as Domain Concepts | Every module defines its exception hierarchy |
| 7 | Observability by Default | Correlation IDs, structured logs, traces on external calls; what a log line may hold |
| 8 | Boundary Enforcement | Import-linter enforces rules at build time; dead code is removed, not left behind |
| 9 | Test Safety Net | 70% code coverage floor, enforced by CI; AI evaluation benchmarks designed, not built (#2520) |
| 10 | Bounded AI Complexity | The milestone engine owns orchestration state; LLM adapters are stateless |
| 11 | Clean Moves, Not Rewrites | Move code to its correct location; don't rewrite during the move; don't leave the origin behind |
| 12 | Escape Hatches | Architectural exceptions are allowed but tracked, counted, and time-limited |
| 13 | One Owner per Fact | Every stored or stated fact has one writer, one point where it is written, and one end of life, recorded in the design |
| 14 | Bounded Execution | Every stated deadline names the mechanism that keeps it; work over user-controlled input runs where its deadline can stop it |

### Principle Hierarchy

```
CRITICAL (Violations block deployment)
├── 5. Composition Root
├── 6. Errors as Domain Concepts
└── 10. Bounded AI Complexity

IMPORTANT (Violations require documented exception)
├── 1. Deployment Agnostic
├── 2. Vertical Modules with Contracts
├── 3. Database Boundaries
├── 7. Observability by Default
├── 8. Boundary Enforcement
├── 11. Clean Moves, Not Rewrites
├── 13. One Owner per Fact
└── 14. Bounded Execution

RECOMMENDED (Apply judgment)
├── 4. Interface-Based Design
├── 9. Test Safety Net
└── 12. Escape Hatches
```

Principles 13 and 14 are IMPORTANT, not CRITICAL: parts of the system violate both today (the Status column of each one's Enforcement table), so "violations block deployment" would be false on the day it was written.

---

## Table of Contents

1. [Deployment Agnostic Architecture](#1-deployment-agnostic-architecture)
2. [Vertical Modules with Contracts](#2-vertical-modules-with-contracts)
3. [Database-Per-Module Boundaries](#3-database-per-module-boundaries)
4. [Interface-Based Design](#4-interface-based-design)
5. [Composition Root](#5-composition-root)
6. [Errors as Domain Concepts](#6-errors-as-domain-concepts)
7. [Observability by Default](#7-observability-by-default)
8. [Architectural Boundary Enforcement](#8-architectural-boundary-enforcement)
9. [Test Safety Net](#9-test-safety-net)
10. [Bounded Complexity for AI Integration](#10-bounded-complexity-for-ai-integration)
11. [Clean Moves, Not Rewrites](#11-clean-moves-not-rewrites)
12. [Escape Hatches](#12-escape-hatches)
13. [One Owner per Fact](#13-one-owner-per-fact)
14. [Bounded Execution](#14-bounded-execution)

---

## 1. Deployment Agnostic Architecture

### Principle

> **"Infrastructure choices are deployment-time decisions, not code-time constraints."**

FaultMaven Core must remain **agnostic to where it runs** (local dev, Docker, Kubernetes, serverless, bare metal). Infrastructure differences are expressed via **provider selection** and **configuration injection**, not code branching.

### Key Rules

| Rule | What it means in practice |
|------|----------------------------|
| ✅ **Single codebase & artifact** | One repository and one build artifact runs everywhere |
| ✅ **Business logic stays neutral** | No deployment-specific branching in services/domain/API handlers |
| ✅ **Provider selection is explicit** | Composition root chooses implementations from env selectors |
| ✅ **Operational neutrality** | Metrics/tracing/jobs are exposed as hooks; runtime decides exporters |
| ✅ **Fail-fast configuration** | Crash at startup if config is invalid (see below) |
| ❌ **No separate "local"/"cloud" packages** | No parallel app trees like `faultmaven/local/` or `faultmaven/cloud/` |
| ❌ **No infra coupling in business logic** | No direct vendor calls (S3/Redis/ChromaDB) from domain services |

### Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│                    Application Code                              │
│                                                                  │
│  Business logic uses interfaces only (no deployment branching)   │
│  • CaseService calls ICaseRepository                             │
│  • KnowledgeService calls IKnowledgeVectorStore                  │
│  • FileStorageService calls IFileStorageBackend                  │
└─────────────────────────────────────────────────────────────────┘
                              ▲
                              │ depends on interfaces
                              │
┌─────────────────────────────────────────────────────────────────┐
│                   Composition Root (main.py)                     │
│                                                                  │
│  Loads settings once, validates config, wires providers          │
│  • STORAGE_BACKEND=s3 → S3StorageBackend                        │
│  • VECTOR_STORAGE_TYPE=chromadb → ChromaVectorStore             │
│  • CHAT_PROVIDER=openai → OpenAIProvider                        │
└─────────────────────────────────────────────────────────────────┘
```

### Fail-Fast Configuration

```python
# bootstrap/lifespan.py's lifespan (called from main.py's app = FastAPI(lifespan=lifespan))
async def startup():
    settings = Settings()  # Pydantic validates types

    # Capability checks - crash with actionable message
    if settings.llm.chat_provider == "openai":
        if not settings.llm.openai_api_key:
            raise StartupError(
                "OPENAI_API_KEY required when CHAT_PROVIDER=openai. "
                "Set the key or use CHAT_PROVIDER=local for offline mode."
            )

    # Connectivity checks with timeout
    try:
        await asyncio.wait_for(
            verify_chromadb_health(settings.chromadb_url),
            timeout=5.0
        )
    except TimeoutError:
        raise StartupError(
            f"ChromaDB at {settings.chromadb_url} not reachable. "
            "Start an external ChromaDB server, or unset CHROMADB_URL "
            "to fall back to the local PersistentClient."
        )
```

**For an SRE Tool, This Is Non-Negotiable**: FaultMaven should never return 500s because Redis is down. If it can't do its job, it shouldn't start.

### Provider Examples

**Local preset** (Development / Self-Host):

```bash
CONFIG_PRESET=local

# Implied defaults:
DATABASE_URL=sqlite+aiosqlite:///./faultmaven.db
TENANT_PROVIDER=single
STORAGE_BACKEND=filesystem
VECTOR_STORAGE_TYPE=chromadb
TRACING_ENABLED=false
```

**Enterprise preset** (Production):

```bash
CONFIG_PRESET=enterprise

DATABASE_URL=postgresql+asyncpg://user:pass@postgres:5432/faultmaven
REDIS_URL=redis://redis:6379/0
VECTOR_STORAGE_TYPE=chromadb
CHROMADB_URL=http://chromadb:8000
STORAGE_BACKEND=s3
TENANT_PROVIDER=multi
OPIK_ENABLED=true
```

No preset sets metrics. Recording is `ENABLE_METRICS` and exposition is `METRICS_EXPORTER`, both default off, outside the presets (see §7).

**Key Insight**: Both configurations run the **SAME codebase** with **ZERO conditional logic** in business services.

---

## 2. Vertical Modules with Contracts

### Principle

> **"Organize code by domain capability. Modules communicate only through explicit contracts."**

Instead of organizing by technical layer (controllers, services, repositories), organize by **domain capability** (auth, case, knowledge, evidence, agent).

**Important**: Vertical slicing applies **only to business domains**, not to all modules. Cross-cutting infrastructure (logging, observability, LLM providers, storage backends) should remain horizontal layers.

**Minimum Criteria for Vertical Modules**: A module is vertical if and only if it meets ALL THREE criteria:
1. ✅ Owns domain data (database tables representing business entities)
2. ✅ Implements business logic (business rules and domain constraints)
3. ✅ Represents a domain capability (distinct business capability)

See [Module Organization Design](module-organization-design.md) for detailed criteria, examples, and edge case handling.

### Before: Horizontal Layering

```
faultmaven/
├── api/v1/routes/           # All API routes together
├── services/                # All services together
├── infrastructure/          # All infrastructure together
├── models/                  # All models together
└── utils/                   # All utilities together
```

**Problem**: Changes to "add case sharing" require touching files across 4-5 directories.

### After: Vertical Modules

```
faultmaven/
├── modules/
│   ├── auth/
│   │   ├── contracts.py      # ← Public interface (DTOs, protocols)
│   │   ├── api/              # Auth endpoints
│   │   ├── domain/           # Auth business logic (PRIVATE)
│   │   └── infrastructure/   # Auth persistence (PRIVATE)
│   │
│   ├── case/
│   │   ├── contracts.py      # ← What case module EXPOSES
│   │   ├── api/
│   │   ├── domain/
│   │   └── infrastructure/
│   │
│   ├── knowledge/
│   │   ├── contracts.py
│   │   ├── api/
│   │   ├── domain/
│   │   └── infrastructure/
│   │
│   └── ...
│
├── _shared/                  # Cross-cutting utilities (NOT business logic)
│   ├── exceptions.py
│   └── logging.py
│
└── core/                     # Shared infrastructure
    ├── container/            # DI wiring
    └── interfaces/           # External provider protocols
```

### The Contract Rule

```python
# ✅ ALLOWED: Import from contracts
from faultmaven.modules.case.contracts import CaseDTO, ICaseRepository

# ❌ FORBIDDEN: Import from internal domain
from faultmaven.modules.case.domain.models.case import Case
```

### When to Use Vertical Slicing

Vertical slicing should be applied to modules that meet **ALL THREE** minimum criteria:

1. ✅ **Own domain data** - Have database tables representing business entities
2. ✅ **Implement business logic** - Enforce business rules and domain constraints
3. ✅ **Represent domain capability** - Distinct business capability

**Examples of Vertical Modules**: `auth/`, `case/`, `knowledge/` (3 modules verified against schema)

**Note**: `evidence/`, `agent/`, and `report/` are **Domain Services** (implement business logic but don't own data). See [Module Organization Design](module-organization-design.md) for schema-verified classification.

**Important**: All vertical modules are **structural peers** (equal structure, equal status). Vertical modules CAN depend on other vertical modules via contracts - high fan-in does NOT change categorization. See [Module Organization Design](module-organization-design.md#vertical-modules-peer-status-and-dependencies) for details.

### When to Keep Horizontal

Components should remain horizontal when they fail **ANY** of the three criteria above. Common patterns:

1. ❌ **No domain data** - Only technical state or no state
2. ❌ **No business logic** - Only technical integration
3. ❌ **No domain capability** - Provides technical capability, not business capability

**Examples of Horizontal Infrastructure**: `infrastructure/llm/`, `infrastructure/logging/`, `infrastructure/observability/`, `infrastructure/storage/`

For complete recommendations, examples, and edge case handling, see [Module Organization Design](module-organization-design.md).

### Benefits

1. **Reduced Cognitive Load**: Developers understand one domain at a time
2. **Clear Ownership**: Each module has defined boundaries
3. **Independent Development**: Teams work on modules in parallel
4. **Easier Testing**: All aspects of a feature are co-located
5. **Future Extraction**: Modules can become microservices if needed

---

## 3. Database-Per-Module Boundaries

### Principle

> **"Modules own their tables. Cross-module data flows through services, not JOINs."**

This table rule is the relational case of [Principle 13.1](#13-one-owner-per-fact); every other store has its row in the [store registry](../data-and-storage/store-registry.md).

### Table Naming Convention

Tables are named after the business entity they store. Module-name prefixes are **not** required — the live schema uses unprefixed names for the primary entity of a module (`users`, `cases`, `evidence`, `reports`, `knowledge_items`) and semantic prefixes only to disambiguate sub-entities or related collections (`case_messages`, `case_actions`, `case_entities`, `oauth_authorization_codes`).

```sql
-- Auth module (user domain)
users, organizations, organization_members, roles, permissions,
role_permissions, teams, team_members, user_audit_log,
oauth_authorization_codes
-- Note: auth sessions live in Redis (FakeRedis local, real Redis cloud)
-- via RedisSessionStore — there is no SQL `sessions` table.

-- Case module (case domain — owns evidence, reports)
cases, case_messages, case_actions, case_tags,
evidence, hypotheses, solutions, uploaded_files,
reports

-- Knowledge module (conversion jobs and drafts by the #2396 ruling)
knowledge_items, conversion_jobs, conversion_drafts

-- Infrastructure-layer (not a domain module)
config_overrides
```

**Source of truth:** `faultmaven/infrastructure/persistence/models.py`. The ER diagram (`docs/architecture/data-and-storage/er-diagram.md`) is regenerated from these models. See [Deployment-Aware Schema Strategy](https://github.com/FaultMaven/faultmaven-doc-internal/blob/main/architecture/deployment-schema-strategy.md) for the per-table applicability matrix and dialect policy.

### Cross-Module Data Access

```python
# ❌ WRONG: Report module queries case tables directly
async def generate_report(case_id):
    case = await db.execute("SELECT * FROM cases WHERE case_id = ?", case_id)

# ✅ RIGHT: Report module calls case repository via contract
async def generate_report(case_id):
    case = await self.case_repo.get(case_id)
```

### Preventing N+1 Problems

When modules can't JOIN, naive implementations create N+1 patterns. **Contracts must include bulk methods**:

```python
# modules/case/contracts.py
class ICaseRepository(Protocol):
    """Public contract for cross-module case access."""

    async def get(self, case_id: str) -> CaseDTO:
        """Single case lookup."""
        ...

    async def get_by_ids(self, case_ids: list[str]) -> list[CaseDTO]:
        """Bulk lookup - prevents N+1."""
        ...

    async def list_for_user(
        self,
        user_id: str,
        limit: int = 100,
        cursor: str | None = None,
    ) -> PaginatedResult[CaseDTO]:
        """Paginated query - prevents unbounded results."""
        ...
```

```python
# ❌ N+1 ANTI-PATTERN
async def generate_bulk_report(case_ids: list[str]):
    cases = []
    for case_id in case_ids:  # 100 cases = 100 queries
        cases.append(await case_repo.get(case_id))

# ✅ BULK PATTERN
async def generate_bulk_report(case_ids: list[str]):
    cases = await case_repo.get_by_ids(case_ids)  # 1 query
```

### Contract Design Rules

1. Every entity query contract includes a bulk variant
2. List endpoints are always paginated (no unbounded `get_all()`)
3. Contracts expose filtering to push predicates to the owning module

---

## 4. Interface-Based Design

### Principle

> **"Depend on abstractions for external boundaries. Use concrete classes internally."**

### When to Use Protocols

| Component | Multiple Implementations? | Use Protocol? |
|-----------|---------------------------|---------------|
| LLM providers | Yes (9 providers: Anthropic, OpenAI, Gemini, Fireworks, Groq, HuggingFace, Cohere, OpenRouter, Local Ollama/vLLM) | ✅ Yes |
| Vector stores | No (one class per store; PersistentClient or HttpClient is the injected client, not a second implementation) | KB only: `IKnowledgeVectorStore`, which `KnowledgeService` is typed against (#2284). No generic vector-store protocol (#1782) |
| Storage backends | Yes (S3, filesystem) | ✅ Yes |
| Session stores | Yes (Redis, FakeRedis) | ✅ Yes |
| Module contracts | Yes (for cross-module calls) | ✅ Yes |
| CaseService | No (one implementation) | ❌ No |
| ReportGenerator | No (one implementation) | ❌ No |

### IDE Navigation Rule

If "Go to Definition" takes you to a Protocol instead of real code, ask: **"Will this ever have two implementations?"** If no, delete the Protocol.

### Key Interfaces

| Interface | Purpose | Implementations |
|-----------|---------|-----------------|
| `ILLMProvider` | LLM integration | Anthropic, OpenAI, Gemini, Fireworks, Groq, HuggingFace, Cohere, OpenRouter, Local (Ollama/vLLM) |
| `IKnowledgeVectorStore` | Knowledge-base search and writes (one collection, every scope) | `KnowledgeVectorStore` over ChromaDB |
| `ISessionStore` | Session management | Redis (cloud), FakeRedis (local) |
| `IFileStorageBackend` | File storage | S3, filesystem |
| `ICaseRepository` | Cross-module case access | SQLite, PostgreSQL hybrid, sessionless variants |

---

## 5. Composition Root

### Principle

> **"All dependency wiring happens in one place. Services never resolve their own dependencies."**

This is the **most critical principle**. Services must be pure—they receive dependencies via constructor, never via container lookup.

### ❌ Anti-Pattern: Service Locator

```python
# WRONG: Service pulls its own dependencies (hidden global state)
class CaseService:
    def __init__(self):
        self.auth = ServiceLocator.get(IAuthService)  # Hidden dependency!
        self.repo = ServiceLocator.get(ICaseRepository)
```

**Problems**:
- Dependencies are hidden (not visible in constructor)
- Hard to test (must mock global container)
- Circular dependencies surface at runtime, not startup

### ✅ Correct: Composition Root

```python
# bootstrap/composition.py - ALL wiring happens here: _wire_composition_root,
# called from compose_application, which bootstrap/lifespan.py calls
async def startup():
    # Create infrastructure
    redis_store = RedisSessionStore(settings.redis_url)
    case_repo = PostgresCaseRepository(db_session)
    auth_service = AuthService(token_store=redis_store)

    # Wire services with explicit dependencies
    case_service = CaseService(
        auth=auth_service,
        repo=case_repo,
    )

    # Attach to app state for route access
    app.state.case_service = case_service


# modules/case/domain/services/case_service.py - NO container knowledge
class CaseService:
    def __init__(self, auth: IAuthService, repo: ICaseRepository):
        self.auth = auth  # Injected, not resolved
        self.repo = repo
```

### Benefits

- Unit tests run 10x faster (no global container to reset)
- Dependency graph is visible in one file
- Circular dependencies surface at startup, not runtime
- Constructor signatures are the complete dependency manifest

### Startup: refuse, or degrade knowingly

Wiring can fail, and a half-wired application is not a degraded feature — it is
a route that 500s on first use, or a gate that never runs, behind a `/health`
that still answers `healthy`. The composition root therefore separates *doing
the wiring* from *deciding whether a failure is survivable*:

| Function (`faultmaven/bootstrap/composition.py`) | Responsibility |
|---|---|
| `_wire_composition_root(app, settings)` | Container init, bootstrap, the RLS role gate, and the whole `app.state` cascade. Raises on failure; decides nothing. |
| `compose_application(app, settings)` | The one decision: refuse the boot, or continue with a warning. |

**One predicate decides, everywhere**: `settings.must_not_degrade` —
`DEPLOYMENT_MODE=cloud`, or any deployment declaring `ENVIRONMENT=production`.
Both composition gates — the DI container's refusal and the composition root —
key on it, so "must not degrade" has one meaning and one spelling. (Gates that
express a *capability* requirement rather than a degradation policy stay on
`is_cloud`: a shared Redis and an external ChromaDB are cloud requirements, and
standalone runs in-process FakeRedis (`fakeredis_or_fail`) and a local ChromaDB
client (`local_chroma_or_fail`, #901) by design at any `ENVIRONMENT` when its
settings name no server or `SKIP_SERVICE_CHECKS=true` skips it. Otherwise a named
server that cannot be used at startup is refused in every mode, #3582.)

A container factory that catches its own construction failure hands it to this
predicate at its wiring line (`unbuilt_where_must_not_degrade`,
`container/providers/refusal.py`): a service the deployment configured that
cannot be constructed refuses the start with `RequiredServiceConstructionError`
where the deployment must not degrade. The services without which no request
of their kind can be served refuse the start in every mode, standalone
included; among them are the case service (#2103), the milestone engine and the
investigation service, its turn cap included (#3003).
No implementation the deployment did not configure is served in a configured
one's place, except where a capability gate above allows it. In
`container/providers/`, `_container_impl.py` and
`bootstrap/composition.py`, every `except` arm that can complete without
raising is listed with its class and reason in the allowlist of
`tests/unit/architecture/test_factories_do_not_swallow_construction_3003.py`.

- **Must not degrade** → startup raises `RuntimeError`, uvicorn exits, the pod
  CrashLoops and the Kubernetes rollout rolls back.
- **Anywhere else** → the failure is logged and the application serves what it
  has. A self-hosted instance missing an optional service is still useful to
  its single user, who can read the log.

`RuntimeError` is the terminal channel: the container's refusal, the bootstrap
failure and the RLS role gate raise it, and both entry points — the web
lifespan and `jobs/run.py` — treat it as fatal in *every* mode, because the
callee has already decided the boot cannot continue.

Genuinely optional services (the conversion service, the query classification
engine) say so at their own wiring line and fall back to `None`. There is no
blanket `except` around the cascade: "optional service absent" is a claim a
specific line makes, not something inferred from an exception reaching a
catch-all.

Under pytest the container raises instead of returning uninitialized, so a
composition failure names itself rather than re-surfacing as an unrelated
assertion in a later test; `initialize(allow_degraded=True)` opts a test back
into the lenient path without weakening the mode gate.

*Rejected alternative*: gating on `ENVIRONMENT` alone. Cloud overlays run
`ENVIRONMENT=staging`, so that gate reads "not production" and serves a partial
API exactly where the guarantee is needed.

The same rule holds for input: **a detector over user text states its domain
and its behaviour outside it**, so a reading of text no format accepts is a
stated degradation, not an acceptance bar (the secret finder's:
`case-scoped-pii-redaction.md` §"The Secret Finder").

---

## 6. Errors as Domain Concepts

### Principle

> **"Services raise typed domain exceptions. Infrastructure errors are wrapped in domain terms. The API layer translates domain exceptions to HTTP responses centrally."**

### Shared Exception Hierarchy

FaultMaven roots every exception in a single shared hierarchy in
[`faultmaven/exceptions.py`](../../../faultmaven/exceptions.py) (base
`FaultMavenException` plus the shared cross-cutting types below). Each
module then defines its own domain exceptions that inherit from that
shared base — e.g. `CaseException(FaultMavenException)` in
[`modules/case/exceptions.py`](../../../faultmaven/modules/case/exceptions.py)
and `KnowledgeException(KnowledgeBaseException)` in
[`modules/knowledge/exceptions.py`](../../../faultmaven/modules/knowledge/exceptions.py).
Modules do not create *parallel* hierarchies rooted at their own base
class: every domain exception ultimately derives from
`FaultMavenException`, so the API layer can translate them to HTTP
responses centrally.

```python
# faultmaven/exceptions.py (excerpt)
class FaultMavenException(Exception): ...
class ServiceError(FaultMavenException): ...
class NotFoundError(ServiceError): ...        # 404
class ConflictError(ServiceError): ...        # 409
class ValidationException(FaultMavenException): ...    # 422
class PermissionDeniedException(FaultMavenException): ...  # 403
class ServiceException(FaultMavenException): ...        # 500
```

### Wrapping Infrastructure Errors

```python
# modules/case/infrastructure/repository.py
async def get_case(self, case_id: str) -> Case:
    try:
        result = await self.db.fetch_one(...)
    except DatabaseError as e:
        # Wrap infrastructure error in domain terms
        raise ServiceException(f"Failed to retrieve case: {e}") from e
    if not result:
        raise NotFoundError(resource_type="case", resource_id=case_id)
    return Case.from_row(result)
```

### API Layer Translation

Translation is centralized in
[`api/exception_handlers.py`](../../../faultmaven/api/exception_handlers.py)
— each domain exception type is registered once with FastAPI and maps
to a known HTTP shape across every route. Routes do not catch and
translate domain exceptions individually. See the [exception
contract specification](../specifications/exception-contract.md) for
the full status-code mapping, response-body shapes, and the
recommended route pattern.

---

## 7. Observability by Default

### Principle

> **"Structured logs with correlation IDs. Traces on every external call. Metrics with consistent naming."**

A trace that holds a prompt or a response is customer content, with the case-data obligations wherever it is stored ([ruling on #2616](https://github.com/FaultMaven/faultmaven/issues/2616#issuecomment-6716225805)); its row is in the [store registry](../data-and-storage/store-registry.md). Producing traces stays a core duty.

### Correlation ID Middleware

```python
@app.middleware("http")
async def correlation_middleware(request, call_next):
    correlation_id = request.headers.get("X-Correlation-ID", str(uuid4()))
    structlog.contextvars.bind_contextvars(correlation_id=correlation_id)
    response = await call_next(request)
    response.headers["X-Correlation-ID"] = correlation_id
    return response
```

### Structured Logging

```python
# All logs include context automatically
logger.info("investigation_started",
    case_id=case.id,
    phase="initial_triage",
    llm_provider=provider.name
)
# Output: {"event": "investigation_started", "case_id": "...", "correlation_id": "..."}
```

### Metric Naming Convention

```
faultmaven_{module}_{operation}_{unit}

Examples:
faultmaven_case_investigation_started_total
faultmaven_function_duration_seconds
faultmaven_knowledge_search_results_count
```

### Key Rules

**One switch, one path.** Every first-party collector, of every type, is created through the metrics shim. The shim returns a real collector only when `ENABLE_METRICS` is `true` and `prometheus_client` imports, and a no-op otherwise. It reads `ENABLE_METRICS` from the environment when a collector is created. The one dotenv loader, `load_settings_dotenv`, fills the environment before any module that creates a collector is imported, so `.env` sets the switch in both run modes. No other variable switches recording. `METRICS_EXPORTER` selects how recorded metrics are exposed (`prometheus_http` mounts `/metrics`; the default is `none`). It switches no collector. Both are needed to scrape.

**Every label is bounded by code or by operator configuration.** A label's values are declared with the collector, and tied by a test to the code that produces them, or bounded by configuration. A request-supplied identifier is mapped onto the bounded set first: a client id onto the configured clients plus `unknown`. A value outside the set raises under tests. In production it is recorded as `other` and logged once per collector and value; the line names the collector, the label and the value's length, never the value. Every declared set also holds `other`. A closed counter's combinations are created at 0; one with more than 100 is declared `sparse`, with a reason, and its series start at their first use. A traced function's name is declared by the code that opens the trace, and a trace name built at run time is recorded as `other`. The collectors that still leave a label open say why in `lazy_labels`, until [#2749](https://github.com/FaultMaven/faultmaven/issues/2749) bounds them; a new one is not allowed. A collector with no writer is removed.

**What a log line may hold.** The server log goes to the operator's log pipeline, outside the tenant boundary (the Logs row of the [store registry](../data-and-storage/store-registry.md)). Six rules govern every output in the outputs table below ([ruling on #2886](https://github.com/FaultMaven/faultmaven/issues/2886#issuecomment-6947540305)); that table and the Enforcement rows say which are kept today:

1. **What a line holds.** A log line holds operational metadata: identifiers, counts, lengths, durations, states, class names, and literals our code wrote. A message that interpolates an exception's text, a payload, or a user-supplied value is not metadata. A first-party exception contributes its class and its `error_code` ([exception contract](../specifications/exception-contract.md)), not its message, because its message may embed a third party's value (the pattern #2868 fixed). An operator command's refusal prints its own first-party refusal sentence whole through `refusal_text` (`cli/_refusal.py`), which returns an exception's message only when its exact class is on its audited list and names any other exception by class: a refusal class is audited when its every message is built from literals, the command's arguments and identifiers our code holds. `refusal_text` is a safe form only at a print's argument position in a file under `cli/`, and inside an audited refusal's construction anywhere; its result held in a name, or passed to a log call, is the exception's text. A class whose `str()` `exit_refusing` prints (`RootSetRefusal`, `DatabaseUrlWhitespaceError`, `NonPersistentDatabaseError`) is held to the same construction rule, and `exit_refusing` prints only such a refusal, a literal, or `pg_url_refusal`'s keys ([ruling on #2889](https://github.com/FaultMaven/faultmaven/issues/2889#issuecomment-7089168215)).

   **Who decides.** A value from outside our code (a client's request, the model's reply, another service's answer, or a stored copy of one) is on a line only as what our code resolved it to: a member of a set our code declares, an id of a shape we mint or of the grammar declared for the service that minted it, or a number, time or address our code parsed. The code that resolves the value decides, once, before the first line that names it, and the metric label and the log line use that result. A value not yet resolved, or refused, is named by its kind and its length. Free text has no resolved form (rule 3). An operator's setting is not an outside value: a line may hold its name and value, never a credential (rule 2), and a database URL only through `describe_database_url`.

2. **No credential value, at any level.**
3. **No case content, at any level, DEBUG included.** Case content is evidence text, a question or search query, a case or runbook title, a prompt, or a model's reply. A line names the content's identifier and length instead.
4. **An exception renders as frames and class names only.** It is rendered as `exception_frames` (`utils/exception_name.py`) renders it: each link's class, then its frames, never a message. It follows `__cause__` and unsuppressed `__context__`, descends into `ExceptionGroup` members (`api/protection.py:403` raises one) as `traceback` caps it (15 members, 10 groups deep, the rest counted; a member already shown is listed as shown above), and drops `__notes__`. For an `exc_info` tuple, the head link's frames are the tuple's traceback. A JSON line holds the render under `frames`, the field `log_error` and the logging policy write, and a caller's own `frames` wins over `exc_info`; a console line shows it as its stack block. An exception value in a log call's fields renders as its class chain where the chain reaches it, and only there ([ruling on #2888](https://github.com/FaultMaven/faultmaven/issues/2888#issuecomment-6971596188)):
   - a top-level field (`error=e`, a stdlib `extra={"e": e}`, a native structlog event that is itself an exception), and a value of the `extra` dict a line carries, one level down, where the chain nests a caller's field that collides with a formatter key;
   - under JSON, an exception the encoder reaches: an item of a `list` or `tuple`, or a `dict` value, at any depth, subclasses included whatever their `__repr__`, since the encoder serializes them item by item.

   Anything else renders through a repr, an exception inside it included: under JSON, an object the encoder cannot serialize (a `set`, a `deque`, a dataclass, any other object); under the console renderer, every container. On the stdlib path the event is the record's message, `record.getMessage()`, so `logging.getLogger(...).error(e)` writes `str(e)`: that is rule 1's message channel (S3, #2889), not a field. A record the renderer cannot render is not written: under JSON, a key `json.dumps` refuses (anything but a `str`, `int`, `float`, `bool` or `None`, such as an exception, a tuple, a UUID or a date) or a circular reference; under either renderer, a repr that raises, or a stdlib record whose `%` arguments do not format (a native structlog event's are interpolated in the logger's chain, so a call such as `get_logger(...).error("ev %s %s", "x")` raises `TypeError` at the call site instead). `logging`'s `handleError` then writes the failure's own traceback, whose exception message is in every dump (a repr that raises prints its message), and the record's message and arguments (for a native structlog event, its whole event dict), or, when a repr in them raises too, "Unable to print the message and arguments - possible formatting error.", to stderr, unredacted and outside the chain. Every handler of the chain replaces it (`ChainStreamHandler.handleError`, `infrastructure/logging/config.py`), and so does `logging.lastResort`'s: one fixed line naming the failure's class and the record's logger, nothing from the record (#2898). Keeping an exception the chain does not reach off the line is rule 1's, at the call site (S3, #2889), as is a message that interpolates the exception's text. Chains stay intact: `from None` is not how a site satisfies this rule, because `modules/agent/tools/base.py` reads the cause chain. A line that logs an unexpected failure before the request is answered with a 5xx carries that exception's frames (`exc_info`), rendered as this rule states ([ruling on #2886](https://github.com/FaultMaven/faultmaven/issues/2886#issuecomment-7076327952)).
5. **One chain for every output.** Every output in the outputs table renders by serializing the record through one chain, never by pasting text into a template. The redactor runs last on every output. The worker child forwards a logged exception as frames, not text. Any output left out of the table is listed with its reason.
6. **The redactor is defence in depth, not the control.** The credential names and forms it blanks are the redactor table below, and extending that table is a design edit, not a per-issue ruling.

**The outputs.** Every output a log line leaves by, and whether it keeps the rules today; an output that does not names the stage that brings it in, or is excluded with its reason. Paths are `faultmaven/` relative unless they start with `alembic`.

| Output | Configured at | In the chain today | Stage |
|---|---|---|---|
| The API process, uvicorn included | `infrastructure/logging/config.py`: `build_log_formatter` (`ProcessorFormatter`: `exc_info_as_frames`, `exceptions_as_class_chains`, the redactor last) on the root handler; uvicorn through `server.py`'s `log_config=None` | The exception's render, yes: frames on the traceback channel, class chains in fields as far as rule 4 states. A message that carries `{e}` is the message channel | Render delivered: S2a, #2888; message channel delivered: S3, #2889 |
| The startup migration's subprocess | `bootstrap/data_init.py`'s `run_alembic_migrations` spawns `fm-migrate` (`cli/migrate.py`) with stderr inherited, the child's own chain; its stdout is counted and dropped. `fm-migrate` gates on `DATABASE_URL` alone, as `alembic/env.py` does, never on the whole settings. The parent logs the exit code and the byte count, and its `RuntimeError` names the exit code alone | Yes | Delivered: S2b, #2888 |
| The maintenance jobs | `jobs/run.py`'s `setup_logging`: `install_log_handler` (`infrastructure/logging/config.py`), the API's `build_log_formatter` on stdout, JSON or console by the log format alone (`LOG_FORMAT`, else `LOG_OUTPUT_FORMAT`, as the API reads it); the API's `get_logger` in a job adds no second handler. `install_log_handler` also configures structlog (`configure_structlog_chain`, the API's call), so a structlog event is a chain line with its fields, and installs the process outputs below; `main` installs them as its first statement | The render and the serialization, yes: the API's chain. `jobs/run.py:508`'s `"Job failed: {exception_log_name(e)}"` names the exception by class (the message channel, switched in S3h) | Render delivered: S2a, #2888; message channel: S3h, #2889 |
| A job's error `print` | `jobs/run.py:745`: `print(f"Error: {exception_log_name(e)}")` to stderr | Yes. It names the exception by `exception_log_name` (rule 1) | Delivered: S3h, #2889 |
| The alembic migration Job | `alembic/env.py`: `install_log_handler` on stderr, the API's chain; `alembic.ini` sets the levels only | Yes. A migration's uncaught exception reaches the chain's `sys.excepthook` (`install_log_handler` installs it) | Records delivered: S2a, #2888; the hook: S2b, #2888 |
| Alembic's `CommandError` under `fm-migrate` | `cli/migrate.py` calls `alembic.command.upgrade` itself, so a `CommandError` is an uncaught exception: the hook renders its class and frames, exit 1 | Yes | Delivered: S2b, #2888 |
| The `alembic` CLI | `alembic.util.err` prints `FAILED: <str(e)>` to stdout and logs the same text | No | Excluded: the third-party CLI owns its print and its log line. For the migration Job, until its command runs `fm-migrate` (a follow-up on #2886, after this image ships); for developer use, permanently |
| The worker child's forwarded records | `infrastructure/worker_process.py`: `_Forward` and `serve`'s failure record send `exception_frames` as their own element; the parent re-logs each record through the API chain with it as `frames` | The render, yes. | Render delivered: S2a, #2888; its readers log no failure text: S3b, #2889 |
| The worker child's stderr | piped: `infrastructure/worker_process.py`'s `run` drains it in fixed-size chunks and keeps none of it (the child points its fd 1 at it). After the reap one record logs the byte count and the exit code: INFO on an end with its result or exit 0, WARNING on any other | Metadata only | Delivered: S2b, #2888 |
| Tracebacks printed or pasted | `container/providers/services.py`'s five repository warnings and `_container_impl.py`'s critical initialization error log `exc_info`, no longer `print_exc()` or `format_exc()` text | The render, yes. The `{e}` in the five warnings and in `_container_impl.py:166`'s `"DI Container initialization failed: {e}"` is the message channel | Render delivered: S2a, #2888; message channel delivered: S3, #2889 |
| An image launched through the `uvicorn` CLI rather than `run_server` | the CLI cannot set `log_config=None`, so uvicorn installs its own handlers; `install_process_outputs` (`infrastructure/logging/process_outputs.py`), run by the launcher, by `faultmaven.asgi:create_app` and by the API worker's chain, removes the handlers on `uvicorn`, `uvicorn.error` and `uvicorn.access`, and `uvicorn.access` stays off (it does not propagate) | Yes. Residual: a CLI-launched supervisor (several workers, or the reloader) imports nothing of ours, so its process start and stop lines are uvicorn's. No shipped launch path uses the CLI (`Dockerfile:154`, `scripts/faultmaven-dev.sh:284`) | Delivered: S2b, #2888 |
| uvicorn's supervisor and its worker children | `run_server` installs the process outputs as its first statement, so a supervisor of several workers or the reloader has them. Each child calls `faultmaven.asgi:create_app` (`run_server`'s core app, a factory: `factory=True` for it alone), which installs them and then imports `faultmaven.main`; a failure there is one CRITICAL record with frames and `SystemExit(1)`, which `multiprocessing` exits on without printing | Yes. Residual: a child's exception outside the app's import (uvicorn's own) is printed by `multiprocessing`; a launch of another app string (the Cloud image's) has its children covered from that app's import on | Delivered: S2b, #2888 |
| Records emitted before logging is configured | `logging.lastResort`: `faultmaven/__init__.py` installs `_last_resort.py`'s `LastResortHandler`, the chain's JSON formatter on stderr at WARNING, so every process that imports `faultmaven` has it. It imports the chain before it takes its lock; a record logged while it renders, one it has no formatter for, or a render that fails, is a fixed line | Yes | Delivered: S2b, #2888 |
| A record a handler cannot render | `logging`'s `handleError`, replaced on every handler of the chain (rule 4) | A fixed line: the failure's class and the logger | Delivered: S2b, #2898 |
| The uncaught-exception hooks | `sys.excepthook` (CRITICAL), `threading.excepthook` and `sys.unraisablehook` (ERROR), each one record with `exc_info`, installed by `install_process_outputs` at process entry while the hook is the interpreter's default (a test runner's or a debugger's stands). `KeyboardInterrupt` goes to the default hook; an unraisable's object is never written. So an uncaught error in the launcher, a job or an `fm-*` command shows the operator its class and frames, with no reason text. Where our code refuses with a remedy, it logs the remedy first, at ERROR, as a fixed literal with no interpolated count, path or value: migrations 005, 007, 008, 013, 018 and 022, `alembic/env.py` for a statement row-level security or a missing privilege refuses (SQLSTATE 42501), `LocalJwtSecretError`, and a settings failure (`get_settings`). The refusal of an unusable Redis or ChromaDB (`StoreUnavailableError`) is logged the same way by the DI container, with the setting's name, the server's address, and the preset's name and the failure's class where they apply | Yes; a hook whose logging fails writes a fixed line | Delivered: S2b, #2888 |
| `warnings` | `warnings.showwarning`, installed the same way: the category's class, the file and the line, never the message. A call with a `file`, and a warning `catch_warnings(record=True)` records, go to the original | Yes | Delivered: S2b, #2888 |
| asyncio's default exception handler and Starlette's lifespan failure | a filter on the `asyncio` and `uvicorn.error` loggers keeps a message's first line: it drops the `future:` and `handle:` reprs (and a callback's repr, from "Exception in callback"), and the `traceback.format_exc()` Starlette pastes into a lifespan failure. `bootstrap/lifespan.py` logs a startup or a shutdown failure with `exc_info` first, so its frames are on the line | Yes | Delivered: S2b, #2888 |
| A third party's own handlers | `sweep_own_handlers` (`infrastructure/logging/process_outputs.py`), at process entry, after the embedding model loads (`infrastructure/model_cache.py`) and at the end of the API's startup: every logger's handler but the chain's and a `NullHandler` is removed, and that logger propagates (`uvicorn.access` excepted). `infrastructure/observability/opik_sdk.py` strips `opik`'s and `sentry_sdk.errors`' where it imports opik. `DATABASE_ECHO` sets the `sqlalchemy.engine` logger's level instead of `echo=`, which added SQLAlchemy's stdout handler | Yes. Residual: a handler a library adds after the last sweep, in a job or a command | Delivered: S2b, #2888 |
| structlog in a process the chain has not configured | `install_log_handler` and the API's chain both call `configure_structlog_chain` | Yes. Residual: an event emitted before any install goes to structlog's default `PrintLogger` on stdout | Delivered: S2b, #2888 |
| `fm-*` commands run in a pod | each command module imports `cli/_log_chain.py` before its own imports, which installs the process outputs, and its `main` calls `install_command_logging` first: the chain on stderr (stdout is the operator's). Their `print` calls in `cli/` | Yes. A `print` names an exception by `exception_log_name`, or prints an audited refusal's sentence through `refusal_text` (rule 1) | Records: S2b, #2888; `print` delivered: S3i, #2889 |
| `SystemExit` with a string | the interpreter prints a non-integer exit code to stderr itself, outside every hook: `main.py`'s `__main__` guard, a literal, and `multiprocessing`'s exit of a child with one | Yes for ours: the census finds no exit whose code may be text (a fixed refusal, `exit_refusing`'s shape, or a logged literal) | Delivered: S3i, #2889. `config/tls_root_set.py`'s refusals raise `RootSetRefusal`, which `apply_root_set` prints through `exit_refusing` (stderr, exit 1, S3i); `_tmpdir_refusal` names the exception by class (S3h) |
| The access log of a proxy in front of the API | the proxy's own configuration | No | Excluded: it is another program's output, whose format its operator sets, and it holds the path as the client sent it. One path is keyed by a person's name, `DELETE /auth/users/{username}` |

**The redactor table.** What the redactor (`redact_log_line`, `infrastructure/logging/url_redaction.py`) blanks on a rendered line.

| Name or form | Status |
|---|---|
| URL query strings (`redact_urls`) | Enforced |
| The values of `set-cookie`, `cookie`, `authorization` and `proxy-authorization`, also after a `_` or `.` segment (`HTTP_AUTHORIZATION`, `HTTP_COOKIE`) | Enforced (#2865) |
| `api-key` and any name ending in it after a `-` (`x-api-key`, `openai-api-key`, `--api-key`), `x-auth-token`; `Set-Cookie2` | Enforced (#2891) |
| A name a JSON line spells in `\u00XX` escapes | Enforced: the line is decoded first |
| `www-authenticate` | Excluded: a challenge, not a credential |
| Flat pairs or lists | Excluded: they cannot be told from a scopes list |
| URL-encoded headers, value-first records, unusual YAML | Excluded: rules 1–4 keep such text off the line |

### Enforcement

| Rule | Check that fails on the next violation | Status |
|---|---|---|
| One switch, one path | Importing each collector-defining module with the switch off registers nothing. Outside the shim, no module imports from `prometheus_client` beyond a listed set of exposition, registry and parser names, and none takes a `Prometheus*` class from the shim, by import or attribute (#2745, S1's pin 2). | Enforced by `tests/unit/infrastructure/shims/test_metrics_one_path_2748.py` |
| Bounded labels | S2's pins 4-6: each label's vocabulary tied to its producer, an out-of-set value raising under tests, and no collector without a writer. | Pending: #2749 |
| The redactor table's enforced rows (rule 6) | A URL query string and a credential header value are blanked on the API process's rendered lines (in a message, a field or a traceback) and in the jobs' rendered message, at a cost linear in the line. A record rendered over `LOG_LINE_MAX_CHARS` = 65,536 characters is never redacted or written: the same renderer writes a replacement, then redacts it, holding the request context's keys (each cut to 256 characters; a value that is not text as its type's name), `event` cut to 1,024 back to whitespace within 128, the frames (`stack` under console) redacted whole, then as their class-header line (after a `stack_info` block, the exception's too) and last 4,096 characters from a line start with `frames_cut`, and `log_line_cut` and `log_line_chars`; a JSON line stays JSON, and a line at or under the limit is as before, which redaction can lengthen up to 3x (#3116 B3). Not tested: a job's traceback. Not covered: `jobs/run.py:745`'s print. | Enforced by `tests/unit/infrastructure/logging/test_credential_header_redaction_2865.py`, `tests/unit/infrastructure/logging/test_credential_header_redaction_2891.py`, `tests/unit/infrastructure/logging/test_url_query_redaction.py` and `tests/unit/infrastructure/logging/test_log_line_limit_3116.py` |
| Frames and class names; one chain (rules 4 and 5) | A chained exception whose cause, context, group member and note each carry a marker renders each link's class and frames with no marker: on the API chain (`exc_info` in any shape, JSON and console), the jobs' line through `setup_logging` (JSON and console), alembic's (a record logged before `fileConfig` included, each line written once), a worker's forwarded and failure records, and the `frames` of a repository warning and of the container's critical error (whose messages are S3's). An exception field renders as rule 4 states, both sides of its boundary pinned: a top-level field, a stdlib `extra=`, a native structlog event and the chain's nested `extra` as the class chain on both renderers; a list, tuple, dict value and list subclass by the JSON encoder; a set and a dataclass under JSON, and a list and a list subclass with its own `__repr__` under console, through their repr; a stdlib `error(e)` writes `str(e)` as its message, rule 1's channel. A jobs JSON line parses to the API's keys, lowercase level and ISO timestamp included, plus the record's fields, whatever its message holds; the log format alone picks JSON, `LOG_OUTPUT_FORMAT` included; a malformed `.env` line's warning and an unrecognized format's warning are each a chain line, and alembic writes its format warning once (the dotenv warning repeats with each later `.env` load, `apply_root_set`'s in alembic and several in a job, and a job's format warning repeats when `LoggingSettings()` validates it again); a job writes each record once. A line without an exception renders as on `main` at 19ab0e8b8 (whole lines, JSON and console). A group shows 15 members and counts the rest. The process's own outputs (S2b): a record before any configure renders as a JSON line, `lastResort`'s; a record the renderer refuses (a tuple key under JSON, a raising repr) is the fixed line on each chain handler; an uncaught exception in the main thread, a thread and a `__del__`, an unretrieved task's exception and a callback's, a `UserWarning` (both chains) and a never-awaited coroutine's warning render class, file, line and frames with no marker, and a hook already set stands; uvicorn's three loggers hold no handler after `LOGGING_CONFIG`; `DATABASE_ECHO`'s statements and the embedding model's libraries log through the chain; a job's structlog event is a chain line with its fields; every `fm-*` command installs the chain; a worker child's stderr (past 1 MB) reaches no output and only its size is logged; a failing migration's stdout and stderr, its `CommandError` included, reach no parent line, exception or fd 2; a child's failed app import and a startup or shutdown failure log frames, no traceback text; `LastResortHandler` imports the chain outside its lock; opik's and `sentry_sdk.errors`' handlers are gone once opik is imported; a refusal's remedy literal is on stderr (migrations 005, 008 and 018, the row-level security refusals, `LocalJwtSecretError`); `fm-migrate` migrates under settings the API would refuse and writes no secret file; an unexpected failure's line before a 5xx carries `exc_info` (delivered in every area: each of the 17 arms S3f gave frames in the case and report areas is pinned by the S3f render test, and each of the 48 arms the sweep gave frames by the sweep's render tests: 15 in the knowledge area, 18 in the api area (its routes, the user-store dependency, the operator audit write, the rate-limit and deduplication middleware failing closed, and the title-scrub and ingest-outcome handlers), 11 in the auth area (the OAuth authorize, approval and revoke routes, the session heartbeat, the revocation-state read, and the user stores' delete), 1 in the llm area (the usage report's store read) and 3 in the engine area (the tool loop's generate and re-issue, and the structured-output re-issue); S3i's areas, and the evidence area, hold no arm that answers a 5xx itself). | Enforced by `tests/unit/infrastructure/logging/test_exceptions_render_as_frames_2888.py`, `tests/integration/test_alembic_logs_through_the_chain_2888.py`, `tests/unit/utils/test_exception_name.py` and, for the process's own outputs, `tests/unit/infrastructure/logging/test_process_outputs_2888.py`, and for the 5xx clause, `tests/unit/modules/case/test_log_lines_name_exceptions_2889_s3f.py`, `tests/unit/modules/knowledge/test_log_lines_exc_info_2889_sweep.py`, `tests/unit/api/test_log_lines_exc_info_2889_sweep.py`, `tests/unit/modules/auth/test_log_lines_exc_info_2889_sweep.py` and `tests/unit/core/investigation/test_log_lines_exc_info_2889_sweep_engine.py` |
| What a line holds: the message channel (rule 1) | No site the census defines is anywhere in `faultmaven/`, and it has no allowlist. A site names an exception by `exception_log_name` and output by exit code and length; an `fm-*` refusal prints through `refusal_text`, `exit_refusing` prints only a refusal our code composed, and no construction of an audited refusal class, or of a class `exit_refusing` prints, reads an exception's text. At the sites the render test drives, a marker in the exception's text, the subprocess's output or the response body is on no rendered line: the registry's provider-failure and chain-failure lines, the router's chain failure, the local service manager's failed-script, stop and start-output lines, the cache-breakpoint refusal, the pricing override, the call meter, the strict-schema fallback, the local provider's validation, request and HTTP-error lines, the engine's LLM error handler, tool-loop re-issue, structured generation's starved re-issue and failed-after-retries lines and case telemetry, an agent tool's failure, the two worker-failure readers, and the knowledge base's collection, search, reindex, ingestion, refused-PDF-page and runbook-gate lines, and the API's request-failure, service-error, token-refusal, unknown-revocation-state, rate-limit-check, unreadable-route-policy, idempotency, readiness and operator-audit lines, and the auth area's token-validation, OAuth grant, revocation-state, user-store, session-store, role-audit, password-reset refusal, profile-lookup and case-redaction lines, and the observability area's health-probe, gauge-publish, SLA, metrics, alerting and error-helper lines, and the case and report areas' case-read, case-list, delete, session-ownership, resume, title, turn-cap, turn-failure, commit-outcome, turn-answer, receipt-validation, message-conversion, evidence-load and report-read lines, and the cache-read, job-store, case-cleanup, service-boundary, encoder and fail-fast `error_code` lines; an `fm-*` store or driver failure prints its class, and an audited refusal prints what `main` printed at `62fe2e23e`. | Enforced by `tests/unit/architecture/test_log_message_channel_census_2889.py`, `tests/unit/infrastructure/llm/test_log_lines_name_exceptions_2889.py`, `tests/unit/core/investigation/test_log_lines_name_exceptions_2889_s3b.py`, `tests/unit/core/investigation/test_log_lines_rule1_remainder_2889.py`, `tests/unit/modules/knowledge/test_log_lines_name_exceptions_2889_s3c.py`, `tests/unit/api/test_log_lines_name_exceptions_2889_s3d.py`, `tests/unit/modules/auth/test_log_lines_name_exceptions_2889_s3e.py`, `tests/unit/infrastructure/observability/test_log_lines_name_exceptions_2889_s3g.py`, `tests/unit/modules/case/test_log_lines_name_exceptions_2889_s3f.py`, `tests/unit/bootstrap/test_log_lines_name_exceptions_2889_s3h.py`, `tests/unit/infrastructure/test_log_lines_name_exceptions_2889_s3i.py` and `tests/unit/cli/test_refusal_text_2889_s3i.py` (#2889) |
| No case content (rule 3) | A marker in the content is absent from the rendered line at every level, at each of the sites S4 counted (53) and where preprocessing keeps an upload its extractor could not parse (#3624), which names a fixed kind and not the reason, since that can quote the upload. Not covered: a site added after it. | Enforced at those sites by `tests/unit/infrastructure/logging/test_log_lines_hold_no_case_content_2890.py` |
| No file name (rules 1 and 3) | A marker in an uploaded or scanned file's name is absent from the rendered line at every level, at each group of our sites that logged one: both storage adapters, the file storage service, the orphan sweep, attachments, reclassification, file search, preprocessing, and the runbook upload, conversion and scan. The same holds for a file's name that the model passes as an evidence or file reference, or a client in a file reclassification, and for one in a parameter of a client's `Content-Type`. A line about a stored object names its key up to the generated id (`loggable_key`, `utils/loggable_key.py`), or, for a key of any other shape, its length; `loggable_ref` beside it does the same for a reference, and `loggable_media_type` names a content type only as a member of `MEDIA_TYPES`, any other by its length. The libraries under the S3 adapter write no line that holds the name (`NOISY_THIRD_PARTY_LOGGERS`, `infrastructure/logging/config.py`), measured against a loopback server where boto3 is installed. Not covered: a site added after it; a name put in a request, which is the next row's. | Delivered: #3614. Enforced at those sites by `tests/unit/infrastructure/logging/test_log_lines_hold_no_file_name_3614.py` and, for reclassification, `tests/unit/modules/agent/test_reclassification_seam.py` |
| No value from outside our code but as our code resolved it, in a request (rule 1, "Who decides") | Two checks. **The guard:** in every test, no line our code writes holds a value the test sent an app: a query's name or value, a header, a path segment no route declares, a body's key or value, a file part's name or media type. Exempt are a word our own source holds (a string or a keyword, docstrings aside), a value under 8 characters, an id of a shape we mint, a number, a time, an address without a zone, a member of `MEDIA_TYPES`, a name or value the published API declares, a segment of any route template of an app that answered in the test, and a field its request's body declares. **The request sweep:** every served operation, OAuth and the contract probe mounted, is sent a request that runs to its end, but for what `REFUSED` lists with the reason, then the marker in one place at a time (each path and query parameter, each text of the body its schema declares, each file part's media type, an undeclared query name and body key, each header the code read; while a store is down, the headers together), at `DEBUG`, with the stores answering, the database down and Redis down, over a row in every table whose free text is the marker; a field added to a model is swept without an edit. A path is named by `loggable_path` (`api/loggable_path.py`), an id by `loggable_id`, a value of a closed set by `loggable_member` (`utils/loggable_key.py`), a forwarded address by `loggable_addresses` (`api/middleware/client_ip.py`), which parses at most 32 entries and drops an IPv6 zone, a claim made for a request's `Idempotency-Key` by its purpose, not that key (`infrastructure/concurrency/owned_claim.py`), an OAuth client by its id where it is configured, else its length, and a redirect URI by its scheme, its length and a shipped extension host. An organization's id from the identity provider has the grammar declared in `modules/auth/infrastructure/sso/workos_provider.py`. Not covered: a branch no test drives; a `DEBUG` line outside the sweep; a sent word our source also holds; a field the code reads from a body whose published schema names none, but for those the sweep lists; a value a line holds in part or transformed; jobs and work after the response; third-party lines; an outside value a test hands to our code without an app; the model's reply, which is the next row's. | Enforced by `tests/log_guard.py`, installed in `tests/conftest.py`, and `tests/integration/api/request_sweep.py`, run by the `test_request_sweep_*` files beside it, with the lines it does not reach in `test_route_lines_hold_no_client_text_3621.py`; for the path's grammar, `tests/unit/api/test_loggable_path_3621.py` and `tests/integration/api/test_request_lines_hold_no_client_text_3621.py`; for `X-Request-ID`, `tests/unit/api/middleware/test_request_id_middleware.py`; for a name on a line written without a request, `tests/unit/infrastructure/logging/test_log_lines_hold_no_names_3620.py`; for a team's id, `tests/unit/modules/knowledge/test_team_publish_membership.py` |
| The same, in a model's reply (rule 1, "Who decides") | The same two checks. **The guard** also reports what a test's `LLMResponse` holds, whichever provider or double built it: its text, each tool call's id, name and arguments, and each name and value of the JSON they hold. Exempt besides is the name of a class the logging code holds: the schema a reply was asked in. **The reply sweep** runs a turn of the booted app on each response schema a turn asks for, and a document's conversion to each way it ends (a draft, an id taken before or during the runbook's call, a reply cut at the output limit, a failed call), at `DEBUG`, with a marker in each text its schema declares, in an undeclared key, and, in a tool call, in the name, the id, arguments that are no document, and each argument of each tool the turn offers. Each place of each schema is marked in a turn that asks for that schema, since which code handles it depends on the case's stage too; the tool calls are marked in a diagnosis turn, which offers every tool the others do. In a turn's reply, a place is marked alone when its name ends in `_id`, `_ids` or `_ref`, when its schema lists the values it may hold, or when its name is in the sweep's list of texts our code compares (`COMPARED`); one turn per schema holds the others, each with a marker of its own, so a line still names its place. Each place of a tool call and of a conversion is marked alone. A field added to a schema is swept without an edit. A tool is named by the metric label that resolved it, and a runbook, whose id is made from the title the model wrote, by its case or its conversion. Not covered: what the previous row leaves out; a response a test hands to our code already parsed, or as a bare string; a line the sweeps' turns and conversions do not reach. The lines of that kind that name something of a reply have ordinary tests: a causal group joined late, a case's conversion, a turn reference that does not parse, a corrected enum value and a file tool that fails. | Enforced by `tests/log_guard.py`, `tests/integration/api/test_reply_sweep_turn_3626.py`, `tests/integration/api/test_reply_sweep_conversion_3626.py` and the ordinary tests, in `test_reply_values_resolved_3626.py`, `test_log_lines_hold_no_case_content_2890.py` and `test_log_lines_hold_no_file_name_3614.py` (`tests/unit/infrastructure/logging/`) |

---

## 8. Architectural Boundary Enforcement

### Principle

> **"Architectural rules must be enforced at build time, not code review time."**

FaultMaven uses **import-linter** to automatically detect and prevent violations.

### Enforced Contracts

| Contract | Rule | Enforcement |
|----------|------|-------------|
| **Module Boundaries** | Modules import only from `contracts.py` | `forbidden` type |
| **Layer Separation** | Services cannot import from API layer | `forbidden` type |
| **Model Isolation** | Models cannot import from service layer | `forbidden` type |
| **Knowledge Layers** | API → Domain → Infrastructure | `layers` type |

### Import-Linter Configuration

```ini
# .importlinter
[importlinter]
root_package = faultmaven

[importlinter:contract:module_boundaries]
name = Module internals are private
type = forbidden
source_modules =
    faultmaven.modules.*.domain
    faultmaven.modules.*.infrastructure
forbidden_modules =
    faultmaven.modules

[importlinter:contract:layer_separation]
name = Services cannot import API layer
type = forbidden
source_modules = faultmaven.services
forbidden_modules = faultmaven.api

[importlinter:contract:model_isolation]
name = Models cannot import services
type = forbidden
source_modules = faultmaven.models
forbidden_modules = faultmaven.services
```

### Dead Code Intolerance

Unused files create false signals during audits, confuse AI assistants reading the codebase, and obscure the real architecture. If code has zero imports and no route registration, remove it. Git history preserves everything — the codebase should reflect what the system *is*, not what it *was*.

### CI/CD Integration

```yaml
# .github/workflows/ci.yml
- name: Check architectural boundaries
  run: |
    pip install import-linter
    lint-imports
```

---

## 9. Test Safety Net

### Principle

> **"70% code coverage floor, enforced by CI, plus evaluation benchmarks for AI behavior."**

### Two Testing Dimensions

| Dimension | What It Tests | Target |
|-----------|---------------|--------|
| **Code Coverage** | Lines executed | The overall floor, enforced by CI (Quality Gates) |
| **AI Evaluation** | Output accuracy | ≥85% on benchmark |

### Code Coverage by Layer

These per-layer figures are targets with no gate: CI gates only the overall total.

| Layer | Target | Test Type |
|-------|--------|-----------|
| Domain services | 85% | Unit (mocked infra) |
| API routes | 70% | Integration |
| Infrastructure | 60% | Contract tests |

### AI Evaluation Strategy

**Designed, not built.** `tests/evaluation/` does not exist and `pytest.ini` registers no `evaluation` marker, so no AI evaluation gate runs. The sketch below and the commands after it are the design; #2520 tracks the outcome instrument the gate needs.

```python
# tests/evaluation/test_investigation_accuracy.py
"""
Benchmark: 50 real incidents with known root causes.
"""

@pytest.mark.evaluation
@pytest.mark.parametrize("incident", load_benchmark_incidents())
async def test_root_cause_identification(incident, agent):
    result = await agent.investigate(incident.symptoms)

    # Semantic similarity to known root cause
    similarity = compute_similarity(result.conclusion, incident.known_root_cause)
    assert similarity >= 0.85

    # Must not hallucinate non-existent services
    for service in result.mentioned_services:
        assert service in incident.known_services, f"Hallucinated: {service}"
```

### Test Commands

```bash
# Fast: Code tests only
pytest -m "not evaluation"

# Full: Include AI evaluation
pytest -m "evaluation" --benchmark
```

### Quality Gates

- ✅ All tests must pass before merging
- ✅ Overall coverage cannot drop below 70%: the Test Standalone and Test Cloud jobs fail under the floor `COVERAGE_FAIL_UNDER` sets in `.github/workflows/ci-cd.yml`
- ⏳ AI evaluation accuracy ≥85%: not built (#2520)

---

## 10. Bounded Complexity for AI Integration

### Principle

> **"LLM calls are stateless pure functions. Orchestration handles state, retries, and fallbacks."**

### Architecture Layers

```
┌─────────────────────────────────────────────────┐
│      Orchestration Layer (Stateful)              │
│                                                  │
│  Owns: Investigation state, hypotheses, retries │
│                                                  │
│  • MilestoneEngine (opportunistic investigation) │
│  • InvestigationService (turn lifecycle)        │
│  • HypothesisManager (confidence scoring)       │
│  • LLMRouter (provider fallback chain)          │
└─────────────────────────────────────────────────┘
                      │
                      │ Delegates stateless calls
                      ▼
┌─────────────────────────────────────────────────┐
│      LLM Adapter Layer (Stateless)               │
│                                                  │
│  Owns: Provider protocol, request formatting    │
│  Rule: Pure functions, no retry logic           │
│                                                  │
│  • ILLMProvider implementations                 │
│  • Token counting (BEFORE call)                 │
│  • Response parsing                             │
└─────────────────────────────────────────────────┘
                      │
                      ▼
┌─────────────────────────────────────────────────┐
│      External LLM APIs                           │
│  OpenAI, Anthropic, Fireworks, Ollama            │
└─────────────────────────────────────────────────┘
```

### Layer Responsibilities

| Concern | Orchestration (milestone engine) | LLM Adapter |
|---------|---------------------------|-------------|
| State management | ✅ Owns | ❌ None |
| Retry logic | ✅ Owns | ❌ None |
| Provider fallback | ✅ Owns | ❌ None |
| Token counting | ❌ Delegates | ✅ Owns |
| Request formatting | ❌ Delegates | ✅ Owns |

### LLM Adapter Contract (Stateless)

```python
class ILLMAdapter(Protocol):
    """Stateless LLM call interface."""

    async def complete(
        self,
        messages: list[Message],
        max_tokens: int,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """
        Pure function: (messages, config) → response

        - No retries (orchestration handles)
        - No state (orchestration handles)
        - Validates tokens BEFORE calling
        """
        ...

    def count_tokens(self, messages: list[Message]) -> int:
        """Synchronous token counting."""
        ...
```

### Orchestration Handles Retries

```python
# orchestration/investigation_runner.py
async def run_phase(self, phase: Phase) -> PhaseResult:
    for attempt in range(3):
        try:
            # LLM adapter is stateless - just makes the call
            return await self.llm_adapter.complete(phase.prompt)
        except RateLimitError:
            await asyncio.sleep(2 ** attempt)
        except ProviderError:
            self.llm_adapter = self.fallback_chain.next()
    raise InvestigationFailed("All LLM providers exhausted")
```

---

## 11. Clean Moves, Not Rewrites

### Principle

> **"Move code to its correct location. Don't rewrite logic during a move. Don't leave the old copy behind."**

### Process

1. **Identify** the target structure
2. **Move** files with `git mv` (preserves history and blame)
3. **Update** all references and imports
4. **Test** — all tests must pass
5. **Delete** the origin — no shims, no re-exports, no "TODO: remove old version"
6. **Commit** — one bounded move per commit, each commit complete

### Pre-Launch vs Post-Launch

**Pre-launch:** Clean breaks over compatibility layers. Dead code misleads future developers and AI assistants — it's not "safe to leave for now," it's actively harmful to codebase legibility.

**Post-launch:** When external consumers depend on import paths or API contracts, introduce a deprecation window with a sunset date (see P12). Even post-launch, bias toward completing the move over maintaining two paths.

### The Rewrite Trap

Moving code is not rewriting it. If you find yourself changing logic during a structural move, stop — that's two changes conflated into one. Move first, refactor logic in a separate commit.

---

## 12. Escape Hatches

### Principle

> **"Architectural exceptions are allowed but tracked, counted, and time-limited."**

### Exception Format

```python
# ARCHITECTURE-EXCEPTION
# Violation: Direct import from case domain (violates Principle 2)
# Reason: Report PDF generation needs deep case structure access
# Ticket: FMVN-1234
# Approved: @jane on 2026-01-15
# Sunset: 2026-04-15 (90 days)
from faultmaven.modules.case.domain.models.case import Case
```

### Pre-Launch Rule

During active development, escape hatches should not defer cleanup. If the correct location for code is known, move it there. Escape hatches exist for production constraints, not development convenience.

### Automated Enforcement

**Not built.** `scripts/check_architecture_exceptions.py` does not exist, and no `ARCHITECTURE-EXCEPTION` marker appears in the code. The sketch below is the design.

```python
# scripts/check_architecture_exceptions.py
def check_exceptions():
    exceptions = find_all_exceptions()

    # Count check: Alert if too many
    if len(exceptions) > 10:
        warn(f"Exception count ({len(exceptions)}) exceeds threshold")

    # Sunset check: Fail if expired
    for exc in exceptions:
        if exc.sunset_date < date.today():
            fail(f"Expired exception in {exc.file}")

    print(f"Active exceptions: {len(exceptions)}")
```

### CI Integration

Not built: no CI step runs the check. The design:

```yaml
- name: Check architecture exceptions
  run: python scripts/check_architecture_exceptions.py
```

### Quarterly Review

1. Export all active exceptions
2. For each exception older than 90 days:
   - Fix the underlying issue, OR
   - Renew with new sunset date (requires re-approval)
3. Track trend: exception count should decrease

---

## 13. One Owner per Fact

### Principle

> Every fact FaultMaven stores or states has one writer, one point where it is written, and one end of life, and the design records all three. Every other part reads the writer's record.

Ruled on 2026-11-08 ([transcription on #2614](https://github.com/FaultMaven/faultmaven/pull/2614#issuecomment-6716219954)). The full text adopted is recorded in the [ruling on #2617](https://github.com/FaultMaven/faultmaven/issues/2617#issuecomment-6718120222).

- **13.1 Stores.** Every store whose contents outlive a request or cross a process has a row in one store registry: what it holds (customer content, derived data, or operational metadata), its owner kinds (case, conversion, document, user, enterprise, process), its tenant stamp (on the row itself, or derived through the owning row, in which case the retirement path names that join), its writer, where its write sits relative to the turn's commit (inside it, gated on it, or outside it with the reason), its end of life for each owner kind (delete, tenant retirement, wipe), and its retention bound. Principle 3's table rule is the registry's relational rows. A store is written only by the module its row names as its writer.
- **13.2 Derived facts.** A fact that more than one surface states is held in one form only. Either it is a recorded verdict: final, written once by the decider that made it, with the rows and the problem statement it was read under, and later derivations take it as input and never recompute it. Or it is a recomputation: never stored, or stored only as a cache that no surface states; if the two differ, the cache is wrong. Every surface renders the record.
- **13.3 Statements.** The model proposes through structured fields. The engine takes no outcome from prose. Text that states a case outcome is composed by the engine from the record.
- **13.4 Resources, SDK policy and work in flight.** A composition owns what it opens, sets each third-party SDK's process-wide policy once before the SDK is imported, and drains what it started. The root set a TLS client verifies the peer against is such a policy:

  > Every TLS client in the process verifies against one named root set, set in the composition before any client is imported; an operator extends it in one place; a client that cannot read it is listed as an exception with its reason.

  The set is the operating system's CA bundle, and an operator adds a private CA through one documented setting that every client reads ([ruling on #2685](https://github.com/FaultMaven/faultmaven/issues/2685#issuecomment-6754909029)). Because the composition sets it, the rule covers the local process (`scripts/faultmaven-dev.sh`) as well as the images. The setting is `TLS_EXTRA_CA_FILE`, a PEM file of CA certificates (#2692). `apply_root_set` (`faultmaven/config/tls_root_set.py`) is its one writer and the first statement of `run_server`, each `fm-*` `main()`, the jobs runner, `alembic/env.py` and the demo seeder. It names the set in every variable a client reads: `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `AWS_CA_BUNDLE`, `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH` and `PGSSLROOTCERT` name one file, and `SSL_CERT_DIR` an empty directory the package ships, so no capath is a second source. A certificate is a PEM block labelled `CERTIFICATE`. The OS bundle is, in order: on native Windows, the CA and ROOT certificate stores' server-auth roots, read as CPython's `load_default_certs` reads them, when the store yields any; else OpenSSL's default file or a distribution bundle file; else the certificates in OpenSSL's certificate directory. Unset, the file is the OS bundle file, or, when the bundle comes from the Windows store or OpenSSL's directory, the written file below; set, it is the bundle, a newline, then the setting's certificates re-encoded through DER (never its keys or other blocks), at `<tmp>/faultmaven-tls-<uid>/<sha256>.pem` in a directory only that user can write: one file per content, reused by every start that computes it and never deleted. An apply that finds the file missing or altered (a host that ages `/tmp` can remove it under an idle process) re-writes it. The set is read once per start, so a change takes effect at the next start. An inherited file variable is accepted only when its real path is the file the process names, or its bytes are exactly the bytes it would write; every file variable is then exported as the process's own path. No inherited file's certificates are compared, because a PEM parser and OpenSSL can disagree on which blocks a file holds (ruling 1 on #2692, narrowed 2026-11-12): a Nix or conda bundle with the same roots in other bytes refuses, and the remedy is to unset it or put its CA in `TLS_EXTRA_CA_FILE`. An inherited `SSL_CERT_DIR`, read as an `os.pathsep` list as OpenSSL reads it, is accepted only when no element holds a hashed entry. The start is refused when no OS bundle loads, the setting holds no certificate or an `X509` or `TRUSTED CERTIFICATE` block, no temporary directory is usable, the file cannot be written safely, a written set does not load, or an owned variable is anything else ([ruling on #2692](https://github.com/FaultMaven/faultmaven/issues/2692)); for a refused file in a `faultmaven-tls-<uid>` directory, the refusal says it is a set file from an earlier start that is missing, altered or not this start's set, and to restart that process or unset the variable. The Postgres drivers read roots through inputs of their own besides `PGSSLROOTCERT`, and the set owns them by refusal ([#2787](https://github.com/FaultMaven/faultmaven/issues/2787)): a CRL source, whose every certificate asyncpg and libpq load as a trusted root (`PGSSLCRL`, `PGSSLCRLDIR`, a URL's `sslcrl` or `sslcrldir`, `root.crl` under `~/.postgresql` in `Path.home()` (`USERPROFILE` on Windows) or the effective user's password-database home, and on Windows under libpq's `%APPDATA%\postgresql`, the folder resolved as libpq resolves it), and a service-file section, whose `sslrootcert` and `sslcrl` win over the environment (`PGSERVICE`, a URL's `service`). libpq, the migration process, reads all of them; asyncpg, the app's driver, reads a CRL file through `PGSSLCRL` or the home default, and the URL keys and a service file only when handed a DSN. No file is safe to export in their place: an empty one does not load in asyncpg, and any file that loads turns on CRL checking. So each one present at start refuses it: either variable or `PGSERVICE` with any value, a `DATABASE_URL` query, read as the engine's `make_url` reads it, naming `sslcrl`, `sslcrldir`, `service` or `dsn` (which carries any of them), or holding any key that is not a plain option name (`[a-z][a-z0-9_]*`: psycopg2 writes a key into the conninfo unescaped, so `?application_name%3D=%20sslcrl%3D/z` hands libpq `sslcrl`; such a key is refused by the rule, not named), and a `root.crl` file in either home. The refusal names the input and never the URL. `pg_connect_args` and alembic's `get_database_url` refuse the same URL keys, for an engine URL the start's check does not read. Postgres CRL checking is not supported under the set. `apply_root_set` also sets `PGGSSENCMODE=disable` unless it is set, so libpq negotiates no GSSAPI encryption in place of TLS unless the URL's `gssencmode` or the environment names a mode ([#2788](https://github.com/FaultMaven/faultmaven/issues/2788)). Like every other root input, these are read once per start. The census below gives each client's root source and how it reads the set.

The registry is [Store Registry](../data-and-storage/store-registry.md).

**The TLS client census (13.4).** Every TLS client the [design check on #2685](https://github.com/FaultMaven/faultmaven/issues/2685) names: the root source it reads today, and the variable or API through which it reads the set, or why it is an exception. Each row marked *measured* accepts a private CA given through `TLS_EXTRA_CA_FILE` and refuses it without the set, by loopback handshake (`scripts/check_tls_root_set.py`). Versions are the lockfile's (`requirements/cloud.txt`; the Slack agent's are its `requirements.txt`). Each root source was read in that version's source, or for curl and git in the binaries of the published core image, and is cited on the stage's PR (#2704).

| Client, and where FaultMaven uses it | Root source today | How it reads the set, or why it is an exception |
|---|---|---|
| aiohttp 3.14.5: the 15 `aiohttp.ClientSession(` sites (the LLM providers, the local model manager, alerting, APM) | OpenSSL's default paths, through one `ssl.create_default_context()` aiohttp builds when it is imported | `SSL_CERT_FILE` (the set) and `SSL_CERT_DIR` (empty), both set before aiohttp is imported; its import-time context holds the set. Measured |
| slack-sdk 3.46.0: the Slack agent's `WebClient` | OpenSSL's default paths, through urllib's default context (the agent passes no `ssl`) | Unchanged: the Slack agent's process is its own stage (#2733) |
| curl: the core image's health probe and `scripts/faultmaven-dev.sh`, plain HTTP to localhost only | The OS bundle, libcurl's compiled default file and directory | Exception: it speaks plain HTTP to localhost, and the probe runs outside the processes FaultMaven launches. In them `CURL_CA_BUNDLE` names the set, and curl still reads its compiled default capath |
| git: installed in the core image; nothing in the image build or `faultmaven/` runs it | The OS bundle, the compiled default of the GnuTLS libcurl its HTTPS helper links | Exception: nothing runs it. Its default is the OS bundle; it is extended only through `GIT_SSL_CAINFO` / `GIT_SSL_CAPATH` or `http.sslCAInfo` |
| httpx 0.28.1: `web_search` (the Tavily SDK's client and the Google CSE call); the Slack agent's core-API client and its file downloader | certifi | `SSL_CERT_FILE`'s file alone (with the default `verify` and `trust_env`), so it trusts exactly the stdlib's roots. Measured |
| The ChromaDB client 1.5.8 (`chromadb.HttpClient`, with `CHROMADB_URL` set) | certifi, through httpx; FaultMaven sets no `chroma_server_ssl_verify` | As httpx |
| `huggingface_hub` 1.11.0: the BGE-M3 download, at image build and on first load in the local process (the image runs with `HF_HUB_OFFLINE=1`) | certifi, through httpx | As httpx. Build-time exception: a `RUN` step does not apply the set (`Dockerfile:63`) |
| `hf_xet`: `huggingface_hub`'s Rust transfer client | The OS store, through `rustls-native-certs` | Exception: no Python SSL context to measure. It reads `SSL_CERT_FILE` (the set), and the image runs offline |
| requests 2.33.1: tiktoken's encoding download (at image build; on first use in the local process), the Presidio session (its analyzer calls and both services' health probes), the local Opik health probe | certifi | `REQUESTS_CA_BUNDLE`, then `CURL_CA_BUNDLE`; both name the set. Measured. Build-time exception: the tiktoken download (`Dockerfile:78`) |
| botocore 1.43.119: the S3 storage backend | certifi (its own `cacert.pem` only when certifi is not installed) | `AWS_CA_BUNDLE`, the set. Measured |
| opik 1.11.14: the trace SDK's REST client | certifi, through httpx | `SSL_CERT_FILE`'s file alone becomes its `verify`. Measured |
| redis 7.4.0 under TLS (`rediss://`) | OpenSSL's default paths | As aiohttp. Measured |
| asyncpg 0.31.0 (the app's Postgres driver) and psycopg2 2.9.11 / libpq (the migration process's) | `sslrootcert`, `PGSSLROOTCERT` or `~/.postgresql/root.crt`; without one, `sslmode=require` encrypts without verifying. Also a CRL source (`PGSSLCRL`, `PGSSLCRLDIR`, a URL's `sslcrl` / `sslcrldir`, `~/.postgresql/root.crl`), loaded as trusted roots, and a service file (`PGSERVICE`, a URL's `service`), whose `sslrootcert` / `sslcrl` win; libpq reads every one, asyncpg the CRL file, and the URL keys and service file only when handed a DSN | `PGSSLROOTCERT`, the set, so `require` (SQLAlchemy's `?ssl=require`) verifies the chain; a private-CA Postgres needs its CA in `TLS_EXTRA_CA_FILE`. Under libpq's default `sslmode=prefer` (the migration process), libpq verifies against the set and, when that fails, connects in plaintext: put the server's CA in `TLS_EXTRA_CA_FILE`, or set `sslmode=require` or `verify-full` in `DATABASE_URL` to fail closed (ruled 2026-11-12 on #2692). The API's asyncpg path under `prefer` is unaffected. A CRL or service-file input present refuses the start, a URL's `dsn` included, and `PGGSSENCMODE` defaults to `disable` (#2787). Measured: asyncpg `verify-full` and `require`, psycopg2 `verify-full`; the CRL inputs, which refuse the start applied and make an outside-CA server verify bare (asyncpg and psycopg2 through `PGSSLCRL`, asyncpg through the home `root.crl`) |
| litellm (its `HTTPHandler`), sentry-sdk (its transport pool), WorkOS (its httpx client) | certifi | `SSL_CERT_FILE` (sentry-sdk then `REQUESTS_CA_BUNDLE`); WorkOS as httpx. Measured |
| Per-client overrides: `SSL_VERIFY` (litellm), `OPIK_CHECK_TLS_CERTIFICATE`, `rediss://…?ssl_cert_reqs=none`, `sslrootcert=` in `DATABASE_URL`; `OTEL_EXPORTER_OTLP_*CERTIFICATE`; `WEBSOCKET_CLIENT_CA_BUNDLE` | The operator's explicit value | Exceptions, unchanged: the first four turn one client's verification off or name its roots; core constructs no OTLP exporter; no core client reads the last |
| gRPC (grpcio 1.80.0, installed for chromadb and the OTLP gRPC exporter): FaultMaven opens no TLS channel at this commit | Its packaged `roots.pem`, which holds both roots `scripts/check_image_trust_store.py` bans; in the core image linked to the OS bundle | `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`, the set, which replaces `roots.pem` for `ssl_channel_credentials()`. Measured. The link is the default in a process the set was not applied to, and only the image check covers it, requiring every `roots.pem` in the image to be the cafile: the handshake check's applied leg names the set |
| pip: image builds; the core image's base ships pip 24.0, the Slack agent's (`python:3.12-slim`) pip ≥ 24.2 | Core image (pip 24.0): the `PIP_CERT` the core `Dockerfile` sets to the OS bundle, which replaces the vendored bundle; that bundle, read by `pip --isolated` or a pip without `PIP_CERT`, the `Dockerfile` links to the OS bundle. Slack agent image (pip ≥ 24.2): truststore (OpenSSL's default paths), plus the vendored bundle, which its `Dockerfile` links to the OS bundle, plus `PIP_CERT` | pip < 24.2: `PIP_CERT`. pip ≥ 24.2 loads truststore (OpenSSL's default paths), its vendored bundle and `PIP_CERT` together; `PIP_USE_DEPRECATED=legacy-certs` (`--use-deprecated=legacy-certs`) turns truststore off, and `PIP_CERT` then replaces the vendored bundle. The rule: every pip's vendored bundle must be the OS bundle, by link, so a pip that is run `--isolated` or without `PIP_CERT` still verifies against the OS bundle. Each image must link the bundle and set `PIP_CERT` (the core and Slack agent images do so); `PIP_CERT` alone is bypassed by `pip --isolated` or a scrubbed environment (`--isolated` still honours `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE`), which is why the link is the mechanism. The limit: a reinstall of pip (`--force-reinstall` replaces the link with a regular file), a `--user` install that shadows it, a venv created later, a pip config file that names `cert` (the global and site files and `PIP_CONFIG_FILE`, which `--isolated` still loads), and an operator's own `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE` outside a process that applied the set (`--isolated` still honours them; they replace `PIP_CERT`, and the linked bundle too on a pip < 24.2 or under `legacy-certs`, while a pip ≥ 24.2 adds them to it) are not covered, so the guarantee is the image as shipped ([ruling on #2756](https://github.com/FaultMaven/faultmaven/issues/2756)) |
| The ensurepip pip wheel (`ensurepip/_bundled/pip-*.whl`, which the base ships) | The vendored certifi inside the wheel | A file the base ships, not a client in the process. The rule: the image ships no pip wheel that holds a banned root, so the core `Dockerfile` removes the ensurepip pip wheel and `python -m venv` in the image needs `--without-pip` (nothing in core creates a venv). The rule, and the pip bundle's link, hold for the image's filesystem: the base's lower layer still holds the original wheel and bundle bytes, which `docker save` shows and no process in the container can read |

### Enforcement

One check per clause. This table's Status column is the principle's only status surface.

| Clause | Check that fails on the next violation | Precedent | Status |
|---|---|---|---|
| 13.1 Stores | A census of the store client constructors in `faultmaven/` (ChromaDB, Redis, the trace SDK, object storage, metrics, files under the data root; for metrics, a collector created outside the shim), kept equal to the registry's writer column. An in-process cache cannot be censused this way; it gets its row by review. | `tests/unit/architecture/test_server_written_rows_census_1660.py`, `tests/unit/architecture/test_llm_call_metering_census.py` | Pending: a stage of #2616 |
| 13.2 Derived facts | #2615's pins: a narration package that may not import the derivations; a purity test over a case whose every other attribute raises; a census of derivation calls per function. | `tests/unit/architecture/test_message_rows_have_one_constructor.py` | Pending: #2615 |
| 13.3 Statements | A turn-order test driven through `process_turn`: outcome text is written only by the renderer, after the record. | `tests/unit/architecture/test_turn_commits_once_1882.py` | Pending: #2615 |
| 13.4 Resources, SDK policy and work in flight | Resources: compose, shut down, and the process's file descriptors and threads return to their baseline. Work in flight: the drain waits for work within its bound, cancels the cancellable work past it, awaits a settlement to its end, and the last release drains before the stores close. SDK policy: the trace SDK is imported in one module only, and a subprocess probe shows no crash reporter active. | Resources: `tests/integration/container/test_a_composition_closes_what_it_opened.py`. Work in flight: `tests/unit/infrastructure/test_inflight_record_2096.py`, `tests/unit/container/test_container_shutdown.py` (`test_the_last_release_drains_then_resets_then_closes_then_stops_the_process`). SDK policy: `tests/unit/architecture/test_opik_imported_in_one_module_2620.py`, and `tests/unit/infrastructure/observability/test_opik_fail_closed.py` (`TestCrashReporting`) | Resources: built (#2503). Work in flight: built (#2505). SDK policy (the trace SDK): built (#2620) |
| 13.4 TLS root set | #2692's pins: a client built with defaults (aiohttp, httpx, requests, botocore, gRPC) loads the named set, measured from its own SSL context, not the environment; the operator's one setting adds a private CA that each of those clients accepts, in the image and in the local process; and the image check requires every pip's vendored bundle the image holds to be the cafile (certificate-set equality with the cafile, which stays `PIP_CERT`) and every pip wheel the image holds to be absent or hold no banned root, whatever the pip version, reading no `PIP_USE_DEPRECATED`, so `legacy-certs` is no exemption. This supersedes #2692's pin 3, which held only on a pip ≥ 24.2 base ([ruling on #2756](https://github.com/FaultMaven/faultmaven/issues/2756)). `pip --isolated` and a pip without `PIP_CERT` must verify against the OS bundle in the built image, measured from pip's own session by `scripts/check_pip_root_set.py`. | `scripts/check_image_trust_store.py` and `scripts/check_pip_root_set.py` at the image build (`tests/unit/scripts/test_check_image_trust_store.py`, `tests/integration/scripts/test_check_pip_root_set.py`); `scripts/check_tls_root_set.py --require-all` in the built image, the `ci-cd.yml` step "TLS root set handshakes in the image"; `tests/unit/config/test_tls_root_set_2692.py`, `test_tls_root_set_launchers_2692.py`, `tests/integration/scripts/test_check_tls_root_set.py`; the Postgres CRL and service-file refusals and `PGGSSENCMODE`: the check's `asyncpg crl input`, `psycopg2 crl input` and `asyncpg home root.crl` rows (refused at start applied, an outside-CA server verified bare), `tests/unit/config/test_tls_root_set_pg_inputs_2787.py` and `tests/integration/test_alembic_refuses_pg_root_inputs_2787.py`; and `features.tls_root_set` on `GET /admin/config/status` (`tests/unit/config/test_tls_root_set_status_2692.py`) | Enforced (#2692, #2759, #2787) |

---

## 14. Bounded Execution

### Principle

> Every deadline the design states names the mechanism that keeps it.
>
> A thread keeps neither the event loop free nor a deadline: native code that holds the interpreter lock stalls the loop, and cancelling a thread's future does not stop the thread. A thread is the place for I/O, and for native code that releases the lock and has no deadline to keep.
>
> Work over input a user controls, and any work the design gives a deadline, runs where that deadline can stop it: a process the deadline kills, under declared time, memory and output limits. A worker pays its work's once-a-process costs before it reports `working`.
>
> Work stays in the API process only under a declared input limit and a growth test over that limit; a pattern the system did not write never runs there.

The mechanism is one shared worker, `faultmaven/infrastructure/worker_process.py`: a job runs in a spawned process of its own (`python -m` its worker module, which imports what the job needs and little else), killed and reaped at its deadline, a cancellation and any other end included, before its slot frees. The reap itself has no limit: a killed worker that cannot exit (a process stuck in the kernel) holds its slot until it does, because its memory is still counted. Its caller waits with it, except an encode's, which waits at most the embedding guard's bound, and a query's, which waits at most `QUERY_REAP_SECONDS` past its deadline. While a query worker killed on a query cannot be reaped, every later query refuses at its deadline. One killed at its start is replaced on the next query while it still holds its memory, so two are then held where *Container memory* (below) counts one. The worker bounds itself before it touches the input: it dies with its parent, raises its `oom_score_adj` (which picks it first only where a container's OOM is not grouped), and sets its CPU-time and address-space limits, and the parent reads its output under a limit. A phased job's call has one wall bound, the sum of its steps' allowances (the start, the request, the work, the result), and the work a bound of its own besides, which counts the work alone. A start's CPU is fixed and its wall time is the host's load, foreign load included, so a slow start borrows from the rest of the call rather than being refused (#3236); an expired bound is logged with the CPU the worker had used. Each application declares its deadlines and limits. Built for **document preparation** (#2622): Stages 0-5 of a conversion, one worker per job under two slots, killed at the 120 s deadline (`document_preprocessor.py`, `preparation_worker.py`). Built for **Evidence Tier 1** (#2637): one phased worker per extraction under `max(2, int(index_cores()))` slots, killed when `extract` runs past its 2 s deadline; the wait for a slot has a declared bound of its own, and the start, each transfer declared allowances inside the call's bound (`preprocessing_service.py`, `extraction_worker.py`). Built for the **runbook validator gate** (#2661): the checks one request needs (the verdict and score, the full gate, its security half) run in one phased worker under four slots, in order, and an `ITIMER_PROF` timer armed at the start of each check stops it past 3 s of its own CPU time, serialising its answer included; the timer is disarmed however the check ends, and `RLIMIT_CPU` stays as the backstop. A CPU-time deadline counts the check alone, so outside a band of 1 s around it a document gets the same verdict under any load. Every gate input is bounded at 100,000 characters first, the text verify publishes included: `frontmatter.dumps` re-emits its frontmatter in block style, up to about 11.5 times its length, measured (block re-emission and PyYAML's 10-character `\U…` escape per astral character together), and verify refuses a text over `DRAFT_CONTENT_MAX_CHARS` before the gate call (#3155). No frontmatter load accepts a YAML anchor, an alias or nesting past `MAX_FRONTMATTER_DEPTH` = 3 levels, which grew it without bound (`load_frontmatter_yaml`, `utils/frontmatter.py`, #2674). The gate fails closed. A refusal that depends only on the input is a 422 with its `reason`: past the CPU deadline `validation_timeout`, past the memory limit `validation_too_large`, an answer past the output limit `validation_output_too_large`. One that depends on load is a 503 with `Retry-After`: past the slot wait `RUNBOOK_VALIDATION_BUSY`; past the wall-clock backstop, a kill or a worker that could not start `RUNBOOK_VALIDATION_UNAVAILABLE`. A check that raises is a defect in it: the generic 500 `SERVICE_ERROR`, not retryable and logged. No check runs in the API process (`runbook_gate.py`, `validation_worker.py`). Built for the **knowledge-base upload path** (#2851): every BGE-M3 token count of a KB write runs in a phased worker under two slots (Rust `tokenizers`, no torch; `embedding_guard.py`, `token_count_worker.py`), and every KB indexing encode in a phased worker of its own (`index_slot.py`, `encode_worker.py`) whose call bound, the sum of its steps' allowances, is the embedding guard's bound less a 5 s reap margin, so a ticket never reads stuck while its worker is reaped; a caller that goes away kills it. Both pin their thread pools before their imports read them. A count that finds no slot within its hang bound, or gives no answer, gives no count: KB admission refuses a request when a request window is set (`INDEX_REQUEST_WINDOW_SECONDS`, default 0), with `KNOWLEDGE_EMBEDDER_TIMEOUT` for no slot and `KNOWLEDGE_EMBEDDER_UNAVAILABLE` for no answer; otherwise, and for the boot repair, which is never refused, the guard counts inside the embed and, with no answer, bounds the encode by the texts' UTF-8 bytes. The evidence guard counts no tokens: it sizes its bound from the byte bound, so an evidence encode never waits behind KB counts. An encode answers `KNOWLEDGE_EMBEDDER_TIMEOUT` past its call bound or its work's own and `KNOWLEDGE_EMBEDDER_UNAVAILABLE` at any other end. Every ticket is charged the worker's measured load (30 s), which KB admission counts. Built for the **case-evidence encode** (#2905): every evidence encode, reached through `vectorize_file`, runs from the evidence slot, in the KB slot's order, in the same per-job `encode_worker` under the host lock, killed and reaped at the embedding guard's bound before its ticket releases. Each pays a worker's load, about 20 s, inside its tool call. Built for the **query embed** (#2905): every query embed (`embed_query_or_raise`) runs in its serving process's one long-lived query worker, the *query* term below (`query_embedder.py`, `query_worker.py`). Every indexing encode runs at batch 4, a text over `INDEX_RATE_BREAKPOINT_TOKENS` encoded alone (#2920). Built for **`search_file`'s regex** (#2686), since the model writes the pattern: each regex search runs in a phased worker of its own under `SEARCH_SLOTS` = 2 slots (`search_file_tool.py`, `search_file_worker.py`), its file a raw part; an `ITIMER_PROF` timer stops the work past 15 s of its own CPU time (`SEARCH_WORK_CPU_SECONDS`, as the gate's), with `RLIMIT_CPU` past it and a wall backstop at twice it (`SEARCH_PHASES`), and its address space and output scale with the file's characters, UTF-8 and lines, every `str` sized at 4 bytes a character as one astral character makes it (`search_memory_limit`, `search_output_limit`). The search reads the file a line at a time and builds only the windows it returns. Each end is an error the model reads, never a timeout for the engine, so no reactive vectorization follows: past the CPU deadline, the pattern did not finish; past the memory or output limit, it matched more than one search can hold; a pattern `re` cannot build, invalid; no slot within 10 s, retry; past the wall backstop or any other end, unavailable. Keyword search, a substring test the system wrote, stays in the API process. No application claims a victim ordering: where a deployment groups its container's OOM (`memory.oom.group = 1`), a memory-cgroup OOM kills every process in it whatever `oom_score_adj` says. A container limit at or above the worst-overlap formula (*Container memory*, below) leaves no overlap of the jobs' caps that can reach it; one below it is reported, never refused.

**Admission** ([ruling on #2661](https://github.com/FaultMaven/faultmaven/issues/2661#issuecomment-6739425246), #2645). A principal that holds no slot of a worker takes one while one is free; a principal that already holds a slot takes another only while at least two are free, so a slot stays free for a newcomer. A freed slot goes to the waiting principal holding the fewest slots, earliest first among equals, if this rule admits it. A lone principal so uses N−1 of N slots. In a single-tenant deployment the principal is the user who asked: the wait being shared out is people's, and one user's batch would otherwise hold every slot from their teammates. Under `TENANT_PROVIDER=multi` it is the user's enterprise, and its people take turns within it (*Between enterprises*, below). The residual: two newcomers arriving at once can leave one waiting while a third principal holds two slots. `FairSlots` in `worker_process.py` applies it to all five workers: document preparation, Evidence Tier 1, the runbook gate (#2661), the KB token counts (#2851) and `search_file`'s regex searches (#2686). A service account speaks for many people, so a request from an account whose `service_channel` is `slack` may name the person who asked in `X-FaultMaven-Requester` ([ruling on #2852](https://github.com/FaultMaven/faultmaven/issues/2852#issuecomment-6998822644)). The rule above still holds the account, per pool: a requester buys no slot. Among one account's waiters, a freed slot goes to the one whose requester holds the fewest of that pool; then to the requester granted least recently since the account last held no slot and had no waiter, one not granted since then first; then the earliest. A grant takes the account's earliest place in the queue, so accounts rank against each other as they do without requesters, each account's grants are the ones it gets without them, and each person's own jobs run first-in, first-out ([ruling](https://github.com/FaultMaven/faultmaven/issues/2852#issuecomment-7000630527)). `FairSlots` keys a waiter by `(account, requester)`, never by one joined string, since an account id may hold a colon, and keeps one grant stamp per requester, dropped when its account goes idle. So on a two-slot pool the people of a workspace take turns, one job each, never side by side: a second person waits for the first's running job, not for the first's queued batch. At three or more slots they run side by side. The id orders admission and nothing else: authorization, ownership, queries and stored rows see the account. From any other account, or malformed, it is ignored and the request is admitted as the account, with no 4xx. Under it a turn reaches Tier 1 (an attachment or a reclassification) and, through the runbook conversion a resolved turn starts, the runbook gate. The conversion is admitted as the case's creator, so it keeps the requester only when the Slack account created the case.

**Between enterprises** (`TENANT_PROVIDER=multi`). Slots are shared between enterprises first, then between the people of each. The rule above holds with the enterprise as its principal, and the turns it gives one account's requesters go to the enterprise's people: a person is a user, or a user and the requester it names, so someone a Slack service account names takes turns like any colleague. `worker_process.admission_principal` makes the key, `(enterprise, (user, requester))`, from the enterprise the request is bound to; a task the request starts inherits it. Work with no usable enterprise, such as a startup repair, shares one key (`tenant_context.NO_ENTERPRISE`) and is never admitted by user. This replaces, under `multi` only, two earlier statements: that the principal is the user and not the enterprise (#2661), and that a requester id reorders only its own account's jobs (#2852).

What follows for an enterprise, in each serving process:

- It uses at most N−1 of a pool's N slots, so one job at a time on a two-slot pool: document preparation, the token counts, regex searches, and Evidence Tier 1 on two cores or fewer.
- On a larger pool, one person's batch can hold every slot the enterprise may use. A colleague then gets the next of them to free, not the slot kept free, which is for another enterprise.
- As many enterprises as a pool has slots, each running a job, fill it. A newcomer then waits for one job to end.

An operator whose enterprises need more raises the pool's slots, whose memory *Container memory* counts, not the rule.

### Container memory

Memory is the one bound the workers share ([#2921](https://github.com/FaultMaven/faultmaven/issues/2921)). Each job is bounded alone by its `RLIMIT_AS`, and each pool by its slots, but every job draws on the same container. The container's worst overlap is every slot of every pool held at once, each job at its address-space limit, beside the API processes. In the serving processes (*W*, `serving_processes` in `config/worker_stores.py`: `WORKERS`, `ServerSettings.workers`, or 1 under `RELOAD`; the `enterprise` preset sets `WORKERS` to 4, `config/presets.py`), the upload limit in MB (*U*, `UploadSettings.max_upload_size_mb`, `MAX_UPLOAD_SIZE_MB`, which has no upper bound) and the cores (*C*, `index_slot.index_cores()`: the container's CPU quota, else the node's cores, capped at `INDEX_MAX_CORES`):

> worst overlap = supervisor + *W* × (API + buffers(*U*, *C*) + pools(*U*, *C*) + query) + encode

- **supervisor**: uvicorn's supervising process, one per container, present when *W* is above 1 or under `RELOAD` (`run_server`, `server.py`). Before it starts the serving processes it runs the configuration's refusals and, with *W* above 1, the startup migration (`_prepare_workers`). No constant bounds it; it is measured.
- **API**: one serving process's resident memory, without BGE-M3: its queries embed in its query worker (*query*, below; #2905). No constant bounds it; it is measured.
- **buffers**: what one serving process holds for each job it runs: the request, which `worker_process.run` holds twice as UTF-8 while it sends it (its encoded parts and the joined request), and the output, read under the job's output limit and held, while the process reads and parses it, at up to a multiple of that limit, its caller's `*_ANSWER_HOLD` (#3122). The reader (`worker_process._parts`) holds a phased answer's bytes beside its decoding, widened from 2 to 4 bytes a character at an astral one, 7 (`PHASED_ANSWER_HOLD`), or up to 8 when a part holds a lone surrogate, whose `surrogatepass` error copies that part (each part is decoded alone) while the decode runs: Tier 1 and preparation can receive one at their limit, within their 12 and 13; a search's file text cannot (it is decoded with `errors="replace"`), and its invalid-pattern message, `re`'s error text (`search_file_worker._compile`), can carry raw characters of the pattern only in a fragment that does not grow with the pattern, a quote that grows with it (a group name) `repr`-escaped, so with no lone surrogate; a count's answer is two integers; a caller's `json.loads` builds each string again, over-allocated by a quarter and widened the same way, (2 + 4) × 1.25. So preparation, whose one frame line stays alive while it is parsed, holds 1 + 4 + 7.5, rounded up to 13; Tier 1 the parts and its parse, 4 + 7.5, so 12, which the metrics sanity check, lowering an extract both parts carry, also comes to; the gate, whose answer is ASCII, 1 + 7.5, so 9; a count, whose answer is two integers, and a search, whose parse is its head, the reader's 7. Each bounds what its worker's code can write over any input: every collection in an answer that input grows is capped, each cap cited at the constant, except the gate's errors and warnings, uncapped in count but bounded per entry by their templates' length (`GATE_ANSWER_HOLD`'s derivation, `runbook_gate.py`), and three in Tier 1's `file_meta` bounded only by the output limit (`exception_types`, iostat's device lists, the metrics `anomalies`), the densest, metrics regions whose every value is at its costliest per byte (one-character names and timestamps, a `drop`, an uncached `sample_count`), holding 8.5 per byte (#3127). An answer the worker's code cannot write is its defect, outside the term. Each caller reads and parses its answer under the slot (#3128), so a slot holds one at a time; what a request keeps of it after the release is *held answers*, below. The widths and over-allocation are CPython's, measured on 3.11, the image's. Per job: preparation, 13 × `PREPARATION_OUTPUT_LIMIT_BYTES` (its request names a file); Tier 1, the upload's decoded text in, *U* MB when the upload is UTF-8-clean and up to 3 *U* when the decode replaced its bytes with U+FFFD, and 12 × (`TIER1_OUTPUT_BASE_MIB` + `TIER1_OUTPUT_MIB_PER_MB` × *U*) MiB out; the gate, one call's texts in, up to two (verify checks the draft and the text it publishes, `aenforce_runbook_security`), each at most `DRAFT_CONTENT_MAX_CHARS` characters (`modules/knowledge/draft_content.py`; 400 KB of UTF-8; verify's re-emitted text included, refused over the bound before the gate call, #3155), and 9 × `GATE_OUTPUT_LIMIT_BYTES` out; a count, the document's texts in and 7 × `TOKEN_COUNT_OUTPUT_LIMIT_BYTES`, 1 MiB, out (`infrastructure/embedding_guard.py`); a regex search, the file's decoded text in, as Tier 1's, and 7 × `search_output_limit` out, which is the text's UTF-8 and each line's number prefix, plus 1 MiB (`modules/agent/tools/search_file_tool.py`; at most 3 *U* MiB of UTF-8 and *U* + 1 lines, since a decoded byte makes at most one character). Each pool's slots times these. Once per serving process, the query worker's: one query in, at most `QUERY_SENT_MAX_CHARS` = 8,192 of its characters, its line held as text and as UTF-8 at up to 12 bytes a character, an astral character's surrogate-pair escape (`QUERY_REQUEST_BYTES`, 192 KiB), and 4 × `QUERY_OUTPUT_LIMIT_BYTES`, 64 KiB, out (`QUERY_ANSWER_HOLD`: the line, its parse, and the vector decoded and checked before the exchange's lock frees; `infrastructure/query_embedder.py`).
- **held answers**: what a request keeps of a worker's answer once its slot is free: the prepared document, for the conversion; the gate's errors and warnings; a search's matched text; and a Tier 1 extract, its two parts of at most `MAX_STORED_EXTRACT_CHARS` each and its `file_meta`. It is part of the API term: the requests at once bound it, not the slots, and no constant bounds those, so the status names it (`held_answers`).
- **pools**: each per-loop pool's slots times its `RLIMIT_AS`. A pool's slots are made per event loop (`worker_process.loop_slots`), so every serving process has its own: the table's first five rows.
- **encode**: an indexing encode's `RLIMIT_AS`, KB or case evidence (both slots' encodes, #2905), once per container while the host lock (`index_slot.HOST_LOCK_PATH`) holds: one encode at a time per container, whichever serving process holds the lock; with its texts in and `index_slot.encode_output_limit_bytes(texts)` out, which are outside the bounded terms (`encode_buffers`): that limit grows with the write's texts, which no constant bounds. A serving process that cannot open or lock the file encodes without it (`EncodeSlot._lock_host`), so without the lock the term is *W* × `ENCODE_MEMORY_BYTES`.
- **query**: each serving process's one long-lived query worker (`infrastructure/query_embedder.py`, `query_worker.py`; #2905), which holds BGE-M3 and embeds every query, one at a time, at its `RLIMIT_AS`, `QUERY_MEMORY_BYTES` = 6,656 MiB: about 1.5 times its VmPeak at the query bound, measured in the image (3,883 MiB at 2 CPUs, 4,359 MiB with no CPU quota, at 4 threads), rounded up to a whole 256 MiB. A query's size bound is `QUERY_MAX_TOKENS` = 256 BGE-M3 tokens, special tokens included (`embedding_guard.py`): a longer query is embedded on its first 256, its lengths logged, and at most `QUERY_SENT_MAX_CHARS` of it is sent. A long-lived worker sets no `RLIMIT_CPU`; two deadlines replace it: `EMBED_TIMEOUT_SECONDS` (10 s) per query, past which the worker is killed and reaped before the next query, and `QUERY_START_SECONDS` (60 s) from its spawn to `ready`, past which it is killed. A query is sent only while `QUERY_SEND_MIN_SECONDS` (5 s, the measured 4.29 s at the bound beside an encode, rounded up) of its deadline remain; with less, after waiting for another query or a load, it refuses unsent, logged with the time left against the floor, so a deadline kill means the worker itself overran. Every end that reaps the worker (a deadline kill, the start bound, a load failure, an exit, an answer malformed, mismatched or past its limit) is logged with its reason and exit code, and a respawn follows after a backoff of 1 s doubling to 60 s, reset only by a good answer; a query meanwhile refuses with the recoverable timeout, logged as the worker restarting. The caller waits `QUERY_REAP_SECONDS` (1 s) past its deadline for the exchange's own end, a backstop on that wait, not a longer deadline: the worker is still killed at 10 s. The startup preload (`PRELOAD_MODELS`) starts it and waits for `ready` within that bound. Measured in the image at `--cpus 2`, a query at the bound took at most 2.74 s alone, 4.29 s beside an encode, and 8.49–8.98 s with *W* = 4 serving processes querying at once, one query at a time each; with queries queued, a query sent with the floor's 5 s left can still pass its deadline at *W* = 4 (#3194). *W* = 4 beside an encode at 2 CPUs was not measured. The send floor is derived from the 4.29 s, and no other constant is tuned to these figures.

| Pool | Slots | `RLIMIT_AS` per job | At *U* = 10, *C* = 2 |
|---|---|---|---|
| Document preparation | `PREPARATION_SLOTS` = 2 (`modules/knowledge/domain/services/document_preprocessor.py`) | `preparation_memory_limit(U)`: `PREPARATION_MEMORY_BASE_MIB` + `PREPARATION_MEMORY_MIB_PER_UPLOAD_MB` × *U* = 128 + 64 *U* MiB | 2 × 768 = 1,536 MiB |
| Evidence Tier 1 | `TIER1_SLOTS` = max(2, int(*C*)), 2 to 4 (`modules/preprocessing/preprocessing_service.py`) | `tier1_limits(U)`: `TIER1_MEMORY_BASE_MIB` + `TIER1_MEMORY_MIB_PER_MB` × *U* = 96 + 240 *U* MiB | 2 × 2,496 = 4,992 MiB |
| Runbook gate | `GATE_SLOTS` = 4 (`modules/knowledge/domain/services/runbook_gate.py`) | `GATE_MEMORY_BYTES` = 256 MiB | 4 × 256 = 1,024 MiB |
| KB token counts | `TOKEN_COUNT_SLOTS` = 2 (`infrastructure/embedding_guard.py`) | `TOKEN_COUNT_MEMORY_BYTES` = 1 GiB | 2 × 1,024 = 2,048 MiB |
| Regex searches | `SEARCH_SLOTS` = 2 (`modules/agent/tools/search_file_tool.py`) | `search_memory_limit`: `SEARCH_MEMORY_BASE_MIB` (64 MiB) + the text at 4 bytes a character + the answer's text twice at 4 bytes a character (its characters and its line-number prefixes), at most 64 + 4 *U* + 8 × (*U* + (*U* + 1) prefixes) MiB | 2 × 984 = 1,968 MiB |
| Query worker | 1 per serving process (`infrastructure/query_embedder.py`) | `QUERY_MEMORY_BYTES` = 6,656 MiB | 6,656 MiB |
| Indexing encode, KB or case evidence | 1 per container while the host lock holds (`index_slot.HOST_LOCK_PATH`, `infrastructure/index_slot.py`) | `ENCODE_MEMORY_BYTES` = 12 GiB | 12,288 MiB |

At the default 10 MB, two cores and one serving process, the caps sum to 1,536 + 4,992 + 1,024 + 2,048 + 1,968 + 6,656 + 12,288 = 30,512 MiB, about 29.8 GiB, before the API term. The buffers add about 3.99 GiB at the worst input the formula counts, the decoded text replacement characters (Tier 1's and a search's input at 3 *U*): 2 × 13 × 5 + 2 × (2 × 30 + 12 × 61) + 4 × (2 × 0.76 + 9 × 10) + 2 × (2 × 10 + 7 × 1) + 2 × (2 × 30 + 7 × 131) + (0.19 + 4 × 0.06) = 4,088.54 MiB, the encode's outside it. Each further MB of upload limit adds *W* × (2 × 64 + `TIER1_SLOTS` × 240 + 2 × (4 + 8 × (1 + 10))) MiB of caps and *W* × (`TIER1_SLOTS` × (6 + 12 × 6) + 2 × 2 + 2 × (6 + 7 × (3 + 10))) MiB of buffers (a search's output limit grows with the text's UTF-8 and 10 MiB a MB for the line-number prefixes while they have 8 digits, below about 95 MB): on two cores and one serving process, 792 MiB of caps and 354 MiB of buffers, 1,146 MiB a MB in all. At 50 MB one Tier 1 slot is 12,096 MiB. Each further serving process adds the first five rows, the query worker, the API term and the buffers again, and the first past one adds the supervisor term; each core past two, up to four, adds a Tier 1 slot.

The formula bounds the jobs' caps, not resident use. `RLIMIT_AS` counts every mapping a job makes, so a job's resident peak is below its cap, and a job that reaches its cap ends in its own process without taking more of the container. At the cap, preparation refuses the document as out of memory (`DOCUMENT_TOO_COMPLEX`) and the gate as `validation_too_large`; Tier 1 gives the preview with `error_fallback`; a regex search is told its pattern matched more than one search can hold; a count gives no answer, and KB admission refuses a request with `KNOWLEDGE_EMBEDDER_UNAVAILABLE` when a request window is set (`INDEX_REQUEST_WINDOW_SECONDS`, default 0; otherwise, and for the boot repair, which is never refused, the guard counts inside the embed and, with no answer, bounds the encode by the texts' UTF-8 bytes); and an encode gives no answer, which KB indexing answers `KNOWLEDGE_EMBEDDER_UNAVAILABLE` and `vectorize_file` reports as the embedder unavailable; the query worker exits, its query refuses with `KNOWLEDGE_EMBEDDER_UNAVAILABLE`, and a respawn follows after its backoff. A native allocator that fails under the cap can abort its worker with a signal instead of raising: Tier 1, a count and an encode then answer as above, the gate answers `RUNBOOK_VALIDATION_UNAVAILABLE`, and preparation refuses the document as unreadable while parsing (stage 1) but fails the conversion with a 500 after it. A limit at or above the formula leaves no overlap of the jobs' caps that can reach it; that holds for the jobs only. The supervisor and API terms are measured, not bounded. The evidence encode, which grew a serving process by about 0.3 GiB for one 10 MB upload's source code and 1.6 GiB for a log (measured on #2934), now runs in an encode worker under the encode term (#2905). A limit below the formula is sized from resident use, which grows with the input. The resident peaks measured for this formula are recorded in its pull request (#2934), not here, because they move with every parser, model and limit.

Whether the container's OOM is grouped is the deployment's choice. On cgroup v2, recent Kubernetes releases group a container's OOM (`memory.oom.group = 1`), and the kubelet can opt out. Where it is grouped, one OOM kills the container whole, the API process with its workers, and every request and turn in flight fails. Where it is not, each worker's `oom_score_adj` makes it the kernel's first choice. Standalone compose sets no container memory limit, so no container OOM is reached there; a host-wide OOM still can be, the kernel does not group it, and each worker's `oom_score_adj` makes the workers its first victims.

A formula over the container's limit is reported, never refused at startup ([ruling (c)](https://github.com/FaultMaven/faultmaven/issues/2853#issuecomment-6996091690)). A refusal would stop a running deployment, a standalone `docker run --memory` included, the moment a setting moved the formula past its limit. The report is #2921's configuration status (Enforcement, below): `container_memory` on `GET /admin/config/status` gives the bounded terms, Tier 1 at its worst input, each serving process's query worker (`query_bytes`) and the encode once, as under the host lock, as `job_caps_bytes` (the lock-less term is `encode_without_host_lock_bytes`), with the `headroom_bytes` the container's limit leaves, and lists the supervisor, API, the encode's buffers and the held answers as outside it (`unbounded_terms`). Startup logs a warning when the caps exceed the limit, and a failure of that check is logged by its class, never refused.

### Enforcement

| Check that fails on the next violation | Status |
|---|---|
| A responsiveness test with a stage that holds the interpreter lock in C (for example a large `re.sub`); it fails on a thread-only design. | Built for document preparation (#2622): `test_a_stage_holding_the_lock_in_c_leaves_the_event_loop_free` in `tests/unit/modules/knowledge/test_document_extraction_off_the_loop_2153.py`. Its stage holds the lock in a C loop without a regex, so the test adds no ReDoS pattern. Built for Evidence Tier 1 (#2637): `test_an_extraction_past_its_deadline_stops_at_it` in `tests/unit/modules/preprocessing/test_tier1_runs_in_a_killable_worker_2637.py`, with an extractor that holds the lock in C (a cubic `re.sub` over a constant) and one that loops in Python: while it runs the loop turns three times with its worker alive, and once the preview is given no thread of the API process is inside the extractor and its worker was killed. Built for the runbook gate (#2661): `test_a_check_past_its_deadline_is_killed_and_refused` in `tests/unit/modules/knowledge/test_runbook_gate_runs_in_a_killable_worker_2661.py`, the same two checks, driven through `POST /knowledge/documents` and `POST /knowledge/runbooks/create`. Built for the query embed (#2905): in `tests/unit/infrastructure/test_query_embeds_in_a_long_lived_worker_2905.py`, `test_a_query_past_its_deadline_is_killed_and_the_next_answers` (no thread of the API process inside the query, the worker reaped, the next query answered after the backoff), and `test_a_query_embed_answers_while_an_evidence_encode_worker_hangs` in `test_kb_encode_runs_in_a_killable_worker_2851.py`. |
| A census of thread offloads over user-sized input, each naming the mechanism that keeps its deadline. | Built (#2622): the table below, kept equal to the files by `tests/unit/architecture/test_thread_offload_census_2622.py`. The test checks the set of files, not each one's mechanism: a file that starts or stops offloading fails it until its row is added or removed. |
| Each in-process path over user input names its input limit and its growth test, or it moves to a worker. | Built (#3116). Sub-stage B of #2596's in-process stage built the growth tests (pin 3): B1 declared the KB query's and the coverage scan's limits; B2 made the Tier 0 classifier's patterns linear in its sample; B3 declared `redact_log_line`'s limit, applied Presidio's spans in one pass and gave `vectorize_file`'s split its growth test; B7 declared the title scrub's limit; B6 declared `search_file`'s keyword query limit and gave keyword search its growth tests; B5a refused YAML anchors, aliases and nesting past 32 levels before the paste classifier loads, made `reverse` one pass and gave `deep_analysis`'s section search its keyword limits, each with its growth test. B5b made the KB document search's phrase test and excerpt linear under the semantic search's query limit, bounded the case-to-runbook source and `case_evidence_search`'s question, and declared `core/processing/log_analyzer.py` unreachable; B5c deleted it, with the rest of `core/processing/`, `CaseDataIngestionService`, `ILogProcessor` and their wiring. B5d held every write of KB document text to `DRAFT_CONTENT_MAX_CHARS`, verify's frontmatter rewrite included (#3155). The table below lists today's paths; nothing yet fails when a new one appears. Sub-stage A moved `search_file`'s regex to a worker (#2686) and refused YAML anchors, aliases and deep nesting at every frontmatter load (#2674); Phase 4 entity extraction was removed from intake (#2644). A growth test is a `tests.wallclock.assert_linear_growth` check (`tests/wallclock/growth.py`). |
| The configuration status reports the computed worst overlap (*Container memory*) beside the container's limit. | Built (#2921). In `tests/unit/api/test_container_memory_status_2921.py`, `test_the_cgroup_parse_matrix` reads each cgroup state with its source (an unreadable `memory.oom.group` keeps the limit); `test_the_worked_figures_at_ten_mb_one_process_two_cores`, `test_each_further_upload_mb_adds_1146_mib` and `test_a_second_serving_process_adds_its_pools_buffers_and_the_supervisor` pin this section's figures as literals. `tests/unit/infrastructure/test_worker_answer_hold_3122.py` reads and parses each caller's worst answer at its output limit under `tracemalloc`, with a lone surrogate too for Tier 1 and preparation, and holds it within its `*_ANSWER_HOLD`, plus a fixed slack for other threads' allocations, and above that less one (#3122); `test_answers_bound_to_slot_3128.py` beside it holds eight Tier 1 answers over two slots within the two slots' term (#3128). In `tests/integration/api/test_container_memory_status_2921.py`, `test_the_app_starts_serves_and_reports_under_every_cgroup_state` boots the app over the limit (reported, warned once) and under absent, invalid and unreadable cgroups, and `test_the_app_starts_and_serves_when_the_check_raises` boots it with the check failing. |
| A cold worker's work, after it reports `working`, compiles no regular expression a module could have compiled at import. | Built for Evidence Tier 1 (#3475): `test_the_work_step_compiles_only_its_own_stand_in` in `tests/unit/modules/preprocessing/test_tier1_warm_before_work_3475.py` counts every compile from any frame over six config rows; the one left is spelled for the file. |

**In-process work over user input.** Work that runs inline in the API process, on the event loop, never enters the census below, which lists thread offloads only. Under the sentence above each such path names the pattern's author, its input limit and its growth test, or it moves to a worker. Paths are `faultmaven/` relative.

| Path | Input, and who writes the pattern | Input limit | Growth test | Disposition |
|---|---|---|---|---|
| **Moved:** `search_file`, the model's regex (`modules/agent/tools/search_file_worker.py`, `regex_excerpts`, `regex_lines`; run by `SearchFileTool._regex_in_worker`) | The model's pattern over an evidence file | The file, by `MAX_UPLOAD_SIZE_MB`; the pattern, by nothing | not needed: no longer in the API process | Moved to a Principle 14 worker per search (#2686), since the system did not write the pattern. Keyword mode stays in-process: the next row |
| `search_file`'s keyword search (`modules/agent/tools/search_file_worker.py`: `keyword_excerpts` at `:141` and `keyword_lines` at `:188`, merging windows by the regex search's rule, `_merged_windows` at `:52`; run inline by `SearchFileTool.execute_with_context`, `modules/agent/tools/search_file_tool.py:528-535`) | The system's substring test, each keyword the model's, over an evidence file | The query: `KEYWORD_QUERY_MAX_CHARS` = 128 characters (`search_file_tool.py:61`), a longer one refused before the file is read (`:464`), since each line's test grows with the terms' length; the file, by `MAX_UPLOAD_SIZE_MB`. Measured at the limit over 10 MB: at most 0.24 s per MB for terms of one letter with another near their end (where the substring search pays most) on lines of that letter, at most 0.08 s per MB for `ERROR WARN zzznomatch` over a log holding `ERROR` on every line (21.5 s over 12.3 MB on `main`) | `tests/unit/modules/agent/tools/test_keyword_search_linear_3116.py`: `test_a_hostile_query_is_linear_in_the_file` (one term of 128, two of 63, seven of 17 and 32 of 3 on 2,400-character lines) and `test_a_keyword_on_every_line_is_linear_in_the_file` (`ERROR` and `ERROR WARN zzznomatch`; the excerpts format super-linear on `main`, the count format linear there), each in both formats (marked `performance`); the answers within the limit `main`'s for the first `cap` and their total, captured at `9e50bf1b0` (`keyword_search_oracle_9e50bf1b0.json`), with the regex search's; a 129-character query refused before any read | Stays: one pass keeps the first `cap` windows and counts the rest, and the fallback tests every keyword in one more (#3116 B6) |
| `search_file`'s vocabulary scan (`modules/agent/tools/search_file_tool.py:1003-1011`; its patterns at `:910-919`, run at `:1017-1026`) | The system's patterns over the first 102,400 characters | 102,400 characters | `tests/unit/modules/agent/tools/test_vocabulary_scan_2723.py` | Stays: its patterns are linear (the host:port pattern is `HOST_PORT_RE`, `utils/host_port.py`, #2723) |
| The Tier 0 classifier (`modules/preprocessing/classifier.py:433`, `:637`, `:1016`; on a paste, `paste_shape` at `:670`, sampling at `modules/preprocessing/paste_shapes.py:315`, `:321`) | The system's patterns over the first 5,000 characters; on a paste, its shape rules and the YAML loader over a sample and the JSON parse over a longer prefix; on a CSV or TSV upload, a split with no pattern over the whole first line (`classifier.py:1012`) | 5,000 characters, lowercased after the cut on the rule path (`:637`), so up to 10,000 code points (`İ` lowercases to two); on a paste, `SAMPLE_CHARS` = 20,000 characters for the rules and the YAML loader and `JSON_PARSE_CHARS` = 2,000,000 for the JSON parse (`paste_shapes.py:55`, `:65`); the first line at `:1012`, the file to `MAX_UPLOAD_SIZE_MB`. The email pattern runs only behind the short-text gate, at most 1,500 characters and 25 lines (`_SHORT_TEXT_MAX_CHARS`, `_SHORT_TEXT_MAX_LINES`, `:1098-1099`), so over at most 3,000 code points, as do the key-value and numeric-column patterns (`:1189`, `:1196`): each rescans a run of blank lines from every line start, bounded there by the 25 lines | `tests/unit/modules/preprocessing/test_classifier_linear_patterns_3116.py`: each rewritten pattern linear up to its bound (10,000; the email 3,000; the config hint's unlowercased 5,000) under its site's flags, its `main` form super-linear; `classify` linear up to the sample for an upload and a paste on six run shapes, each super-linear on `main` (0.3-1.6 s a call at 4,992 characters), marked `performance` (run by `benchmarks.yml` without coverage, under which it cannot decide); the literals of every test module that uses `DataClassifier` classified as on `main`. `tests/unit/modules/preprocessing/test_classifier_pattern_equivalence_3116.py`: each rewrite's answer (yes/no; the prose pattern's `findall` count) equal to `main`'s over every short string of its alphabet, a seeded sample and the KB pack's chunks. `tests/unit/modules/preprocessing/test_paste_yaml_bounded_3116.py`: a paste of five merge-alias levels and one nested a level past the bound neither claimed nor loaded (a spy on `yaml.load`); an anchored compose paste uncertain; the YAML rule linear up to `SAMPLE_CHARS` on three admitted shapes, nesting at the bound among them, and on admitted YAML followed by a flow nest a quarter of the sample deep, super-linear on `main` (marked `performance`) | Stays: its patterns are linear in the sample (#3116 B2). On a paste, the YAML rule refuses any anchor or alias, and nesting past `YAML_MAX_DEPTH` = 32 levels (`paste_shapes.py:60`), from the parse events before it loads (`:289`, the scan `utils/yaml_scan.py` that frontmatter shares): merge-key aliases expand exponentially on load (six levels, 508 bytes, took 2.9 s on `main`), and deep flow nesting is quadratic in libyaml's parse and load alike. Such a paste is left to the next rule (#3116 B5a) |
| The coverage scan, `extract_time_range_ts` (`modules/preprocessing/extractors/utils.py:894`, splitting off only the lines it scans (`:962`, `:990-992`), each read through `_window_search` (`:672`); called at `modules/preprocessing/preprocessing_service.py:1308` in the parent, and at `core/investigation/milestone_engine/milestone_inference.py:134`, there over an evidence extract the model wrote; both pass `allow_stated_dates=False`, which reads the line each end stops on a second time for stated dates (`_stated_date_test`, `:632`, #3321, #3326)) | The system's timestamp patterns over the first 10 lines and at most the last 100 (`_HEAD_SCAN_LINES`, `_TAIL_SCAN_LINES`, `utils.py:65-66`); for stated dates, a key regex per match with `=` or `:`, or only blanks, in the 64 characters before it once blanks and a value lead (an opener or a weekday) are stripped from their end, none for any other match, whose stated-date lead is a string comparison on those characters | 110 lines, each read whole up to `COVERAGE_LINE_SCAN_MAX_CHARS` = 2,048 characters plus a 64-character margin, and a longer one only at its first and last 2,048, each with the margin (`utils.py:72`, `:76`), on both calls; a timestamp only in the middle of a line longer than both windows is not found. A key is read in the 64 characters before its match, and a line's leading key once within the head window (`:653`), so the stated-date reads are bounded by the matches the two windows hold | `tests/unit/modules/preprocessing/test_coverage_line_window_3116.py`: linear in line length up to the whole-line read and no pattern reading past a window on longer lines, with and without stated dates; key reads within their bounds on 180 KB and 1.8 MB lines of stated dates, and none for a match without a separator before it, 180 KB lines of `since` leads included; timestamps at either end of a long line found, and the results as on `main` for the split and for the lines a plain cut misread | Stays: the windows bound it by construction (#3116 B1), as the vocabulary scan's and the classifier's prefixes do |
| The forwarded read, `a_line_dates_the_content` (`modules/preprocessing/extractors/utils.py:1019`, its label rule `_a_label_stamp_goes_on` at `:1039`), asked through `PreprocessingService.takes_a_caller_instant` (`modules/preprocessing/preprocessing_service.py:1372`) by `modules/agent/domain/services/investigation_service/attachments.py:555`, only for a paste carrying `observed_at` whose scan read no time at either end (#3349) | The system's timestamp patterns and `_LINE_KEY` over every line holding a digit, each read whole on the observation path | `FORWARDED_READ_MAX_CHARS` = 65,536 characters (`preprocessing_service.py:354`); longer content is not read and takes no caller instant. At the limit the worst shape, one-digit lines, took 0.11-0.25 s (median 0.16 s) on a development machine under load; newlines only and one-letter lines, skipped for holding no digit, 0.01 s. The label rule's note test, `_BRACKETED`, is one anchored match per labelled line: measured at most 0.042 s on labelled shapes at the limit, and no growth test runs it | `tests/unit/modules/preprocessing/test_coverage_line_window_3116.py`: the same number of pattern reads a line at a quarter, half and all of the limit, none past its line (`test_the_forwarded_read_grows_with_the_line_count`), and none on a 180 KB line (`test_a_line_past_the_cap_is_not_read`) | Stays: the character limit bounds it, and its reads are linear in the lines within it |
| **Removed:** Phase 4 entity extraction (formerly in `modules/preprocessing/preprocessing_service.py`, `extract_entities_for_data_type(detailed_data_type, content)`); no longer a path over user input | The system's patterns over the whole upload | The file, by `MAX_UPLOAD_SIZE_MB` | none | Removed from intake (#2644); the registry is retired by ruling (#1708) |
| Frontmatter (`utils/frontmatter.py`, `load_frontmatter_yaml` and `load_post`: every frontmatter load, `parse_frontmatter`, the gate's `_extract_metadata`, preparation's field test, the scan, verify's and the title scrub's `python-frontmatter` loads, and verify's tags) | YAML the author writes, over the frontmatter block | The runbook upload, by `MAX_UPLOAD_SIZE_MB` (`upload_document`'s size check, `modules/knowledge/api/routes.py`); the conversion upload, by the same setting (`convert_document`'s size check, `modules/knowledge/api/conversion_routes.py`); the draft edit, by `DRAFT_CONTENT_MAX_CHARS` = 100,000 (`modules/knowledge/draft_content.py:26`; `DraftUpdateRequest.content`, `modules/knowledge/domain/models/conversion.py:275-279`), parsed on verify (`conversion_service/service.py:2238`), whose re-emitted text is held to it too (`:2263`, #3155): before #2674 `frontmatter.dumps` re-emitted aliases expanded, so a 62 KB draft published 30 MB; the scan (`runbook_scan.py`); the manual create form (`RunbookCreateRequest`, `conversion_routes.py`) declares no `max_length` beyond `title`, but `RequestBodySizeLimitMiddleware` (`api/middleware/body_size.py`, mounted by `setup_middleware` in `bootstrap/middleware.py`) caps the whole JSON body at `MAX_UPLOAD_SIZE_MB` | none yet (sub-stage B) | Anchors, aliases and nesting past `MAX_FRONTMATTER_DEPTH` = 3 levels refused at every load, from the parse events, before any value is built (#2674; the scan `utils/yaml_scan.py`, which the paste classifier shares): the gate answers "YAML anchors and aliases (&name, *name) are not allowed in runbook frontmatter; write each value out in full" or the depth's own sentence, verify a draft stored before them with the same 422, every other load reads the frontmatter as unparseable. Verify's re-emission reaches up to about 11.5 times its draft, measured (block re-emission and PyYAML's 10-character `\U…` escape per astral character together), and a verified text over `DRAFT_CONTENT_MAX_CHARS` is refused before anything is written (#3155) |
| The query classifier (`modules/agent/domain/services/query_classifier.py`, `classify_query`) and the continuation gate (`modules/agent/domain/services/out_of_band.py`, `reads_as_continuation`) | The system's patterns over the user's message | `classification_window`: the whole message up to 4,000 characters, else its first and last 2,000, cut at whitespace (at most 4,003; #2798) | `tests/unit/modules/agent/domain/services/test_query_classifier.py` (`TestClassificationReadsABoundedWindow`, `TestTheWindowsSeam`), `test_out_of_band.py` (`TestTheContinuationGateIsBounded`) | Stays |
| Title generation's scrub (`modules/case/api/title_generation.py`: `_redact_title_source` at `:714`, the first step of `_scrub_title_source` (`:753`) and `_has_problem_statement` (`:945`); `_sanitize_title_content` at `:608`; the context read, `_extract_user_signals_from_context` at `:852`; each on a redaction thread, `in_redaction_pool`) | The system's patterns (the sanitizer's regex half, `redact_secrets`, then the email, phone, IPv4, URL and path patterns) over each title source: the problem statement, evidence and file summaries, the user messages, the case description and the regenerate route's hint | `TITLE_SOURCE_MAX_CHARS` = 4,000: at most the first so many characters of a source are kept, cut back to a whitespace. It is redacted once, read with what follows them up to `reading.WINDOW_CHARS` = 1,900,000 characters, since what names a secret may come after it, so no span the cut splits leaves a fragment (#1967). A case whose scrubbed substance is empty is refused (`:1137`), so no prompt is built from its raw context. The context read: its 10 messages (`CONTEXT_MESSAGE_LIMIT`), each within the request body limit (`MAX_UPLOAD_SIZE_MB`), split and filtered in one linear pass | `tests/unit/modules/case/test_title_source_limit_3135.py`: `_scrub_title_source` and `_has_problem_statement` linear up to 4,000 on `"a."` and `"a@"` and, with `_extract_user_signals_from_context`, on a long dotted token among words (all through a sanitizer that redacts nothing, as the real one does to these shapes, so the growth measurement can decide under the 4,000 cap, #3262), and, through the real sanitizer, on dotted runs between spaces; super-linear on `main` for `"a."` and that token (marked `performance`); a source within 4,000 redacted as on `main`, the 4,000/4,001 edge, and a secret named after the cut hidden before it; a secret straddling the cut leaves no fragment, before a run with no whitespace and after shrinkage; the email marks equal to `main`'s, the class's `|` removed, over every short string and a seeded sample | Stays: its patterns are linear in the window, the email pattern's run read once (#3116 B7) |
| The KB query patterns (`infrastructure/knowledge/knowledge_vector_store.py:105-112`, used at `:1225`, `:1297`; the tokenizer split `_TOKEN_SEPARATORS.split(query)` at `:1201`) | The system's patterns over the query | `KB_QUERY_MAX_CHARS` = 1,000 characters (`models/interfaces.py:505`): `hybrid_search` refuses a longer query before anything runs (`knowledge_vector_store.py:935`, `KnowledgeQueryTooLong`); `kb_qa`, the model's question, answers one as a tool error with no store call (`modules/agent/tools/kb_tool_adapter.py:95`), after one `strip` and a length check, as `case_evidence_search` does (its row), and sends one within it to `hybrid_search`, where this row's patterns read it; `search_knowledge` refuses a longer raw query the same way before its sanitizer runs (`modules/knowledge/domain/services/knowledge_service.py:672`, #3116 B3), and cuts its sanitized query back to the last whitespace within it (`_cut_to_query_limit`, `:542`). Its bounded callers are within it: the engine's own search for a turn without tools (300), the KB-question lookup's 300, and its topic's 200 and context's 300 | `tests/unit/infrastructure/knowledge/test_kb_query_limit_2721.py`: `_extract_search_keywords` and `_query_has_identifier` linear from a first window at the limit (in the required suite, not marked `performance`), each rewritten pattern's yes/no equal to its old one over every short string, the bounded callers' limits compared to it; `kb_qa`'s refusal, a fixed count of linear built-in passes with no growth test (pin 3, as ruled on #3116), pinned before any store call by `test_kb_qa_answers_a_longer_question_with_no_store_call` | Stays: the error-code, service-name and dotted-name patterns start a match only at the start of their run (a negative lookbehind), linear and answering as before (#2721) |
| `redact_log_line` (`infrastructure/logging/url_redaction.py:426`: `redact_urls` at `:123`, then `redact_credential_headers` at `:413`, #2865; run by the logging renderer, `redacting_renderer` at `:550` (calling it at `:544`, and over a cut record's whole frames at `:507`), in every formatter `build_log_formatter` builds: the API process, the maintenance jobs and alembic) | The system's URL and credential-header patterns over each log record, inline on every record; [§7](#7-observability-by-default) bars case content from a log line, and S4 (#2890) removes the sites that still carry it | `LOG_LINE_MAX_CHARS` = 65,536 rendered characters (`url_redaction.py:468`): a longer record is never redacted, and the renderer writes [§7](#7-observability-by-default)'s bounded replacement in its place; redaction can lengthen a line within it up to 3x. A cut record's frames are redacted whole before their cut (`:507`), at a cost linear in their length, which `LOG_LINE_MAX_CHARS` does not bound | `test_redact_log_line_is_linear_up_to_the_limit` and `test_the_frames_cut_is_linear_past_the_limit` in `tests/unit/infrastructure/logging/test_log_line_limit_3116.py`. A line of scheme separators (`a://` repeated) is covered by its fixed pass count alone (pin 3, as ruled on #3116): with no `?`, the URL pass ends after one scan (`url_redaction.py:130`, bytes `:137`), and with no scan word the header pass ends after a lowercase copy and one find per word (`:387-389`, bytes `:426-428`); `test_a_line_of_separators_is_returned_after_a_fixed_count_of_scans` pins that each arm returns its input unrebuilt. Its growth case left the parametrization, read undecided on the benchmark runner in both arms (bytes, run 46235414576; str, run 46261177348). The window's positive control, `test_the_window_catches_a_quadratic_term_16x_the_str_arm` (marked `performance`), adds a quadratic term 16x the `str` arm's cost at the limit. Its power, measured in ten local runs on one machine and not a guarantee on the runner: a term about 12x that cost read super-linear every time, 8x about half the time, 4x never (undecided), 2.5x linear; `test_a_long_near_miss_line_does_not_blow_up` and `test_a_line_of_many_scheme_separators_does_not_blow_up` in `tests/unit/infrastructure/logging/test_url_query_redaction.py`; `TestTheCostIsLinear` in `tests/unit/infrastructure/logging/test_credential_header_redaction_2865.py` | Stays: its limit declared (#3116 B3) |
| `CaseRedactionContext.reverse` (`infrastructure/security/case_redaction.py:314`; inline at `modules/agent/domain/services/investigation_service/turn_results.py:134`, and per anchor line through `mint_chat_data_offer`, `core/investigation/milestone_engine/engine.py:1485`) | The system's token pattern, `<[^<>]+>` (`case_redaction.py:43`), over the model's reply, each token looked up in the case's registry and left as it is when not a key | The reply, by `STRUCTURED_OUTPUT_MAX_TOKENS_CEILING` = 16,000 tokens (`core/investigation/milestone_engine/generation.py:135`, which the truncation ladder reaches); the registry, by nothing (every distinct value redacted over the case, kept 168 h), so the reply is read once whatever the registry's size | `tests/unit/infrastructure/security/test_reverse_one_pass_3116.py`: `test_reverse_is_linear_in_the_reply_and_the_registry_together` (n placeholders against n entries; super-linear on `main`, marked `performance`); the answers `main`'s loop's on keys the sanitizer minted from log lines, every entity type's key and narrow keys that prefix one another; every regex pattern's and default Presidio entity's key matched whole; a replaced value not scanned again | Stays: one pass, where `main` scanned the reply once per registry entry (#3116 B5a) |
| `deep_analysis`'s section search, `LocalTier2Service._find_relevant_sections` (`core/preprocessing/tier2/local_service.py:167`; inline in `analyze`, `:91`; the default backend, `DEEP_ANALYSIS_BACKEND=local`, `config/settings.py:2908`) | The system's substring test, each keyword a word of the model's query (`modules/agent/tools/deep_analysis_tool.py:124`), over a stored upload | The upload, by `MAX_UPLOAD_SIZE_MB`; the keywords, `DEEP_ANALYSIS_MAX_KEYWORDS` = 32 and `DEEP_ANALYSIS_MAX_KEYWORD_CHARS` = 128 (`local_service.py:42-43`): distinct words of three or more characters, taken in query order (those that name an address by its placeholder first, #3710) while they number at most 32 and hold at most 128 characters in all (each line's test grows with their length; 128 is `search_file`'s keyword query limit, measured for the same test), the rest ignored, not refused, since the query reaches the model whole. A window's length is a running sum, each line added as the window's end passes it and dropped as its start does (both only move forward), with nothing stored per line; each section's text is joined once, and the search stops at `max_excerpts` sections | `tests/unit/core/preprocessing/test_deep_analysis_sections_3116.py`: `test_the_search_is_linear_in_lines_and_keywords_together` (n lines, none matching, and n distinct keywords; super-linear on `main`) and `test_the_search_is_linear_in_lines_and_keyword_length_together` (n lines of 2,400 characters and, after one keyword of 121, 31 near misses of about n characters; super-linear on `main` and under the count limit alone), marked `performance`; the sections `main`'s on 611 queries within both limits, CRLF, `İ` and long lines among them, captured at `fc3fa51f2` (`deep_analysis_sections_oracle_3116.json`); the 33rd distinct keyword, and the word that passes 128 characters with every word after it, not searched for | Stays: linear in the upload under its keyword limits (#3116 B5a) |
| The chat-data anchors, `locate_blocks` (`core/investigation/chat_data.py:57`; called at `:218` by `mint_chat_data_offer`) | Whole-line equality, each anchor line the model's, over the user's typed message | `MAX_CHAT_DATA_ANCHORS` = 50 anchors (`modules/case/domain/models/chat_data.py:32`, cut at `chat_data.py:216`); the message, by the request body limit | none: each anchor reads the message's lines at most three times, so the cost is linear with a constant of at most 50 | Stays |
| The time-window parse, `_extract_time_window_from_query` (`core/investigation/prompts/context_builder/evidence.py:85`; called at `:1087` only behind `timeline_rerank_enabled`, default off, `config/settings.py:3083`) | The system's time patterns (`evidence.py:32`, `:51`) over the user's message | The message as `sanitize_user_input` cuts it, 10,000 characters (`context_builder/text_shaping.py:454`, called at `context_builder/assembly.py:911`) | none: its quantifiers are bounded but for whitespace runs, each read once per match attempt | Stays |
| The KB document search, `fulltext_search_documents` (`modules/knowledge/domain/services/knowledge_service.py:3296`, `POST /documents/search`): each document's title and content scored by `_score_text_match` with `_contains_phrase` (`:432`) and the word overlap, and each result's excerpt cut by `_match_excerpt` (`:473`), each call on a thread (`:3401`, `:3446`) | The system's word tokenizer, `_tokenize` with the pattern `_token_re` picks (`:397`): `\w+` (`_MAIN_TOKEN_RE`) for ASCII text, and otherwise `_TOKEN_RE` (`:394`), a `\w+` run that also continues through the Mn and Mc marks written inside words (#3157), over the caller's query and each visible document | The query: `KB_QUERY_MAX_CHARS` = 1,000 characters, a longer one refused before anything runs (`:3354`, `KnowledgeQueryTooLong`; the route answers 422 first, `fulltext_search_documents` in `modules/knowledge/api/routes.py`); at most `_MAX_SCORED_DOCUMENTS` = 500 documents (`:341`); a document's content, by `DRAFT_CONTENT_MAX_CHARS` = 100,000 for each of its four writers (#3155): the upload (`:2415`) and the edit (`:3610`) by their own checks, verify by its check of the text its frontmatter rewrite would publish (`conversion_service/service.py:2263`, refused before anything is written), and every `ingest_runbook` caller, the pack seed included, by the check that is its first statement (`:1587`; a pack runbook over it fails and is reported, its prior row still served). Rows verified before #3155 may be longer. Measured at 1,000,000 characters, on a host at load average 13: about 89 ms to tokenize one document, and 60.6 s end to end for 500 of them from the shipped runbooks' text with a 137-word query and 100 excerpts, the event loop's lag at most 121 ms, the work scaling linearly with the content past it; at 100,000 characters, 7.8–9.2 s and 28 ms | `tests/unit/modules/knowledge/test_fulltext_search_linear_3116.py`: `test_the_phrase_score_is_linear_in_content_and_query_together` and `test_the_excerpt_is_linear_in_content_and_query_together` (content to 100,000 characters, the bound on every write of a document's text, and query words to the limit, together; super-linear on `main`), marked `performance`; the phrase test `main`'s over every pair of a token-list corpus, the excerpt `main`'s over the pack's runbooks wherever `main` anchored where the words rule does (#3161), and the search's answers `main`'s over the pack, `main`'s functions at `78b0e8669` run as the oracle; a 1,001-character query refused by the service and by the route | Stays: the phrase test is one substring search over the space-joined tokens, and the excerpt finds the phrase by that same search, else by one more that lets the last word continue (#3161), and reads the content's words a fixed number of times, where `main` compared the query at every offset and ran a regex per query word (#3116 B5b) |
| The case-to-runbook source: `CaseConversionRequest.from_case` (`modules/knowledge/domain/models/conversion.py:354`, inline at resolution, `core/investigation/milestone_engine/runbook_creation.py:205`), then `case_source_text` (`modules/knowledge/domain/services/conversion_service/case_source.py:68`; inline in `_convert_from_case_impl`, `conversion_service/service.py:683`, before `model_boundary_redacted`, `:1024`) | No pattern: the resolved case's fields, joined, then redacted (the shared redaction patterns, linear); `from_case` classifies each solution against only the actions with its content key (`solution_content_key`, `action_content_key`), indexed once, the record's executed actions read once (`executed_actions`, then `solution_outcome` with no record for the rest; #3140 S4c-2b), where `main` scanned every action for each solution (1.68 s at 4,000 of each, as the review of #3153 measured; 20 ms now) | `CASE_SOURCE_MAX_CHARS` = 100,000 characters (`case_source.py:19`), measured before redaction: over it, whole parts are cut, proposed solution blocks first (last first), then the evidence briefs (last first), then the validated hypotheses, then the working conclusion's reasoning, and the source ends with "[case material cut at the 100,000-character limit]", a line outside the count, and a WARNING names the case and both sizes. The title, problem, root cause, its conditions and mechanism, the applied blocks and the working conclusion's statement are never cut: when they alone pass the limit the conversion is refused (`:116`, `ConversionRejectedError`, `CASE_SOURCE_TOO_LONG`), and the conversion at resolution logs it and goes on | `tests/unit/modules/knowledge/test_case_source_limit_3116.py`: `test_the_cut_is_linear_in_the_proposed_blocks` (from just over the limit to about 9x it, every call cutting) and `test_from_case_is_linear_in_solutions_and_actions_together` (n solutions and n actions; super-linear on `main`), marked `performance`; the source `main`'s byte for byte within the limit, captured at `78b0e8669` (`case_source_oracle_78b0e8669.json`); the cut against a quadratic re-join on 300 random cases; the refusal before redaction | Stays: each length is summed, not re-joined, so the cut is linear in the case (#3116 B5b) |
| `case_evidence_search`'s question (`modules/agent/tools/kb_tool_adapter.py:232`) | No pattern before the refusal: one `strip` and a length check over the model's question | `KB_QUERY_MAX_CHARS` = 1,000 characters, a longer question answered as a tool error in `kb_qa`'s words before any call (`kb_tool_adapter.py:232`); its schema states it. A question within it is embedded once (`embed_query_or_raise`, in the query worker, *Container memory*'s query term, on at most its first 256 tokens; the case store has no hybrid search, so the KB query patterns never read it) and reaches the synthesis call through the turn's case redaction (the census's `infrastructure/security/case_redaction.py` row) | none needed: a fixed count of linear built-in passes (pin 3, as ruled on #3116). `test_a_longer_question_is_refused_with_no_call` in `tests/unit/modules/agent/tools/test_case_evidence_question_limit_3116.py` pins the refusal before any call; `test_the_schema_states_the_limit` the schema | Stays (#3116 B5b) |
| **Worker-contained:** the evidence YAML load (`modules/preprocessing/extractors/config_extractor.py:379`) | The YAML loader over an uploaded config | The upload, by `MAX_UPLOAD_SIZE_MB` | not needed: not in the API process | Runs in the Tier 1 worker (`modules/preprocessing/extraction_worker.py:22`), stopped by `TIER1_TIMEOUT_SECONDS` (`modules/preprocessing/preprocessing_service.py:79`) and held under its `RLIMIT_AS`; merge-key aliases expand there as on the paste path, contained |

**The thread offload census.** Every module in `faultmaven/` that calls `asyncio.to_thread`, `run_in_executor` or an executor's `submit`, with what it hands to the thread and what keeps the rule: I/O, native code that releases the interpreter lock and has no deadline to keep, redaction (ruled to keep its thread on #2596, measured inside its bound: its patterns are the system's; its input is bounded by `MAX_UPLOAD_SIZE_MB` for uploads and turns, and by `KB_QUERY_MAX_CHARS` = 1,000 for the KB query, which `search_knowledge` refuses raw over it before sanitizing (`modules/knowledge/domain/services/knowledge_service.py:672`); its callers send at most that: the KB-question lookup's problem statement at 300 (`kb_question_lookup.py:114`) or topic at 200 or context at 300 (`modules/agent/domain/services/query_classifier.py:816`, `:830`). `model_boundary_redacted` (`infrastructure/security/model_content.py:326`, `:329`) redacts knowledge-authoring content on its way to the model (module docstring `:22-29`); its production callers pass message lists from the conversion pipeline (`conversion_service/pipeline.py:60`, `conversion_service/service.py:1024`, `document_preprocessor.py:399`) over the conversion upload, bounded by `MAX_UPLOAD_SIZE_MB` (`pipeline.py:60`, the uploaded text; `document_preprocessor.py:399`, the triage sample of the upload), except `service.py:1024`, which case-to-runbook conversion also reaches (`_convert_from_case_impl` to `_prepare_conversion`, `service.py:697`) over the case source, whose parts are held to `CASE_SOURCE_MAX_CHARS` = 100,000 characters before redaction, plus the marker line when cut (`conversion_service/case_source.py:19`, #3116 B5b; the in-process table's row); redaction's growth tests are the finder's bounds (`tests/eval/redaction_acceptance/bounds.py`, every hostile shape within ten times a step's cost, and the cap over them) and the two limits' tests in `tests/unit/infrastructure/security/test_secrets_reading.py`; a text past a limit is withheld, never sent (`REDACTION_LIMIT`); Presidio's spans are applied in one pass, overlapping spans as one region (`redaction.py:496`, #3116 B3), its growth test `test_applying_the_spans_is_linear_in_their_count` in `tests/unit/infrastructure/security/test_presidio_splice_3116.py`), or a #2596 stage still to come.

| Module | What runs in the thread | Kind |
|---|---|---|
| `faultmaven/api/routes/admin_config.py` | The trace SDK's status for `GET /admin/config/status`: a read of its SQLite message store (#2629) | I/O |
| `faultmaven/cli/personal_tenant.py` | The identity provider's organization calls | I/O |
| `faultmaven/core/preprocessing/vector_storage.py` | Chunking a stored structural index (at most `MAX_STORED_EXTRACT_CHARS`) for `vectorize_file`: tiktoken's encodes and the split around them (#2936) | Native code that releases the lock for the encodes; the split around them linear inside its bound (`tests/unit/core/preprocessing/test_vector_split_growth_3116.py`, #3116 B3), measured at most about 0.9 s a call at 64 KiB (`ab\n` runs) with the event loop's lag 6–12 ms |
| `faultmaven/infrastructure/base_client.py` | A blocking client's calls (the ChromaDB HTTP client) | I/O |
| `faultmaven/infrastructure/deletion_records/object_store.py` | The object store's calls | I/O |
| `faultmaven/infrastructure/health/component_monitor.py` | Health probes | I/O |
| `faultmaven/infrastructure/index_slot.py` | An indexing encode's wait, KB or case evidence: the host lock, then its `encode_worker` (#2851, #2905) | I/O |
| `faultmaven/infrastructure/observability/trace_erasure.py` | The trace backend's deletes | I/O |
| `faultmaven/infrastructure/security/case_redaction.py` | The copy of a stored file that marks the addresses a search's placeholders hide (`sought_in`, #3710): the redactor's IP and MAC shapes, or the address itself, over the lines that hold it | The system's patterns, linear in the file (`MAX_UPLOAD_SIZE_MB`) for each address the query names, at most 300 |
| `faultmaven/infrastructure/security/redaction.py` | `in_redaction_pool`, the one way redaction leaves the event loop (the sanitizer, the case context, the title's scrubs): the secret finder, two long texts at a time in the process, each within `reading.DEADLINE_SECONDS` of its thread's time and a turn's within `reading.TURN_SECONDS`, and Presidio's calls | Redaction |
| `faultmaven/infrastructure/storage/filesystem.py` | File reads, writes and walks | I/O |
| `faultmaven/infrastructure/storage/s3.py` | S3 calls | I/O |
| `faultmaven/infrastructure/tasks/erase_tenants.py` | The identity provider's organization and user deletes | I/O |
| `faultmaven/modules/agent/tools/search_file_tool.py` | Writing the results of a search over that copy from the stored file (`search_file_worker.write_texts`, #3710) | One pass over the file's lines, up to the last result |
| `faultmaven/modules/auth/domain/services/sso_login_service.py` | The identity provider's calls | I/O |
| `faultmaven/modules/knowledge/api/conversion_routes.py` | Copying and hashing the upload | I/O |
| `faultmaven/modules/knowledge/api/routes.py` | Hashing the upload for its idempotency fingerprint | I/O |
| `faultmaven/modules/knowledge/domain/services/knowledge_service.py` | The KB document search's score of each document and excerpt of each result (#3116 B5b) | Work linear in its input (the in-process table's row): a query of at most 1,000 characters over at most 500 documents, each at most 100,000 characters (#3155; rows verified before it may be longer), a thread hop per document and per excerpt, so the loop runs between them (lag at most 121 ms at 1,000,000 characters, scaling linearly past it) |
| `faultmaven/modules/preprocessing/preprocessing_service.py` | Redacting what a config's unparsed report, Tier 1 fallback or small-file passthrough stores in place of its extract (`kept_upload`, #3179): the secret finder over the upload, or over three windows of 1,900,000 characters of a longer one, within 30 s of processor time | Redaction |

---

## References

### Core Documents

- **[ADR-001: Monolith Evolution Strategy](../decisions/adr-001-monolith-evolution-strategy.md)**
- **[Module Organization Design](module-organization-design.md)** — Vertical vs horizontal module organization
- **[Store Registry](../data-and-storage/store-registry.md)** — One row per store (Principle 13.1)

### Supporting Documents

- **[Testing Guide](../../development/testing/guide.md)**

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.0 | 2026-01-05 | Original 7 principles |
| 2.0 | 2026-01-09 | Consolidated to 10 principles with enforcement mechanisms |
| 2.1 | 2026-04-16 | P8: dead code intolerance. P11: "Clean Moves, Not Rewrites" with pre/post-launch distinction. P12: pre-launch cleanup rule. |
| 2.2 | 2026-04-19 | P3 table lists synchronized with the storage redesign: removed `sessions` (auth sessions are Redis-only per `case-and-session-concepts.md`), `evidence_artifacts` and `standalone_evidence` (deleted dead-path tables), `agent_tool_calls` v1 (deleted; v2 renamed to canonical `agent_tool_calls`). Added `conversion_jobs` and `conversion_drafts` to case module list. Added `llm_config_overrides` as infrastructure-layer (not a domain module). Cross-reference to `deployment-schema-strategy.md` for the per-table applicability matrix. |
| 2.3 | 2026-11-08 | P13 "One Owner per Fact" and P14 "Bounded Execution" added as ruled ([#2614](https://github.com/FaultMaven/faultmaven/pull/2614#issuecomment-6716219954); P13's adopted text: [#2617](https://github.com/FaultMaven/faultmaven/issues/2617#issuecomment-6718120222); P14: [#2596](https://github.com/FaultMaven/faultmaven/issues/2596#issuecomment-6716225975)), each with its enforcement table. P3 and P7 point at the [store registry](../data-and-storage/store-registry.md). P5 names `bootstrap/composition.py` as the composition root. P9's AI evaluation gate and P12's automated enforcement are marked not built. |
| 2.4 | 2026-11-08 | P9: the 70% coverage floor is enforced by CI, which gates on `COVERAGE_FAIL_UNDER` in `ci-cd.yml` ([#2619](https://github.com/FaultMaven/faultmaven/issues/2619)). The Two Testing Dimensions row points to Quality Gates, the per-layer figures are marked targets with no gate, and Quality Gates no longer claims the pipeline enforces all rules. |
| 2.5 | 2026-11-08 | P14 applied to document preparation ([#2622](https://github.com/FaultMaven/faultmaven/issues/2622)): its responsiveness test and the thread offload census built. |
| 2.6 | 2026-11-09 | P14 applied to Evidence Tier 1 ([#2637](https://github.com/FaultMaven/faultmaven/issues/2637)): the shared worker named as the mechanism of both applications, phased bounds for Tier 1, its responsiveness test built, and its census row removed. |
| 2.7 | 2026-11-10 | P13.4 names the TLS root set as an SDK policy ([ruling on #2685](https://github.com/FaultMaven/faultmaven/issues/2685#issuecomment-6754909029)): one set, the OS bundle, for every TLS client and run mode, extended in one place. Its enforcement row and the TLS client census added ([#2691](https://github.com/FaultMaven/faultmaven/issues/2691)). 13.4's build status is stated in its Status column only. |
| 2.8 | 2026-11-11 | P14 states when work may stay in the API process ([ruling on #2596](https://github.com/FaultMaven/faultmaven/issues/2596#issuecomment-6754909397)), with its enforcement row and the in-process table ([#2693](https://github.com/FaultMaven/faultmaven/issues/2693)). |
| 2.9 | 2026-11-12 | P13.4: the TLS root set's mechanism, `TLS_EXTRA_CA_FILE` and `apply_root_set`, its equality rule (narrowed to the set's path or bytes) and file-lifetime rules, the Windows certificate store as the OS bundle there, and the census's reading of it, with its exceptions ([#2692](https://github.com/FaultMaven/faultmaven/issues/2692) S1.1). |
| 2.10 | 2026-11-12 | P13.4: the TLS root set enforced in the core image ([#2692](https://github.com/FaultMaven/faultmaven/issues/2692) S1.2): grpcio's `roots.pem` linked to the OS bundle, the image check reading every `roots.pem` and the bundle of every pip and pip wheel ([#2665](https://github.com/FaultMaven/faultmaven/issues/2665)), the handshake check run in the built image, and `features.tls_root_set` on the config status. |
| 2.11 | 2026-11-12 | P13.4 states the ruled pip mechanism: every pip's vendored bundle linked to the OS bundle, no pip wheel holding a banned root, an image check that judges every pip bundle whatever its version or `legacy-certs`; with the reinstall, `--user`, later-venv and operator `REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE` limit ([ruling on #2756](https://github.com/FaultMaven/faultmaven/issues/2756); S1.3a, #2758). To be built by S1.3b (#2759). |
| 2.12 | 2026-11-12 | P13.4: the pip mechanism built in the core image (S1.3b, [#2759](https://github.com/FaultMaven/faultmaven/issues/2759)): every pip's vendored bundle linked to the OS bundle, the ensurepip pip wheel removed, the image check judging every pip bundle whatever its version, and `pip --isolated` and a pip without `PIP_CERT` measured from pip's own session at the image build. |
| 2.13 | 2026-11-13 | P7 states the metrics switch and the label rules ([#2747](https://github.com/FaultMaven/faultmaven/issues/2747), stage D of [#2745](https://github.com/FaultMaven/faultmaven/issues/2745)): one switch, `ENABLE_METRICS`, read by the shim; every label bounded by code or by operator configuration. §1's presets no longer list a metrics variable. |
| 2.14 | 2026-11-13 | P14 states the admission rule for its workers' slots ([ruling on #2661](https://github.com/FaultMaven/faultmaven/issues/2661#issuecomment-6739425246)), applied to document preparation and Evidence Tier 1 ([#2645](https://github.com/FaultMaven/faultmaven/issues/2645)). |
| 2.15 | 2026-11-16 | P13.4: the Postgres drivers' CRL sources and service file are root inputs the set owns by refusal, a URL's `dsn` included, and `PGGSSENCMODE` defaults to `disable` ([#2787](https://github.com/FaultMaven/faultmaven/issues/2787), stage S1d of [#2685](https://github.com/FaultMaven/faultmaven/issues/2685); #2786, #2834, #2788). The census row and the enforcement row name them and the check's CRL rows. |
| 2.16 | 2026-11-16 | P14 applied to the runbook validator gate ([#2661](https://github.com/FaultMaven/faultmaven/issues/2661), 3b1): one worker call per request's checks, each under a CPU-time deadline, and the admission rule; its 422, 503 and 500 answers; its responsiveness test; its census row removed; the verify exception to the 100,000-character bound (#2674). |
| 2.17 | 2026-12-11 | P14: a phased job's call has one wall bound, the sum of its steps' allowances, and only the work keeps a bound of its own; a slow start borrows from the rest of the call ([#3236](https://github.com/FaultMaven/faultmaven/issues/3236)). |
| 2.18 | 2026-12-30 | P14: under `TENANT_PROVIDER=multi`, worker slots are shared between enterprises first, then between the people of each, a Slack requester among them; work with no usable enterprise shares one key. A single-tenant deployment is unchanged. |

### Key Changes Across Versions

| Area | v1.0 | v2.0 | v2.1 |
|------|------|------|------|
| DI Pattern | Service Locator example | Pure Composition Root | (unchanged) |
| Module Communication | Implicit | Explicit contracts | (unchanged) |
| Database Access | Not addressed | Per-module boundaries, N+1 prevention | Table-prefix rule relaxed: unprefixed primary tables, semantic prefixes only for sub-entities |
| Error Handling | Not addressed | Domain exception hierarchies | (unchanged) |
| Observability | Not addressed | Correlation IDs, structured logs | (unchanged) |
| Testing | "Don't decrease coverage" | 70% floor + 85% AI evaluation | (unchanged) |
| AI Architecture | Implicit | Explicit orchestration/adapter boundary | (unchanged) |
| Boundary Enforcement | Not addressed | Import-linter contracts | P8 extended: dead code intolerance |
| Exceptions | Not addressed | 90-day sunsets with automation | Promoted to standalone P12 |
| Code Movement | Not addressed | Not addressed | New P11: clean moves over rewrites; pre/post-launch distinction |

---

**Document Owner**: Engineering Leadership
**Status**: Active
**Last Updated**: 2026-12-30
