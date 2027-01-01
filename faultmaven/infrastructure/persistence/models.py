"""SQLAlchemy ORM models for FaultMaven persistence layer.

Schema is organized into four domains:

- **User domain** — `enterprises`, `users`, `organizations`, `teams`,
  `team_invitations` and their membership/audit/auth tables, plus `turn_usage`
  (the per-UTC-day investigation-turn ledger the cap reserves against, keyed on
  a billing subject). Three tiers, three questions (ADR-017): the **enterprise**
  isolates (`enterprise_id` is the RLS key), the **organization** bills (a cost
  centre, no role in visibility), the **team** shares (formed by consent, inside
  one enterprise, may span organizations). `llm_usage_daily` and
  `llm_turn_spend` are the LLM usage ledger (#640): what the billed calls cost,
  per payer and actor per UTC day, and per engine turn.
- **Case domain** — `cases` and its children: evidence, hypotheses, solutions,
  messages, files, actions, tags, entities, hypothesis-evidence junction,
  reports, archives.
- **Knowledge domain** — `knowledge_items` (RAG corpus), `conversion_jobs` /
  `conversion_drafts` (document-to-runbook).
- **Config domain** — `config_overrides` (dashboard hot-reloaded settings).

Conventions:

- Primary keys: VARCHAR(36) UUIDs, named `<entity>_id`.
- Audit columns: `created_at`, `updated_at` (server-default `now()`).
- `*_by` audit columns are real FKs to `users.user_id` with `ON DELETE SET NULL`.
- `enterprise_id` is denormalized onto every tenant-scoped table for fast RLS
  without JOINs; `ON DELETE CASCADE` so enterprise deletion clears its rows.
- `organization_id` beside it is nullable **billing attribution** stamped from
  the actor's organization at write time; `ON DELETE SET NULL`, because losing a
  cost centre must not destroy the data it paid for. It is never read for
  visibility.
- `case_id` ON DELETE policy splits by table role:
  * Lifecycle-side (evidence, hypotheses, messages, etc.): `CASCADE` — die with the case.
  * Permanence-side (conversion_jobs): `SET NULL` — survive case deletion.
- JSON columns use `Text` for cross-dialect compatibility (PG promotes to JSONB
  via dialect-specific migration; SQLite stores as TEXT).
- Tags: PG-only `TEXT[]` + GIN; SQLite uses comma-separated TEXT with a CHECK
  forbidding commas in tag values, so the format round-trips.
- Soft delete: `deleted_at` exists only on `users`, `organizations`, `teams`,
  `enterprises` (account-style entities). Cases and their children use hard
  delete with FK CASCADE.
"""

import enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import declarative_base, relationship, validates
from sqlalchemy.sql import func
from sqlalchemy.types import JSON, TypeDecorator

from faultmaven.config.idempotency_key import IDEMPOTENCY_KEY_MAX_LENGTH
from faultmaven.modules.knowledge.draft_content import (
    ensure_draft_content_within_bound,
)
from faultmaven.modules.knowledge.taxonomy import (
    KnowledgeScope,
    RunbookSeverity,
    vocabulary,
)

Base = declarative_base()


def sql_value_list(enum_cls: type[enum.Enum]) -> str:
    """A vocabulary as the body of a SQL ``IN (...)``: ``'a', 'b'``.

    For CHECK constraints built from the enum that owns the vocabulary, so the
    database cannot admit a different set than the code (#1886). The values are
    our own enum literals; a quote in one would be a bug, so it is refused
    rather than escaped.
    """
    values = vocabulary(enum_cls)
    if any("'" in value for value in values):
        raise ValueError(f"{enum_cls.__name__} has a value with a quote in it")
    return ", ".join(f"'{value}'" for value in values)


# ============================================================
# Enums (Python-side; stored as VARCHAR with CHECK constraints)
# ============================================================


class CaseState(str, enum.Enum):
    INQUIRY = "inquiry"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"
    CLOSED = "closed"


class HypothesisState(str, enum.Enum):
    ACTIVE = "active"
    VALIDATED = "validated"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"
    RETIRED = "retired"


