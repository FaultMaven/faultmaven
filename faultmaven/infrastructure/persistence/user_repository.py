"""User Repository for user account persistence.

This module provides the repository pattern for User domain model persistence.
It abstracts database operations and provides clean interfaces for the service layer.

Adapters:
- InMemoryUserRepository: Development/testing (RAM storage)
- PostgreSQLUserRepository: Production (SQLAlchemy ORM)
"""

import json
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Collection, Dict, List, Optional, Sequence

from pydantic import (
    BaseModel,
    EmailStr,
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
)

# At module level, not inside a method like this file's other imports:
# importing it registers SQLITE_CASEFOLD on every SQLite connection, and the
# account search names that function.
from faultmaven.infrastructure.persistence.db_compat import SQLITE_CASEFOLD

if TYPE_CHECKING:
    from faultmaven.modules.auth.contracts import AccountMetadata


class User(BaseModel):
    """
    Enterprise user model for repository pattern.

    Matches user-storage-design.md schema.
    All fields align with production PostgreSQL schema.
    """

    # ============================================================
    # Identity
    # ============================================================
    user_id: str = Field(..., description="Unique user identifier")
    username: str = Field(
        ..., min_length=1, max_length=100, description="Unique username"
    )
    email: EmailStr = Field(..., description="User email address")
    enterprise_id: Optional[str] = Field(
        None,
        description=(
            "Enterprise (top-tier tenant) this user belongs to. Required to scope "
            "cross-tenant lookups — e.g. resolving an existing user by email within "
            "the caller's enterprise when adding them to an organization."
        ),
    )
    organization_id: Optional[str] = Field(
        None,
        description=(
            "Organization this login is scoped to. RUNTIME-ATTACHED ONLY, never "
            "persisted: the `users` table has no organization column (membership "
            "lives in `organization_members`) and `_domain_to_dict` deliberately "
            "omits it, so a user read back from the database always carries None. "
            "It exists so mint-time tenancy can ride the token chain — the SSO "
            "exchange attaches the organization resolved at callback time and "
            "`/auth/refresh` re-attaches the validated refresh claim, which is "
            "what `resolve_billing_organization` reads when building the token's "
            "`organization_id` claim."
        ),
    )

    # ============================================================
    # Authentication
    # ============================================================
    hashed_password: Optional[str] = Field(
        None, description="Bcrypt password hash (NULL for SSO-only users)"
    )
    is_active: bool = Field(True, description="Account active status")

    # ============================================================
    # Profile
    # ============================================================
    display_name: str = Field(
        ..., min_length=1, max_length=200, description="Display name"
    )
    avatar_url: Optional[str] = Field(
        None, max_length=500, description="Profile picture URL"
    )
    timezone: str = Field("UTC", max_length=50, description="User timezone")
    locale: str = Field("en-US", max_length=10, description="User locale (i18n)")
    account_kind: str = Field(
        "individual",
        max_length=20,
        description=(
            "Account kind (ADR-017 D6): 'individual' (a human) or 'service' "
            "(an agent acting for an integration). A team is a group of "
            "accounts, never an account."
        ),
    )
    service_channel: Optional[str] = Field(
        None,
        max_length=20,
        description=(
            "Which integration a 'service' account serves ('slack'), or None "
            "for a human. Separate from the kind so a second integration is a "
            "new value here rather than a third account kind."
        ),
    )

    use_runbooks: Optional[bool] = Field(
        None,
        description=(
            "Whether this account's new cases use runbooks in the "
            "investigation. None is the deployment's default."
        ),
    )
    use_builtin_runbooks: Optional[bool] = Field(
        None, description="The same, for the built-in runbooks among them"
    )

    # ============================================================
    # Email Verification
    # ============================================================
    is_email_verified: bool = Field(False, description="Email verification status")
    email_verified_at: Optional[datetime] = Field(
        None, description="When email was verified"
    )

    # ============================================================
    # SSO Integration
    # ============================================================
    sso_provider: Optional[str] = Field(
        None, max_length=50, description="SSO provider (google, okta, azure)"
    )
    sso_provider_id: Optional[str] = Field(
        None, max_length=255, description="External user ID from SSO provider"
    )

    # ============================================================
    # Timestamps
    # ============================================================
    created_at: datetime = Field(..., description="Account creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    last_login_at: Optional[datetime] = Field(None, description="Last successful login")
    last_password_change_at: Optional[datetime] = Field(
        None, description="Last password change"
    )

    # ============================================================
    # Soft Delete
    # ============================================================
    deleted_at: Optional[datetime] = Field(
        None, description="Soft delete timestamp (NULL = active)"
    )

    # ============================================================
    # Authorization (Simplified for InMemory/Redis)
    # ============================================================
    roles: List[str] = Field(
        default_factory=list, description="User roles (development only)"
    )

    #: The columns as the database held them at the read, which a save compares
    #: against; None on an account built by hand. Roles are kept as the column's
    #: own text too, since several texts read as one role list.
    _read_columns: Optional[dict] = PrivateAttr(None)
    _read_dev_roles: Optional[str] = PrivateAttr(None)

    def __eq__(self, other: object) -> bool:
        """The same account field by field, however either was obtained."""
        if type(self) is not type(other):
            return NotImplemented
        return self.__dict__ == other.__dict__


# ============================================================
# The operator account list's columns
# ============================================================

#: Exactly the fields of ``AccountMetadata`` — the only columns the
#: cross-enterprise account read selects. Never ``hashed_password``,
#: ``sso_provider``/``sso_provider_id``, ``dev_roles``, ``avatar_url``,
#: ``timezone``, ``locale`` or ``deleted_at``.
ACCOUNT_METADATA_COLUMNS = (
    "user_id",
    "enterprise_id",
    "email",
    "display_name",
    "account_kind",
    "service_channel",
    "is_active",
    "is_email_verified",
    "last_login_at",
    "created_at",
    "updated_at",
)

#: The largest OFFSET a PostgreSQL ``bigint`` holds. The API bounds the offset
#: below by 0 and not at all above, so a larger one is answered here — an empty
#: page — rather than sent to the database as a value it cannot bind.
_MAX_SQL_OFFSET = 2**63 - 1

#: The LIKE escape character for a literal substring search.
_LIKE_ESCAPE = "/"


def _like_substring(search: str) -> str:
    """``search`` as a LIKE pattern matching it as a literal substring: ``%``,
    ``_`` and the escape character itself lose their meaning."""
    escaped = (
        search.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )
    return f"%{escaped}%"


#: A ``dev_roles`` value that holds roles: a JSON array of JSON strings, the
#: shape ``_domain_to_dict`` writes, in the form PostgreSQL's ``jsonb`` input
#: accepts — so a value that matches can always be cast, and one that does not
#: is never handed to a JSON parser in SQL. Anything else (NULL, empty,
#: malformed, a scalar, an object, an array holding a non-string) holds no
#: roles. Read the same way by ``_stored_roles`` and by the role filter, on
#: both dialects (PostgreSQL ``~``, SQLite ``REGEXP``), so the three cannot
#: disagree about a row. Also valid Python ``re`` syntax.
_JSON_WS = "[ \t\n\r]*"
_JSON_STRING = (
    '"(?:'
    # Any character but the quote, the backslash and a control character...
    r'[^"\\'
    + "\x01-\x1f]"
    # ...or an escape: a simple one,
    + r'|\\(?:["\\/bfnrt]'
    # a \u escape other than \u0000 or a lone surrogate (jsonb refuses both),
    + r"|u(?!0000)(?![Dd][89A-Fa-f])[0-9A-Fa-f]{4}"
    # or a surrogate pair.
    + r"|u[Dd][89ABab][0-9A-Fa-f]{2}\\u[Dd][C-Fc-f][0-9A-Fa-f]{2})"
    + ')*"'
)
_ROLES_ARRAY = (
    rf"^{_JSON_WS}\[{_JSON_WS}"
    rf"(?:{_JSON_STRING}{_JSON_WS}(?:,{_JSON_WS}{_JSON_STRING}{_JSON_WS})*)?"
    rf"\]{_JSON_WS}$"
)
_ROLES_ARRAY_RE = re.compile(_ROLES_ARRAY)


def _stored_roles(raw: Optional[str]) -> List[str]:
    """The roles a ``dev_roles`` value holds; see :data:`_ROLES_ARRAY`."""
    if not raw or not _ROLES_ARRAY_RE.search(raw):
        return []
    return json.loads(raw)


#: An account's email as the model stores it: validating one normalizes it.
STORED_EMAIL: TypeAdapter[str] = TypeAdapter(User.model_fields["email"].annotation)


def email_refusal(email: Optional[str]) -> Optional[str]:
    """Why no account can be stored with ``email``, or ``None``: the one rule."""
    from faultmaven.infrastructure.persistence.models import UserModel

    if not email:
        return "It is empty."
    if len(email) > (longest := UserModel.__table__.c.email.type.length):
        return f"It is longer than {longest} characters."
    try:
        STORED_EMAIL.validate_python(email)
    except ValidationError as error:
        detail = error.errors()[0]
        return detail.get("ctx", {}).get("reason") or detail["msg"]
    return None


def _cannot_match(**text_filters: Optional[str]) -> bool:
    """A string filter no stored value can satisfy, which the listings answer
    with an empty page and no query:

    * a NUL in any of them: no column stores one, and PostgreSQL's driver
      refuses to bind one;
    * a search longer than twice the widest searchable column. Lowering can
      lengthen a value ("İ" lowers to two characters) but never by more than
      that, so a longer search contains more than any lowered value holds —
      and SQLite refuses a LIKE pattern past its length limit.
    """
    from faultmaven.infrastructure.persistence.models import UserModel

    present = [value for value in text_filters.values() if value is not None]
    if any("\x00" in value for value in present):
        return True
    search = text_filters.get("search")
    widest = max(
        UserModel.__table__.c.email.type.length,
        UserModel.__table__.c.display_name.type.length,
    )
    return search is not None and len(search) > 2 * widest


def _account_metadata(source) -> "AccountMetadata":
    """``AccountMetadata`` from anything carrying its eleven attributes."""
    from faultmaven.modules.auth.contracts import AccountMetadata

    return AccountMetadata(
        **{name: getattr(source, name) for name in ACCOUNT_METADATA_COLUMNS}
    )


#: Columns that state one fact between them, so a write of one writes them all:
#: an activation beside a deactivation must not leave an active account marked
#: deleted, nor a verification stand beside an address it was not made for.
_ONE_FACT = (
    frozenset({"is_active", "deleted_at"}),
    frozenset({"email", "is_email_verified", "email_verified_at"}),
)


# ============================================================
# Repository Interface
# ============================================================


class UserRepository(ABC):
    """Abstract repository interface for User persistence."""

    @abstractmethod
    async def save(self, user: User) -> User:
        """Insert an account built by hand, or write what changed on one read."""
        pass

    @abstractmethod
    async def get(self, user_id: str) -> Optional[User]:
        """Retrieve user by ID."""
        pass

    @abstractmethod
    async def get_by_username(self, username: str) -> Optional[User]:
        """Retrieve user by username."""
        pass

    @abstractmethod
    async def get_by_email(self, email: str) -> Optional[User]:
        """Retrieve user by email."""
        pass

    @abstractmethod
    async def get_by_sso(self, provider: str, provider_id: str) -> Optional[User]:
        """Retrieve user by external SSO subject (provider + provider_id)."""
        pass

    @abstractmethod
    async def list(self, limit: int = 50, offset: int = 0) -> tuple[List[User], int]:
        """List users with pagination."""
        pass

    @abstractmethod
    async def list_users(
        self,
        limit: int = 50,
        offset: int = 0,
        is_active: Optional[bool] = None,
        enterprise_id: Optional[str] = None,
        role: Optional[str] = None,
        search: Optional[str] = None,
    ) -> tuple[List[User], int]:
        """One page of accounts and the number of accounts matching the filters.

        Every filter is applied to the whole store BEFORE the page is cut, and
        ``total`` counts every match rather than the page, so paging through
        the matches visits each exactly once whatever their number. ``None``
        filters nothing.

        ``role`` matches one of the account's ``effective_roles`` exactly: those
        it holds, or ``member`` when it holds none — the roles the account list
        reports for it. ``search`` is a case-insensitive substring of the email
        or the display name, with ``%`` and ``_`` taken literally. A string
        filter no stored value can satisfy (a NUL in any, a search longer than
        any searchable value) answers an empty page with a total of 0, and an
        offset past any row count an empty page with the true total.

        ``enterprise_id`` is the tenant predicate the operator surface confines
        by (``api/operator_user_scope``, #1318). It is a query predicate rather
        than a post-filter on purpose: the operator listings otherwise load every
        user row in the deployment and project the caller's tenant out of them,
        which makes ``total`` a deployment-wide count and couples one tenant's
        listing to every other tenant's rows — a single row that fails hydration
        (an email the model rejects, say) takes the listing down for everyone.

        It is the ENTERPRISE ID and not a materialised set of account ids, which
        is what it used to be: the scope read every member id of the enterprise
        and handed them over as an ``IN (...)`` list, so an enterprise with ten
        thousand accounts cost a full id scan plus a ten-thousand-element
        parameter list on every page of every listing. The column is indexed and
        the predicate is one comparison.

        ``None`` means no restriction, which is only ever the single-tenant
        answer — the deployment IS the tenant. Under ``multi`` the scope always
        resolves an enterprise, so "no restriction" and "an enterprise with no
        accounts" cannot be confused: the latter is a real id that matches
        nothing.

        Newest account first, ``user_id`` breaking ties, so a page boundary
        among accounts created in one statement falls in one place — the order
        :meth:`list_account_metadata` uses too.
        """
        pass

    @abstractmethod
    async def count_users(self, enterprise_id: Optional[str] = None) -> int:
        """How many accounts are anchored to ``enterprise_id`` — or exist at
        all, for ``None``. A count and nothing else: no page is read."""
        pass

    @abstractmethod
    async def list_account_metadata(
        self,
        *,
        is_active: Optional[bool],
        search: Optional[str],
        enterprise_id: Optional[str],
        limit: int,
        offset: int,
    ) -> tuple[List["AccountMetadata"], int]:
        """The operator's account list across EVERY enterprise.

        Selects exactly the eleven columns of :class:`AccountMetadata` — never
        the password hash, the SSO provider or subject, the role list or a
        preference. ``users`` is outside row-level security, so this spans every
        enterprise as an ordinary query; that is why it has exactly one caller,
        ``GET /admin/users`` under ``TENANT_PROVIDER=multi``, behind the
        operator role and after the access is recorded.

        ``search`` is a case-insensitive substring of the email or the display
        name with ``%`` and ``_`` taken literally. Newest account first,
        ``user_id`` breaking ties. ``total`` counts every match and is read
        with the page; a search no stored value can contain (a NUL, or longer
        than any searchable value) answers an empty page with a total of 0, and
        an offset past any row count an empty page with the true total.
        """
        pass

    @abstractmethod
    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[User]:
        """The accounts among ``user_ids`` anchored to ``enterprise_id``, in one
        read. An id anchored elsewhere, or naming nobody, is absent from the
        result. The operator's account list reads its manageable rows' roles
        through this, confined to the operator's own enterprise."""
        pass

    @abstractmethod
    async def list_enterprise_member_ids(self, enterprise_id: str) -> frozenset:
        """Every account id anchored to ``enterprise_id`` (ADR-017 D3).

        The isolation roster. ``users.enterprise_id`` *is* enterprise
        membership — there is no join table for it — so this is one indexed
        read, and it is the predicate the operator user-administration surface
        confines itself with (``api/operator_user_scope``).

        ``users`` is deliberately outside RLS (every tenant's accounts live in
        one table and the login path must reach a row before any tenant is
        bound), so this predicate is the whole of the confinement: it has no
        database backstop underneath it and must never be dropped "because RLS
        covers it".

        Returns an empty set — never ``None`` — for an enterprise with no
        accounts, so a caller cannot read "no members" as "no restriction".
        """
        pass

    @abstractmethod
    async def update(self, user: User) -> User:
        """``save`` for an existing account, whose changed email or name is free."""
        pass

    @abstractmethod
    async def touch_last_login(self, user_id: str, at: datetime) -> bool:
        """Stamp ``last_login_at`` on one user row; True if the row existed.

        The write-path for a login that changes nothing else (#1127 review): a
        targeted single-column write that reads no account first.

        Deliberately leaves ``updated_at`` alone: a login does not modify the
        account, and stamping it here would turn the admin-visible "last
        modified" into a shadow of ``last_login_at``.
        """
        pass

    @abstractmethod
    async def create(self, user: User) -> User:
        """Create a new user."""
        pass

    @abstractmethod
    async def delete(self, user_id: str) -> bool:
        """Delete user by ID."""
        pass


# ============================================================
# In-Memory Implementation (for Testing/Development)
# ============================================================


class InMemoryUserRepository(UserRepository):
    """In-memory user repository for testing and development."""

    def __init__(self):
        """Initialize empty in-memory store."""
        self._users: Dict[str, User] = {}
        self._username_index: Dict[str, str] = {}
        self._email_index: Dict[str, str] = {}

    async def save(self, user: User) -> User:
        """Save user to memory."""
        user.updated_at = datetime.now(timezone.utc)
        self._users[user.user_id] = user.model_copy(deep=True)
        self._username_index[user.username.lower()] = user.user_id
        self._email_index[user.email.lower()] = user.user_id
        return user

    async def get(self, user_id: str) -> Optional[User]:
        """Get user from memory."""
        return self._users.get(user_id)

    async def get_by_username(self, username: str) -> Optional[User]:
        """Get user by username."""
        user_id = self._username_index.get(username.lower())
        if user_id:
            return self._users.get(user_id)
        return None

    async def get_by_email(self, email: str) -> Optional[User]:
        """Get user by email."""
        user_id = self._email_index.get(email.lower())
        if user_id:
            return self._users.get(user_id)
        return None

    async def get_by_sso(self, provider: str, provider_id: str) -> Optional[User]:
        """Get user by external SSO subject."""
        # Never match on empty subject: a password user has NULL sso fields, and
        # (None, None) must not resolve to it.
        if not provider or not provider_id:
            return None
        for user in self._users.values():
            if user.sso_provider == provider and user.sso_provider_id == provider_id:
                return user
        return None

    async def touch_last_login(self, user_id: str, at: datetime) -> bool:
        """Stamp last_login_at on the stored row; nothing else moves."""
        user = self._users.get(user_id)
        if user is None:
            return False
        user.last_login_at = at
        return True

    async def list(self, limit: int = 50, offset: int = 0) -> tuple[List[User], int]:
        """List users with pagination."""
        all_users = list(self._users.values())
        all_users.sort(key=lambda u: u.created_at, reverse=True)
        total_count = len(all_users)
        paginated = all_users[offset : offset + limit]
        return paginated, total_count

    async def list_account_metadata(
        self,
        *,
        is_active: Optional[bool],
        search: Optional[str],
        enterprise_id: Optional[str],
        limit: int,
        offset: int,
    ) -> tuple[List["AccountMetadata"], int]:
        """Every enterprise's accounts, as metadata (in-memory)."""
        rows = self._matching(
            is_active=is_active, enterprise_id=enterprise_id, search=search
        )
        return [_account_metadata(u) for u in rows[offset : offset + limit]], len(rows)

    def _matching(
        self,
        *,
        is_active: Optional[bool],
        enterprise_id: Optional[str],
        search: Optional[str],
        role: Optional[str] = None,
    ) -> List[User]:
        """Every stored account matching the filters, in listing order."""
        rows = list(self._users.values())
        if enterprise_id is not None:
            rows = [u for u in rows if u.enterprise_id == enterprise_id]
        if is_active is not None:
            rows = [u for u in rows if u.is_active == is_active]
        if search is not None:
            needle = search.lower()
            rows = [
                u
                for u in rows
                if needle in u.email.lower() or needle in u.display_name.lower()
            ]
        if role is not None:
            from faultmaven.modules.auth.contracts import effective_roles

            rows = [u for u in rows if role in effective_roles(u.roles)]
        # Two stable sorts: user_id ascending, then created_at descending, so
        # the newest account comes first and ties fall in user_id order.
        rows.sort(key=lambda u: u.user_id)
        rows.sort(key=lambda u: u.created_at, reverse=True)
        return rows

    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[User]:
        """The accounts among ``user_ids`` anchored to ``enterprise_id``."""
        wanted = set(user_ids)
        return [
            user
            for user in self._users.values()
            if user.enterprise_id == enterprise_id and user.user_id in wanted
        ]

    async def list_enterprise_member_ids(self, enterprise_id: str) -> frozenset:
        """Every account id anchored to ``enterprise_id`` (in-memory)."""
        if not enterprise_id:
            return frozenset()
        return frozenset(
            user.user_id
            for user in self._users.values()
            if user.enterprise_id == enterprise_id
        )

    async def list_users(
        self,
        limit: int = 50,
        offset: int = 0,
        is_active: Optional[bool] = None,
        enterprise_id: Optional[str] = None,
        role: Optional[str] = None,
        search: Optional[str] = None,
    ) -> tuple[List[User], int]:
        """One page of the matching accounts, and how many match (in-memory)."""
        rows = self._matching(
            is_active=is_active, enterprise_id=enterprise_id, search=search, role=role
        )
        return rows[offset : offset + limit], len(rows)

    async def count_users(self, enterprise_id: Optional[str] = None) -> int:
        """How many accounts there are — in ``enterprise_id``, or in all."""
        return sum(
            1
            for user in self._users.values()
            if enterprise_id is None or user.enterprise_id == enterprise_id
        )

    async def create(self, user: User) -> User:
        """Create a new user."""
        from faultmaven.exceptions import ConflictError

        if user.email.lower() in self._email_index:
            raise ConflictError("Email already registered")
        if user.username.lower() in self._username_index:
            raise ConflictError("Username already taken")
        return await self.save(user)

    async def update(self, user: User) -> User:
        """Update existing user."""
        existing = self._users.get(user.user_id)
        if not existing:
            from faultmaven.exceptions import NotFoundError

            raise NotFoundError("User", user.user_id)

        original_email = existing.email
        original_username = existing.username

        if original_email.lower() != user.email.lower():
            existing_with_email = self._email_index.get(user.email.lower())
            if existing_with_email and existing_with_email != user.user_id:
                from faultmaven.exceptions import ConflictError

                raise ConflictError("Email already in use")
            self._email_index.pop(original_email.lower(), None)

        if original_username.lower() != user.username.lower():
            existing_with_username = self._username_index.get(user.username.lower())
            if existing_with_username and existing_with_username != user.user_id:
                from faultmaven.exceptions import ConflictError

                raise ConflictError("Username already taken")
            self._username_index.pop(original_username.lower(), None)

        return await self.save(user)

    async def delete(self, user_id: str) -> bool:
        """Delete user from memory."""
        user = self._users.get(user_id)
        if not user:
            return False
        self._username_index.pop(user.username.lower(), None)
        self._email_index.pop(user.email.lower(), None)
        del self._users[user_id]
        return True


# ============================================================
# SQLAlchemy ORM Implementation (Production)
# ============================================================


class PostgreSQLUserRepository(UserRepository):
    """SQLAlchemy ORM user repository for production use.

    Works with both SQLite and PostgreSQL via SQLAlchemy abstraction.
    """

    def __init__(self, db_session):
        """Initialize repository with database session."""
        self.db = db_session

    def _model_to_domain(self, model) -> User:
        """Convert UserModel ORM instance to User domain object.

        Roles come from the `dev_roles` TEXT column (JSON array), which is the
        canonical source of the JWT `roles` claim in BOTH auth modes and stays
        so across the multi-tenant flip (#706). `organization_members.role_id`
        records affiliation — written by the SSO login path, read to verify
        membership — and is deliberately NOT the claim source, so this field is
        the one to read for effective roles in either mode.

        The org-scoped `Permission` mapping is the management axis only and is
        wired to no endpoint check, by decision (#1040,
        `docs/architecture/security/org-permission-enforcement.md`): where it is
        enforced, organization management resolves it per request from
        `organization_members` rather than from anything minted here — so this
        field stays the source of the `roles` claim without becoming the org
        authorization source.

        A ``dev_roles`` value that is not a JSON array of strings reads as no
        roles (:data:`_ROLES_ARRAY`), as the role filter reads it.
        """
        roles = _stored_roles(getattr(model, "dev_roles", None))

        user = User(
            user_id=model.user_id,
            username=model.username,
            email=model.email,
            enterprise_id=getattr(model, "enterprise_id", None),
            display_name=model.display_name,
            avatar_url=model.avatar_url,
            timezone=model.timezone,
            locale=model.locale,
            hashed_password=model.hashed_password,
            is_active=model.is_active,
            is_email_verified=model.is_email_verified,
            email_verified_at=model.email_verified_at,
            sso_provider=model.sso_provider,
            sso_provider_id=model.sso_provider_id,
            created_at=model.created_at,
            updated_at=model.updated_at,
            last_login_at=model.last_login_at,
            last_password_change_at=model.last_password_change_at,
            deleted_at=model.deleted_at,
            roles=roles,
            account_kind=getattr(model, "account_kind", "individual"),
            service_channel=getattr(model, "service_channel", None),
            use_runbooks=model.use_runbooks,
            use_builtin_runbooks=model.use_builtin_runbooks,
        )
        user._read_columns = self._columns(user)
        user._read_dev_roles = getattr(model, "dev_roles", None)
        return user

    def _domain_to_dict(self, user: User) -> dict:
        """Convert User domain object to dict for ORM model assignment.

        enterprise_id is taken from the user object and is **required**. It
        used to fall back to the Standalone sentinel, and that substitution was
        silent and wrong in the direction that matters: under ``multi`` the
        sentinel is not a tenant, so the row lands somewhere no session can
        reach, and the caller — who is the only one able to resolve the right
        one — never learns it failed to. A ``None`` isolation key is a caller
        bug; it surfaces here, where it becomes knowable, rather than as a row
        nobody can read.

        ``User.organization_id`` is deliberately absent from the returned dict:
        it is a runtime-only mint-time field (#869) and the ``users`` table has
        no such column — organization affiliation is a row in
        ``organization_members``, written by the SSO login path.
        """
        if not user.enterprise_id:
            raise ValueError(
                f"user {user.user_id!r} has no enterprise_id; every account is "
                "anchored to exactly one enterprise (ADR-017 D3) and the caller "
                "is the only one that can resolve which"
            )
        return self._columns(user)

    @staticmethod
    def _columns(user: User) -> dict:
        """``user`` as column values, whatever they are."""
        return {
            "user_id": user.user_id,
            "enterprise_id": user.enterprise_id,
            "username": user.username,
            "email": user.email,
            "display_name": user.display_name,
            "avatar_url": user.avatar_url,
            "timezone": user.timezone,
            "locale": user.locale,
            "use_runbooks": user.use_runbooks,
            "use_builtin_runbooks": user.use_builtin_runbooks,
            "hashed_password": user.hashed_password,
            "is_active": user.is_active,
            "is_email_verified": user.is_email_verified,
            "email_verified_at": user.email_verified_at,
            "sso_provider": user.sso_provider,
            "sso_provider_id": user.sso_provider_id,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
            "last_login_at": user.last_login_at,
            "last_password_change_at": user.last_password_change_at,
            "deleted_at": user.deleted_at,
            "account_kind": getattr(user, "account_kind", "individual"),
            "service_channel": getattr(user, "service_channel", None),
            # dev_roles: JSON-serialised role list, and the canonical source of
            # the JWT role claim in BOTH auth modes (#706). Deriving the claim
            # from organization_members → roles is left unwired rather than
            # half-wired: a partial derivation is what makes role
            # administration silently stop taking effect.
            "dev_roles": json.dumps(user.roles) if user.roles else None,
        }

    def _changes(self, user: User) -> dict:
        """The columns a save of ``user`` writes: all for one built by hand, else
        those that differ from the read, and what goes with them (_ONE_FACT)."""
        columns = self._domain_to_dict(user)
        read = user._read_columns
        if read is None:
            return columns
        changed = {name for name, value in columns.items() if value != read[name]}
        for fact in _ONE_FACT:
            if changed & fact:
                changed |= fact
        changed -= {"user_id", "created_at"}
        return {name: value for name, value in columns.items() if name in changed}

    async def _key_conflict(self, user: User, written: Collection[str]):
        """The ``ConflictError`` for the first unique key in the ``written``
        columns that another account holds, or ``None``."""
        from sqlalchemy import select

        from faultmaven.exceptions import ConflictError
        from faultmaven.infrastructure.persistence.models import UserModel

        email = "registered" if user._read_columns is None else "in use"
        for reason, message, *key in (
            ("duplicate_email", f"Email already {email}", "email"),
            ("duplicate_username", "Username already taken", "username"),
            (
                "duplicate_sign_in_identity",
                "Sign-in identity already registered",
                "sso_provider",
                "sso_provider_id",
            ),
        ):
            values = [getattr(user, name) for name in key]
            if None in values or not set(key) & set(written):
                continue  # NULL is no key: ``== None`` would match every NULL
            held = [getattr(UserModel, n) == v for n, v in zip(key, values)]
            stmt = select(UserModel.user_id).where(
                UserModel.user_id != user.user_id, *held
            )
            if (await self.db.execute(stmt)).first():
                return ConflictError(message, "user", conflict_reason=reason)
        return None

    async def save(self, user: User) -> User:
        """Insert an account built by hand, or write what changed on one read
        from the database, and refresh ``user`` from the stored row.

        New roles or a new enterprise require the row to hold the value they
        were computed from, or already the new one; on any other column the last
        writer wins. Reasons: ``repository-pattern.md`` §4.1.3.

        Raises:
            ConflictError: the roles or the enterprise changed since the read,
                another account holds the email, username or sign-in identity, or
                the enterprise it would enter or leave is being erased (#3569).
            NotFoundError: the account was deleted since the read.
        """
        from sqlalchemy import insert, or_, select, update
        from sqlalchemy.exc import IntegrityError

        from faultmaven.exceptions import ACCOUNT_CHANGED, ConflictError, NotFoundError
        from faultmaven.infrastructure.persistence.account_anchor import (
            any_being_erased,
        )
        from faultmaven.infrastructure.persistence.models import UserModel

        values = {**self._changes(user), "updated_at": datetime.now(timezone.utc)}
        if "enterprise_id" in values:
            left = (user._read_columns or {}).get("enterprise_id")
            if await any_being_erased(self.db, left, values["enterprise_id"]):
                await self.db.rollback()
                raise ConflictError(
                    "The enterprise is being erased: no account can be added to it, "
                    "moved to it or moved out of it. Nothing was saved.",
                    resource_type="User",
                    resource_id=user.user_id,
                    conflict_reason="enterprise_being_erased",
                )
        if user._read_columns is None:
            stmt = insert(UserModel).values(**values)
        else:
            stmt = update(UserModel).where(UserModel.user_id == user.user_id)
            for column, read in (
                (UserModel.enterprise_id, user._read_columns["enterprise_id"]),
                (UserModel.dev_roles, user._read_dev_roles),
            ):
                if column.key in values:
                    held = map(column.is_not_distinct_from, (read, values[column.key]))
                    stmt = stmt.where(or_(*held))
            stmt = stmt.values(**values).execution_options(synchronize_session=False)
        try:
            result = await self.db.execute(
                stmt.returning(UserModel), execution_options={"populate_existing": True}
            )
        except IntegrityError as error:
            # The whole transaction: ``save`` is its only writer, as its commit
            # below assumes. The holder is read back, not taken from the driver.
            await self.db.rollback()
            conflict = await self._key_conflict(user, values)
            if conflict is None:
                raise
            raise conflict from error
        model = result.scalar_one_or_none()
        if model is None:
            exists = select(UserModel.user_id).where(UserModel.user_id == user.user_id)
            if (await self.db.execute(exists)).first() is None:
                raise NotFoundError("User", user.user_id)
            raise ConflictError(
                "The account's roles or enterprise changed meanwhile, so nothing "
                "was saved. Reload the account and try again.",
                resource_type="User",
                resource_id=user.user_id,
                conflict_reason="account_changed",
                error_code=ACCOUNT_CHANGED,
            )
        stored = self._model_to_domain(model)
        await self.db.commit()

        # Only what the row holds: ``organization_id`` is attached at runtime.
        for name in stored.model_fields_set:
            setattr(user, name, getattr(stored, name))
        user._read_columns = stored._read_columns
        user._read_dev_roles = stored._read_dev_roles
        return user

    async def get(self, user_id: str) -> Optional[User]:
        """Retrieve user by ID."""
        from sqlalchemy import select

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = select(UserModel).where(UserModel.user_id == user_id)
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_domain(model) if model else None

    async def get_by_username(self, username: str) -> Optional[User]:
        """Retrieve user by username (case-insensitive)."""
        from sqlalchemy import func, select

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = select(UserModel).where(
            func.lower(UserModel.username) == func.lower(username)
        )
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_domain(model) if model else None

    async def get_by_email(self, email: str) -> Optional[User]:
        """Retrieve user by email (case-insensitive)."""
        from sqlalchemy import func, select

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = select(UserModel).where(func.lower(UserModel.email) == func.lower(email))
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_domain(model) if model else None

    async def get_by_sso(self, provider: str, provider_id: str) -> Optional[User]:
        """Retrieve user by external SSO subject (provider + provider_id)."""
        # Never match on empty subject: `sso_provider == None` renders as
        # `IS NULL` and would match every password (non-SSO) user.
        if not provider or not provider_id:
            return None

        from sqlalchemy import select

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = select(UserModel).where(
            UserModel.sso_provider == provider,
            UserModel.sso_provider_id == provider_id,
        )
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return self._model_to_domain(model) if model else None

    async def list(self, limit: int = 50, offset: int = 0) -> tuple[List[User], int]:
        """List users with pagination."""
        from sqlalchemy import func, select

        from faultmaven.infrastructure.persistence.models import UserModel

        count_stmt = select(func.count()).select_from(UserModel)
        count_result = await self.db.execute(count_stmt)
        total_count = count_result.scalar()

        stmt = (
            select(UserModel)
            .order_by(UserModel.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self.db.execute(stmt)
        models = result.scalars().all()

        return [self._model_to_domain(m) for m in models], total_count

    async def list_users(
        self,
        limit: int = 50,
        offset: int = 0,
        is_active: Optional[bool] = None,
        enterprise_id: Optional[str] = None,
        role: Optional[str] = None,
        search: Optional[str] = None,
    ) -> tuple[List[User], int]:
        """One page of the matching accounts, and how many match — every filter
        applied by the query, before LIMIT/OFFSET."""
        from faultmaven.infrastructure.persistence.models import UserModel

        rows, total = await self._read(
            (UserModel,),
            is_active=is_active,
            enterprise_id=enterprise_id,
            role=role,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [self._model_to_domain(row[0]) for row in rows], total

    async def list_account_metadata(
        self,
        *,
        is_active: Optional[bool],
        search: Optional[str],
        enterprise_id: Optional[str],
        limit: int,
        offset: int,
    ) -> tuple[List["AccountMetadata"], int]:
        """Every enterprise's accounts, as metadata — the eleven columns only."""
        from faultmaven.infrastructure.persistence.models import UserModel

        rows, total = await self._read(
            tuple(getattr(UserModel, name) for name in ACCOUNT_METADATA_COLUMNS),
            is_active=is_active,
            enterprise_id=enterprise_id,
            role=None,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [_account_metadata(row) for row in rows], total

    async def count_users(self, enterprise_id: Optional[str] = None) -> int:
        """How many accounts there are — in ``enterprise_id``, or in all."""
        filters = self._account_filters(
            is_active=None, enterprise_id=enterprise_id, role=None, search=None
        )
        return 0 if filters is None else await self._count(filters)

    async def _count(self, filters: list) -> int:
        from sqlalchemy import func, select

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = select(func.count()).select_from(UserModel).where(*filters)
        return int((await self.db.execute(stmt)).scalar_one())

    async def _read(
        self,
        selected: tuple,
        *,
        is_active: Optional[bool],
        enterprise_id: Optional[str],
        role: Optional[str],
        search: Optional[str],
        limit: int,
        offset: int,
    ) -> tuple[list, int]:
        """One page of ``selected`` over the matching accounts — newest first,
        ``user_id`` breaking ties so a page boundary among accounts created in
        one instant falls in one place — and the number of matches. Every input
        the database cannot be handed is answered here, for both listings.

        The page and its total come from ONE statement, so they describe the
        same snapshot. ``count(*) OVER ()`` runs over a narrow subquery of ids
        and sort keys, and only the page's rows are read in full, so the
        database sorts the matches' ids rather than every matching row at full
        width. Only an empty page — the offset is past the last match, or past
        any offset the database can bind — needs the separate count.
        """
        from sqlalchemy import func, select

        from faultmaven.infrastructure.persistence.models import UserModel

        filters = self._account_filters(
            is_active=is_active, enterprise_id=enterprise_id, role=role, search=search
        )
        if filters is None:
            return [], 0
        if offset > _MAX_SQL_OFFSET:
            return [], await self._count(filters)

        order = (UserModel.created_at.desc(), UserModel.user_id)
        page = (
            select(UserModel.user_id, func.count().over().label("matching"))
            .where(*filters)
            .order_by(*order)
            .limit(limit)
            .offset(offset)
            .subquery()
        )
        stmt = (
            select(*selected, page.c.matching)
            .select_from(UserModel)
            .join(page, UserModel.user_id == page.c.user_id)
            .order_by(*order)
        )
        rows = (await self.db.execute(stmt)).all()
        if not rows:
            return [], await self._count(filters)
        return rows, int(rows[0].matching)

    def _account_filters(
        self,
        *,
        is_active: Optional[bool],
        enterprise_id: Optional[str],
        role: Optional[str],
        search: Optional[str],
    ) -> Optional[list]:
        """The WHERE clauses of an account listing, or ``None`` when no account
        can match (:func:`_cannot_match`); a ``None`` filter filters nothing.

        ``search`` is a case-insensitive substring of the email or the display
        name, both sides folded by the database — on SQLite by
        :data:`SQLITE_CASEFOLD`, whose built-in ``lower()`` folds ASCII only —
        and the needle literal, so ``%`` and ``_`` match themselves.
        """
        from sqlalchemy import func, literal, or_

        from faultmaven.infrastructure.persistence.models import UserModel

        if _cannot_match(enterprise_id=enterprise_id, role=role, search=search):
            return None
        filters = []
        if is_active is not None:
            filters.append(UserModel.is_active == is_active)
        # One indexed comparison. ``None`` is the single-tenant "no restriction";
        # a real id that matches nothing is a tenant with no accounts, and
        # correctly returns nothing.
        if enterprise_id is not None:
            filters.append(UserModel.enterprise_id == enterprise_id)
        if search is not None:
            fold = getattr(func, SQLITE_CASEFOLD if self._on_sqlite() else "lower")
            pattern = fold(literal(_like_substring(search)))
            filters.append(
                or_(
                    fold(UserModel.email).like(pattern, escape=_LIKE_ESCAPE),
                    fold(UserModel.display_name).like(pattern, escape=_LIKE_ESCAPE),
                )
            )
        if role is not None:
            filters.append(self._holds_role(role))
        return filters

    def _on_sqlite(self) -> bool:
        return self.db.get_bind().dialect.name == "sqlite"

    def _holds_role(self, role: str):
        """``role`` is among the account's ``effective_roles``: those its
        ``dev_roles`` holds, or ``ROLELESS_ACCOUNT_ROLE`` when it holds none.

        Only a value :data:`_ROLES_ARRAY` admits reaches the JSON reader, and
        anything else holds no roles — as ``_stored_roles`` reads it — so no row
        can make the filter raise, on either dialect. The array is read once:
        an admitted array holds an element exactly when its text holds a quote,
        so "holds none" needs no parse. An element is compared whole and
        case-sensitively.
        """
        from sqlalchemy import case, cast, false, func, literal, or_, select, true

        from faultmaven.infrastructure.persistence.models import UserModel
        from faultmaven.modules.auth.contracts import ROLELESS_ACCOUNT_ROLE

        dev_roles = UserModel.dev_roles
        if self._on_sqlite():
            held = func.json_each(dev_roles).table_valued("value")
            holds = select(held.c.value).where(held.c.value == role).exists()
            holds_none = func.instr(dev_roles, literal('"')) == 0
        else:
            from sqlalchemy.dialects.postgresql import JSONB

            holds = cast(dev_roles, JSONB).has_key(role)
            holds_none = func.strpos(dev_roles, literal('"')) == 0
        if role == ROLELESS_ACCOUNT_ROLE:
            return case(
                (dev_roles.regexp_match(_ROLES_ARRAY), or_(holds_none, holds)),
                else_=true(),
            )
        return case((dev_roles.regexp_match(_ROLES_ARRAY), holds), else_=false())

    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[User]:
        """The accounts among ``user_ids`` anchored to ``enterprise_id``, in one
        read."""
        from sqlalchemy import select

        from faultmaven.infrastructure.persistence.models import UserModel

        if not user_ids:
            return []
        stmt = select(UserModel).where(
            UserModel.enterprise_id == enterprise_id,
            UserModel.user_id.in_(list(user_ids)),
        )
        models = (await self.db.execute(stmt)).scalars().all()
        return [self._model_to_domain(m) for m in models]

    async def list_enterprise_member_ids(self, enterprise_id: str) -> frozenset:
        """Every account id anchored to ``enterprise_id``."""
        from sqlalchemy import select

        from faultmaven.infrastructure.persistence.models import UserModel

        if not enterprise_id:
            return frozenset()
        stmt = select(UserModel.user_id).where(UserModel.enterprise_id == enterprise_id)
        result = await self.db.execute(stmt)
        return frozenset(result.scalars().all())

    async def create(self, user: User) -> User:
        """Create a new user with uniqueness checks."""
        from faultmaven.exceptions import ConflictError

        if await self.get_by_email(user.email):
            raise ConflictError("Email already registered")
        if await self.get_by_username(user.username):
            raise ConflictError("Username already taken")
        user._read_columns = None  # a new row, whatever ``user`` was read as
        return await self.save(user)

    async def update(self, user: User) -> User:
        """``save`` for an existing account, whose changed email or name is free."""
        from sqlalchemy import func, select

        from faultmaven.exceptions import ConflictError, NotFoundError
        from faultmaven.infrastructure.persistence.models import UserModel

        if not await self.get(user.user_id):
            raise NotFoundError("User", user.user_id)

        changes = self._changes(user)
        if "email" in changes:
            stmt = select(UserModel.user_id).where(
                func.lower(UserModel.email) == func.lower(user.email),
                UserModel.user_id != user.user_id,
            )
            result = await self.db.execute(stmt)
            if result.first():
                raise ConflictError("Email already in use")

        if "username" in changes:
            stmt = select(UserModel.user_id).where(
                func.lower(UserModel.username) == func.lower(user.username),
                UserModel.user_id != user.user_id,
            )
            result = await self.db.execute(stmt)
            if result.first():
                raise ConflictError("Username already taken")

        return await self.save(user)

    async def touch_last_login(self, user_id: str, at: datetime) -> bool:
        """Stamp ``last_login_at`` with a targeted single-column UPDATE.

        NOT ``get()`` + ``save()``: a stamp needs nothing from the row, so one
        statement does it and there is no copy to go stale.

        ``updated_at`` is deliberately not touched (see the interface
        docstring) — and that takes the explicit self-assignment below, not
        just omission: the column carries ``onupdate=func.now()``, which fires
        on any UPDATE that doesn't set the column itself. Naming it in SET as
        its own current value suppresses the default while writing nothing.
        """
        from sqlalchemy import update

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = (
            update(UserModel)
            .where(UserModel.user_id == user_id)
            .values(last_login_at=at, updated_at=UserModel.updated_at)
        )
        result = await self.db.execute(stmt)
        await self.db.commit()
        return result.rowcount > 0

    async def delete(self, user_id: str) -> bool:
        """Delete user."""
        from sqlalchemy import delete

        from faultmaven.infrastructure.persistence.models import UserModel

        stmt = delete(UserModel).where(UserModel.user_id == user_id)
        result = await self.db.execute(stmt)
        await self.db.commit()
        return result.rowcount > 0


# ============================================================
# Sessionless Wrapper (Production DI)
# ============================================================


class SessionlessUserRepository(UserRepository):
    """Sessionless user repository that opens a session per operation.

    Holds NO session instance. Each method acquires a fresh session via
    ``get_db_session()`` — the context manager commits on success, rolls
    back on error, and always closes — then delegates to a per-call
    ``PostgreSQLUserRepository`` bound to that session.

    This follows Architectural Design Principle 5 (Composition Root — no
    shared session state), mirroring ``SessionlessCaseRepository``. It is
    the fix for the idle-in-transaction leak (#703): the previous wiring
    handed a single process-lifetime ``AsyncSession`` to a singleton store,
    and the read methods never committed/closed, so PostgreSQL left the
    backing connection ``idle in transaction`` indefinitely. Per-operation
    sessions end every transaction promptly, avoid sharing one AsyncSession
    across concurrent requests, and re-apply the RLS tenant scope per op.
    """

    async def save(self, user: User) -> User:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).save(user)

    async def get(self, user_id: str) -> Optional[User]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).get(user_id)

    async def get_by_username(self, username: str) -> Optional[User]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).get_by_username(username)

    async def get_by_email(self, email: str) -> Optional[User]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).get_by_email(email)

    async def get_by_sso(self, provider: str, provider_id: str) -> Optional[User]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).get_by_sso(
                provider, provider_id
            )

    async def list(self, limit: int = 50, offset: int = 0) -> tuple[List[User], int]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).list(
                limit=limit, offset=offset
            )

    async def list_users(
        self,
        limit: int = 50,
        offset: int = 0,
        is_active: Optional[bool] = None,
        enterprise_id: Optional[str] = None,
        role: Optional[str] = None,
        search: Optional[str] = None,
    ) -> tuple[List[User], int]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).list_users(
                limit=limit,
                offset=offset,
                is_active=is_active,
                enterprise_id=enterprise_id,
                role=role,
                search=search,
            )

    async def count_users(self, enterprise_id: Optional[str] = None) -> int:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).count_users(enterprise_id)

    async def list_account_metadata(
        self,
        *,
        is_active: Optional[bool],
        search: Optional[str],
        enterprise_id: Optional[str],
        limit: int,
        offset: int,
    ) -> tuple[List["AccountMetadata"], int]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).list_account_metadata(
                is_active=is_active,
                search=search,
                enterprise_id=enterprise_id,
                limit=limit,
                offset=offset,
            )

    async def get_many_in_enterprise(
        self, enterprise_id: str, user_ids: Sequence[str]
    ) -> List[User]:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).get_many_in_enterprise(
                enterprise_id, user_ids
            )

    async def list_enterprise_member_ids(self, enterprise_id: str) -> frozenset:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).list_enterprise_member_ids(
                enterprise_id
            )

    async def update(self, user: User) -> User:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).update(user)

    async def touch_last_login(self, user_id: str, at: datetime) -> bool:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).touch_last_login(user_id, at)

    async def create(self, user: User) -> User:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).create(user)

    async def delete(self, user_id: str) -> bool:
        from faultmaven.infrastructure.persistence.database import get_db_session

        async with get_db_session() as session:
            return await PostgreSQLUserRepository(session).delete(user_id)
