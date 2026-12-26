"""Database-backed User Storage System

Purpose: Database implementation of user storage for local and cloud deployments

This module provides a database-backed user store that uses UserRepository
(SQLite for local, PostgreSQL for cloud) to persist user data across restarts.
It adapts between DevUser (authentication model) and User (repository model).
"""

import logging
import re
from datetime import datetime, timezone
from typing import Collection, List, Optional

from sqlalchemy.exc import IntegrityError

from faultmaven.exceptions import (
    ConflictError,
    NotFoundError,
    UserLookupFailed,
    ValidationException,
)
from faultmaven.infrastructure.auth.synthesized_email import (
    is_synthesized_email,
    synthesized_email,
)
from faultmaven.infrastructure.persistence.user_repository import (
    STORED_EMAIL,
    User,
    UserRepository,
    email_refusal,
)
from faultmaven.modules.auth.domain.display_name import (
    neutral_display_name,
    usable_display_name,
)
from faultmaven.modules.auth.domain.models.auth import DevUser
from faultmaven.modules.auth.exceptions import AccountOwnsCasesError
from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)

#: The stored columns a DevUser carries and ``update_user`` applies.
_DEVUSER_COLUMNS = (
    "username",
    "email",
    "display_name",
    "is_active",
    "roles",
    "enterprise_id",
    "account_kind",
    "service_channel",
)