class SolutionState(str, enum.Enum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    IMPLEMENTED = "implemented"
    VERIFIED = "verified"


class KnowledgeItemType(str, enum.Enum):
    TROUBLESHOOTING_GUIDE = "troubleshooting_guide"
    ERROR_PATTERN = "error_pattern"
    SOLUTION_TEMPLATE = "solution_template"
    API_DOCUMENTATION = "api_documentation"
    CONFIGURATION_GUIDE = "configuration_guide"
    BEST_PRACTICE = "best_practice"
    FAQ = "faq"
    RUNBOOK = "runbook"


class ReportType(str, enum.Enum):
    """Case-summary documents. Runbooks live in `knowledge_items`, not here."""

    RESOLUTION_SUMMARY = "resolution_summary"
    CLOSURE_SUMMARY = "closure_summary"


class ReportFormat(str, enum.Enum):
    MARKDOWN = "markdown"
    HTML = "html"


class ReportStatus(str, enum.Enum):
    GENERATING = "generating"
    COMPLETED = "completed"
    FAILED = "failed"


class MessageRole(str, enum.Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class RoleScope(str, enum.Enum):
    SYSTEM = "system"
    ENTERPRISE = "enterprise"
    ORGANIZATION = "organization"
    TEAM = "team"


class PiiScanStatus(str, enum.Enum):
    NOT_SCANNED = "not_scanned"
    SCANNING = "scanning"
    CLEAN = "clean"
    PII_DETECTED = "pii_detected"
    REMEDIATED = "remediated"
    SCAN_FAILED = "scan_failed"


# Tags: cross-dialect column type. PG uses native VARCHAR(50)[] + GIN
# (the GIN index is declared per-table via postgresql_using="gin"); SQLite
# uses comma-separated TEXT. The Pydantic-side comma-ban validator on tag
# values keeps the round-trip lossless.
#
# Implemented as a TypeDecorator so ORM-mode repositories (e.g. the
# knowledge module's KnowledgeItemRepository) can pass a Python list[str]
# directly without manual serialization. Raw-SQL repos (the case-domain
# SQLite + PG hybrid repos) bypass the decorator and continue to bind
# pre-serialized values via their own _serialize_tags helpers — that's
# fine because TypeDecorator only intercepts ORM-level binds, not raw
# `text(...)` parameter binding.
class _TagsArrayType(TypeDecorator):
    """Cross-dialect Python list[str] <-> column storage."""

    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            # NOTE: migration 022 hard-codes the same VARCHAR(50)[] width for
            # evidence.advances_milestones. Keep the two in sync if it changes.
            return dialect.type_descriptor(ARRAY(String(50)))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, list):
            raise TypeError(f"tags must be a list of str, got {type(value).__name__}")
        if dialect.name == "postgresql":
            # asyncpg/psycopg bind list directly to text[]
            return value if value else None
        # SQLite: comma-separated TEXT; the no-comma validator on the
        # domain side keeps this round-trip lossless.
        return ",".join(value) if value else None

    def process_result_value(self, value, dialect):
        if value is None or value == "":
            return []
        if dialect.name == "postgresql":
            return list(value)
        # SQLite: comma-separated TEXT
        return [t for t in value.split(",") if t]


TagsArray = _TagsArrayType()

# JSON blob: cross-dialect column type for JSON-shaped data (metadata,
# domain-state JSON, etc.). PG promotes to JSONB for fast key lookups and
# expression indexes; SQLite keeps it as TEXT and parses in application
# code. Use this in place of `Text` whenever the column's contents are
# `json.dumps()`-encoded structured data, not free-form prose.
JsonBlob = Text().with_variant(JSONB, "postgresql")


# ============================================================
# User Domain
# ============================================================


class EnterpriseModel(Base):
    """The isolation boundary (ADR-017 D1): may these two accounts ever see each
    other's data? Nothing crosses an enterprise line — no share, no team, no
    query. Every tenant-scoped table carries `enterprise_id` and every RLS policy
    keys on it. An enterprise groups accounts, organizations and teams; it is
    derived from the verified email domain at sign-up (D3) and grants nothing on
    its own."""

    __tablename__ = "enterprises"

    enterprise_id = Column(String(36), primary_key=True)
    name = Column(String(255), nullable=False)
    slug = Column(String(100), nullable=False)
    plan_tier = Column(String(20), nullable=False, server_default="free")
    max_members = Column(Integer, nullable=False, server_default="5")
    max_cases = Column(Integer, nullable=True)
    billing_email = Column(String(255), nullable=True)
    settings = Column(JsonBlob, nullable=True)  # JSON: SSO config, feature flags, etc.
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    #: The verified email domain this enterprise is the tenant for, case-folded
    #: (ADR-017 D3). NULL for a personal enterprise: a consumer-mail account gets
    #: an enterprise of its own and no domain claims it, which is what makes
    #: "a personal account can never share" true by construction rather than by
    #: rule. Unique among LIVE rows, for the reason ``slug`` is.
    domain = Column(String(255), nullable=True)
    #: An erasure of the tenant has begun and cannot be withdrawn (ADR-022).
    #: From then on no account is created in it or moves into it or out of it
    #: (``account_anchor``).
    #: Beside ``deleted_at``, not instead of it: sign-in and the token mint read
    #: that one.
    deleting_since = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Unique among LIVE rows only. A retired tenant keeps its slug, and the
        # next tenant for the same subject derives exactly the same one — the
        # derived key is a function of the subject, not of the tenant — so
        # deployment-wide uniqueness would force a rename on every retirement.
        # The partial unique index is the only one: it has the same leading
        # column and every lookup is for a LIVE enterprise, so a second plain
        # B-tree on ``slug`` served no query and was maintained on every write.
        Index(
            "ix_enterprises_slug_live",
            "slug",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Same liveness rule as the slug, and for a sharper reason: a retired
        # enterprise keeps its domain, and the next sign-up from that domain must
        # be able to create the live one. Unique among live rows is what makes
        # "the domain has exactly one enterprise" true without a rename.
        Index(
            "ix_enterprises_domain_live",
            "domain",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("LENGTH(TRIM(name)) > 0", name="enterprises_name_not_empty"),
        CheckConstraint(
            "plan_tier IN ('free', 'starter', 'pro', 'business')",
            name="enterprises_plan_tier_check",
        ),
    )


class UserModel(Base):
    """User account. Anchored to exactly one enterprise (the isolation boundary)
    and, at most, one organization (the billing roster) via
    `organization_members`."""

    __tablename__ = "users"

    user_id = Column(String(36), primary_key=True)
    # Every account is anchored to exactly one enterprise (ADR-017 D3) — the
    # isolation membership, and the source of the token's ``enterprise_id``
    # claim. In standalone it is the seeded default enterprise; under multi the
    # sign-up derives it from the verified email domain. NOT NULL: an unanchored
    # account is an account no policy can place, and the retirement path that
    # once needed that state now re-anchors instead (ADR-017, "no data
    # migration").
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The unique indexes on these two compare letter case and the lookups fold it,
    # so every writer looks the value up before it stores it.
    username = Column(String(100), nullable=False, unique=True)
    email = Column(String(255), nullable=False, unique=True)
    display_name = Column(String(200), nullable=False)
    avatar_url = Column(String(500), nullable=True)
    timezone = Column(String(50), nullable=False, server_default="UTC")
    locale = Column(String(10), nullable=False, server_default="en-US")
    hashed_password = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, server_default="1")
    is_email_verified = Column(Boolean, nullable=False, server_default="0")
    email_verified_at = Column(DateTime(timezone=True), nullable=True)
    sso_provider = Column(String(50), nullable=True)
    sso_provider_id = Column(String(255), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    last_password_change_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    # ⚠️ THE GENERAL ROLE STORE — read past the `dev_` prefix. This is the
    # **canonical** source of the JWT `roles` claim in BOTH `AUTH_MODE=local`
    # and `AUTH_MODE=oauth`, and it stays so across the multi-tenant flip
    # (#706). Cloud does NOT derive roles from the RBAC join tables:
    # `organization_members.role_id` records affiliation and is deliberately not
    # the claim source. Stores a JSON array, e.g. '["user","admin"]'.
    #
    # The name is a historical artifact of migration 012, which added it "for
    # local-mode role persistence" before it became the store for every mode.
    # It is kept rather than renamed because the column is on the live auth path
    # of a deployed cloud install, where a rolling deploy would have old pods
    # reading `dev_roles` against a renamed schema. Reason about cloud role
    # state FROM THIS COLUMN; the prefix is wrong, not the data (fm#1050).
    dev_roles = Column(Text, nullable=True)
    # Account kind (ADR-017 D6): exactly two kinds exist — 'individual' (a
    # human) and 'service' (an agent acting for an integration). A team is a
    # group of accounts, never an account. Drives the derived case `source`.
    account_kind = Column(String(20), nullable=False, server_default="individual")
    # Which integration a service account serves ('slack'). Separate from
    # ``account_kind`` so a second integration is a new value here rather than a
    # third account kind. NULL for an individual.
    service_channel = Column(String(20), nullable=True)
    # What this user's new cases start with (``cases.use_runbooks``,
    # ``cases.use_builtin_runbooks``). NULL is the deployment's default.
    use_runbooks = Column(Boolean, nullable=True)
    use_builtin_runbooks = Column(Boolean, nullable=True)

    __table_args__ = (
        UniqueConstraint("sso_provider", "sso_provider_id", name="users_sso_unique"),
        Index("ix_users_email", "email", unique=True),
        Index("ix_users_username", "username", unique=True),
        Index("ix_users_is_active", "is_active"),
        CheckConstraint(
            "LENGTH(TRIM(display_name)) > 0", name="users_display_name_not_empty"
        ),
        CheckConstraint(
            "account_kind IN ('individual', 'service')",
            name="users_account_kind_check",
        ),
        # NOTE: a "(hashed_password IS NOT NULL) OR (sso_provider IS NOT NULL)"
        # CHECK was previously declared here. It blocked the intentional
        # passwordless dev-login flow (local mode), which creates users
        # with both fields NULL. Credential-required-for-login is enforced
        # at the auth-endpoint layer via AUTH_MODE, not at the table.
        # Dropped in migration 007.
    )


class OrganizationModel(Base):
    """The billing target (ADR-017 D1/D5): who pays for these accounts. It
    carries the plan, the metering and the turn allowance, and has **no role in
    visibility** — two accounts in one organization with no common team see
    nothing of each other's. An organization lives inside one enterprise; it
    does not contain teams."""

    __tablename__ = "organizations"

    organization_id = Column(String(36), primary_key=True)
    # Every organization is owned by an enterprise (Enterprise > Org > Team).
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(255), nullable=False)
    slug = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    owner_id = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_active = Column(Boolean, nullable=False, server_default="1")
    settings = Column(JsonBlob, nullable=True)  # JSON
    #: Operator override for the per-UTC-day investigation-turn cap
    #: (ADR-016 D5.3). Three-valued on purpose, because the policy it overrides
    #: is itself conditional: ``NULL`` = no override (a personal tenant takes
    #: the deployment default, a company tenant is uncapped), ``0`` = explicitly
    #: uncapped, ``N > 0`` = capped at N turns per UTC day. Written by
    #: ``fm-set-turn-cap``; read on every turn, so a change takes effect on the
    #: next turn with no restart.
    daily_turn_cap = Column(Integer, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Partial, for the reason ``enterprises`` is: a retired organization keeps
        # its slug and the subject's next tenant derives the same one. A UNIQUE
        # constraint cannot carry a WHERE clause, so this is an index.
        Index(
            "ix_organizations_slug_live",
            "enterprise_id",
            "slug",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("LENGTH(TRIM(name)) > 0", name="organizations_name_not_empty"),
        CheckConstraint("LENGTH(slug) > 0", name="organizations_slug_not_empty"),
        CheckConstraint(
            "daily_turn_cap IS NULL OR daily_turn_cap >= 0",
            name="organizations_daily_turn_cap_non_negative",
        ),
    )


class OrganizationMemberModel(Base):
    """The billing roster (ADR-017 D5): which accounts a subscription covers, and
    each member's organization-management role. Composite PK; one role per
    (user, org). It is **not** the isolation membership — that is
    ``users.enterprise_id`` — and an account may be in no organization at all."""

    __tablename__ = "organization_members"

    user_id = Column(
        String(36), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role_id = Column(
        String(36),
        ForeignKey("roles.role_id", ondelete="RESTRICT"),
        nullable=False,
    )
    invited_by = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    invited_at = Column(DateTime(timezone=True), nullable=True)
    invitation_accepted_at = Column(DateTime(timezone=True), nullable=True)
    joined_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_active_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_org_members_organization_id", "organization_id"),
        Index("ix_org_members_role_id", "role_id"),
    )


class TurnUsageModel(Base):
    """Investigation turns accepted for one billing subject on one UTC day.

    The ledger behind the per-tenant turn cap (ADR-016 D5.3, re-keyed by
    ADR-017 D5). The subject is the account's **organization** when it has one
    and the **account itself** when it does not, because the allowance is a
    billing fact and an account in no organization still has one. ``usage_date``
    is a **UTC calendar day**, not a rolling window, because that is what the
    refusal message promises the user ("resets at 00:00 UTC") and a sliding
    window could not honour it.

    The composite primary key is what lets the reservation be a single
    ``INSERT … ON CONFLICT … DO UPDATE SET turn_count = turn_count + 1
    WHERE turn_count < :cap RETURNING turn_count``: an empty RETURNING *is* the
    refusal, so the check and the increment cannot interleave and a refused turn
    increments nothing.

    ``enterprise_id`` **leads that key**, and it has to: RLS scopes this table on
    it, so a conflict target that omits it can resolve to a row the inserting
    session cannot see. That is not hypothetical — an account that is re-anchored
    to a new enterprise mid-day (``fm-personal-tenant re-anchor``) keeps its
    ``billing_subject_id``, so its next reservation conflicts with the row its
    old enterprise wrote this morning. The policy hides that row, ``ON CONFLICT
    DO UPDATE`` cannot update what it cannot see, and PostgreSQL raises rather
    than inserting a duplicate — turning every remaining turn of the UTC day into
    ``TenantTurnCapUnavailable``. With the enterprise in the key the two rows are
    two facts, which is what they are: the ledger is per enterprise, per subject,
    per day.

    There are deliberately no ``created_at``/``updated_at`` columns — every write
    after the first arrives through ``ON CONFLICT DO UPDATE``, which does not
    fire SQLAlchemy's ``onupdate``, so a timestamp here would freeze at the day's
    first turn while looking like it tracked the last one.

    Rows are written for **every** subject a cap decision reaches, capped or not.
    An uncapped subject is never refused, but its counts are what the owner tunes
    the default against. A single-tenant deployment writes nothing at all: it is
    answered from the deployment mode before any port is touched.

    Tenanted: a tenant can neither read nor write another enterprise's ledger row.

    ``billing_subject_id`` carries no foreign key: it is polymorphic (an
    ``organizations.organization_id`` or a ``users.user_id``), so there is no
    single target table. ``billing_subject_kind`` says which, and the CHECK pins
    the vocabulary to two values so a third, unmetered kind cannot appear.
    """

    __tablename__ = "turn_usage"

    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        primary_key=True,
    )
    billing_subject_kind = Column(String(20), primary_key=True)
    billing_subject_id = Column(String(36), primary_key=True)
    usage_date = Column(Date, primary_key=True)
    turn_count = Column(Integer, nullable=False, server_default=text("0"), default=0)

    __table_args__ = (
        CheckConstraint(
            "billing_subject_kind IN ('organization', 'account')",
            name="turn_usage_subject_kind_check",
        ),
        CheckConstraint("turn_count >= 0", name="turn_usage_non_negative"),
    )


#: The subject kinds a usage row may name. ``turn_usage`` has two; this ledger
#: has a third, ``none``, because metering must not refuse: a billed call with no
#: actor and no billing organization (for example a standalone call made outside
#: an authenticated request) is still spend, and dropping it would make the
#: totals lie. ``turn_usage`` never meets that case because the
#: cap refuses a turn with no subject.
_USAGE_SUBJECT_KIND_CHECK = (
    "billing_subject_kind IN ('organization', 'account', 'none')"
)
#: ``none`` and only ``none`` carries the empty id — the two columns cannot
#: disagree about whether there is a subject.
_USAGE_SUBJECT_ID_CHECK = "(billing_subject_kind = 'none') = (billing_subject_id = '')"


class LlmUsageDailyModel(Base):
    """LLM spend per enterprise, UTC day, payer, actor, provider, model and outcome.

    The persisted half of the metering chokepoint (``infrastructure/llm/
    metering.record_provider_call``, #640): every billed provider call lands in
    exactly one row here, either through its engine turn's flush or as a row of
    its own. Prometheus carries the same figures without a tenant, by design;
    this table carries the tenant, and it survives restarts and sums correctly
    across replicas because every write is an atomic database increment.

    **No key column is nullable.** ``actor_user_id`` is ``''`` when there is no
    actor and ``billing_subject_id`` is ``''`` when the kind is ``none``.
    A NULL in an ``ON CONFLICT`` target never conflicts on SQLite — NULL is
    distinct from NULL — so a nullable key would insert a new row per flush
    instead of incrementing one, and the totals would still be right while the
    row count grew without bound.

    **No foreign key on ``actor_user_id`` or ``billing_subject_id``**, as for
    ``turn_usage.billing_subject_id``. User deletion is a hard delete: ``SET
    NULL`` would merge a deleted user's rows into the no-actor rows, and
    ``CASCADE`` would erase their spend from the enterprise totals. A deleted
    user's id therefore stays in these rows, the same posture as ``turn_usage``.

    There are deliberately no ``created_at``/``updated_at`` columns — every write
    after the first arrives through ``ON CONFLICT DO UPDATE``, which does not fire
    SQLAlchemy's ``onupdate``, so a timestamp here would freeze at the day's first
    call while looking like it tracked the last one (the ``TurnUsageModel``
    reasoning, unchanged).

    ``estimated_cost_usd`` is the estimate at call time from the price table then
    in force, over PRICED calls only; ``unpriced_calls`` counts the calls it
    therefore leaves out. Tokens are always stored, so re-pricing stays possible.

    Tenanted: ``enterprise_id`` leads the key for the reason ``TurnUsageModel``
    gives — a conflict target narrower than the RLS predicate can resolve to a
    row the inserting session cannot see.
    """

    __tablename__ = "llm_usage_daily"

    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        primary_key=True,
    )
    usage_date = Column(Date, primary_key=True)
    billing_subject_kind = Column(String(20), primary_key=True)
    billing_subject_id = Column(String(36), primary_key=True)
    actor_user_id = Column(String(36), primary_key=True)
    provider = Column(String(64), primary_key=True)
    model = Column(String(255), primary_key=True)
    outcome = Column(String(20), primary_key=True)
    input_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    output_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    cache_read_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    cache_write_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    estimated_cost_usd = Column(
        Float, nullable=False, server_default=text("0"), default=0.0
    )
    calls = Column(Integer, nullable=False, server_default=text("0"), default=0)
    unpriced_calls = Column(
        Integer, nullable=False, server_default=text("0"), default=0
    )

    __table_args__ = (
        CheckConstraint(
            _USAGE_SUBJECT_KIND_CHECK, name="llm_usage_daily_subject_kind_check"
        ),
        CheckConstraint(
            _USAGE_SUBJECT_ID_CHECK, name="llm_usage_daily_subject_id_check"
        ),
        CheckConstraint(
            "outcome IN ('kept', 'low_confidence')",
            name="llm_usage_daily_outcome_check",
        ),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND cache_read_tokens >= 0 "
            "AND cache_write_tokens >= 0 AND calls >= 0 AND unpriced_calls >= 0",
            name="llm_usage_daily_non_negative",
        ),
    )


class LlmTurnSpendModel(Base):
    """One engine turn's LLM spend: the per-turn half of the usage ledger (#640).

    Written once per engine turn that made a billed call, by the flush at the end
    of ``MilestoneEngine.process_turn``, in the same transaction as that turn's
    ``llm_usage_daily`` increments. It is what a per-turn distribution and a
    "heaviest turns" drill-down read; the daily rows cannot answer either.

    Addressed by the message clock, ``(enterprise_id, case_id, turn_number)``,
    and labelled with ``investigation_turn`` for display (#1387: display the
    ordinal, address by the clock). A retried turn that reuses the clock
    ACCUMULATES into its row — every counter is an increment and
    ``occurred_at`` takes the later flush — rather than conflicting.

    Rows go with their case (``ON DELETE CASCADE``). The daily rows name no case
    and keep the spend, so after a case is deleted the per-turn figures shrink
    and the daily totals do not.

    The key and FK rules are ``LlmUsageDailyModel``'s: no key column is nullable
    (``actor_user_id`` is ``''`` for no actor), and there is no foreign key on the
    actor or the billing subject, so a deleted user's id stays in the row.
    ``occurred_at`` is the flush time, which is also why there is no
    ``updated_at``: it IS the last write.
    """

    __tablename__ = "llm_turn_spend"

    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        primary_key=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        primary_key=True,
    )
    turn_number = Column(Integer, primary_key=True)
    investigation_turn = Column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    actor_user_id = Column(String(36), nullable=False, server_default=text("''"))
    billing_subject_kind = Column(String(20), nullable=False)
    billing_subject_id = Column(String(36), nullable=False, server_default=text("''"))
    input_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    output_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    cache_read_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    cache_write_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    spend_weighted_tokens = Column(
        BigInteger, nullable=False, server_default=text("0"), default=0
    )
    calls = Column(Integer, nullable=False, server_default=text("0"), default=0)
    low_confidence_calls = Column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    unpriced_calls = Column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    estimated_cost_usd = Column(
        Float, nullable=False, server_default=text("0"), default=0.0
    )
    occurred_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            _USAGE_SUBJECT_KIND_CHECK, name="llm_turn_spend_subject_kind_check"
        ),
        CheckConstraint(
            _USAGE_SUBJECT_ID_CHECK, name="llm_turn_spend_subject_id_check"
        ),
        CheckConstraint(
            "turn_number >= 0 AND investigation_turn >= 0 AND input_tokens >= 0 "
            "AND output_tokens >= 0 AND cache_read_tokens >= 0 "
            "AND cache_write_tokens >= 0 AND spend_weighted_tokens >= 0 "
            "AND calls >= 0 AND low_confidence_calls >= 0 AND unpriced_calls >= 0",
            name="llm_turn_spend_non_negative",
        ),
        Index("ix_llm_turn_spend_enterprise_occurred", "enterprise_id", "occurred_at"),
    )


