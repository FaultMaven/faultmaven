"""API Request/Response Models

Pydantic models for FastAPI request validation and response serialization:

- Admin user, LLM configuration and config-status models
- The backend-capabilities response (``GET /api/v1/meta/capabilities``)
"""

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# ============================================================
# Admin User Management Models (TASK-019)
# ============================================================


class AdminUserListItem(BaseModel):
    """One account in the operator's account list.

    Under ``TENANT_PROVIDER=multi`` the list spans every enterprise; the
    operator administers only the accounts of their own enterprise, which
    ``manageable`` marks.
    """

    user_id: str
    enterprise_id: str = Field(
        ..., description="The enterprise the account is anchored to."
    )
    email: str
    full_name: str
    roles: List[str] = Field(
        ...,
        description=(
            "The account's organization-scoped roles. Reported only for an "
            "account the operator can manage (`manageable`); on a row outside "
            "the operator's enterprise the list is empty, which means 'not "
            "reported', not 'holds no role'."
        ),
    )
    account_kind: Literal["individual", "service"] = Field(
        ...,
        description=(
            "'individual' for a person, 'service' for an integration's service "
            "account."
        ),
    )
    service_channel: Optional[str] = Field(
        None,
        description=(
            "Which integration a service account serves (for example "
            "'slack'); null for a person."
        ),
    )
    is_active: bool
    is_verified: bool
    last_login_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    manageable: bool = Field(
        ...,
        description=(
            "Whether the operator can administer this account (deactivate, "
            "activate, change its roles). True for every account in the "
            "operator's own enterprise — every account under single-tenancy. "
            "False for an account in another enterprise, which the "
            "administration routes answer with 404. Per-target refusals still "
            "apply on a manageable row: an operator cannot deactivate or "
            "re-role their own account."
        ),
    )

    model_config = ConfigDict(from_attributes=True)


class AdminUserListResponse(BaseModel):
    """Admin user list response with pagination.

    ``total`` counts every account matching the filters that the list ranges
    over — every enterprise under ``TENANT_PROVIDER=multi``.
    """

    users: List[AdminUserListItem]
    total: int
    limit: int
    offset: int


class UserDetailResponse(BaseModel):
    """Detailed user information (admin only)."""

    user_id: str
    enterprise_id: str
    email: str
    full_name: str
    roles: List[str]
    permissions: List[str]
    is_active: bool
    is_verified: bool
    last_login_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    metadata: Dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True)


class UserStatusResponse(BaseModel):
    """User activation/deactivation response."""

    user_id: str
    is_active: bool
    updated_at: datetime
    message: str


class RoleAssignmentRequest(BaseModel):
    """Role assignment request."""

    role: str = Field(
        ...,
        pattern="^(admin|member|viewer)$",
        description="Role to assign (admin, member, or viewer)",
    )


class RoleAssignmentResponse(BaseModel):
    """Role assignment response."""

    user_id: str
    roles: List[str]
    updated_at: datetime
    message: str


class OrganizationUserListItem(BaseModel):
    """User list item for organization user list (limited info)."""

    user_id: str
    email: str
    full_name: str
    roles: List[str]
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class OrganizationUserListResponse(BaseModel):
    """Organization user list response with pagination."""

    users: List[OrganizationUserListItem]
    total: int
    limit: int
    offset: int


# ============================================================
# LLM Configuration Models (Dashboard Phase 1a)
# ============================================================


class LLMProviderDetail(BaseModel):
    """Individual LLM provider status for dashboard display."""

    name: str
    display_name: str
    enabled: bool = Field(
        description="Provider is initialized and in the fallback chain"
    )
    connected: bool = Field(description="Provider responded to last health check")
    has_api_key: bool = Field(description="API key is configured (value never exposed)")
    state: str = Field(
        default="not_configured",
        description="Provider lifecycle state: not_configured, configured, or active",
    )
    models: List[str] = Field(default_factory=list)
    selected_model: Optional[str] = Field(
        None, description="Currently active model for this provider"
    )
    available_models: List[str] = Field(
        default_factory=list,
        description="Models the user can choose from for this provider",
    )
    selected_model_priced: Optional[bool] = Field(
        None,
        description=(
            "Whether selected_model has a rate in the cost table. False means "
            "this provider's calls report $0 spend. None when no model is "
            "resolved yet (provider not initialized)."
        ),
    )
    open_catalogue: bool = Field(
        False,
        description="Any model name may be set for this provider, not only "
        "available_models (the model spec file, #3436)",
    )
    default_model: Optional[str] = Field(
        None, description="The model a role on this provider runs with none set"
    )
    role_defaults: Dict[str, str] = Field(
        default_factory=dict,
        description="Per role, the model a role on this provider runs with none "
        "set, where it differs from default_model",
    )
    error_message: Optional[str] = None
    health: str = Field(
        default="unknown", description="HEALTHY, DEGRADED, UNHEALTHY, or UNKNOWN"
    )
    avg_latency_ms: float = 0.0