class DatabaseUserStore:
    """Database-backed user storage system.

    Manages user accounts using UserRepository (SQLite/PostgreSQL).
    Adapts between DevUser (auth model) and User (repository model).

    Role persistence strategy (settled in #706):
    - ``dev_roles`` (TEXT, JSON array) is the **canonical** source of the JWT
      ``roles`` claim in BOTH ``AUTH_MODE=local`` and ``AUTH_MODE=oauth``, and
      stays so across the multi-tenant flip. ``organization_members.role_id``
      records affiliation — written by the SSO login path, read for membership
      verification — and is deliberately NOT the claim source.
    - Deriving the claim from the RBAC join tables is left unwired rather than
      half-wired: a partial derivation is exactly what makes role
      administration silently stop taking effect. So ``assign_role`` /
      ``remove_role`` writing here is correct in both modes, ungated.
    - Those methods manage only the **org-scoped** role axis and preserve
      ``platform_admin`` and the base ``user`` marker. See
      ``user_service._split_role_axes``.

    Storage backends:
    - SQLite (local deployment via DATABASE_URL)
    - PostgreSQL (cloud deployment)
    """

    def __init__(self, user_repository: UserRepository):
        """Initialize database user store

        Args:
            user_repository: UserRepository instance. In production this is a
                SessionlessUserRepository, which opens a fresh session per
                operation — the store holds no session and has nothing to
                release at shutdown (#703).
        """
        self.user_repository = user_repository

        # Validation patterns
        self.username_pattern = re.compile(r"^([^@]+@[^@]+\.[^@]+|[a-zA-Z0-9._-]+)$")

    def _user_to_devuser(self, user: User) -> DevUser:
        """Convert User (repository model) to DevUser (auth model).

        ``enterprise_id`` is carried across because it is the account's
        persisted isolation anchor and the source of the token's ``enterprise_id``
        claim (ADR-017 D3/D9). Dropping it here would leave
        ``DevUser.__post_init__`` to stamp the Standalone sentinel, which under
        ``multi`` mints an empty claim and a dead credential — fail-closed, but
        for the wrong reason and on every login.
        """
        dev_user = DevUser(
            user_id=user.user_id,
            username=user.username,
            email=user.email,
            display_name=user.display_name,
            created_at=user.created_at,
            is_dev_user=True,
            is_active=user.is_active,
            roles=user.roles if user.roles else ["user"],
            enterprise_id=user.enterprise_id,
            account_kind=user.account_kind,
            service_channel=user.service_channel,
        )
        dev_user.stored = user
        return dev_user

    async def get_user(self, user_id: str) -> Optional[DevUser]:
        """Get user by ID.

        Args:
            user_id: User identifier

        Returns:
            DevUser if the lookup completed and matched, None if it completed
            and matched nothing. Never None because the lookup *failed* — see
            :class:`~faultmaven.exceptions.UserLookupFailed` (#1043).

        Raises:
            UserLookupFailed: The lookup could not be completed. The caller must
                not read this as "no such user".
        """
        # An empty id matches no user by construction: there is nothing to ask
        # the database, so "absent" here is a completed answer, not a guess.
        if not user_id:
            return None

        try:
            user = await self.user_repository.get(user_id)
        except Exception as e:
            logger.error(f"Failed to get user {user_id}: {exception_log_name(e)}")
            raise UserLookupFailed(
                f"Could not look up user id {user_id!r}: {e}. This is NOT "
                "'no such user' — the lookup itself failed, so the account's "
                "existence is unknown.",
                lookup="user_id",
                identifier=user_id,
            ) from e

        return self._user_to_devuser(user) if user else None

    async def get_user_by_username(self, username: str) -> Optional[DevUser]:
        """Get user by username.

        Args:
            username: Username to search for

        Returns:
            DevUser if the lookup completed and matched, None if it completed
            and matched nothing. See :meth:`get_user` (#1043).

        Raises:
            UserLookupFailed: The lookup could not be completed.
        """
        if not username:
            return None

        try:
            user = await self.user_repository.get_by_username(username)
        except Exception as e:
            logger.error(
                f"Failed to get user by username {username}: {exception_log_name(e)}"
            )
            raise UserLookupFailed(
                f"Could not look up username {username!r}: {e}. This is NOT "
                "'no such user' — the lookup itself failed, so the account's "
                "existence is unknown.",
                lookup="username",
                identifier=username,
            ) from e

        return self._user_to_devuser(user) if user else None

    async def get_user_by_email(self, email: str) -> Optional[DevUser]:
        """Get user by email address.

        Args:
            email: Email address to search for

        Returns:
            DevUser if the lookup completed and matched, None if it completed
            and matched nothing. See :meth:`get_user` (#1043).

        Raises:
            UserLookupFailed: The lookup could not be completed.
        """
        if not email:
            return None

        try:
            user = await self.user_repository.get_by_email(email)
        except Exception as e:
            logger.error(
                f"Failed to get user by email {email}: {exception_log_name(e)}"
            )
            raise UserLookupFailed(
                f"Could not look up email {email!r}: {e}. This is NOT "
                "'no such user' — the lookup itself failed, so the account's "
                "existence is unknown.",
                lookup="email",
                identifier=email,
            ) from e

        return self._user_to_devuser(user) if user else None

    async def create_user(
        self,
        username: str,
        email: str = None,
        display_name: str = None,
        account_kind: str = "individual",
        service_channel: str = None,
        *,
        enterprise_id: str,
    ) -> DevUser:
        """Create new development user

        Args:
            username: Unique username
            email: User email address (else the username, or one made from it)
            display_name: Human-readable display name (optional, auto-generated if not provided)
            account_kind: ADR-017 D6 account kind — 'individual' (a human) or
                'service' (an agent acting for an integration). Set at creation
                so a service account is never briefly persisted as an individual.
            service_channel: Which integration a 'service' account serves
                ('slack'), or None for a human. Set at creation for the same
                reason: it is what decides the derived ``cases.source``.
            enterprise_id: The enterprise this account is anchored to (ADR-017
                D3) — keyword-only and REQUIRED, with no default. A default here
                would be the #1143 trap: every caller that stayed quiet would
                get the Standalone sentinel, which under ``multi`` is not a
                tenant, so the account's next refresh mints an empty isolation
                claim and every request it makes afterwards is refused. Callers
                that genuinely mean "this deployment's one enterprise" say so by
                passing the binding.

        Returns:
            Created DevUser

        Raises:
            ValidationException: Username or email that cannot be used.
            ConflictError: Username or email already exists.
            Exception: If user creation fails for unforeseen reasons.
        """
        try:
            # Validate inputs
            username = username.strip()
            if not self._validate_username(username):
                raise ValidationException(f"Invalid username format: {username}")

            # Check if user already exists
            existing = await self.get_user_by_username(username)
            if existing:
                raise ConflictError(
                    f"User with username '{username}' already exists",
                    resource_type="user",
                    resource_id=username,
                    conflict_reason="duplicate_username",
                )

            given = bool(email)
            if given:
                email = email.strip().lower()
                taken = f"User with email '{email}' already exists"
            elif "@" in username:  # an address, by the username rule
                # Never a service account's: it would hold a person's address,
                # and that person's first sign-in would be refused.
                if account_kind != "individual":
                    raise ValidationException(
                        f"Username '{username}' is an email address, which a "
                        "service account cannot have. Use another username."
                    )
                email = username.lower()
                taken = f"User with email '{email}' already exists"
            else:
                email = synthesized_email(username)
                taken = f"The address generated for '{username}' is in use: '{email}'"
            if reason := email_refusal(email):
                raise ValidationException(
                    f"Email address '{email}' cannot be used: {reason}"
                    if given
                    else f"Username '{username}' does not make a usable email "
                    f"address: {reason} Give an email address, or use another "
                    "username."
                )
            # As stored, so that the lookup below finds its holder.
            email = STORED_EMAIL.validate_python(email)

            # Check email uniqueness
            if await self.get_user_by_email(email):
                raise ConflictError(
                    taken,
                    resource_type="user",
                    resource_id=email,
                    conflict_reason="duplicate_email",
                )

            # Generate UUID for user_id
            import uuid

            user_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)

            display_name = self._display_name_for(
                user_id, username, email, display_name
            )

            # Create User model for repository
            user = User(
                user_id=user_id,
                enterprise_id=enterprise_id,
                username=username,
                email=email,
                display_name=display_name,
                avatar_url=None,
                timezone="UTC",
                locale="en-US",
                hashed_password=None,
                is_active=True,
                is_email_verified=False,
                email_verified_at=None,
                sso_provider=None,
                sso_provider_id=None,
                created_at=now,
                updated_at=now,
                last_login_at=None,
                last_password_change_at=None,
                deleted_at=None,
                roles=["user"],
                account_kind=account_kind,
                service_channel=service_channel,
            )

            saved_user = await self.user_repository.save(user)

            # Convert to DevUser for return
            return self._user_to_devuser(saved_user)

        except Exception as e:
            logger.error(f"Failed to create user {username}: {exception_log_name(e)}")
            raise

    async def update_user(self, user: DevUser) -> DevUser:
        """Write the fields the caller changed on a DevUser, and refresh it.

        DevUser is a partial view of a stored account, so its changes are
        applied onto the account it was read as (``DevUser.stored``) and saved
        from there: columns DevUser does not carry are untouched, and a role or
        enterprise change is refused if that column moved since the read. When
        ``stored`` is ``None`` the row is read here, and every field that differs
        from it counts as changed.

        Args:
            user: DevUser with updated fields

        Returns:
            ``user``, as the account is now stored

        Raises:
            NotFoundError: If user not found.
            ConflictError: Roles or enterprise moved, or email or username taken.
        """
        try:
            stored = user.stored or await self.user_repository.get(user.user_id)
            if not stored:
                raise NotFoundError(
                    resource_type="user",
                    resource_id=user.user_id,
                    message=f"User {user.user_id} not found",
                )

            user.roles = user.roles or ["user"]
            seen = self._user_to_devuser(stored)
            for name in _DEVUSER_COLUMNS:
                if getattr(user, name) != getattr(seen, name):
                    setattr(stored, name, getattr(user, name))

            saved = self._user_to_devuser(await self.user_repository.update(stored))
            for name in (*_DEVUSER_COLUMNS, "stored"):
                setattr(user, name, getattr(saved, name))
            return user

        except Exception as e:
            logger.error(
                f"Failed to update user {user.user_id}: {exception_log_name(e)}"
            )
            raise

    async def record_login(self, user_id: str) -> None:
        """Stamp ``last_login_at`` on the stored user row.

        A separate method rather than a field on ``update_user``: DevUser has
        no last-login concept, and ``update_user`` deliberately leaves login
        timestamps alone. This is the local-mode counterpart of the stamp the
        SSO login path writes (``sso_login_service``), and the row it writes is
        the one ``GET /auth/me`` (#1123) and the admin listing report from.

        Delegates to ``touch_last_login``, a targeted single-column UPDATE.
        ``updated_at`` is left alone: a login does not modify the account.

        NOT called by ``create_user``: account creation (CLI, bootstrap admin)
        is not a login. Login handlers call this on successful authentication.

        Raises:
            NotFoundError: If user not found.
        """
        stamped = await self.user_repository.touch_last_login(
            user_id, datetime.now(timezone.utc)
        )
        if not stamped:
            raise NotFoundError(
                resource_type="user",
                resource_id=user_id,
                message=f"User {user_id} not found",
            )

    async def delete_user(self, user_id: str) -> bool:
        """Delete user by ID

        Args:
            user_id: User identifier

        Returns:
            True if deleted, False if not found or the delete failed

        Raises:
            AccountOwnsCasesError: the database refused the delete because the
                account created cases (#1923). The one reference to ``users``
                that refuses is ``cases.user_id``, so the refusal is told apart
                by its type alone; it propagates rather than reading as
                ``False``, so the caller can say what to do about it.
        """
        try:
            return await self.user_repository.delete(user_id)
        except IntegrityError as e:
            logger.warning(f"Refused to delete user {user_id}: it created cases")
            raise AccountOwnsCasesError(user_id) from e
        except Exception as e:
            logger.error(
                f"Failed to delete user {user_id}: {exception_log_name(e)}", exc_info=e
            )
            return False

    async def list_users(
        self,
        limit: int = 100,
        offset: int = 0,
        enterprise_id: Optional[str] = None,
    ) -> List[DevUser]:
        """List users with pagination, optionally confined to one enterprise

        Args:
            limit: Maximum number of users to return
            offset: Pagination offset
            enterprise_id: The tenant the listing is confined to, or ``None`` for
                no restriction — which is only ever the single-tenant answer.
                The operator surface confines by it
                (``api/operator_user_scope``, #1318) and passes it here rather
                than filtering the returned page: the page is deployment-wide, so
                a tenant's users could fall outside it, and one row elsewhere
                that fails hydration empties this listing for every caller (the
                ``except`` below returns ``[]``). It used to be a materialised
                set of account ids, which is a full roster scan to express one
                indexed comparison.

        Returns:
            List of DevUser objects
        """
        try:
            if enterprise_id is not None:
                users, _ = await self.user_repository.list_users(
                    limit=limit, offset=offset, enterprise_id=enterprise_id
                )
            else:
                users, _ = await self.user_repository.list(limit=limit, offset=offset)
            return [self._user_to_devuser(user) for user in users]
        except Exception as e:
            logger.error(f"Failed to list users: {exception_log_name(e)}")
            return []

    async def count_users(self, enterprise_id: Optional[str] = None) -> int:
        """Get total number of users, optionally confined to one enterprise

        Args:
            enterprise_id: The tenant to count, or ``None`` for the deployment.

        Returns:
            Total user count. ``0`` on failure, which the confined caller reads
            as "nothing to show" rather than as the deployment's population —
            the direction that cannot disclose another tenant's size.
        """
        try:
            return await self.user_repository.count_users(enterprise_id)
        except Exception as e:
            logger.error(f"Failed to count users: {exception_log_name(e)}")
            return 0

    def _validate_username(self, username: str) -> bool:
        """Validate username format"""
        if not username or len(username) < 1:
            return False
        return bool(self.username_pattern.match(username))

    def _display_name_for(
        self, user_id: str, username: str, email: str, display_name: Optional[str]
    ) -> str:
        """The display name a new account is stored with (#1924).

        The name given, else the username's title-cased form, whichever first
        passes the display-name rule: nothing holding an ``@`` (an address
        username renders as one), nor the email's local part (username
        ``alice`` with ``alice@acme.com`` renders as ``Alice``). Neither passing,
        the neutral label. The rule judges against a REAL email only: a
        synthesized one was derived from the username, not the other way round.
        """
        real_email = None if is_synthesized_email(email) else email
        return (
            usable_display_name(display_name, email=real_email)
            or usable_display_name(
                self._generate_display_name(username), email=real_email
            )
            or neutral_display_name(user_id)
        )

    def _generate_display_name(self, username: str) -> str:
        """Generate display name from username"""
        # Capitalize first letter and replace underscores/dots with spaces
        display = username.replace("_", " ").replace(".", " ").title()
        return display if display else username

    # OAuth service compatibility adapter
    async def get(self, user_id: str) -> Optional[DevUser]:
        """Get user by ID (OAuth service compatibility)

        This method provides compatibility with the OAuth service which expects
        a .get() method instead of .get_user().

        Args:
            user_id: User ID

        Returns:
            DevUser if found, None otherwise
        """
        return await self.get_user(user_id)