class SSOOrgMappingModel(Base):
    """IdP organization → FaultMaven **enterprise** (#869, ADR-017 D9).

    An SSO customer already has an IdP organization; this row says which
    enterprise its members land in on sign-in. They land in no FaultMaven
    organization until a subscription assigns them one — the mapping decides
    isolation, not billing.

    Deliberately **NOT** RLS-tenanted, unlike ``organizations`` and
    ``organization_members``. The SSO callback that reads this row is
    unauthenticated: no tenant is bound yet, so anything under the
    tenant-isolation policy is unreadable at mapping-resolution time — binding
    the tenant is the very thing this lookup decides. A row holds only an
    identifier equivalence (the IdP's org id ↔ a FaultMaven enterprise id) and no
    tenant data, so leaving it outside RLS discloses nothing.

    ``(provider, provider_org_id)`` is the primary key: one IdP organization
    resolves to at most one enterprise. The reverse uniqueness
    (``provider``, ``enterprise_id``) keeps it 1:1 per provider, so "which IdP
    org owns this tenant" has a single answer.
    """

    __tablename__ = "sso_org_mappings"

    provider = Column(String(50), primary_key=True)
    provider_org_id = Column(String(255), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "provider", "enterprise_id", name="uq_sso_org_mappings_enterprise"
        ),
    )


class SSOPersonalEnterpriseModel(Base):
    """IdP **subject** → the personal enterprise it owns (ADR-017 D9).

        The sibling of :class:`SSOOrgMappingModel`, and outside RLS for exactly the
        same reason: it is read on the unauthenticated SSO callback, before any
        tenant is bound, because binding the tenant is what the lookup decides.

        It exists because ``sso_org_mappings`` cannot answer this question. That
        table is keyed on the IdP's *organization* id, and AuthKit only reports one
        when the sign-in was organization-scoped — a returning individual's login
        may carry none at all. So a returning individual needs a lookup keyed on the
        one identifier every login carries, the subject.

    ``(provider, subject)`` is the primary key: a subject of ONE provider owns at
        most one personal enterprise, which is what makes first-login provisioning
        idempotent and what arbitrates a race between two concurrent first logins —
        the loser's INSERT violates this key and rolls its whole transaction back.

        The provider is part of it because a subject handle is only unique *within*
        an IdP. Keyed on ``subject`` alone, a same-spelled subject arriving from a
        second provider collides with the first provider's row: the second sign-in
        either fails on the primary key or, worse, resolves to a tenant belonging to
        a different person at a different IdP. ``find_live_binding`` already filters
        on the provider, so the lookup was asking a question the key could not
        answer.

        ``enterprise_id`` is unique in the other direction: a personal enterprise
        belongs to exactly one subject, so it can never become a shared tenant by a
        second row pointing at it.

        A row holds identifiers and no tenant data. The subject is the IdP's own
        opaque handle, never an email.
    """

    __tablename__ = "sso_personal_enterprises"

    #: The IdP's opaque subject handle (``user_01H…``).
    subject = Column(String(255), primary_key=True)
    provider = Column(String(50), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The IdP organization minted to hold this one member. Recorded so a retry
    #: after a partial failure can be reconciled against the IdP by an operator,
    #: and so "which WorkOS org is this tenant" has an answer that does not
    #: depend on re-deriving it from the subject.
    provider_org_id = Column(String(255), nullable=False)
    #: Whether the IdP-side membership was established. The membership is
    #: written AFTER this row commits (an IdP membership is what makes AuthKit
    #: echo the organization, and an echoed organization with no committed
    #: mapping is a permanent ``sso_org_unmapped``), so a login that stopped in
    #: between leaves this False and the next one finishes the job — without
    #: costing every returning sign-in a WorkOS round-trip.
    membership_confirmed = Column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    #: When this personal tenant was retired, or NULL while it is live. Typed
    #: columns rather than a settings blob, and here rather than on
    #: ``enterprises``, because the sign-in that must tell "this subject's own
    #: tenant was retired" from "the company that owned this account is gone"
    #: reads the subject, not the enterprise. A parse of a JSON marker fails
    #: open; a column read does not.
    retired_at = Column(DateTime(timezone=True), nullable=True)
    #: The operator's ``--next-login`` choice at retirement, constrained to the
    #: two values the code implements.
    retirement_state = Column(String(16), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "enterprise_id", name="uq_sso_personal_enterprises_enterprise"
        ),
        # The velocity gate counts recent provisionings for one provider.
        Index(
            "ix_sso_personal_enterprises_provider_created_at",
            "provider",
            "created_at",
        ),
        CheckConstraint(
            "retirement_state IS NULL OR retirement_state IN "
            "('refuse', 'fresh_tenant')",
            name="sso_personal_enterprises_retirement_state_check",
        ),
        # C2: the two "is this retired?" predicates cannot disagree. Three
        # readers ask the question — the login path, the CLI and the repository —
        # and a row with one column set and the other NULL would answer
        # differently depending on which one asked.
        CheckConstraint(
            "(retired_at IS NULL) = (retirement_state IS NULL)",
            name="sso_personal_enterprises_retirement_pair_check",
        ),
    )


class TeamModel(Base):
    """The sharing unit (ADR-017 D1/D4): who has agreed to share. A team is
    formed by consent, lives inside exactly one enterprise, and may span
    organizations — two cost centres of one company share an incident through
    one team. It is parented by its enterprise, never by an organization."""

    __tablename__ = "teams"

    team_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Unique among LIVE teams only, the same rule ``enterprises.slug`` and
        # ``enterprises.domain`` follow. A full constraint let a soft-deleted
        # team hold its name hostage for ever: ``leave_team``'s sole-member
        # soft-delete retires a team by design, and nobody could then create
        # another with that name — a 500 from an unhandled unique violation,
        # for a name the enterprise can no longer see.
        Index(
            "teams_enterprise_name_unique",
            "enterprise_id",
            "name",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("LENGTH(TRIM(name)) > 0", name="teams_name_not_empty"),
    )


class TeamInvitationModel(Base):
    """An offer to join a team, and the consent record that answers it (D4).

    A team admin invites an address; the invitee accepts. A pending invitation
    grants nothing — it is what keeps a stranger from pulling a colleague into a
    team's view without a word. The address need not have an account yet: the
    invitation resolves when that address signs up **and lands in the same
    enterprise**, which is why ``invited_user_id`` is nullable and ``email`` is
    not.

    Tenant data, and RLS-enrolled as such: who was invited into which team is
    exactly the sort of row the wall exists to keep on one side of it. The
    enterprise is denormalised here rather than reached through ``teams`` so the
    policy needs no hop, matching every other scoped table.
    """

    __tablename__ = "team_invitations"

    invitation_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    team_id = Column(
        String(36),
        ForeignKey("teams.team_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: The invited address, always. Case-folded by the writer.
    email = Column(String(255), nullable=False)
    #: The account the address resolved to, once it has one.
    invited_user_id = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    invited_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    status = Column(String(20), nullable=False, server_default="pending", index=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at = Column(DateTime(timezone=True), nullable=True)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    #: Who ended the offer, and when. One pair for both endings, because
    #: ``status='revoked'`` is reached from two directions — the team admin
    #: withdrawing the offer and the invitee declining it — and the row is the
    #: only place that difference survives. Comparing ``revoked_by`` against
    #: ``invited_by`` is what tells the two apart; a second status value would
    #: have said the same thing while widening the CHECK every reader parses.
    revoked_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'accepted', 'revoked', 'expired')",
            name="team_invitations_status_check",
        ),
        CheckConstraint(
            "LENGTH(TRIM(email)) > 0", name="team_invitations_email_not_empty"
        ),
        Index("ix_team_invitations_email", "email"),
        # One PENDING offer per address per team, enforced by the database
        # rather than by the read-then-write in the repository: re-inviting is
        # idempotent, and two concurrent invites of the same address would
        # otherwise leave two live offers, of which accepting one leaves the
        # other pending forever. Partial, so the accepted/revoked/expired
        # history of an address on a team is kept in full.
        Index(
            "ix_team_invitations_pending_unique",
            "team_id",
            "email",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )


class TeamMemberModel(Base):
    """User ↔ team membership. Composite PK.

    The one tenant-scoped table with no ``enterprise_id`` of its own: a pure
    ``(user_id, team_id)`` join, whose policy reaches the key by a single hop
    through ``teams.enterprise_id``."""

    __tablename__ = "team_members"

    user_id = Column(
        String(36), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    team_id = Column(
        String(36), ForeignKey("teams.team_id", ondelete="CASCADE"), primary_key=True
    )
    team_role = Column(String(50), nullable=True)
    joined_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_team_members_team_id", "team_id"),)


class RoleModel(Base):
    """RBAC role. `scope` indicates the level at which the role grants access:
    system-wide, enterprise-wide, organization-wide, or team-wide."""

    __tablename__ = "roles"

    role_id = Column(String(36), primary_key=True)
    name = Column(String(100), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    scope = Column(String(20), nullable=False, server_default="organization")
    is_system_role = Column(Boolean, nullable=False, server_default="0")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "scope IN ('system', 'enterprise', 'organization', 'team')",
            name="roles_scope_check",
        ),
    )


class PermissionModel(Base):
    """RBAC permission: a (resource, action) pair like ('cases', 'read')."""

    __tablename__ = "permissions"

    permission_id = Column(String(36), primary_key=True)
    resource = Column(String(50), nullable=False)
    action = Column(String(50), nullable=False)
    description = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "resource", "action", name="permissions_resource_action_unique"
        ),
    )


class RolePermissionModel(Base):
    """Role-to-permission junction."""

    __tablename__ = "role_permissions"

    role_id = Column(
        String(36), ForeignKey("roles.role_id", ondelete="CASCADE"), primary_key=True
    )
    permission_id = Column(
        String(36),
        ForeignKey("permissions.permission_id", ondelete="CASCADE"),
        primary_key=True,
    )


class UserAuditLogModel(Base):
    """Audit trail for user actions."""

    __tablename__ = "user_audit_log"

    audit_id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type = Column(String(100), nullable=False, index=True)
    event_category = Column(String(50), nullable=False)
    resource_type = Column(String(50), nullable=True)
    resource_id = Column(String(50), nullable=True)
    details = Column(Text, nullable=True)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)
    session_id = Column(String(64), nullable=True)
    success = Column(Boolean, nullable=False, server_default="1")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_user_audit_log_user_id", "user_id", "created_at"),
        # Read per enterprise, newest first: the RLS policy keys on
        # ``enterprise_id`` and every listing orders by ``created_at``. Its
        # leading column also serves the plain enterprise lookups, so this
        # replaces the bare single-column index rather than joining it. There is
        # no organization pair: billing attribution is stamped, never filtered.
        Index("ix_user_audit_log_enterprise_id", "enterprise_id", "created_at"),
    )