class LLMRoleRouting(BaseModel):
    """Resolved routing for one capability role.

    ``primary_provider`` alone does not describe what is running: a role set to
    a provider of its own stays put when the anchor moves, and an unset role
    follows it. A page showing only the anchor reports a configuration that
    omits load-bearing routing (#1206).
    """

    model_config = ConfigDict(protected_namespaces=())

    role: str = Field(
        description=(
            "Capability role: chat, classifier, synthesis, knowledge, da, "
            "structured_output"
        )
    )
    provider: str = Field(description="Provider this role's calls are routed to")
    model: str = Field(
        description=(
            "Model this role runs on; empty string when that provider has no "
            "model configured"
        )
    )
    provider_source: str = Field(
        description=(
            "Where the provider came from: 'env-default' (this role's own key "
            "is set), 'admin-override' (dashboard-written), or 'inherited' "
            "(no role key — follows CHAT_PROVIDER and moves with it)"
        )
    )
    model_source: str = Field(
        description=(
            "Where the model came from: 'env-default' (a variable names it), "
            "'admin-override', or 'spec-default' (no variable names it: the "
            "model spec file's default, or none for a provider without one)"
        )
    )
    provider_key: str = Field(
        description="Environment key carrying the provider decision, e.g. CLASSIFIER_PROVIDER"
    )
    model_key: str = Field(
        description=(
            "Environment key carrying the model decision, e.g. "
            "CLASSIFIER_MODEL or CHAT_MODEL; empty when no variable names it "
            "(model_source spec-default)"
        )
    )
    provider_initialized: bool = Field(
        description=(
            "The named provider was built by the registry. False means its "
            "credential or configuration is missing: a sending role's calls are "
            "refused, never sent to another provider, and startup refuses it"
        )
    )
    model_listed: Optional[bool] = Field(
        description=(
            "The model is in its provider's list in the model spec file. "
            "False: not listed on a closed catalogue. Null: no model, or an "
            "open catalogue (azure, openrouter, local) that does not list it, "
            "so nothing was checked"
        )
    )


class LLMConfigResponse(BaseModel):
    """LLM configuration and provider status response."""

    deployment: str = Field(description="Deployment mode: 'standalone' or 'cloud'")
    config_readonly: bool = Field(
        description="True in standalone mode (config managed via .env file)"
    )
    primary_provider: str
    strict_mode: bool
    fallback_chain: List[str]
    providers: Dict[str, LLMProviderDetail]
    role_routing: List[LLMRoleRouting] = Field(
        default_factory=list,
        description=(
            "Resolved (provider, model) per capability role, with provenance. "
            "A stored blank provider follows chat: its row reads 'inherited' "
            "while config_sources reports the key 'admin-override'."
        ),
    )
    config_sources: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Provenance per storable setting key (each role's provider and "
            "model, strict_provider_mode, each provider's API key): "
            "'admin-override' (a row is stored, a blank one included) or "
            "'env-default' (.env / seed). Always 'env-default' in standalone "
            "(no DB overrides)."
        ),
    )
    retired_stored_keys: List[str] = Field(
        default_factory=list,
        description=(
            "Stored keys nothing applies (retired names, #3436): removable by "
            "PUT's reset or fm-llm-overrides. Names only, never values; empty "
            "in standalone."
        ),
    )
    timestamp: datetime


class LLMConnectionTestRequest(BaseModel):
    """Request to test an LLM provider connection."""

    provider: str = Field(
        ..., description="Provider name to test (e.g. 'anthropic', 'openai')"
    )


class LLMConnectionTestResponse(BaseModel):
    """Result of an LLM provider connection test."""

    model_config = ConfigDict(protected_namespaces=())

    provider: str
    connected: bool
    response_time_ms: int = 0
    error_message: Optional[str] = None
    model_used: Optional[str] = None
    timestamp: datetime