class OperatorAccessAuditModel(Base):
    """Append-only record of platform-operator access to tenant data (ADR-012 D8/D9).

    Distinct from ``user_audit_log``, which is RLS-tenanted: its policy keys on
    ``enterprise_id``, so it structurally cannot hold a *cross-tenant* event —
    a list spanning every tenant has no single enterprise to stamp. This table
    is deliberately NOT tenant-scoped for that reason, and carries a nullable
    ``target_enterprise_id`` (NULL = the access spanned all tenants).

    Append-only is enforced by database triggers (migration 035), not by
    convention: an operator must not be able to edit or erase the record of
    their own access, which is the whole evidentiary value of the table.

    ``reason``/``expires_at``/``grant_id`` are nullable because they only become
    meaningful once break-glass exists (#815). Ambient list access has no grant;
    a break-glass content read fills all three.
    """

    __tablename__ = "operator_access_audit"

    audit_id = Column(Integer, primary_key=True, autoincrement=True)

    # Deliberately NOT a foreign key. Evidence must outlive the account it
    # describes, so the row keeps a denormalised username and an unreferenced
    # id. An FK would also be actively harmful: any ondelete action is executed
    # as a write against this table, which the append-only triggers reject —
    # ON DELETE SET NULL would make deleting an operator who has ever been
    # audited fail outright.
    operator_user_id = Column(String(36), nullable=True)
    operator_username = Column(String(255), nullable=True)

    # 'list' (metadata) or 'content_open' (title/transcript/evidence). The
    # metadata/content boundary is the thing D8/D9 governs, so it is a column
    # rather than a detail-blob key.
    action = Column(String(32), nullable=False)

    # NULL target_enterprise_id = access spanned all tenants (a cross-tenant
    # list). NULL target_case_id = the access was not scoped to one case.
    target_enterprise_id = Column(String(36), nullable=True)
    target_case_id = Column(String(36), nullable=True)

    # Break-glass fields (#815). Nullable until that path exists.
    reason = Column(Text, nullable=True)
    grant_id = Column(String(36), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)

    # Deployment mode at access time — the same operator action carries
    # different governance weight in standalone vs cloud.
    deployment_mode = Column(String(32), nullable=True)
    # JSON blob for non-authorizing context (filters applied, result counts).
    details = Column(Text, nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    __table_args__ = (
        # Constrain the governed distinction (metadata vs content) at the schema
        # layer, so a typo cannot silently create a fourth, unaudited category.
        # ``role_granted``/``role_revoked`` were admitted by migration 042.
        CheckConstraint(
            "action IN ('list', 'content_open', 'role_granted', 'role_revoked')",
            name="operator_access_audit_action_valid",
        ),
        Index("ix_operator_access_audit_operator", "operator_user_id", "created_at"),
        Index(
            "ix_operator_access_audit_target_enterprise",
            "target_enterprise_id",
            "created_at",
        ),
        Index("ix_operator_access_audit_case", "target_case_id", "created_at"),
        # Every access taken under one grant (migration 036). 035 left this
        # column unindexed because it was 100% NULL until break-glass existed.
        Index("ix_operator_access_audit_grant", "grant_id"),
    )


class OperatorAccessGrantModel(Base):
    """A platform operator's break-glass license over ONE case (ADR-012 D9).

    Time-boxed and reason-required: the Cloud content boundary. See
    ``docs/architecture/security/break-glass-content-access.md``.

    Not append-only — revocation and approval are real UPDATEs — but the columns
    that constitute the justification (operator, case, enterprise, reason,
    created_at, expires_at) are pinned by database triggers, and DELETE is
    rejected. Extending access means creating a *new* grant with a fresh reason,
    never widening an existing window.

    ``operator_user_id`` is deliberately not a foreign key, for the same reason
    as ``OperatorAccessAuditModel``: the row is evidence and must outlive the
    account, and every ondelete action would execute as a write the triggers
    reject.
    """

    __tablename__ = "operator_access_grants"

    grant_id = Column(String(36), primary_key=True)

    operator_user_id = Column(String(36), nullable=False)
    operator_username = Column(String(255), nullable=True)

    # One case, never a whole tenant (D9). The enterprise is stored alongside
    # because it is what the request rebinds its RLS scope to under
    # TENANT_PROVIDER=multi — the case row itself is unreadable until after that
    # rebind, so the enterprise cannot be derived from it. NOT NULL: a grant with
    # no enterprise is a grant over everything.
    target_case_id = Column(String(36), nullable=False)
    target_enterprise_id = Column(String(36), nullable=False)

    reason = Column(Text, nullable=False)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    revoked_by = Column(String(36), nullable=True)

    # Seam for customer-initiated approval; 'auto_approved' today.
    approval_state = Column(String(32), nullable=False, server_default="auto_approved")
    approved_by = Column(String(36), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)

    deployment_mode = Column(String(32), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "approval_state IN ('auto_approved', 'pending', 'approved', 'denied')",
            name="operator_access_grants_approval_state_valid",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="operator_access_grants_window_valid",
        ),
        Index(
            "ix_operator_access_grants_operator_case",
            "operator_user_id",
            "target_case_id",
            "expires_at",
        ),
        Index(
            "ix_operator_access_grants_target_enterprise",
            "target_enterprise_id",
            "created_at",
        ),
    )


class OAuthAuthorizationCodeModel(Base):
    """OAuth 2.0 PKCE authorization codes."""

    __tablename__ = "oauth_authorization_codes"

    code = Column(String(64), primary_key=True)
    user_id = Column(
        String(36), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    redirect_uri = Column(Text, nullable=False)
    code_challenge = Column(String(64), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used = Column(Boolean, nullable=False, server_default="0")
    # Organization the authorizing session was bound to (#872). Nullable: a
    # single-tenant deployment has no tenant to carry, and a code issued before
    # this column existed has none either. Deliberately not a foreign key and not
    # RLS-tenanted — the row is a 10-minute credential read by primary key from
    # the *unauthenticated* token endpoint, where no tenant is bound and an RLS
    # policy would hide the very row the exchange must find (the same reasoning
    # migration 038 applies to `sso_org_mappings`).
    organization_id = Column(String(36), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("idx_auth_codes_expires_at", "expires_at"),)


class TokenRevocationModel(Base):
    """Durable token revocation state (#828).

    The revocation store used to live only in the cache client, which in
    standalone is the in-process FakeRedis — so an API restart
    resurrected every revoked-but-unexpired token. This table is the durable
    backing the standalone store reads and writes instead; cloud keeps the
    real-Redis store, where the cache is an external service.

    **Two granularities, one table, provably disjoint keyspaces.** ``scope``
    is ``'jti'`` (one token) or ``'user'`` (a per-user watermark), and it is
    part of the primary key, so a ``jti`` value can never address a user's
    watermark row. That separation is not a matter of trusting the jti: it
    arrives inside a token submitted to ``POST /auth/oauth/revoke``, which RFC
    7009 makes unauthenticated by design. A column is a stronger fence than the
    Redis store's ``jti:``/``user:`` key segments, which are only distinct
    because no jti may contain the other's literal prefix.

    **Outside RLS.** The request-path revocation check runs before any tenant
    is bound — it is part of deciding whether the caller is anybody at all — so
    an enterprise policy here would hide the very row the check must find. The
    same reasoning already exempts ``oauth_authorization_codes`` and
    ``sso_org_mappings``. Nothing tenant-identifying is stored: a jti and a
    user id, both opaque.

    **No foreign key to ``users``.** ``ON DELETE CASCADE`` would erase a
    watermark at exactly the moment it matters most — account deletion is one
    of the flows that writes one (#769) — and the ``jti`` rows name no user at
    all. Rows expire on their own instead.
    """

    __tablename__ = "token_revocations"

    #: ``'jti'`` or ``'user'`` — see the class docstring for why this is part
    #: of the key rather than a discriminator column beside it.
    scope = Column(String(8), primary_key=True)
    #: The revoked token's ``jti``, or the revoked user's id.
    subject = Column(String(255), primary_key=True)
    #: Watermark instant as a Unix timestamp, at full precision. Meaningful
    #: only for ``scope='user'``; a ``jti`` row revokes unconditionally and
    #: carries its writer's mark instead: ``0`` a revocation, ``-1`` a
    #: refresh-token claim (#2764). Float rather than an integer because a
    #: token's full-precision basis (``fm_basis``) is compared against it
    #: unfloored (#2050).
    revoked_at = Column(Float, nullable=False, server_default="0")
    #: When this entry may be forgotten. Reads filter on it, so an elapsed row
    #: is already invisible whether or not anything has swept it — the Redis
    #: TTL equivalent, minus the automatic delete.
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "scope IN ('jti', 'user')", name="token_revocations_scope_check"
        ),
        Index("idx_token_revocations_expires_at", "expires_at"),
    )


# ============================================================
# Case Domain
# ============================================================