class LLMRolePairUpdate(BaseModel):
    """One role's stored pair to set. An absent field is left as stored."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    provider: Optional[str] = Field(
        None,
        description="Store <role>_provider. An empty string stores it blank: "
        "the role follows chat, outranking the environment (refused for chat). "
        "Given without a model, the role's stored model is stored blank too.",
    )
    model: Optional[str] = Field(
        None,
        description="Store <role>_model. An empty string stores it blank: the "
        "provider's default for the role.",
    )


class LLMConfigUpdateRequest(BaseModel):
    """Request to update the stored LLM configuration (#3436). Unknown fields
    are refused (422), the retired primary_provider, fallback_chain and model
    included."""

    model_config = ConfigDict(extra="forbid")

    roles: Dict[str, LLMRolePairUpdate] = Field(
        default_factory=dict,
        description="Per role (chat, classifier, synthesis, knowledge, da, "
        "structured_output), the pair to store",
    )
    strict_mode: Optional[bool] = Field(None, description="Store strict_provider_mode")
    reset: List[str] = Field(
        default_factory=list,
        description="Stored keys to remove, each back to the environment's "
        "value; a role's provider takes its stored model with it",
    )
    provider_name: Optional[str] = Field(
        None, description="The provider whose API key is set (with api_key)"
    )
    api_key: Optional[str] = Field(
        None, description="New API key value for provider_name (with it)"
    )


class LLMConfigUpdateResponse(BaseModel):
    """Response after updating LLM configuration."""

    updated_keys: List[str] = Field(description="Config keys that were updated")
    reset_keys: List[str] = Field(
        default_factory=list, description="Stored keys that were removed"
    )
    applied: bool = Field(
        description="This replica serves the stored configuration. False: "
        "stored, but its reload refused it; the message says why"
    )
    message: str
    timestamp: datetime


# ============================================================
# Environment Configuration Status Models (Dashboard Phase 1a)
# ============================================================


class FeatureStatus(BaseModel):
    """Status of an optional feature that depends on configuration."""

    enabled: bool = Field(description="Feature is active and usable")
    has_api_key: bool = Field(
        default=False, description="Required API key is configured"
    )
    description: str = Field(default="", description="Brief explanation of the feature")
    config_hint: str = Field(
        default="",
        description="What the user needs to set to enable this feature",
    )


# ============================================================
# LLM usage view (GET /admin/llm/usage, #640, #1764)
# ============================================================


class LLMUsageWindow(BaseModel):
    """Whole UTC days ending today, inclusive."""

    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from", description="First day of the window (UTC)")
    to: date = Field(description="Last day of the window: today (UTC)")
    days: int = Field(description="Days in the window")
    timezone: Literal["UTC"] = "UTC"


class LLMUsageScope(BaseModel):
    """Whose usage this is: the enterprise the request is bound to, only."""

    enterprise_id: str
    deployment: Literal["standalone", "cloud"]
    tenancy: Literal["single", "multi"] = Field(
        description=(
            "`multi`: the figures are this enterprise's only, never the "
            "deployment's. `single`: the enterprise is the whole deployment."
        )
    )


class LLMUsageCoverage(BaseModel):
    """How much of the window the ledger can speak for. There is no backfill."""

    metering_since: Optional[date] = Field(
        description=(
            "The earliest day with recorded spend for this enterprise; null "
            "when none is recorded. Not when metering began: days before it "
            "have no recorded spend, either before the ledger was deployed, "
            "metered with nothing spent, or pruned past "
            "LLM_USAGE_DAILY_RETENTION_DAYS."
        )
    )
    window_fully_covered: bool = Field(
        description="True when `metering_since` is on or before the window's first day"
    )
    turns_since: date = Field(
        description=(
            "The first day `turns` reads: the later of the window's first day "
            "and the turn-retention horizon (today minus "
            "LLM_USAGE_TURN_RETENTION_DAYS, plus one). Turn rows before it are "
            "pruned, or will be, so `turns` never reads them and can cover less "
            "of the window than `totals`."
        )
    )
    turns_fully_covered: bool = Field(
        description="True when the turn-retention horizon reaches the window's first day"
    )


class LLMUsageCalls(BaseModel):
    total: int
    kept: int = Field(description="Calls whose answer was returned to the caller")
    low_confidence: int = Field(
        description="Calls billed and then discarded by the fallback chain"
    )


class LLMUsageTokens(BaseModel):
    """Disjoint buckets: `total` is their sum."""

    input: int
    output: int
    cache_read: int
    cache_write: int
    total: int


class LLMUsageBucket(BaseModel):
    """Summed figures over a set of billed calls."""

    calls: LLMUsageCalls
    tokens: LLMUsageTokens
    cache_hit_rate: Optional[float] = Field(
        description=(
            "cache_read / (input + cache_read + cache_write): the share of "
            "prompt tokens read from a provider prompt cache; null when the "
            "sum is 0"
        )
    )
    estimated_cost_usd: float = Field(
        description=(
            "Priced calls only, estimated at call time from the price table "
            "then in force. Not a bill."
        )
    )
    unpriced_calls: int = Field(
        description="Calls that had no price entry when made: left out of the cost"
    )
    cost_complete: bool = Field(
        description="False whenever `unpriced_calls` > 0: the cost is a lower bound"
    )


class LLMUsageDay(LLMUsageBucket):
    date: date


class LLMUsageGroup(LLMUsageBucket):
    """One row of `groups`, keyed by the request's `group_by`."""

    key: Dict[str, Optional[str]] = Field(
        description=(
            "`provider_model`: {provider, model}. `user`: {user_id}, where "
            '"" is no actor. `billing_subject`: {kind, id}, kind one of '
            '`organization | account | none` and id "" for `none`. Under '
            "multi-tenancy every `account` subject is one group with id null: "
            "an account's id is a user id, shown in standalone only."
        )
    )
    rate_status: Optional[Literal["priced", "zero_cost", "unpriced"]] = Field(
        description=(
            "`provider_model` groups only, null otherwise: how the RUNNING "
            "price table prices the model now. `zero_cost` is a declared-free "
            "self-hosted provider, not an unpriced one."
        )
    )


class LLMUnpricedModel(BaseModel):
    """A model the running price table cannot price, with calls in the window."""

    provider: str
    model: str
    calls: int = Field(description="Its stored `unpriced_calls` in the window")


class LLMSpendPercentiles(BaseModel):
    """Nearest-rank percentiles of `spend_weighted_tokens`; null with no turns."""

    p50: Optional[int]
    p95: Optional[int]
    max: Optional[int]


class LLMTurnBudget(BaseModel):
    """The in-effect per-turn settings, read at request time."""

    soft: Optional[int] = Field(
        description="PROMPT_TURN_TOKEN_BUDGET; null when it is 0 (disabled)"
    )
    ceiling: int = Field(description="PROMPT_TURN_TOKEN_CEILING")


class LLMTurnHistogramBin(BaseModel):
    """Turns with lower <= spend_weighted_tokens < upper."""

    lower: int
    upper: Optional[int] = Field(description="null: no upper bound")
    count: int


class LLMHeavyTurn(BaseModel):
    """One of the heaviest turns. Ids and numbers only: no title, no content."""

    case_id: str
    turn_number: int = Field(description="The message clock")
    investigation_turn: Optional[int] = Field(description="The ordinal to display")
    occurred_at: datetime
    spend_weighted_tokens: int
    calls: int
    estimated_cost_usd: float
    unpriced_calls: int


class LLMTurnSpendSummary(BaseModel):
    """Engine turns from `coverage.turns_since` to the window's last day: the
    window clipped to the turn-retention horizon. Turn rows go with their case,
    so a case deletion shrinks these and not `totals` or `by_day`."""

    count: int
    spend_weighted_tokens: LLMSpendPercentiles
    budget: LLMTurnBudget
    over_soft: int = Field(description="Turns whose spend exceeded `budget.soft`")
    over_ceiling: int = Field(description="Turns whose spend exceeded `budget.ceiling`")
    histogram: List[LLMTurnHistogramBin] = Field(
        description=(
            "Edges 0, soft/2, soft, ceiling, then open-ended; the soft edges "
            "are dropped when the budget is disabled, and the edges are sorted "
            "and de-duplicated"
        )
    )
    heaviest: List[LLMHeavyTurn] = Field(description="The ten heaviest, heaviest first")


class LLMUsageReport(BaseModel):
    """`GET /admin/llm/usage`: the bound enterprise's LLM usage, from the ledger."""

    window: LLMUsageWindow
    scope: LLMUsageScope
    coverage: LLMUsageCoverage
    as_of: datetime
    totals: LLMUsageBucket
    by_day: List[LLMUsageDay] = Field(
        description="Every day in the window, zeros included"
    )
    groups: List[LLMUsageGroup] = Field(
        description="Shaped by `group_by`; largest token total first"
    )
    unpriced: List[LLMUnpricedModel] = Field(
        description=(
            "Models the running price table cannot price that have unpriced "
            "calls in the window. Non-empty: cost is under-reported."
        )
    )
    turns: LLMTurnSpendSummary


class PersonalTenantLimitsStatus(BaseModel):
    """The three settings that bound self-service sign-up, at their effective
    values.

    Reported as VALUES rather than as ``features`` entries. Two of the three are
    numbers, which ``FeatureStatus`` has nowhere to put, and the ``features``
    contract is stricter than this: ``enabled`` there must report a runtime
    EFFECT (#1234), which "did you set this knob" is not. They sit here with
    ``auth_mode`` and ``pii_redaction_enabled``, whose claim is the same one —
    this is the configuration the process is running with.

    Reporting them at all is the ``first_party_consent_skip`` argument (#1234)
    applied to configuration: all three are silent by construction. A
    deployment with self-service sign-up off refuses org-less identities with
    the same message it would give a misconfigured IdP; a deployment at its
    hourly provisioning ceiling refuses the same way; and a personal tenant at
    its daily turn cap gets a usage-allowance message that names no setting.
    None of the three appears in ``/health``, and a startup log line has rolled
    out of ``kubectl logs`` long before anyone asks.
    """

    sso_jit_personal_tenant_enabled: bool = Field(
        description=(
            "SSO_JIT_PERSONAL_TENANT_ENABLED — whether an SSO identity with no "
            "IdP organization may provision a personal tenant on its first "
            "sign-in, i.e. whether self-service sign-up is open. Multi-tenant "
            "(Cloud) deployments only: a single-tenant deployment has one "
            "organization and never reaches the branch this gates."
        )
    )
    sso_jit_personal_tenant_max_per_hour: int = Field(
        description=(
            "SSO_JIT_PERSONAL_TENANT_MAX_PER_HOUR — the ceiling on NEW personal "
            "enterprises provisioned per rolling hour, deployment-wide. It "
            "bounds provisioning only; tenants that already exist sign in "
            "regardless."
        )
    )
    tenant_daily_turn_cap: int = Field(
        description=(
            "TENANT_DAILY_TURN_CAP — investigation turns an account in NO "
            "organization may take per UTC day before further turns are "
            "refused with 429. The deployment DEFAULT only: an organization is "
            "uncapped, a single-tenant deployment is never capped, and a "
            "per-organization override set with fm-set-turn-cap beats this "
            "value."
        )
    )


class TurnTimingStatus(BaseModel):
    """The turn's time bounds for the chat provider in force (#1905).

    The same two numbers ``GET /api/v1/meta/capabilities`` publishes to clients,
    resolved by ``config/turn_ceiling.resolve_turn_ceiling`` on every request,
    so a dashboard provider switch shows here on the next read.
    """

    chat_provider: Optional[str] = Field(
        description=(
            "The chat provider the ceiling was resolved for; null when none is "
            "configured and AGENT_REQUEST_TIMEOUT applies."
        )
    )
    turn_ceiling_seconds: float = Field(
        description=(
            "AGENT_REQUEST_TIMEOUT, or this provider's "
            "AGENT_PROVIDER_TIMEOUT_OVERRIDES entry: the bound on a turn's "
            "preparation and the deadline its LLM calls budget against."
        )
    )
    turn_response_bound_seconds: float = Field(
        description=(
            "The nominal bound on the turn route's answer: the ceiling plus "
            "the commit reserve and the auto-title bound. Clients size their "
            "timeout from it plus a network margin, which also covers the "
            "short steps it leaves out (the case and receipt lookups before "
            "the deadline starts, the commit's actual duration)."
        )
    )


class PromptBudgetStatus(BaseModel):
    """The prompt budget a turn's first build is sized to (#3411), resolved
    on every request by the function the engine sizes with. The squeeze and
    fallback counters that say whether it is enough are in Prometheus
    (``faultmaven_prompt_*``)."""

    configured_target_tokens: int = Field(
        description="PROMPT_TARGET_TOKENS, as configured."
    )
    target_tokens: int = Field(
        description=(
            "The target in effect: the configured one, clamped to the hard "
            "ceiling when the model's window is known."
        )
    )
    hard_ceiling_tokens: Optional[int] = Field(
        description=(
            "The model's context window less its response reserve, the most "
            "a prompt may hold. Null when the window is unknown: no hard "
            "ceiling is enforced on a turn's first build, and the provider's "
            "context-length retry is the net."
        )
    )
    window_known: bool = Field(
        description="Whether the model's context window is known."
    )


class DatabaseTimeoutsStatus(BaseModel):
    """The bounds in force on a database that stops answering (#2280).

    Read from what the running process built — the database engine and the
    token-revocation store — not from settings. Each value is in seconds;
    ``null`` means no bound is set: the setting is ``0``, or the bound does not
    apply to this deployment (the four PostgreSQL bounds on a SQLite engine,
    the revocation read on the Redis store).
    """

    command_timeout_seconds: Optional[float] = Field(
        description=(
            "DATABASE_COMMAND_TIMEOUT_SECONDS: how long one PostgreSQL command "
            "may take before the client aborts its connection."
        )
    )
    connect_timeout_seconds: Optional[float] = Field(
        description=(
            "DATABASE_CONNECT_TIMEOUT_SECONDS: how long a new PostgreSQL "
            "connection may take to open."
        )
    )
    statement_timeout_seconds: Optional[float] = Field(
        description=(
            "The server's statement_timeout, set per transaction: the command "
            "timeout less DATABASE_STATEMENT_TIMEOUT_MARGIN_SECONDS, so a slow "
            "server cancels its own statement before the client gives up."
        )
    )
    client_connection_check_interval_seconds: Optional[float] = Field(
        description=(
            "DATABASE_CLIENT_CONNECTION_CHECK_INTERVAL_SECONDS: the server's "
            "client_connection_check_interval, set per transaction (opt-in)."
        )
    )
    revocation_read_timeout_seconds: Optional[float] = Field(
        description=(
            "REVOCATION_READ_TIMEOUT_SECONDS: the deadline on the database "
            "token-revocation read every authenticated request makes; past it "
            "the request fails closed with 503 REVOCATION_STATE_UNKNOWN."
        )
    )


class KnowledgeIndexingStatus(BaseModel):
    """The KB indexing window and this process's encode order (#2055, #2920).

    Numbers, so not a ``features`` entry. A KB encode that never returns is
    killed at its time bound, and the slot frees once its worker is reaped
    (#2851). While one is held past that bound, and with a window set, every
    later KB write is refused 503: ``encoding_for_seconds`` far past any
    document's estimate is that state. An evidence encode is killed at its
    bound the same way (#2905). A job waiting for the host lock behind another
    process's stuck encode keeps its estimate queued: a later write it leaves
    no room for answers ``busy``. ``waiting_for_host_lock`` shows it.
    """

    window_seconds: int = Field(
        description=(
            "INDEX_REQUEST_WINDOW_SECONDS: the seconds a KB upload, update or "
            "verify may spend indexing its document. A document that would not "
            "fit is refused before anything is written (413 alone, 503 behind "
            "other indexing); 0 refuses nothing up front."
        )
    )
    queued: int = Field(
        description=(
            "This process's encodes, KB and evidence: the running one and the "
            "ones waiting their turn."
        )
    )
    encoding_for_seconds: Optional[float] = Field(
        description=(
            "How long this process's running encode, KB or evidence, has run; null "
            "when none runs."
        )
    )
    host_lock_available: bool = Field(
        description=(
            "False while this process's latest attempt to open or lock the "
            "host lock file failed: its encodes, KB or evidence, then run without "
            "serialising against the other worker processes of the container."
        )
    )
    waiting_for_host_lock: bool = Field(
        description=(
            "True while this process's encode order is blocked on the host "
            "lock, behind another worker process's encode."
        )
    )


class ContainerMemoryStatus(BaseModel):
    """The jobs' address-space caps beside the container's memory limit (#2921).

    The bounded terms of Principle 14's worst-overlap formula (*Container
    memory*): every slot of every worker pool held at once, each job at its
    ``RLIMIT_AS``, with the buffers its serving process holds for it, each
    serving process's query worker, and an indexing encode, KB or evidence,
    once, as while the host lock holds. Caps, not resident use.
    Reported, never refused.
    """

    job_caps_bytes: int = Field(
        description=(
            "pools_bytes + buffers_bytes + encode_bytes + query_bytes; "
            "unbounded_terms are outside it. Assumes the host lock holds: without it the encode term "
            "is encode_without_host_lock_bytes (knowledge_indexing."
            "host_lock_available)."
        )
    )
    pools_bytes: int = Field(
        description=(
            "serving_processes x each pool's slots x its RLIMIT_AS: document "
            "preparation, Evidence Tier 1, the runbook gate, the KB token counts, "
            "the regex searches (at a file of U MB)."
        )
    )
    buffers_bytes: int = Field(
        description=(
            "serving_processes x each pool's slots x its job's buffers, U the "
            "upload limit; an answer counts its output limit times the most the "
            "process holds of it per byte, reading and parsing it: preparation, "
            "13 x its output limit; Tier 1, 2 x 3U in and 12 x its output limit; "
            "the gate, 2 x two texts at the draft bound (4 bytes a character) in "
            "and 9 x its output limit (the text verify publishes included: it is "
            "refused over the draft bound before the gate call, #3155); a token "
            "count, 2U in and 7 x its 1 MiB output limit; a regex search, 2 x 3U "
            "in and 7 x its output limit at a file of U MB; the query worker, one "
            "query in (192 KiB) and 4 x its 64 KiB output limit."
        )
    )
    encode_bytes: int = Field(
        description="An encode's RLIMIT_AS, once per container under the host lock."
    )
    query_bytes: int = Field(
        description=(
            "serving_processes x the query worker's RLIMIT_AS: each serving "
            "process embeds its queries in one long-lived worker."
        )
    )
    encode_without_host_lock_bytes: int = Field(
        description=(
            "serving_processes x the encode's RLIMIT_AS, the term when no process "
            "holds the host lock (knowledge_indexing.host_lock_available)."
        )
    )
    serving_processes: int = Field(description="WORKERS, or 1 under RELOAD.")
    upload_limit_mb: int = Field(description="MAX_UPLOAD_SIZE_MB.")
    tier1_slots: int = Field(description="Evidence Tier 1's slots in force.")
    unbounded_terms: List[
        Literal["api", "supervisor", "encode_buffers", "held_answers"]
    ] = Field(
        description=(
            "Terms no constant bounds: 'api', each serving process's resident "
            "memory; 'supervisor', uvicorn's, above one serving process or under "
            "RELOAD; 'encode_buffers', an encode's texts in and output; "
            "'held_answers', what each request keeps of a worker's answer once "
            "its slot is free, bounded by the requests at once, not the slots."
        )
    )
    memory_max_bytes: Optional[int] = Field(
        description=(
            "memory.max (v1: memory.limit_in_bytes). Null under cgroup_v2 or "
            "cgroup_v1: no limit at this cgroup; under any other source: unknown."
        )
    )
    oom_group: Optional[bool] = Field(
        description=(
            "memory.oom.group: true when one OOM kills the whole container, the "
            "API included. Null whenever cgroup_source is not cgroup_v2 "
            "(cgroup_v1 has no grouping; otherwise the limit was not read), and "
            "when memory.oom.group cannot be read or holds neither 0 nor 1."
        )
    )
    cgroup_source: Literal[
        "cgroup_v2", "cgroup_v1", "absent", "unreadable", "invalid"
    ] = Field(
        description=(
            "Where the limit was read: 'absent' when neither version's limit "
            "file exists; 'unreadable' or 'invalid' when it could not be read or "
            "held neither a non-negative integer nor 'max' (v2's no limit, "
            "reported as cgroup_v2)."
        )
    )
    headroom_bytes: Optional[int] = Field(
        description=(
            "memory_max_bytes - job_caps_bytes, negative when over: what the "
            "limit leaves for unbounded_terms, to compare with their measured "
            "resident use. Assumes the host lock holds, as job_caps_bytes does. "
            "Null with no limit known."
        )
    )
    job_caps_exceed_limit: Optional[bool] = Field(
        description=(
            "True: the jobs' caps alone exceed the limit. False: they alone fit, "
            "which says nothing of unbounded_terms, and assumes the host lock "
            "holds, as job_caps_bytes does. Null: no limit known."
        )
    )


class TraceBackendStatus(BaseModel):
    """The LLM trace SDK's process policy, and its client's state (#2616 part c).

    The first four are the record the process wrote when it configured the
    SDK at startup. The last two are the serving worker's own: read from a
    client that worker process has already built, never building one. Another
    worker or replica holds its own client and buffer. An SDK whose internals
    moved reads ``unknown`` and null, never ``disconnected`` or 0.
    """

    sentry_reporting: bool = Field(
        description=(
            "Whether the trace SDK's crash reporting (Comet's Sentry) is active "
            "in this process. Off unless OPIK_SENTRY_ENABLE=true is set in the "
            "environment or .env."
        )
    )
    capture_content: bool = Field(
        description=(
            "Whether spans carry prompts and responses (OPIK_CAPTURE_CONTENT). "
            "False in every process this release starts: true is refused at "
            "startup until a retention bound for the trace store is verified "
            "(#2616 K0). An exception's message and traceback are not recorded "
            "either way, only its class."
        )
    )
    project: Optional[str] = Field(
        description=(
            "The Opik project traces are written to and the case delete "
            "searches; null when configuration did not resolve one."
        )
    )
    ping_interval_s: Optional[float] = Field(
        description=(
            "Seconds between the SDK's connection pings. After a failed send or "
            "ping the SDK parks every later trace until a ping succeeds or a "
            "delete on that worker replays them, so this bounds how long a "
            "parked trace waits. "
            "The SDK's own interval when the backend URL has no path, the form "
            "checked live; under any other form, whose ping would reach the "
            "host root, one so long the SDK in effect never pings. Null when no "
            "trace backend is configured."
        )
    )
    server_connection: Literal["connected", "disconnected", "no_client", "unknown"] = (
        Field(
            description=(
                "The serving worker's SDK client's view of its backend: "
                "'connected'; 'disconnected' after a send or a connection ping "
                "failed, while it parks traces locally; 'no_client' when that "
                "worker process has built none; 'unknown' when the SDK's "
                "internals could not be read. Other workers and replicas are "
                "not reported."
            )
        )
    )
    parked_messages: Optional[int] = Field(
        description=(
            "Traces the serving worker process holds in the SDK's local replay "
            "database, unsent; null when it has built no client, its database "
            "is not open, or the SDK's internals could not be read. Other "
            "workers and replicas are not counted."
        )
    )


class DeletionRecordsStatus(BaseModel):
    """The store for the record of a delete, and the deletes not finished (ADR-022)."""

    adapter: Optional[Literal["database", "object_store"]] = Field(
        description="Where the records are written. Null when no store was built."
    )
    last_write_at: Optional[datetime] = Field(
        description="This process's last write in its own transaction. Null: none yet."
    )
    last_write_outcome: Optional[Literal["written", "unconfirmed"]] = Field(
        description="'unconfirmed': the store did not confirm that write."
    )
    cases_marked_over_an_hour: Optional[int] = Field(
        description=(
            "Cases marked as being deleted over an hour ago, in every enterprise. "
            "Null, never 0, when they could not be counted."
        )
    )
    documents_marked_over_an_hour: Optional[int] = Field(
        description="The same for knowledge documents."
    )
    count_unavailable: Optional[
        Literal["function_missing", "not_granted", "query_failed"]
    ] = Field(
        description=(
            "Why those two counts are null: the database is not migrated, its role for "
            "the API may not execute deletion_marks_older_than, or another failure, "
            "named in the server log."
        )
    )
    enterprises_marked_over_a_day: Optional[int] = Field(
        description=(
            "Tenants whose erasure began over a day ago and has not ended. Null, "
            "never 0, when they could not be counted."
        )
    )
    replay_skipped_until: Optional[datetime] = Field(
        description=(
            "Until then a start does not wait for the completed deletes to be "
            "replayed (DELETION_REPLAY_SKIP_UNTIL). Null: no such order is in force."
        )
    )
    replay_skipped_reason: Optional[str] = Field(
        description="The operator's reason for it, null with it."
    )


class EnvConfigStatusResponse(BaseModel):
    """Read-only environment configuration status for dashboard display."""

    auth_mode: str = Field(description="'local' or 'oauth'")
    deployment: str = Field(
        description="'standalone' or 'cloud' — from DEPLOYMENT_MODE (ADR-004)"
    )
    db_backend: str = Field(
        description=(
            "'sqlite' or 'postgresql' — the dialect of the database engine the "
            "running process built; 'not initialized' before it has built one"
        )
    )
    session_storage: str = Field(
        description=(
            "'redis' or 'fakeredis (inmemory)' — the Redis client the session "
            "store actually uses, not the configured one; 'not initialized' "
            "before the composition root has set it"
        )
    )
    session_ttl_seconds: Optional[int] = Field(
        description=(
            "The TTL the session store the process built sets on every session "
            "write: SESSION_TIMEOUT_MINUTES in seconds, read from the store rather "
            "than from settings. A session lapses this long after its last write "
            "(creation, resumption, a heartbeat, an update). Null before the "
            "composition root has built the store."
        )
    )
    vector_storage: str = Field(
        description=(
            "What the running process's KB and evidence ChromaDB clients talk to: "
            "'chromadb (server)', 'chromadb (persistent, split: kb + evidence)', "
            "'disabled' when neither was built, or a per-client breakdown when "
            "they differ"
        )
    )
    llm_provider: str = Field(
        description=(
            "The provider routing tries first: the head of the provider "
            "registry's fallback chain, the same value GET /admin/llm/config "
            "reports as primary_provider. `not_set` when the chain is empty."
        )
    )
    pii_redaction_enabled: bool
    rate_limit_enabled: bool = Field(
        description=(
            "Rate limiting middleware is installed on this deployment. Read "
            "from the running middleware stack rather than from configuration: "
            "no rate-limit setting exists, the protection presets decide by "
            "environment name, and no environment variable turns it off. A "
            "deployment reports false here only if protection setup raised and "
            "the development carve-out let it boot anyway."
        )
    )
    features: Dict[str, FeatureStatus] = Field(
        default_factory=dict,
        description="Optional features and their configuration status",
    )
    prompt_budget: PromptBudgetStatus = Field(
        description=(
            "The prompt budget a turn's first build is sized to: the "
            "configured and in-effect targets and the hard ceiling (#3411)."
        )
    )
    turn_timing: TurnTimingStatus = Field(
        description=(
            "The resolved turn ceiling and response bound for the chat provider "
            "in force, as clients read them on GET /api/v1/meta/capabilities."
        )
    )
    personal_tenant_limits: PersonalTenantLimitsStatus = Field(
        description=(
            "Effective values of the settings that bound self-service "
            "sign-up: whether an org-less SSO identity may provision a "
            "personal tenant, how many such tenants may be provisioned per "
            "hour deployment-wide, and how many investigation turns each one "
            "gets per UTC day."
        )
    )
    case_archiving_start_date: Optional[date] = Field(
        default=None,
        description=(
            "No case is archived before this day begins, at 00:00 UTC "
            "(CASE_ARCHIVING_START_DATE). Null: no case is archived."
        ),
    )
    database_timeouts: DatabaseTimeoutsStatus = Field(
        description=(
            "The bounds in force on a database that stops answering: the "
            "PostgreSQL command, connect and statement timeouts the engine was "
            "built with, and the deadline on the token-revocation read."
        )
    )
    knowledge_indexing: KnowledgeIndexingStatus = Field(
        description=(
            "The KB indexing request window, and this process's indexing "
            "slot: how many encodes it holds and how long the running one has "
            "run."
        )
    )
    container_memory: ContainerMemoryStatus = Field(
        description=(
            "The jobs' address-space caps for this configuration (Principle 14, "
            "Container memory) beside the container's cgroup memory limit and "
            "OOM grouping, and whether the caps alone exceed it."
        )
    )
    trace_backend: TraceBackendStatus = Field(
        description=(
            "The LLM trace SDK's process policy (crash reporting, content "
            "capture, project, ping interval) and the serving worker's trace "
            "client: whether it reaches the backend, and how many traces it "
            "holds unsent."
        )
    )
    deletion_records: DeletionRecordsStatus
    timestamp: datetime


# ============================================================
# Backend capabilities (GET /api/v1/meta/capabilities)
# ============================================================
# Field names are the wire's camelCase: the response predates its model, and
# the model publishes the shape clients already read rather than renaming it.


class BackendCapabilityFeatures(BaseModel):
    """Feature gates a client reads to show or hide surfaces."""

    extensionKB: bool = Field(description="Always false: the extension KB was removed.")
    adminKB: bool
    teamSharing: bool = Field(
        description="Team-based KB/case sharing; true only when team management is live."
    )
    managementConsole: bool = Field(
        description="The org/team management console; same signal as teamSharing."
    )
    caseHistory: bool
    sso: bool
    multiTenant: bool = Field(
        description=(
            "True when this backend runs the multi-tenant provider "
            "(TENANT_PROVIDER=multi). Derived from the same setting the KB "
            "write policy reads; a client gates operator-only KB writes on "
            "it, and treats an absent field as true."
        )
    )


class BackendCapabilityLimits(BaseModel):
    """Limits a client applies before sending, and the turn's time bounds."""

    maxFileBytes: int
    allowedExtensions: List[str]
    turnCeilingSeconds: float = Field(
        description=(
            "The turn ceiling for the chat provider in force: a turn that uses "
            "all of it is answered 504 REQUEST_TIMEOUT, nothing committed."
        )
    )
    turnResponseBoundSeconds: float = Field(
        description=(
            "The nominal bound on how long POST /cases/{case_id}/turns takes "
            "to answer: the ceiling plus the commit reserve and the auto-title "
            "bound after it. Not a hard guarantee: it leaves out short steps "
            "(the case and receipt lookups before the deadline starts, the "
            "commit's actual duration), so size a client timeout as this plus "
            "a network margin that covers them. Both values are resolved per "
            "request and change when an operator switches the chat provider, "
            "so re-read them per session."
        )
    )


class BackendBranding(BaseModel):
    name: str
    supportUrl: str


class BackendCapabilities(BaseModel):
    """What this backend offers, for the browser extension and the Dashboard."""

    deploymentMode: Literal["cloud", "self-hosted"]
    kbManagement: str
    dashboardUrl: str
    features: BackendCapabilityFeatures
    limits: BackendCapabilityLimits
    branding: BackendBranding