class CaseModel(Base):
    """Investigation case. Aggregate root of the case domain."""

    __tablename__ = "cases"

    case_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # The CREATOR (ADR-020 D1): the account that opened the case, changed only
    # by an operator's ``fm-reassign-cases``. It holds governance — delete,
    # share, unshare, reassign — and is the case's "mine" read arm.
    # ``ON DELETE RESTRICT`` (#1923): an account that created cases cannot be
    # deleted until they are reassigned, so no path leaves a case with no
    # creator. That is the PostgreSQL key (015). SQLite keeps the stored
    # ``SET NULL`` clause and two triggers enforce the rule there (a
    # ``BEFORE DELETE`` on ``users``, and a ``BEFORE UPDATE`` on ``cases``
    # refusing a creator turned NULL, which catches ``REPLACE``), because
    # rebuilding ``cases`` to change the clause is unsafe under its 16
    # inbound keys. Nullable still: rows
    # orphaned before 015 stay NULL, and nothing recovers them.
    user_id = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # The DRIVER (ADR-020 D1): who holds the investigation writes. NULL means
    # the creator drives, so the effective driver is
    # ``COALESCE(driver_id, user_id)`` and "the creator drives" has one stored
    # form. ``ON DELETE SET NULL`` hands a deleted driver's cases back to their
    # creators through the key itself. Changed only by a VERSIONED write
    # (reassignment or a release), never by ``update_metadata_fields``. It
    # grants no visibility: no read path keys on it. The index serves the
    # release queries (``WHERE driver_id = :account``) and the FK's own
    # ON DELETE scan.
    driver_id = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # What the investigation may search: runbooks at all, and the built-in ones
    # (``Case.runbook_use``). Set when the case is created; no full-row save
    # writes them, so a change made during a turn is not written back.
    use_runbooks = Column(Boolean, nullable=False, server_default="1")
    use_builtin_runbooks = Column(Boolean, nullable=False, server_default="1")
    # The durable mark of a case delete (ADR-022), set before anything is
    # erased. Once it is set, triggers (revision 027) refuse every write to
    # the row and to the case's rows, and only the delete itself follows.
    deleting_since = Column(DateTime(timezone=True), nullable=True)
    # When the case was archived, and when an operator last undid that (ADR-014).
    # ``fm-archive-cases`` sets the first (#3576), and no save of a case may.
    archived_at = Column(DateTime(timezone=True), nullable=True)
    archive_undone_at = Column(DateTime(timezone=True), nullable=True)

    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=False, server_default="")
    state = Column(String(50), nullable=False, server_default="inquiry", index=True)
    # Case origin, derived from the creating account's service_channel
    # (ADR-017 D6) at creation:
    # 'copilot' (individual), 'slack' (Slack service account), or 'api'.
    source = Column(String(20), nullable=False, server_default="copilot", index=True)

    # Investigation state (first-class columns; drive milestone engine logic)
    investigation_strategy = Column(Text, nullable=True)
    current_turn = Column(Integer, nullable=False, server_default="0")
    turns_without_progress = Column(Integer, nullable=False, server_default="0")

    # Optimistic concurrency control
    version = Column(Integer, nullable=False, server_default="1")

    # Terminal state
    closure_reason = Column(String(100), nullable=True)
    last_activity_at = Column(DateTime(timezone=True), nullable=True, index=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Denormalized per-disposition eligibility view (JSON text), maintained
    # at the save chokepoint (CaseRepository.prepare_for_save) by the offer
    # projection. Shape: ``DispositionEligibility``:
    # {"resolved": "ready|needs_info|not_eligible",
    #  "closed":   "ready|suggests_alternative|not_eligible"}
    # Read by the UI adapter to gate the status menu's Close on case content.
    disposition_eligibility = Column(Text, nullable=True)

    # JSON blobs for complex domain objects (not query targets)
    inquiry = Column(JsonBlob, nullable=False, server_default="{}")
    problem_verification = Column(JsonBlob, nullable=True)
    working_conclusion = Column(JsonBlob, nullable=True)
    root_cause_conclusion = Column(JsonBlob, nullable=True)
    escalation_state = Column(JsonBlob, nullable=True)
    documentation = Column(JsonBlob, nullable=False, server_default="{}")
    progress = Column(JsonBlob, nullable=False, server_default="{}")
    case_metadata = Column("metadata", JsonBlob, nullable=False, server_default="{}")

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Relationships
    evidence = relationship(
        "EvidenceModel", back_populates="case", cascade="all, delete-orphan"
    )
    evidence_needs = relationship(
        "EvidenceNeedModel", back_populates="case", cascade="all, delete-orphan"
    )
    hypotheses = relationship(
        "HypothesisModel", back_populates="case", cascade="all, delete-orphan"
    )
    solutions = relationship(
        "SolutionModel", back_populates="case", cascade="all, delete-orphan"
    )
    causal_nodes = relationship(
        "CausalNodeModel", back_populates="case", cascade="all, delete-orphan"
    )
    messages = relationship(
        "CaseMessageModel", back_populates="case", cascade="all, delete-orphan"
    )
    uploaded_files = relationship(
        "UploadedFileModel", back_populates="case", cascade="all, delete-orphan"
    )
    actions = relationship(
        "CaseActionModel", back_populates="case", cascade="all, delete-orphan"
    )
    tags = relationship(
        "CaseTagModel", back_populates="case", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint("LENGTH(TRIM(title)) > 0", name="cases_title_not_empty"),
        CheckConstraint(
            "state IN ('inquiry', 'investigating', 'resolved', 'closed')",
            name="cases_state_check",
        ),
        # Description = problem statement. INVESTIGATING and RESOLVED both
        # require the problem to be articulated:
        #   - INVESTIGATING: entry gate; you can't investigate without a problem.
        #   - RESOLVED: a resolved case must have a known problem (per the
        #     transitions spec, RESOLVED only comes from INVESTIGATING which
        #     already required it; this CHECK is defense-in-depth).
        # INQUIRY allows empty (still being formulated). CLOSED allows empty
        # because the inquiry → closed early-abandon path is legitimate; if
        # the case went through INVESTIGATING first, description is non-empty
        # via that gate's enforcement.
        CheckConstraint(
            "state IN ('inquiry', 'closed') OR LENGTH(TRIM(description)) > 0",
            name="cases_description_required_for_investigation",
        ),
        CheckConstraint("current_turn >= 0", name="cases_current_turn_nonnegative"),
        CheckConstraint(
            "turns_without_progress >= 0",
            name="cases_turns_without_progress_nonnegative",
        ),
        CheckConstraint("version >= 1", name="cases_version_positive"),
    )


class UploadedFileModel(Base):
    """File uploaded to the system. `case_id` is nullable: case evidence
    uploads carry a case_id; KB conversion uploads (`POST /knowledge/convert`)
    do not. `content_hash` enables file-level dedup at the storage backend."""

    __tablename__ = "uploaded_files"

    file_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    uploaded_by = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    filename = Column(String(255), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    content_type = Column(String(100), nullable=True)  # MIME type
    content_hash = Column(String(64), nullable=True, index=True)
    # A file-storage backend key (a key under the local backend's root, an
    # S3 key, an Azure blob name), or NULL — never anything else. The backend
    # interprets it; nothing else does. KB conversion-source rows
    # (``upload_source='conversion_source'``, no ``case_id``) are NULL: no
    # backend holds their file, so there is no key to store (#836).
    storage_ref = Column(String(1000), nullable=True)
    # Provenance: how this file got into the system. Distinct from the
    # data-classification field on `evidence.source_type`. Values:
    # `file_upload`, `conversion_source`, `api_push`, etc.
    upload_source = Column(String(50), nullable=False, server_default="file_upload")
    uploaded_at_turn = Column(Integer, nullable=False, server_default="0")
    file_metadata = Column("metadata", JsonBlob, nullable=False, server_default="{}")

    # Preprocessing artifacts — landed here after migration 010 collapsed
    # the dual evidence-creation paths. Previously these lived on an
    # auto-DOCUMENT Evidence row that was created at upload time. They
    # describe the FILE, not any claim about it, so they belong with the
    # file. All nullable: preprocessing may not run (e.g., on KB-conversion
    # source uploads), and small/short files may have no temporal coverage.
    summary = Column(Text, nullable=True)
    structural_index = Column(Text, nullable=True)
    data_type = Column(String(50), nullable=True)
    coverage_start_ts = Column(DateTime(timezone=True), nullable=True)
    coverage_end_ts = Column(DateTime(timezone=True), nullable=True)
    # Which pattern produced the span beside it (or ``caller_declared``).
    # Promoted with the span because it decides what may be asserted from
    # it — see migration 049.
    coverage_source = Column(String(50), nullable=True)

    uploaded_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    case = relationship("CaseModel", back_populates="uploaded_files")

    __table_args__ = (
        CheckConstraint(
            "LENGTH(TRIM(filename)) > 0", name="uploaded_files_filename_not_empty"
        ),
        CheckConstraint("size_bytes >= 0", name="uploaded_files_size_nonnegative"),
        CheckConstraint(
            "uploaded_at_turn >= 0", name="uploaded_files_turn_nonnegative"
        ),
    )


class EvidenceModel(Base):
    """Evidence collected during a case. One row per claim-anchored extract
    that the LLM produced via ``evidence_to_add`` during INVESTIGATING.

    Post-010 semantics (single creation path):
    - ``summary``: always-present short label for the extract
    - ``extract``: optional verbatim quote (the focused slice supporting
      the claim); may be NULL when the summary is self-contained
    - ``source_file_id``: links to the source file in ``uploaded_files``;
      NULL only on a fact the engine derived (``source_type=
      'engine_inference'``, M6's disconfirmation row). A chat message is
      never a source: what the user writes is a claim (#1930). The
      ``evidence_source_invariant`` CHECK enforces this.

    Preprocessing artifacts (file summary, structural index, file-level
    data type, coverage timestamps) live on ``uploaded_files`` — they
    describe the file, not any claim about it."""

    __tablename__ = "evidence"

    evidence_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_file_id = Column(
        String(36),
        ForeignKey("uploaded_files.file_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Classification
    category = Column(String(50), nullable=False, index=True)
    source_type = Column(String(50), nullable=True)

    # What this evidence validates (milestone name or hypothesis ID).
    # Server default 'legacy' allows pre-009 rows to satisfy NOT NULL;
    # new writers must populate explicitly.
    primary_purpose = Column(String(100), nullable=False, server_default="legacy")

    # Free-form agent analysis of this evidence and its significance.
    analysis = Column(Text, nullable=True)

    # Processing mode used to extract this evidence:
    # triage | directed_analysis | semantic_search.
    processing_mode = Column(String(50), nullable=True)

    # Which milestones this evidence helped complete. TagsArray shape
    # (TEXT[] on PG, comma-encoded TEXT on SQLite); empty when none.
    advances_milestones = Column(TagsArray, nullable=True)

    # Two-field shape (see case-schema.md §4.3):
    # - summary: short label, ALWAYS present. The LLM writes this when it
    #   declares the evidence via evidence_to_add.
    # - extract: optional verbatim quote that supports the summary. NULL
    #   when the summary is self-contained.
    # File-level preprocessing artifacts (structural index, file summary)
    # live on uploaded_files, not here. source_file_id links to the source
    # file; storage_ref lives on uploaded_files.
    summary = Column(String(500), nullable=False)
    extract = Column(Text, nullable=True)

    # Investigation context
    is_primary = Column(Boolean, nullable=False, server_default="0")
    reliability_score = Column(Float, nullable=True)
    tags = Column(TagsArray, nullable=True)
    collected_at_turn = Column(Integer, nullable=True, index=True)
    coverage_start_ts = Column(DateTime(timezone=True), nullable=True)
    coverage_end_ts = Column(DateTime(timezone=True), nullable=True)
    # Which pattern produced the span beside it (or ``caller_declared``).
    # Promoted with the span because it decides what may be asserted from
    # it — see migration 049.
    coverage_source = Column(String(50), nullable=True)

    # Lifecycle: True once vectorized into the case vector store.
    vectorized = Column(Boolean, nullable=False, server_default="0")

    # Who collected: user UUID or sentinel ('system' for automated
    # collection). Free-form VARCHAR per case_actions.triggered_by
    # precedent — value space is heterogeneous, FK would force
    # inventing sentinel users rows. Server default 'system' covers
    # pre-009 rows without losing them.
    collected_by = Column(String(50), nullable=False, server_default="system")

    evidence_metadata = Column(
        "metadata", JsonBlob, nullable=False, server_default="{}"
    )

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    case = relationship("CaseModel", back_populates="evidence")

    __table_args__ = (
        CheckConstraint("LENGTH(TRIM(summary)) > 0", name="evidence_summary_not_empty"),
        # extract is nullable when the summary is self-contained. When
        # set, must not be whitespace-only — mirrored in Pydantic
        # Evidence._extract_not_empty_when_set for cross-layer defense.
        CheckConstraint(
            "extract IS NULL OR LENGTH(TRIM(extract)) > 0",
            name="evidence_extract_not_empty",
        ),
        # Source-tracking invariant: every evidence row has a source. A
        # NULL source_file_id is permitted only on a fact the engine
        # derived (source_type='engine_inference'); a chat message is
        # never a source (#1930).
        CheckConstraint(
            "source_file_id IS NOT NULL OR source_type = 'engine_inference'",
            name="evidence_source_invariant",
        ),
        CheckConstraint(
            "reliability_score IS NULL OR (reliability_score >= 0 AND reliability_score <= 1)",
            name="evidence_reliability_range",
        ),
        Index("ix_evidence_case_is_primary", "case_id", "is_primary"),
        Index(
            "ix_evidence_coverage", "case_id", "coverage_start_ts", "coverage_end_ts"
        ),
        # PG: GIN over the TEXT[] tags column for fast membership queries.
        # SQLite: degrades to a btree on the TEXT column (harmless, unused).
        Index("ix_evidence_tags", "tags", postgresql_using="gin"),
    )


class EvidenceNeedModel(Base):
    """Demand-side counterpart to evidence rows: verification requirements
    the investigation has identified.

    Needs live in a flat pool on the case — not anchored to specific
    hypotheses. ``motivating_hypothesis_ids`` is stored as a JSON list
    (small, mutated as a unit, never queried by ID across cases) per
    evidence-needs-design.md §8.7. The hypothesis-evidence relationship
    proper is recorded through the existing ``hypothesis_evidence``
    junction at evidence-collection time.

    Lifecycle is LLM-driven (create / update / supersede via
    ``EvidenceNeedUpdate`` emissions); the engine enforces one
    deterministic rule (hypothesis-retirement supersession when the
    motivating list becomes empty AND purpose='causal_verification').

    See: docs/architecture/investigation-engine/evidence-needs-design.md
    """

    __tablename__ = "evidence_needs"

    need_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Demand-side classification (mirrors NeedPurpose enum).
    purpose = Column(String(30), nullable=False)

    # Surface-able text + LLM rationale for why this data would help.
    request_text = Column(String(500), nullable=False)
    rationale = Column(String(500), nullable=False)

    priority = Column(String(10), nullable=False, server_default="medium")
    state = Column(String(20), nullable=False, server_default="pending", index=True)

    # Model-declared obtainability of the discriminating data this need asks for
    # (mirrors NeedObtainability: unknown | obtainable | unobtainable). Scoped to
    # causal_verification needs in practice; UNKNOWN default is fail-safe (keeps
    # the case engaging). Persisting it is what makes the declared-data-wall arm of
    # the verification-status handoff durable across turns. Auto-revoked to
    # 'unknown' on FULFILLED/SUPERSEDED by the domain model before save.
    obtainability = Column(String(20), nullable=False, server_default="unknown")

    # JSON list of hypothesis IDs that motivate this need. Empty list
    # means the need is motivated by the problem statement (symptom
    # needs). Stored as a blob — the list is small, never indexed, and
    # mutated as a unit by the engine on hypothesis-retirement events.
    motivating_hypothesis_ids = Column(JsonBlob, nullable=False, server_default="[]")

    # JSON list of turn numbers on which this need was surfaced to the user as
    # an EVIDENCE suggestion (#1079). Durable so the rendered ask count spans
    # the whole case rather than the prompt's verbatim history window. Stored as
    # a blob for the same reasons as motivating_hypothesis_ids: small, never
    # indexed, mutated as a unit.
    surfaced_turns = Column(JsonBlob, nullable=False, server_default="[]")

    # Provenance (#1079): True when the engine inferred this need from an
    # EVIDENCE suggestion the model raised without declaring one. Readers of
    # the model's deliberate demand must exclude these — see
    # MilestoneEngine._awaiting_recent_evidence.
    engine_inferred = Column(Boolean, nullable=False, server_default="0")

    # Required iff state='superseded'; NULL otherwise. Mirrors the
    # Pydantic model_validator on EvidenceNeed.
    superseded_reason = Column(String(500), nullable=True)

    created_at_turn = Column(Integer, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    case = relationship("CaseModel", back_populates="evidence_needs")
    fulfillments = relationship(
        "EvidenceNeedFulfillmentModel",
        back_populates="need",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "purpose IN ('symptom_verification', 'causal_verification')",
            name="evidence_needs_purpose_check",
        ),
        CheckConstraint(
            "priority IN ('high', 'medium', 'low')",
            name="evidence_needs_priority_check",
        ),
        CheckConstraint(
            "state IN ('pending', 'partially_met', 'fulfilled', 'superseded')",
            name="evidence_needs_state_check",
        ),
        CheckConstraint(
            "obtainability IN ('unknown', 'obtainable', 'unobtainable')",
            name="evidence_needs_obtainability_check",
        ),
        # superseded_reason required iff state='superseded'. Two-way:
        # SUPERSEDED requires a reason, non-SUPERSEDED forbids it.
        CheckConstraint(
            "(state = 'superseded' AND superseded_reason IS NOT NULL)"
            " OR (state != 'superseded' AND superseded_reason IS NULL)",
            name="evidence_needs_superseded_reason_invariant",
        ),
        CheckConstraint(
            "LENGTH(TRIM(request_text)) > 0",
            name="evidence_needs_request_text_not_empty",
        ),
        CheckConstraint(
            "LENGTH(TRIM(rationale)) > 0",
            name="evidence_needs_rationale_not_empty",
        ),
        CheckConstraint(
            "created_at_turn >= 0",
            name="evidence_needs_created_at_turn_nonnegative",
        ),
        Index("ix_evidence_needs_case_state", "case_id", "state"),
        Index("ix_evidence_needs_case_purpose", "case_id", "purpose"),
    )


class EvidenceNeedFulfillmentModel(Base):
    """Junction: evidence_need ↔ evidence row.

    Records which evidence rows fulfill which needs. Many-to-many:
    a single need accumulates multiple fulfillments across DIAGNOSIS
    (presence evidence) and MITIGATION/TREATMENT (absence evidence);
    a single evidence row can fulfill multiple needs when the same
    data answers multiple hypotheses (cross-hypothesis sharing per
    evidence-needs-design.md §5.2).
    """

    __tablename__ = "evidence_need_fulfillment"

    need_id = Column(
        String(36),
        ForeignKey("evidence_needs.need_id", ondelete="CASCADE"),
        primary_key=True,
    )
    evidence_id = Column(
        String(36),
        ForeignKey("evidence.evidence_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    linked_at_turn = Column(Integer, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    need = relationship("EvidenceNeedModel", back_populates="fulfillments")

    __table_args__ = (
        CheckConstraint(
            "linked_at_turn >= 0",
            name="evidence_need_fulfillment_linked_at_turn_nonnegative",
        ),
        Index("ix_evidence_need_fulfillment_evidence", "evidence_id"),
    )


class CaseEntityModel(Base):
    """Cross-evidence entity index. One row per
    (case, entity_type, entity_value, evidence) tuple. Enables single-indexed
    lookups like 'which evidence mentions IP 10.0.0.5 in this case?'."""

    __tablename__ = "case_entities"

    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    entity_type = Column(String(20), primary_key=True)
    entity_value = Column(String(255), primary_key=True)
    evidence_id = Column(
        String(36),
        ForeignKey("evidence.evidence_id", ondelete="CASCADE"),
        primary_key=True,
    )
    mention_count = Column(Integer, nullable=False, server_default="1")
    in_error_context = Column(Boolean, nullable=False, server_default="0")
    first_seen_ts = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_case_entities_lookup", "case_id", "entity_type", "entity_value"),
        Index("idx_case_entities_by_evidence", "evidence_id"),
    )


class HypothesisModel(Base):
    """Hypothesis for root cause analysis. Evidence linkage lives in the
    `hypothesis_evidence` junction (not a JSON blob)."""

    __tablename__ = "hypotheses"

    hypothesis_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Causal-chain header (Two-Dimensional Hypothesis Methodology §9.1): a
    # hypothesis is a root->D path over the case's causal graph. NULL root while
    # the chain is still expanding (lazy). `path` is the ordered node_id list.
    root_node_id = Column(
        String(36),
        ForeignKey("causal_nodes.node_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    path = Column(JsonBlob, nullable=False, server_default="[]")

    statement = Column(Text, nullable=False)
    state = Column(String(20), nullable=False, server_default="active", index=True)
    likelihood = Column(Numeric(3, 2), nullable=True, server_default="0.5")
    initial_likelihood = Column(Numeric(3, 2), nullable=True, server_default="0.5")
    category = Column(String(50), nullable=False, index=True)
    generation_mode = Column(String(20), nullable=False, server_default="systematic")
    rationale = Column(Text, nullable=True)
    retirement_reason = Column(Text, nullable=True)
    refutation_reason = Column(String(200), nullable=True)

    # Turn tracking
    generated_at_turn = Column(Integer, nullable=False, server_default="0")
    last_updated_turn = Column(Integer, nullable=False, server_default="0")
    last_progress_at_turn = Column(Integer, nullable=False, server_default="0")
    iterations_without_progress = Column(Integer, nullable=False, server_default="0")

    tested_at = Column(DateTime(timezone=True), nullable=True)
    concluded_at = Column(DateTime(timezone=True), nullable=True)

    created_by = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    updated_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )

    hypothesis_metadata = Column(
        "metadata", JsonBlob, nullable=False, server_default="{}"
    )

    proposed_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    case = relationship("CaseModel", back_populates="hypotheses")

    __table_args__ = (
        CheckConstraint(
            "LENGTH(TRIM(statement)) > 0", name="hypotheses_statement_not_empty"
        ),
        CheckConstraint(
            "state IN ('active', 'validated', 'refuted', 'inconclusive', 'retired')",
            name="hypotheses_state_check",
        ),
        CheckConstraint(
            "likelihood IS NULL OR (likelihood >= 0 AND likelihood <= 1)",
            name="hypotheses_likelihood_range",
        ),
    )


class HypothesisEvidenceModel(Base):
    """Junction: hypothesis ↔ evidence with relationship qualifier.
    Replaces the old `hypotheses.evidence_links` JSON blob."""

    __tablename__ = "hypothesis_evidence"

    hypothesis_id = Column(
        String(36),
        ForeignKey("hypotheses.hypothesis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    evidence_id = Column(
        String(36),
        ForeignKey("evidence.evidence_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    relationship_type = Column(
        String(30), nullable=False
    )  # supports | refutes | related
    confidence = Column(Numeric(3, 2), nullable=True)
    linked_at_turn = Column(Integer, nullable=True)
    linked_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "relationship_type IN ('supports', 'refutes', 'related')",
            name="hypothesis_evidence_relationship_check",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="hypothesis_evidence_confidence_range",
        ),
        Index("ix_hypothesis_evidence_evidence", "evidence_id"),
    )


class SolutionModel(Base):
    """Proposed and applied solution. May or may not link to a hypothesis."""

    __tablename__ = "solutions"

    solution_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    hypothesis_id = Column(
        String(36),
        ForeignKey("hypotheses.hypothesis_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Causal-graph linkage (methodology §7.4, §9.1): which node this solution
    # acts on, and which intervention quadrant it occupies.
    node_id = Column(
        String(36),
        ForeignKey("causal_nodes.node_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    quadrant = Column(String(20), nullable=True)

    title = Column(String(500), nullable=False)
    description = Column(Text, nullable=False)
    solution_type = Column(String(30), nullable=False, server_default="other")
    state = Column(String(20), nullable=False, server_default="proposed", index=True)
    risk_level = Column(String(20), nullable=True)
    estimated_effort = Column(String(50), nullable=True)
    immediate_action = Column(Text, nullable=True)
    longterm_fix = Column(Text, nullable=True)
    implementation_steps = Column(JsonBlob, nullable=True)
    commands = Column(JsonBlob, nullable=True)
    risks = Column(JsonBlob, nullable=True)

    # Sentinel-friendly actor columns. Free-form VARCHAR per the
    # case_actions.triggered_by precedent — Pydantic Solution uses
    # 'agent' as a valid value, which a FK to users could not store.
    proposed_by = Column(String(50), nullable=False, server_default="agent")
    applied_by = Column(String(50), nullable=True)

    # Verification metadata. ``verification_method`` and
    # ``effectiveness`` complete the audit trail the Pydantic model
    # has been carrying without storage.
    verification_method = Column(String(500), nullable=True)
    verification_evidence_id = Column(
        String(36),
        ForeignKey("evidence.evidence_id", ondelete="SET NULL"),
        nullable=True,
    )
    effectiveness = Column(Float, nullable=True)
    verification_result = Column(Text, nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)

    solution_metadata = Column(
        "metadata", JsonBlob, nullable=False, server_default="{}"
    )

    proposed_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    applied_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    case = relationship("CaseModel", back_populates="solutions")

    __table_args__ = (
        CheckConstraint(
            "LENGTH(TRIM(description)) > 0", name="solutions_description_not_empty"
        ),
        CheckConstraint(
            "state IN ('proposed', 'accepted', 'rejected', 'implemented', 'verified')",
            name="solutions_state_check",
        ),
        CheckConstraint(
            "risk_level IS NULL OR risk_level IN ('low', 'medium', 'high', 'critical')",
            name="solutions_risk_level_check",
        ),
        CheckConstraint(
            "effectiveness IS NULL OR (effectiveness >= 0 AND effectiveness <= 1)",
            name="solutions_effectiveness_range",
        ),
        CheckConstraint(
            "quadrant IS NULL OR quadrant IN "
            "('remediation', 'defensive_fix', 'mitigation', 'loop_break')",
            name="solutions_quadrant_check",
        ),
    )


class CausalNodeModel(Base):
    """A node in the case's causal graph (Two-Dimensional Hypothesis
    Methodology §3/§9.1): the active problem (PROBLEM), an intermediate state,
    or a candidate root cause (ROOT). Node-scoped evidence lives in the
    `causal_node_evidence` junction (not a JSON blob)."""

    __tablename__ = "causal_nodes"

    node_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    statement = Column(Text, nullable=False)
    node_type = Column(String(20), nullable=False, index=True)
    node_state = Column(
        String(20), nullable=False, server_default="candidate", index=True
    )
    validation_method = Column(String(20), nullable=False, server_default="none")
    belief = Column(Numeric(3, 2), nullable=True, server_default="0.5")
    signature_consistent = Column(Boolean, nullable=False, server_default="1")
    actionable = Column(Boolean, nullable=False, server_default="0")
    category = Column(String(50), nullable=True, index=True)
    state_epoch = Column(Integer, nullable=False, server_default="0")

    # Turn tracking (stagnation / decay; advances on investigation turns only)
    generated_at_turn = Column(Integer, nullable=False, server_default="0")
    last_updated_turn = Column(Integer, nullable=False, server_default="0")
    last_progress_at_turn = Column(Integer, nullable=False, server_default="0")
    iterations_without_progress = Column(Integer, nullable=False, server_default="0")

    refutation_reason = Column(String(200), nullable=True)
    rationale = Column(Text, nullable=True)

    node_metadata = Column("metadata", JsonBlob, nullable=False, server_default="{}")

    proposed_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    case = relationship("CaseModel", back_populates="causal_nodes")

    __table_args__ = (
        CheckConstraint(
            "LENGTH(TRIM(statement)) > 0", name="causal_nodes_statement_not_empty"
        ),
        CheckConstraint(
            "node_type IN ('problem', 'intermediate', 'root')",
            name="causal_nodes_node_type_check",
        ),
        CheckConstraint(
            "node_state IN ('candidate', 'validated', 'refuted', 'inconclusive')",
            name="causal_nodes_node_state_check",
        ),
        CheckConstraint(
            "validation_method IN ('none', 'empirical', 'deductive')",
            name="causal_nodes_validation_method_check",
        ),
        CheckConstraint(
            "belief IS NULL OR (belief >= 0 AND belief <= 1)",
            name="causal_nodes_belief_range",
        ),
        # Cross-column invariants mirroring the CausalNode Pydantic validators
        # (M4 / M1 / refutation pairing) so non-model write paths can't persist
        # a row the loader would reject. NOT actionable is dialect-safe.
        CheckConstraint(
            "node_state <> 'validated' OR validation_method <> 'none'",
            name="causal_nodes_validated_requires_method",
        ),
        CheckConstraint(
            "NOT (node_type = 'root' AND node_state = 'validated' AND NOT actionable)",
            name="causal_nodes_validated_root_actionable",
        ),
        CheckConstraint(
            "(node_state = 'refuted' AND refutation_reason IS NOT NULL) "
            "OR (node_state <> 'refuted' AND refutation_reason IS NULL)",
            name="causal_nodes_refutation_pairing",
        ),
        # At most one PROBLEM node (the active problem D) per case.
        Index(
            "uq_causal_nodes_one_problem_per_case",
            "case_id",
            unique=True,
            sqlite_where=text("node_type = 'problem'"),
            postgresql_where=text("node_type = 'problem'"),
        ),
    )


class CausalEdgeModel(Base):
    """A directed cause -> effect edge in the causal graph (methodology S1).
    Edges sharing (effect_node_id, and_group) are co-necessary (an AND-set, M7);
    a null/distinct and_group denotes an independent (OR) alternative cause."""

    __tablename__ = "causal_edges"

    edge_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    cause_node_id = Column(
        String(36),
        ForeignKey("causal_nodes.node_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    effect_node_id = Column(
        String(36),
        ForeignKey("causal_nodes.node_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    and_group = Column(String(64), nullable=True)
    reasoning = Column(Text, nullable=True)
    created_at_turn = Column(Integer, nullable=False, server_default="0")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "cause_node_id <> effect_node_id", name="causal_edges_no_self_loop"
        ),
    )


class CausalNodeEvidenceModel(Base):
    """Junction: causal node ↔ evidence with a stance (methodology §9.1).
    The node-scoped counterpart of `hypothesis_evidence`."""

    __tablename__ = "causal_node_evidence"

    node_id = Column(
        String(36),
        ForeignKey("causal_nodes.node_id", ondelete="CASCADE"),
        primary_key=True,
    )
    evidence_id = Column(
        String(36),
        ForeignKey("evidence.evidence_id", ondelete="CASCADE"),
        primary_key=True,
    )
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    stance = Column(String(20), nullable=False)  # supports | refutes | neutral
    stance_confidence = Column(Numeric(3, 2), nullable=True)
    reasoning = Column(Text, nullable=True)
    linked_at_turn = Column(Integer, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "stance IN ('supports', 'refutes', 'neutral')",
            name="causal_node_evidence_stance_check",
        ),
        CheckConstraint(
            "stance_confidence IS NULL OR "
            "(stance_confidence >= 0 AND stance_confidence <= 1)",
            name="causal_node_evidence_confidence_range",
        ),
        Index("ix_causal_node_evidence_evidence", "evidence_id"),
    )


class CaseMessageModel(Base):
    """Conversation message within a case."""

    __tablename__ = "case_messages"

    message_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    turn_number = Column(Integer, nullable=False, server_default="0")
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    # Who wrote this turn (ADR-013 D4's per-turn authorship, ADR-011 D5). Only
    # the case's DRIVER can write a turn (ADR-020 D2), and the driver is not a
    # constant: a reassignment hands the case to a teammate, a release hands it
    # back, and ``fm-reassign-cases`` moves the creator too. So authorship is
    # recorded on the row rather than read off ``cases.driver_id`` or
    # ``cases.user_id`` afterwards.
    #
    # Nullable — assistant and system turns have no human author, and rows
    # predating migration 037 have one we do not know.
    #
    # Deliberately NOT a foreign key, for the same reason as
    # operator_access_audit.operator_user_id: attribution must outlive the
    # account it describes. ON DELETE SET NULL would erase exactly the record
    # that cannot be reconstructed, and RESTRICT would make any user who ever
    # wrote a turn undeletable. A dangling id is the right outcome.
    author_id = Column(String(36), nullable=True)
    token_count = Column(Integer, nullable=True)
    message_metadata = Column("metadata", JsonBlob, nullable=False, server_default="{}")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    case = relationship("CaseModel", back_populates="messages")

    __table_args__ = (
        CheckConstraint(
            "LENGTH(TRIM(content)) > 0", name="case_messages_content_not_empty"
        ),
        CheckConstraint("turn_number >= 0", name="case_messages_turn_nonnegative"),
        CheckConstraint(
            "role IN ('user', 'assistant', 'system')", name="case_messages_role_check"
        ),
        Index("ix_case_messages_case_turn", "case_id", "turn_number"),
        Index("ix_case_messages_case_created", "case_id", "created_at"),
    )


class CaseActionModel(Base):
    """Audit trail of phase transitions and dispositions on a case."""

    __tablename__ = "case_actions"

    transition_id = Column(Integer, primary_key=True, autoincrement=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    from_state = Column(String(50), nullable=True)
    to_state = Column(String(50), nullable=False)
    reason = Column(Text, nullable=True)
    # Free-form actor identifier: user UUID or sentinel like "system",
    # "agent", "scheduler". Not a FK because the value space is heterogeneous;
    # a FK would force inventing a sentinel users row. CHECK can be added
    # later once the sentinel set stabilizes.
    triggered_by = Column(String(50), nullable=False)
    transition_metadata = Column(
        "metadata", JsonBlob, nullable=False, server_default="{}"
    )
    transitioned_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    case = relationship("CaseModel", back_populates="actions")


class CaseTagModel(Base):
    """Free-form tag on a case."""

    __tablename__ = "case_tags"

    tag_id = Column(Integer, primary_key=True, autoincrement=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tag = Column(String(50), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    case = relationship("CaseModel", back_populates="tags")

    __table_args__ = (
        UniqueConstraint("case_id", "tag", name="case_tags_unique"),
        CheckConstraint("LENGTH(TRIM(tag)) > 0", name="case_tags_tag_not_empty"),
        # Tag value cannot contain comma so the SQLite comma-separated tag
        # serialization round-trips losslessly.
        CheckConstraint("tag NOT LIKE '%,%'", name="case_tags_no_commas"),
    )


class ReportModel(Base):
    """Case-summary document (resolution_summary or closure_summary). Cascades
    with the case — these are case-history artifacts, not reusable knowledge.
    Reusable knowledge derived from cases lives in `knowledge_items`."""

    __tablename__ = "reports"

    report_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    generated_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )

    report_type = Column(String(30), nullable=False)
    version = Column(Integer, nullable=False, server_default="1")
    is_current = Column(Boolean, nullable=False, server_default="1")
    linked_to_closure = Column(Boolean, nullable=False, server_default="0")
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    format = Column(String(20), nullable=False, server_default="markdown")
    generation_status = Column(String(20), nullable=False)
    generation_time_ms = Column(Integer, nullable=False)
    report_metadata = Column("metadata", JSON, nullable=True)

    generated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("idx_reports_type_version", "case_id", "report_type"),
        CheckConstraint(
            "report_type IN ('resolution_summary', 'closure_summary')",
            name="reports_type_check",
        ),
        CheckConstraint("format IN ('markdown', 'html')", name="reports_format_check"),
        CheckConstraint(
            "generation_status IN ('generating', 'completed', 'failed')",
            name="reports_status_check",
        ),
        CheckConstraint("version >= 1 AND version <= 5", name="reports_version_check"),
        CheckConstraint(
            "generation_time_ms >= 0 AND generation_time_ms <= 120000",
            name="reports_gen_time_check",
        ),
    )


class TurnReceiptModel(Base):
    """One committed keyed turn: its request identity and its answer (#1888).

    Written by ``ICaseRepository.save(case, reports=..., receipt=...)`` in the
    turn's ONE transaction (#1882), after the case and before the commit, so a
    receipt exists exactly when its turn committed. A retry carrying the same
    ``Idempotency-Key`` is answered from ``response`` instead of running the
    turn again; a commit whose acknowledgement was lost is recognised as
    committed by reading the receipt back.

    A table rather than a field on a row the turn already writes:
    ``case_messages.metadata`` is served verbatim by ``GET /cases/{id}/messages``
    and carries no unique constraint, and ``cases.metadata`` is rewritten by
    every save. A dedicated column on the user's message row would not leak,
    but the table wins on the three things a receipt needs: a unique key, a
    lifecycle of its own, and one concern (the request's identity and its
    acknowledgement), as ``reports`` already ride the same save.

    The key is ``(enterprise_id, case_id, author_id, idempotency_key)``. The
    enterprise LEADS because RLS scopes the table on it (the ``turn_usage``
    lesson, ``.claude/rules/data-model.md``). The author is in it because a
    shared case has several principals and client keys are not UUID-grade, and
    it matches the idempotency middleware's per-principal scope. ``author_id``
    has no foreign key, as ``case_messages.author_id`` has none: the receipt
    goes with its case, not with the account.

    ``response`` is ``JSON``, not ``JsonBlob``: PostgreSQL's ``jsonb`` reorders
    object keys, and the replay must be the bytes the client was sent;
    ``json`` stores the text as given (``TEXT`` on SQLite).

    Lifecycle: deleted with the case (``ON DELETE CASCADE``) and with the
    enterprise; no retention job. A receipt is one small row per keyed turn
    and lives exactly as long as the messages it acknowledges.
    """

    __tablename__ = "turn_receipts"

    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        primary_key=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        primary_key=True,
    )
    author_id = Column(String(36), primary_key=True)
    idempotency_key = Column(String(IDEMPOTENCY_KEY_MAX_LENGTH), primary_key=True)
    # sha256 hex of the turn's semantic inputs.
    request_fingerprint = Column(String(64), nullable=False)
    turn_number = Column(Integer, nullable=False)
    response = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("turn_number >= 0", name="turn_receipts_turn_nonnegative"),
        Index("ix_turn_receipts_case", "case_id"),
    )


class CaseArchiveModel(Base):
    """One finished archive of a case (ADR-014): its files are all in storage.

    A case can have several, because each attempt writes under a new
    ``archive_id``. The row goes with the case. ``fm-archive-cases`` writes it.
    """

    __tablename__ = "case_archives"

    archive_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    manifest_hash = Column(String(64), nullable=False)  # sha256 hex
    # The wait before the case's live data is cleared counts from here.
    written_at = Column(DateTime(timezone=True), nullable=False)
    # When that data was cleared; NULL until then. From then on the database
    # refuses the case new rows and new content (``case_trimmed``).
    trimmed_at = Column(DateTime(timezone=True), nullable=True)
    # When the other stores were last cleared of the case, which nothing sets yet,
    # and when this archive was last found good.
    cleared_at = Column(DateTime(timezone=True), nullable=True)
    checked_at = Column(DateTime(timezone=True), nullable=True)


# ============================================================
# Knowledge Domain
# ============================================================


class KnowledgeItemModel(Base):
    """Knowledge base item (RAG corpus). Scope determines visibility:
    `personal` (one user), `team` (one team), `global` (platform corpus,
    readable by every tenant).

    Ownership invariant (#770): **a tenant cannot plant a global row.** The read
    exemption is ``scope = 'global'`` and asks nothing about who wrote the row, so
    a global row a tenant could write is a row that tenant publishes into every
    other tenant's knowledge base. Two rules, in two places, make that
    unrepresentable:

    * the RLS write policies (baseline) refuse ``scope = 'global'`` on their
      own-enterprise arm, leaving the platform arm — session bound to the
      Standalone enterprise AND the new row stamped with it — as the only way in.
      Pinning the row's ``enterprise_id`` as well as the session is what stops a
      global row from becoming some tenant's to update and delete;
    * ``knowledge_items_global_org_check`` refuses a global row billed to an
      organization (``organization_id IS NULL``), so the platform tier is nobody's
      cost centre.

    The converse of the CHECK does not hold and is not asserted: under ADR-017
    D3/D5 an account may be in **no** organization, so a personal or team row
    legitimately carries a NULL organization too. What every row does carry is
    ``enterprise_id`` — the platform tier's is the standalone enterprise, which is
    what the global-write policy arm compares against."""

    __tablename__ = "knowledge_items"

    item_id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    scope = Column(String(20), nullable=False, server_default="global", index=True)
    owner_id = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    title = Column(String(512), nullable=False)
    content = Column(Text, nullable=False)
    item_type = Column(String(64), nullable=False, index=True)
    category = Column(String(128), nullable=True, index=True)
    tags = Column(TagsArray, nullable=True)

    # Vector storage. embedding_vector holds the BGE-M3 1024-dim vector
    # serialized as TEXT for cross-dialect compatibility; on PG with pgvector
    # this column can be promoted to VECTOR(1024) via a follow-up migration.
    embedding_model = Column(String(128), nullable=False, server_default="bge-m3")
    embedding_vector = Column(Text, nullable=True)
    embedding_version = Column(Integer, nullable=False, server_default="1")

    source_url = Column(String(2048), nullable=True)
    author = Column(String(255), nullable=True)
    language = Column(String(8), nullable=False, server_default="en")

    # Verification: 0=experimental, 1=community, 2=admin_verified
    verification_level = Column(Integer, nullable=False, server_default="0", index=True)
    verification_reason = Column(String(512), nullable=True)
    # Contract: a REAL users.user_id or NULL — never a sentinel string
    # (e.g. "system"). It is an enforced FK (foreign_keys=ON since #378),
    # so a non-user value fails the insert. Platform/system-verified trust
    # belongs in verification_level (e.g. COMMUNITY), not here.
    verified_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    verified_at = Column(DateTime(timezone=True), nullable=True)

    view_count = Column(Integer, nullable=False, server_default="0")
    helpful_count = Column(Integer, nullable=False, server_default="0")
    not_helpful_count = Column(Integer, nullable=False, server_default="0")
    last_retrieved_at = Column(DateTime(timezone=True), nullable=True, index=True)
    is_published = Column(Boolean, nullable=False, server_default="1", index=True)
    # False from an authored ingest's INSERT until its vectors are written
    # (#2394): such a row is never listed or re-embedded, and the KB bootstrap
    # sweeps it with its vectors once stale. The default is true, so a pack
    # INSERT and every row older than the column are complete; an authored
    # INSERT names false explicitly.
    ingest_complete = Column(Boolean, nullable=False, server_default="1")
    # The generation every chunk this row serves carries in its id and its
    # ``vector_generation`` key (#2388): minted at each INSERT and each content
    # change (``mint_vector_generation``), never defaulted. KB admission serves
    # a chunk only when it carries its row's generation.
    vector_generation = Column(String(32), nullable=False)
    # The durable mark of a document delete, as ``cases.deleting_since``.
    deleting_since = Column(DateTime(timezone=True), nullable=True)

    knowledge_metadata = Column(
        "metadata", JsonBlob, nullable=False, server_default="{}"
    )

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            f"scope IN ({sql_value_list(KnowledgeScope)})",
            name="knowledge_items_scope_check",
        ),
        CheckConstraint(
            "scope <> 'global' OR organization_id IS NULL",
            name="knowledge_items_global_org_check",
        ),
        CheckConstraint(
            "item_type IN ('troubleshooting_guide', 'error_pattern', 'solution_template', "
            "'api_documentation', 'configuration_guide', 'best_practice', 'faq', 'runbook')",
            name="knowledge_items_item_type_check",
        ),
        CheckConstraint("view_count >= 0", name="knowledge_items_view_count_check"),
        CheckConstraint(
            "helpful_count >= 0", name="knowledge_items_helpful_count_check"
        ),
        CheckConstraint(
            "not_helpful_count >= 0", name="knowledge_items_not_helpful_count_check"
        ),
        CheckConstraint(
            "embedding_version >= 1", name="knowledge_items_embedding_version_check"
        ),
        CheckConstraint(
            "verification_level >= 0 AND verification_level <= 2",
            name="knowledge_items_verification_level_check",
        ),
        Index("ix_knowledge_items_tags", "tags", postgresql_using="gin"),
    )


class ConversionJobModel(Base):
    """Document-to-runbook conversion job. `case_id` is nullable: most
    conversions are case-less doc uploads; the chat-triggered case conversion
    (`ConversionService.convert_from_case`) sets case_id."""

    __tablename__ = "conversion_jobs"

    id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = Column(
        String(36),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    case_id = Column(
        String(36),
        ForeignKey("cases.case_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # ``live_case_id`` = ``case_id`` iff this is a case-source job currently
    # holding >=1 non-discarded draft; NULL otherwise. The unique index
    # ``uq_conversion_jobs_live_case_id`` below is the multi-replica dedup
    # backstop for ``convert_from_case``: the in-process ``_inflight_runbook``
    # registry and the read-then-check idempotence guard cannot serialize across
    # replicas, so at most one live case-conversion per case is enforced here at
    # the database. NULLs are distinct under a unique index on both SQLite and
    # PostgreSQL, so document jobs, failed no-draft jobs, and fully-discarded
    # jobs never collide. Deliberately NOT an FK: case deletion (which nulls
    # ``case_id`` above) may leave a stale value here — inert, since case ids
    # are never reused and a deleted case cannot be converted; it still clears
    # on draft discard.
    live_case_id = Column(String(36), nullable=True)
    # ON DELETE RESTRICT: the source file IS this job's provenance. You cannot
    # delete the upload while a conversion job (or any of its drafts) still
    # references it; the job records "this exact file processed at this exact
    # time" for audit. Delete the conversion job first, then the upload.
    source_file_id = Column(
        String(36),
        ForeignKey("uploaded_files.file_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    scope = Column(String(20), nullable=False)
    status = Column(String(20), nullable=False, server_default="processing")
    source_type = Column(String(20), nullable=False, server_default="document")
    failure_modes_detected = Column(Integer, nullable=False, server_default="0")
    analysis_result = Column(JSON, nullable=True)
    # Why a partial conversion is partial (migration 048). 047 made
    # ``status='partial'`` storable; without this the reason lived only in the
    # in-memory response and vanished on the next read. NULL means "no warnings
    # recorded" (a pre-048 row), which ``get_conversion`` collapses to ``[]``.
    warnings = Column(JSON, nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)

    drafts = relationship(
        "ConversionDraftModel",
        back_populates="conversion_job",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            # ``'partial'`` (migration 047): ``ConversionStatus.PARTIAL`` is what
            # ``convert_document`` selects for the ordinary outcome of a
            # multi-failure-mode document — some drafts produced, some failure
            # modes refused. The baseline CHECK omitted it, so that outcome
            # could not be written and the commit failed with a bare
            # ``IntegrityError``. Keep this list and ``ConversionStatus`` in
            # step; ``'cancelled'`` is admitted but has no writer.
            "status IN ('processing', 'completed', 'partial', 'failed', 'cancelled')",
            name="conversion_jobs_status_check",
        ),
        CheckConstraint(
            f"scope IN ({sql_value_list(KnowledgeScope)})",
            name="conversion_jobs_scope_check",
        ),
        CheckConstraint(
            "source_type IN ('document', 'case')",
            name="conversion_jobs_source_type_check",
        ),
        Index("uq_conversion_jobs_live_case_id", "live_case_id", unique=True),
    )


class ConversionDraftModel(Base):
    """Individual runbook draft generated from a conversion job."""

    __tablename__ = "conversion_drafts"

    id = Column(String(36), primary_key=True)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    conversion_id = Column(
        String(36),
        ForeignKey("conversion_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    knowledge_item_id = Column(
        String(36),
        ForeignKey("knowledge_items.item_id", ondelete="SET NULL"),
        nullable=True,
    )
    verified_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )

    runbook_id = Column(String(100), nullable=False)
    title = Column(String(255), nullable=False)
    #: The draft's full markdown, frontmatter included: its one home (#1950).
    #: Every replica reads the same text, and nothing about a draft lives on a
    #: pod's disk. ``''`` only on a row migration 018 discarded because its
    #: text was already gone.
    content = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, server_default="draft")
    source_type = Column(String(20), nullable=False, server_default="document")
    document_type = Column(String(50), nullable=True, server_default="runbook")
    domain = Column(String(50), nullable=True)
    service = Column(String(100), nullable=True)
    severity = Column(String(20), nullable=True)
    tags = Column(TagsArray, nullable=True)

    validation_passed = Column(Boolean, nullable=False, server_default="1")
    validation_errors = Column(JSON, nullable=True)
    validation_warnings = Column(JSON, nullable=True)
    quality_score = Column(Numeric(5, 1), nullable=True)
    quality_details = Column(JSON, nullable=True)

    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    verified_at = Column(DateTime(timezone=True), nullable=True)

    conversion_job = relationship("ConversionJobModel", back_populates="drafts")

    @validates("content")
    def _content_within_bound(self, _key, content):
        """Every ORM write of a draft's text is held to the edit bound
        (``DRAFT_CONTENT_MAX_CHARS``, #1950): a draft the user could not save
        back is a draft they cannot edit. Raises ``ValidationException`` (422).
        Two Core ``UPDATE``s write the text without it, and each checks the same
        bound itself first: ``update_draft``'s conditional write
        (``ensure_draft_content_within_bound``) and ``verify_draft``'s
        compare-and-swap (its ``DRAFT_CONTENT_MAX_CHARS`` check, #3155) — see
        ``faultmaven.modules.knowledge.draft_content``."""
        return ensure_draft_content_within_bound(content)

    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'verified', 'discarded')",
            name="conversion_drafts_status_check",
        ),
        # Built from ``RunbookSeverity`` (#1886): this CHECK was a hand copy that
        # lost ``info``, so a runbook the validator passed could not be verified.
        CheckConstraint(
            f"severity IS NULL OR severity IN ({sql_value_list(RunbookSeverity)})",
            name="conversion_drafts_severity_check",
        ),
        Index("ix_conversion_drafts_tags", "tags", postgresql_using="gin"),
        # At most one LIVE draft per (tenant, runbook_id).
        # ``enterprise_id`` leads the key for confidentiality as well as
        # correctness: a unique index is enforced BELOW row-level security, so
        # a key omitting the tenant would reject an insert because of a row the
        # caller cannot see — a cross-tenant existence oracle over titles. It is
        # the enterprise and not the organization because the organization is
        # nullable billing attribution (ADR-017 D2) and NULLs are distinct under
        # a unique index, so an org-led key would stop constraining anything the
        # moment an account had no organization.
        # ``runbook_id`` is minted deterministically from (service, title), so
        # two drafts can legitimately arrive at the same value; before this
        # index nothing rejected them and they were indistinguishable to
        # verify/approve and to ``item_id_from_runbook_id`` (#1230).
        # Partial on ``status <> 'discarded'`` because discard is a SOFT
        # delete: without it a discarded draft would block re-converting its
        # own source forever. Both dialect clauses are identical; they are
        # spelled twice because SQLAlchemy takes the predicate per dialect.
        Index(
            "uq_conversion_drafts_enterprise_runbook_id",
            "enterprise_id",
            "runbook_id",
            unique=True,
            sqlite_where=text("status <> 'discarded'"),
            postgresql_where=text("status <> 'discarded'"),
        ),
    )


class KbRequestReceiptModel(Base):
    """One keyed KB upload or conversion that published: its request identity
    and its answer (#2433). Owned by the knowledge module.

    Written in the transaction that publishes: an upload's in the ``record``
    that completes its item (#2396), a conversion's in ``_persist_job_rows``
    with the job. So a receipt exists exactly when its request published, and
    a retry under the same ``Idempotency-Key`` is answered from it instead of
    publishing again (``modules/knowledge/api/request_idempotency``): an
    upload's from ``response``, its 201 body; a conversion's from its job
    (``conversion_id``), read as it now stands. A conversion's ``response``
    holds only that id, never its drafts, whose text an edit changes (#2452).

    The key is ``(enterprise_id, author_id, route, idempotency_key)``, the
    enterprise first because RLS scopes the table on it, as on
    ``turn_receipts``. ``author_id`` has no foreign key: the receipt goes with
    its subject, not with the account. ``response`` is ``JSON``, not
    ``JsonBlob``, so an upload's replay keeps the key order the client was
    sent.

    The subject is the item (``upload``) or the job (``convert``), exactly the
    one its ``route`` names, and the receipt is deleted with it (``ON DELETE
    CASCADE``): it lives exactly as long as what it describes, and there is no
    retention job.
    """

    __tablename__ = "kb_request_receipts"

    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        primary_key=True,
    )
    author_id = Column(String(36), primary_key=True)
    route = Column(String(16), primary_key=True)
    idempotency_key = Column(String(IDEMPOTENCY_KEY_MAX_LENGTH), primary_key=True)
    # sha256 hex of the request's form fields and file content.
    request_fingerprint = Column(String(64), nullable=False)
    status_code = Column(Integer, nullable=False)
    response = Column(JSON, nullable=False)
    knowledge_item_id = Column(
        String(36),
        ForeignKey("knowledge_items.item_id", ondelete="CASCADE"),
        nullable=True,
    )
    conversion_id = Column(
        String(36),
        ForeignKey("conversion_jobs.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "route IN ('upload', 'convert')", name="kb_request_receipts_route_check"
        ),
        CheckConstraint(
            "(route = 'upload' AND knowledge_item_id IS NOT NULL "
            "AND conversion_id IS NULL) OR (route = 'convert' "
            "AND conversion_id IS NOT NULL AND knowledge_item_id IS NULL)",
            name="kb_request_receipts_subject_check",
        ),
        Index("ix_kb_request_receipts_item", "knowledge_item_id"),
        Index("ix_kb_request_receipts_conversion", "conversion_id"),
    )


# ============================================================
# Sharing Domain
# ============================================================


class ResourceShareModel(Base):
    """Polymorphic share association — makes a resource visible to a scope.

    ADR-013 §D4/D4a + ADR-011 D2/D3. Replaces the retired nullable ``team_id``
    columns on ``cases`` / ``knowledge_items`` / ``conversion_jobs`` with a
    single association table. A row means "``resource_type``:``resource_id`` is
    shared to ``scope_type``:``scope_id``". v1 shares only to teams; the CHECK
    sets already admit ``organization`` so org-level sharing (D4a) is a new
    *row*, not a schema migration.

    Retrieval (ADR-011 D3) resolves the visible-id allowlist in SQL from this
    table — the share table is the single source of truth. ChromaDB metadata
    carries only immutable facts (owner, personal/global), never share state, so
    unshare can never orphan a vector.

    Polymorphic ``resource_id``/``scope_id`` carry no DB foreign key (there is no
    single target table). Referential integrity is application-enforced: every
    share mutation goes through ``ShareRepository``; team-delete and
    resource-delete cascade their share rows in the same transaction. This is
    deliberately fail-safe — a dangling ``resource_id`` matches nothing in the
    allowlist join (invisible, never leaked) and a dangling ``scope_id`` cannot
    enter any allowlist because ``team_members`` rows cascade away with the team.
    ``enterprise_id`` keeps a real FK: it is the RLS tenant key and the
    cross-enterprise-share guard's backstop. A team may span organizations
    (ADR-017 D4), so the share's tenant term is the enterprise; the
    ``organization_id`` beside it is billing attribution only.
    """

    __tablename__ = "resource_shares"

    share_id = Column(String(36), primary_key=True)
    resource_type = Column(String(20), nullable=False)
    resource_id = Column(String(36), nullable=False)
    scope_type = Column(String(20), nullable=False)
    scope_id = Column(String(36), nullable=False)
    enterprise_id = Column(
        String(36),
        ForeignKey("enterprises.enterprise_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    organization_id = Column(
        String(36),
        ForeignKey("organizations.organization_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "resource_type IN ('case', 'knowledge_item', 'conversion_job')",
            name="resource_shares_resource_type_check",
        ),
        CheckConstraint(
            "scope_type IN ('team', 'organization')",
            name="resource_shares_scope_type_check",
        ),
        # One share per (resource, scope). Also indexes the resource->scopes
        # direction (unshare, cascade-on-resource-delete).
        UniqueConstraint(
            "resource_type",
            "resource_id",
            "scope_type",
            "scope_id",
            name="uq_resource_shares_target",
        ),
        # Allowlist direction: scope(s) -> resource_ids (covering on PG).
        Index(
            "ix_resource_shares_scope",
            "scope_type",
            "scope_id",
            "resource_type",
            "resource_id",
        ),
    )


class DeletionRecordModel(Base):
    """That a delete was requested, or completed (ADR-022): no content. ``ids``
    holds the whole record (``deletion_records.base.DeletionRecord``).

    Append-only: a trigger refuses an UPDATE. No foreign key, so a record
    outlives the subject and the enterprise it names."""

    __tablename__ = "deletion_records"

    record_id = Column(String(36), primary_key=True)
    subject_kind = Column(String(20), nullable=False)
    subject_id = Column(String(36), nullable=False)
    enterprise_id = Column(String(36), nullable=False)
    # One per run of a delete: a retried delete writes its own records.
    attempt_id = Column(String(36), nullable=False)
    state = Column(String(20), nullable=False)  # requested | completed
    ids = Column(JsonBlob, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "subject_kind",
            "subject_id",
            "attempt_id",
            "state",
            name="deletion_records_once_per_state",
        ),
        Index("ix_deletion_records_enterprise", "enterprise_id"),
    )


# ============================================================
# Config Domain
# ============================================================


class ConfigOverrideModel(Base):
    """Dashboard-applied runtime configuration overrides. Hot-reloaded into
    runtime settings; takes precedence over .env values. Cloud mode only.

    Scope is broader than LLM (llm-configuration-design.md Phase 2): ``category``
    groups settings ('llm', 'feature', 'operational', 'observability', ...) and
    ``source`` records provenance ('env-seed' seeded from .env vs 'admin' set
    explicitly via the dashboard) so the admin UI can show which is active."""

    __tablename__ = "config_overrides"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)
    category = Column(String(50), nullable=False, server_default="llm")
    source = Column(String(20), nullable=False, server_default="admin")
    updated_by = Column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
