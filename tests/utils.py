"""Centralized test utilities.

Provides common utilities for test ID generation, test data creation,
and other shared test infrastructure.
"""

import asyncio
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Dict,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    TypeVar,
)
from uuid import uuid4

import pytest

from faultmaven.config.settings import REVOCATION_MONOTONE_WINDOW
from faultmaven.models.common import SessionContext
from faultmaven.models.interfaces import ISessionStore
from faultmaven.modules.auth.domain.services.jwt_token_generator import (
    REVOCATION_BASIS_CLAIM,
    ITokenRevocationStore,
    RefreshClaim,
    RevocationBasis,
    SequentialRevocationState,
)
from faultmaven.modules.auth.infrastructure.stores.token_revocation_store import (
    _watermark_covers,
)

if TYPE_CHECKING:  # static analysis only — see make_org_knowledge_item
    from starlette.requests import Request

    from faultmaven.modules.knowledge.domain.models.knowledge_item import (
        KnowledgeItem,
        KnowledgeItemType,
    )

# Default enterprise UUID — mirrors STANDALONE_ENTERPRISE_ID
# and the 001 baseline's seeded row. Tests that build orgs/users without a
# specific enterprise context anchor to this row.
DEFAULT_TEST_ENTERPRISE_ID = "00000000-0000-0000-0000-000000000002"


def reset_settings_singleton() -> None:
    """Clear the settings singleton on the *live* settings module.

    Deliberately late-bound. A module-level
    ``from faultmaven.config.settings import reset_settings`` captures the
    function belonging to whichever module object existed when the test module
    was imported. Anything that drops ``faultmaven.config.settings`` from
    ``sys.modules`` puts a *second* module object in the process, each with its
    own ``_settings_instance``: the captured function then clears a singleton
    nothing reads, while production code — which re-imports by name on every
    call — keeps handing out the other module's stale cached settings. Looking
    the module up through ``sys.modules`` at call time cannot drift that way.
    """
    import faultmaven.config.settings as settings_module

    settings_module.reset_settings()


def get_live_settings():
    """Return the settings from the *live* settings module.

    The read-side counterpart to :func:`reset_settings_singleton`, and
    late-bound for the same reason: a captured ``get_settings`` can answer from
    a different module object than the one production code reads.
    """
    import faultmaven.config.settings as settings_module

    return settings_module.get_settings()


def delenv_every_spelling(monkeypatch, *names: str) -> None:
    """Remove every letter-case spelling of each name from ``os.environ``.

    pydantic-settings binds a variable case-insensitively, so an ambient
    ``database_url`` — or the xdist worker's ``DATABASE_URL`` — still steers a
    test that cleared only the exact name. The keys removed are
    :func:`faultmaven.config.settings.env_var_spellings`, the rule
    ``set_env_var`` uses. Through ``monkeypatch``, so each removal is undone.
    """
    import os

    from faultmaven.config.settings import env_var_spellings

    for name in names:
        for key in env_var_spellings(os.environ, name):
            monkeypatch.delenv(key)


# Fields carrying the single-source JWT token expiry (#888). Field names, not env
# names — the env names are derived from their declared aliases below.
JWT_EXPIRY_FIELDS = ("jwt_access_token_expire_minutes", "jwt_refresh_token_expire_days")

# The env spellings that have addressed those fields and no longer do, each
# mapped to the current name that replaces it. Stated INDEPENDENTLY of
# ``RETIRED_JWT_EXPIRY_ENV_NAMES`` on purpose: this is the historical record, and
# the guard's rejection cases are parametrised from it so that dropping a name
# from the production map turns those cases RED rather than silently deleting
# them. A test whose coverage is defined by the thing under test cannot detect
# that thing shrinking. The two are pinned equal by
# ``test_jwt_expiry_env_units.py``.
RETIRED_JWT_EXPIRY_SPELLINGS = {
    # Pre-#832: the original unsuffixed ``validation_alias`` pair, before the
    # names were made to carry their unit.
    "JWT_ACCESS_TOKEN_EXPIRY": "JWT_ACCESS_TOKEN_EXPIRY_MINUTES",
    "JWT_REFRESH_TOKEN_EXPIRY": "JWT_REFRESH_TOKEN_EXPIRY_DAYS",
    # Pre-#888: the EXPIRE spelling, which bound the duplicate declaration on the
    # security half by field name.
    "JWT_ACCESS_TOKEN_EXPIRE_MINUTES": "JWT_ACCESS_TOKEN_EXPIRY_MINUTES",
    "JWT_REFRESH_TOKEN_EXPIRE_DAYS": "JWT_REFRESH_TOKEN_EXPIRY_DAYS",
}


def jwt_expiry_env_names() -> tuple[str, ...]:
    """Every env name that has ever addressed the JWT expiry fields (#888).

    Tests about *which names bind* must clear all of them first, or an ambient
    ``.env`` decides the outcome. The list is DERIVED rather than restated in
    each test module: the current pair comes from the ``validation_alias``
    actually declared on ``AuthSettings``, so a future rename updates every
    fixture at once instead of leaving hardcoded tuples that quietly stop
    covering the names they are named for.

    The retired names are the union of the production map and
    :data:`RETIRED_JWT_EXPIRY_SPELLINGS`, so the clear stays complete even if the
    production map loses an entry — the fixture must not stop clearing a name
    just because the guard stopped rejecting it.

    Late-bound for the same reason as :func:`get_live_settings` — the constants
    are read off the *live* settings module at call time.
    """
    import faultmaven.config.settings as settings_module

    current = tuple(
        str(settings_module.AuthSettings.model_fields[field].validation_alias)
        for field in JWT_EXPIRY_FIELDS
    )
    retired = tuple(settings_module.RETIRED_JWT_EXPIRY_ENV_NAMES) + tuple(
        RETIRED_JWT_EXPIRY_SPELLINGS
    )
    return tuple(dict.fromkeys(current + retired))


async def seed_default_enterprise(session) -> None:
    """Insert the default enterprise row used as parent for test orgs/users.

    Idempotent: returns silently if the row already exists.
    """
    from faultmaven.infrastructure.persistence.models import EnterpriseModel

    existing = await session.get(EnterpriseModel, DEFAULT_TEST_ENTERPRISE_ID)
    if existing is not None:
        return
    session.add(
        EnterpriseModel(
            enterprise_id=DEFAULT_TEST_ENTERPRISE_ID,
            name="Default Test Enterprise",
            slug="default-test",
        )
    )
    await session.commit()


async def seed_users(
    session,
    user_ids: Iterable[str],
    enterprise_id: Optional[str] = None,
) -> None:
    """Insert user rows so FK-bound tests can reference them.

    `cases.user_id` is a nullable FK to `users.user_id` with
    `ondelete="SET NULL"`. With PRAGMA foreign_keys=ON, hand-crafted user IDs
    that don't exist in `users` fail the FK. Seed minimal valid stubs.

    `users.enterprise_id` is NOT NULL (FK to `enterprises.enterprise_id`).
    The default enterprise row is created automatically; pass an explicit
    `enterprise_id` to anchor users elsewhere.

    The UserModel has unique constraints on `username` and `email`; we derive
    both from the user_id to avoid collisions in batch.
    """
    from faultmaven.infrastructure.persistence.models import UserModel

    enterprise_id = enterprise_id or DEFAULT_TEST_ENTERPRISE_ID
    await seed_default_enterprise(session)

    seen_usernames: set[str] = set()
    seen_emails: set[str] = set()
    for user_id in user_ids:
        existing = await session.get(UserModel, user_id)
        if existing is not None:
            continue
        username = user_id
        suffix = 0
        while username in seen_usernames:
            suffix += 1
            username = f"{user_id}-{suffix}"
        seen_usernames.add(username)
        email = f"{username}@test.local"
        while email in seen_emails:
            suffix += 1
            email = f"{username}-{suffix}@test.local"
        seen_emails.add(email)
        session.add(
            UserModel(
                user_id=user_id,
                enterprise_id=enterprise_id,
                username=username,
                email=email,
                display_name=f"Test User {user_id}",
                hashed_password="x" * 60,  # bcrypt-shaped placeholder
            )
        )
    await session.commit()


class Tenant(NamedTuple):
    """A test's session factory, and the enterprise and owner it writes as."""

    factory: Any
    enterprise_id: str
    owner: str


@asynccontextmanager
async def pg_tenant(url: str, prefix: str) -> AsyncIterator[Tenant]:
    """An enterprise and an owner anchored in it, of the caller's own, on the
    PostgreSQL at ``url`` (#2414).

    The database is shared with every other ``-m postgres`` test, possibly on
    other xdist workers, so both keys are minted here (``ent_<prefix>_<hex>``,
    ``user-<prefix>-<hex>``) and inserted, never adopted: a key that exists
    already raises. Teardown deletes the enterprise, and ``ON DELETE CASCADE``
    on every ``enterprise_id`` key takes each row the test wrote under it, the
    owner included; it deletes nothing when the insert did not land.
    """
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from faultmaven.infrastructure.persistence.models import (
        EnterpriseModel,
        UserModel,
    )

    tag = uuid4().hex[:8]
    enterprise_id, owner = f"ent_{prefix}_{tag}", f"user-{prefix}-{tag}"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    inserted = False
    try:
        async with factory() as session:
            session.add(
                EnterpriseModel(
                    enterprise_id=enterprise_id,
                    name=f"Test Enterprise {enterprise_id}",
                    slug=enterprise_id,
                )
            )
            await session.flush()
            session.add(
                UserModel(
                    user_id=owner,
                    enterprise_id=enterprise_id,
                    username=owner,
                    email=f"{owner}@test.local",
                    display_name=f"Test User {owner}",
                    hashed_password="x" * 60,  # bcrypt-shaped placeholder
                )
            )
            await session.commit()
        inserted = True
        yield Tenant(factory, enterprise_id, owner)
    finally:
        if inserted:
            async with factory() as session:
                await session.execute(
                    delete(EnterpriseModel).where(
                        EnterpriseModel.enterprise_id == enterprise_id
                    )
                )
                await session.commit()
        await engine.dispose()


async def seed_enterprises(session, enterprise_ids: Iterable[str]) -> None:
    """Insert enterprise rows so FK-bound tests can reference them.

    The enterprise analogue of :func:`seed_organizations`, and the seam ADR-017
    needs: once the enterprise is the isolation boundary, a probe has to be able
    to build two of them without inventing an organization to hang them off.

    ``enterprises.slug`` is unique among live rows (migration 052's partial
    index) and is derived here from the enterprise id, which is the table's
    PRIMARY KEY — so two slugs in one batch can only collide if two ids did,
    which the key already forbids. That is why there is no de-duplication loop
    here and there is one in ``seed_organizations``: an organization's slug is
    unique per ENTERPRISE, so distinct org ids in different enterprises really
    can collide on it. Idempotent per id: an enterprise that already exists is
    left alone rather than re-stamped.
    """
    from faultmaven.infrastructure.persistence.models import EnterpriseModel

    for enterprise_id in enterprise_ids:
        existing = await session.get(EnterpriseModel, enterprise_id)
        if existing is not None:
            continue
        session.add(
            EnterpriseModel(
                enterprise_id=enterprise_id,
                name=f"Test Enterprise {enterprise_id}",
                slug=enterprise_id,
            )
        )
    await session.commit()


async def seed_organizations(
    session,
    org_ids: Iterable[str],
    enterprise_id: Optional[str] = None,
) -> None:
    """Insert organization rows so FK-bound tests can reference them.

    `cases.organization_id` is a NOT NULL FK to `organizations`. Tests that
    hand-craft org IDs must seed the matching organization row first to
    satisfy the constraint when PRAGMA foreign_keys=ON.

    `organizations.enterprise_id` is NOT NULL. The default enterprise row
    is created automatically; pass an explicit `enterprise_id` to anchor
    orgs elsewhere.
    """
    from faultmaven.infrastructure.persistence.models import OrganizationModel

    enterprise_id = enterprise_id or DEFAULT_TEST_ENTERPRISE_ID
    await seed_default_enterprise(session)

    seen_slugs: set[str] = set()
    for org_id in org_ids:
        existing = await session.get(OrganizationModel, org_id)
        if existing is not None:
            continue
        # Slugs are unique within an enterprise; derive from org_id but
        # ensure no collision in batch.
        slug = org_id
        suffix = 0
        while slug in seen_slugs:
            suffix += 1
            slug = f"{org_id}-{suffix}"
        seen_slugs.add(slug)
        session.add(
            OrganizationModel(
                organization_id=org_id,
                enterprise_id=enterprise_id,
                name=f"Test Org {org_id}",
                slug=slug,
            )
        )
    await session.commit()


async def seed_teams(
    session,
    team_ids: Iterable[str],
    enterprise_id: Optional[str] = None,
) -> None:
    """Insert team rows so share- and membership-bound tests can reference them.

    A team is parented by its ENTERPRISE (ADR-017 D4): it carries no
    ``organization_id``, and it may span organizations. ``team_members`` reaches
    its tenant key by one hop through ``teams.enterprise_id``, so a membership
    row is only visible once its team exists in the bound enterprise — which is
    why seeding the team is the thing a membership test cannot skip.

    ``teams`` is unique on ``(enterprise_id, name)``; the name is derived from
    the team id, which is the table's PRIMARY KEY, so two names in one batch can
    only collide if two ids did. Idempotent per id.
    """
    from faultmaven.infrastructure.persistence.models import TeamModel

    enterprise_id = enterprise_id or DEFAULT_TEST_ENTERPRISE_ID
    await seed_default_enterprise(session)

    for team_id in team_ids:
        existing = await session.get(TeamModel, team_id)
        if existing is not None:
            continue
        session.add(
            TeamModel(
                team_id=team_id,
                enterprise_id=enterprise_id,
                name=f"Test Team {team_id}",
            )
        )
    await session.commit()


def install_org_autoseed(sync_session) -> None:
    """Auto-create the parent ENTERPRISE and organization rows a flush needs.

    Every tenanted table carries ``enterprise_id NOT NULL`` with an FK
    (ADR-017), and most carry a nullable ``organization_id`` FK beside it. This
    hook seeds whichever parents a pending object references, inside the same
    flush, so FK constraints succeed without churning each test to call
    ``seed_enterprises`` / ``seed_organizations`` by hand. Uses Core INSERT (not
    ``session.add``) so the rows materialize in the current transaction before
    the child INSERTs; objects added via ``session.add()`` inside
    ``before_flush`` defer to the next flush, which is too late to satisfy the
    FK.

    **The enterprise arm is seeded from the referenced ids, not only from the
    default.** Before ADR-017 the only enterprise a test could reference was the
    default one, so ensuring that single row was enough; now every tenanted
    object names an enterprise of its own choosing, and seeding only the default
    would fail the FK for every test that picks its own — which is most of them.

    NOTE: This hook only fires for ORM-mediated writes (via session flush).
    Tests that exercise raw-SQL repositories like ``SQLiteCaseRepository``
    bypass the ORM flush path; those tests should call ``seed_enterprises`` /
    ``seed_organizations`` explicitly before the first save, or wrap the case
    repository with the ``seed_orgs_for_repo`` helper.

    Call once per AsyncSession with `session.sync_session` as the argument.
    """
    from sqlalchemy import event, insert, select

    from faultmaven.infrastructure.persistence.models import (
        EnterpriseModel,
        OrganizationModel,
    )

    @event.listens_for(sync_session, "before_flush")
    def _seed_referenced_tenancy(session, flush_context, instances):
        enterprise_ids: set[str] = set()
        org_ids: set[str] = set()
        for obj in session.new:
            if not isinstance(obj, EnterpriseModel):
                eid = getattr(obj, "enterprise_id", None)
                if eid:
                    enterprise_ids.add(eid)
            if not isinstance(obj, OrganizationModel):
                oid = getattr(obj, "organization_id", None)
                if oid:
                    org_ids.add(oid)

        # An organization needs an enterprise to hang off, so the default is
        # required whenever one is being seeded.
        if org_ids:
            enterprise_ids.add(DEFAULT_TEST_ENTERPRISE_ID)

        if enterprise_ids:
            existing_enterprises = {
                row[0]
                for row in session.execute(
                    select(EnterpriseModel.enterprise_id).where(
                        EnterpriseModel.enterprise_id.in_(enterprise_ids)
                    )
                ).all()
            }
            missing_enterprises = enterprise_ids - existing_enterprises
            if missing_enterprises:
                session.execute(
                    insert(EnterpriseModel),
                    [
                        {
                            "enterprise_id": eid,
                            "name": f"Test Enterprise {eid}",
                            # The slug is unique among live rows, so it has to
                            # be derived from the id rather than shared.
                            "slug": eid,
                        }
                        for eid in sorted(missing_enterprises)
                    ],
                )

        if not org_ids:
            return
        existing = {
            row[0]
            for row in session.execute(
                select(OrganizationModel.organization_id).where(
                    OrganizationModel.organization_id.in_(org_ids)
                )
            ).all()
        }
        missing = org_ids - existing
        if missing:
            session.execute(
                insert(OrganizationModel),
                [
                    {
                        "organization_id": oid,
                        "enterprise_id": DEFAULT_TEST_ENTERPRISE_ID,
                        "name": f"Test Org {oid}",
                        "slug": oid,
                    }
                    for oid in sorted(missing)
                ],
            )


def generate_case_id() -> str:
    """Generate a valid case ID matching the pattern ^case_[a-f0-9]{12}$."""
    return f"case_{uuid4().hex[:12]}"


def generate_item_id() -> str:
    """Generate a valid knowledge item ID."""
    return f"ki_{uuid4().hex[:12]}"


def generate_org_id() -> str:
    """Generate a valid organization ID (BILLING attribution, ADR-017 D2)."""
    return f"org_{uuid4().hex[:12]}"


def generate_enterprise_id() -> str:
    """Generate a valid enterprise ID — the ISOLATION key (ADR-017 D1)."""
    return f"ent_{uuid4().hex[:12]}"


def generate_evidence_id() -> str:
    """Generate a valid evidence ID."""
    return f"ev_{uuid4().hex[:12]}"


def generate_user_id() -> str:
    """Generate a valid user ID."""
    return f"user_{uuid4().hex[:12]}"


#: The loopback names a test's own mock server listens on.
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


@contextmanager
def sockets_refused(*, own_loopback: bool = False) -> Iterator[None]:
    """Refuse every outbound connection for the block, by every connect path.

    ``socket.connect``, ``connect_ex``, ``socket.create_connection`` and
    ``socket.getaddrinfo`` (an HTTP client's attempt starts with name
    resolution) all raise. The patches live on a ``pytest.MonkeyPatch`` of
    their own, so a test's ``monkeypatch.undo()`` cannot lift them: #2023's
    review found test blocks on the test's own ``monkeypatch`` that an undo
    removed, letting a real provider reach a model server on the host.

    ``own_loopback`` admits a loopback connection to a port a socket in this
    process bound inside the block — a test's own mock server — and nothing
    else.

    Every refused attempt is recorded, and the block FAILS at exit if there was
    one: code under test may swallow the refusal (a provider error handler, a
    health probe), and an attempt is a defect whether or not it surfaced.
    """
    import socket

    import pytest

    patcher = pytest.MonkeyPatch()
    bound: set = set()
    attempts: List[str] = []
    real_bind = socket.socket.bind
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def own(address: Any) -> bool:
        return (
            own_loopback
            and isinstance(address, tuple)
            and len(address) >= 2
            and address[0] in _LOOPBACK
            and address[1] in bound
        )

    def refused(address: Any) -> ConnectionRefusedError:
        attempts.append(repr(address))
        return ConnectionRefusedError(
            111, f"network refused in tests (#1998): {address!r}"
        )

    def bind(self, address):
        real_bind(self, address)
        try:
            bound.add(self.getsockname()[1])
        except (OSError, IndexError, TypeError):
            pass

    def connect(self, address):
        if own(address):
            return real_connect(self, address)
        raise refused(address)

    def connect_ex(self, address):
        if own(address):
            return real_connect_ex(self, address)
        raise refused(address)

    def create_connection(address, *args, **kwargs):
        if own(address):
            return real_create_connection(address, *args, **kwargs)
        raise refused(address)

    def getaddrinfo(host, port, *args, **kwargs):
        if own_loopback and host in _LOOPBACK:
            return real_getaddrinfo(host, port, *args, **kwargs)
        attempts.append(f"getaddrinfo{(host, port)!r}")
        raise socket.gaierror(
            socket.EAI_NONAME, f"name resolution refused in tests (#1998): {host!r}"
        )

    if own_loopback:
        patcher.setattr(socket.socket, "bind", bind)
    patcher.setattr(socket.socket, "connect", connect)
    patcher.setattr(socket.socket, "connect_ex", connect_ex)
    patcher.setattr(socket, "create_connection", create_connection)
    patcher.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield
    finally:
        patcher.undo()
    assert not attempts, f"a test attempted network connections: {attempts}"


@contextmanager
def sanitize_pii_pinned(value: bool) -> Iterator[None]:
    """Pin ``SANITIZE_PII`` for the block, whatever the CI job exports.

    The Standalone job runs with ``SANITIZE_PII=false`` and the Cloud job with
    ``true`` (``ci-cd.yml``), so a test that INHERITS the flag tests a different
    thing in each job, and one that is only green under one of them looks like
    a pass in the other (#1661 shipped exactly that). Any test whose outcome
    depends on the flag pins it here: env plus the settings-singleton reset, on
    the way in and again on the way out, so the job's own value is restored for
    whatever runs next.
    """
    import pytest

    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("SANITIZE_PII", "true" if value else "false")
            reset_settings_singleton()
            assert get_live_settings().protection.sanitize_pii is value
            yield
    finally:
        reset_settings_singleton()


#: The pseudonym key :func:`regex_only_sanitizer` pins, so building one never
#: reads or writes a key file and never depends on the deployment mode.
TEST_PSEUDONYM_KEY = "title-test-pseudonym-key-0123456789abcdef"


async def record_nothing(_session) -> bool:
    """The ``record`` of an authored ``ingest_runbook`` whose caller writes no
    row of its own (#2396): it records success, so the ingest commits."""
    return True


def recording_ingest(session_factory, chunks: int = 3):
    """An ``ingest_runbook`` double for a caller under test (#2396): it runs the
    caller's ``record`` in one session and commits, as the completing
    transaction does, raising ``IngestNotRecorded`` when nothing was recorded."""
    from unittest.mock import AsyncMock

    from faultmaven.modules.knowledge.exceptions import IngestNotRecorded

    async def ingest(*, document_id, record, **_kwargs):
        async with session_factory() as session:
            if not await record(session):
                raise IngestNotRecorded(document_id)
            await session.commit()
        return chunks

    return AsyncMock(side_effect=ingest)


#: How long a test waits for a step a concurrent task may never reach (#3144).
ARRIVAL_BOUND_SECONDS = 60

_T = TypeVar("_T")


async def arrived(step: Awaitable[_T], task: asyncio.Task, what: str) -> _T:
    """``step``'s result, once it finishes before ``task`` ends, within
    ``ARRIVAL_BOUND_SECONDS`` (#3144). ``step`` is what the test waits for: an
    event's wait, or a call of its own that ``task`` may block. A task that
    ended first is reported as it ended: its error re-raised with a note
    naming ``what``, its cancellation, or its return. On the bound the step
    and the task are cancelled and awaited before the test fails, so neither
    holds a connection past it."""
    waiter = asyncio.ensure_future(step)
    done, _ = await asyncio.wait(
        {waiter, task},
        timeout=ARRIVAL_BOUND_SECONDS,
        return_when=asyncio.FIRST_COMPLETED,
    )
    if waiter in done:
        return waiter.result()
    waiter.cancel()
    if task not in done:
        task.cancel()
    await asyncio.gather(waiter, task, return_exceptions=True)
    if task not in done:
        pytest.fail(f"{what} never arrived within {ARRIVAL_BOUND_SECONDS} s")
    if task.cancelled():
        pytest.fail(f"{what} never arrived: the task was cancelled first")
    error = task.exception()
    if error is not None:
        error.add_note(f"{what} never arrived: the task raised first")
        raise error
    pytest.fail(f"{what} never arrived: the task returned {task.result()!r} first")


def regex_only_sanitizer(**env: str):
    """A real ``DataSanitizer`` that runs its regex patterns and never Presidio.

    Built from its own settings object — ``SKIP_SERVICE_CHECKS`` on (no health
    probe, so the analyzer is never available) and the pseudonym key pinned —
    under a scoped environment, so nothing leaks into the job's settings and
    the result is the same under both CI profiles. ``env`` adds variables for
    the build (``SANITIZE_PII``, ``PROTECTION_FAIL_OPEN``, ...): the sanitizer
    reads its posture from the settings it was built with.
    """
    import pytest

    from faultmaven.config.settings import FaultMavenSettings
    from faultmaven.infrastructure.security.redaction import DataSanitizer

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SKIP_SERVICE_CHECKS", "true")
        mp.setenv("REDACTION_PSEUDONYM_KEY", TEST_PSEUDONYM_KEY)
        for name, value in env.items():
            mp.setenv(name, value)
        settings = FaultMavenSettings()
    sanitizer = DataSanitizer(settings=settings)
    assert sanitizer.analyzer_available is False
    return sanitizer


def sanitizer_constructions(monkeypatch) -> List[Any]:
    """Every ``DataSanitizer`` constructed from here on, in order (#2235).

    Wraps the real class's ``__init__`` rather than replacing the class: the
    container's factory imports the name at call time, so a patched class
    would see its own construction and count 1 whatever else was built.
    """
    from faultmaven.infrastructure.security.redaction import DataSanitizer

    built: List[Any] = []
    real_init = DataSanitizer.__init__

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        built.append(self)

    monkeypatch.setattr(DataSanitizer, "__init__", __init__)
    return built


def make_org_knowledge_item(
    item_id: Optional[str] = None,
    enterprise_id: Optional[str] = None,
    organization_id: Optional[str] = None,
    title: str = "Sample Knowledge Item",
    content: str = "This is sample content for the knowledge item.",
    item_type: "Optional[KnowledgeItemType]" = None,
    category: Optional[str] = None,
    tags: Optional[List[str]] = None,
    embedding_vector: Optional[List[float]] = None,
    is_published: bool = True,
    view_count: int = 0,
    helpful_count: int = 0,
    not_helpful_count: int = 0,
    created_at: Optional[datetime] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> "KnowledgeItem":
    """Build a valid tenant-owned KnowledgeItem for repository-level tests.

    This is the single definition of a tenant-owned sample item. The repository
    unit tests, the integration suite and the benchmarks all construct through
    here, so a change to the model's tenancy invariants is made in one place
    rather than in three copies that can drift apart.

    ``enterprise_id`` is the ISOLATION key and is always set (ADR-017 D1);
    ``organization_id`` is BILLING attribution and defaults to absent, which is
    the ordinary state.

    Scope is TEAM, a tenant-owned tier:

    * GLOBAL is the organization-free platform tier (#770) and must NOT carry an
      ``organization_id`` (mirrors the ``knowledge_items_global_org_check``
      constraint). It is also the dataclass default, so an item built without
      an explicit scope but *with* an organization id fails construction
      outright.
    * PERSONAL would require an ``owner_id`` backed by a real ``users`` row
      under the FK-on fixtures.

    Suites whose subject *is* the scope rule construct ``KnowledgeItem``
    directly and vary scope themselves — the model's own contract tests
    (``tests/unit/models/test_knowledge_item.py``) and the inventory
    visibility tests (``tests/unit/modules/knowledge/test_documents_inventory.py``).
    They must not route through this helper, which pins one scope by design.

    The knowledge model is imported here rather than at module scope. This
    module is imported by 21 test modules, most of them only for the
    ``generate_*_id`` helpers, and ``faultmaven.modules.knowledge``'s package
    ``__init__`` eagerly pulls in the FastAPI routes and the service layer:
    importing it at module scope took ``import tests.utils`` from 0.40s /
    334 modules to 18.00s / 5472 modules, and dragged in torch. ``item_type``
    defaults to None for the same reason — evaluating the enum member in the
    signature would force the import at def time.
    """
    from faultmaven.modules.knowledge.domain.models.knowledge_item import (
        KnowledgeItem,
        KnowledgeItemType,
    )
    from faultmaven.modules.knowledge.taxonomy import KnowledgeScope

    if item_type is None:
        item_type = KnowledgeItemType.TROUBLESHOOTING_GUIDE

    return KnowledgeItem(
        item_id=item_id or generate_item_id(),
        enterprise_id=enterprise_id or generate_org_id(),
        organization_id=organization_id,
        scope=KnowledgeScope.TEAM,
        title=title,
        content=content,
        item_type=item_type,
        category=category,
        tags=tags or [],
        embedding_vector=embedding_vector,
        is_published=is_published,
        view_count=view_count,
        helpful_count=helpful_count,
        not_helpful_count=not_helpful_count,
        created_at=created_at or datetime.now(timezone.utc),
        metadata=metadata,
    )


def terminal_verdict(*evidence_ids: str) -> Dict[str, Any]:
    """Root-node metadata for a verdict marked terminal, citing its basis:
    the causal_evidence rows of the case that show why the root arose (#2036
    D6), which a post-fix cause re-check confirms the cause through (#2557).
    In the product chain emission refuses a citation that is not a row of
    the case, so a fixture cites real rows and never a placeholder."""
    if not evidence_ids:
        raise ValueError("a terminal verdict cites the rows it rests on (D6)")
    return {"root_terminal": True, "root_terminal_evidence_ids": list(evidence_ids)}


def mechanism_verdict(*evidence_ids: str) -> Dict[str, Any]:
    """Root-node metadata for a verdict that a mechanism produces the root's
    state again (``root_terminal`` false), citing the causal_evidence rows
    that show it: the one thing that holds a validated root from being the
    identified cause (#2036, #3382). An uncited false is refused, so a
    fixture cites real rows."""
    if not evidence_ids:
        raise ValueError("a held verdict cites the rows that show the mechanism")
    return {"root_terminal": False, "root_terminal_evidence_ids": list(evidence_ids)}


def bridge_flat_hypotheses_to_graph(case) -> None:
    """Test helper: project a case's flat hypotheses into degenerate root->D
    chains (the retired Option-1 bridge, removed from production in PR B2c).

    Each not-yet-chained ``Hypothesis`` becomes a ROOT node (the hypothesis
    statement) -> the single PROBLEM node ``D``, carrying the hypothesis's
    evidence on the root and left ``CANDIDATE``. Idempotent; no-op until a
    problem statement exists to anchor ``D``. Kept here (not in production) as a
    compact way to stand up a known degenerate-chain graph for engine-lane tests
    (promote/demote) and the orphan-resolution stub path. Heavy imports are
    deferred so importing this module stays cheap for non-graph tests.
    """
    from faultmaven.core.investigation.causal_graph.ingestion import seed_problem_node
    from faultmaven.modules.case.contracts import (
        CausalEdge,
        CausalNode,
        EvidenceStance,
        NodeEvidenceLink,
        NodeType,
    )

    problem_node = seed_problem_node(case)
    if problem_node is None:
        return  # nothing to anchor on yet
    d_id = problem_node.node_id

    for hyp in case.hypotheses.values():
        if hyp.root_node_id:
            continue
        supports = [
            link.evidence_id
            for link in hyp.evidence_links
            if link.stance == EvidenceStance.SUPPORTS
        ]
        root = CausalNode(
            statement=hyp.statement[:500],
            node_type=NodeType.ROOT,
            # The bridged chain is the hypothesis's whole cause: its root is
            # terminal (the why-stopping verdict, #2036), citing the rows that
            # support it (D6); with none it has no verdict yet.
            metadata=terminal_verdict(*supports) if supports else {},
            category=hyp.category,
            generated_at_turn=hyp.generated_at_turn,
            evidence_links=[
                NodeEvidenceLink(
                    evidence_id=link.evidence_id,
                    stance=link.stance,
                    reasoning=link.reasoning,
                    stance_confidence=link.stance_confidence,
                )
                for link in hyp.evidence_links
            ],
        )
        case.causal_nodes[root.node_id] = root
        case.causal_edges.append(
            CausalEdge(
                cause_node_id=root.node_id,
                effect_node_id=d_id,
                created_at_turn=hyp.generated_at_turn,
            )
        )
        hyp.root_node_id = root.node_id
        hyp.path = [root.node_id, d_id]


class InMemoryRevocationStore(SequentialRevocationState, ITokenRevocationStore):
    """In-memory implementation of the full token-revocation contract.

    Records what production Redis would: revoked JTIs with their TTLs, and
    per-user revocation watermarks. Tests may inspect ``revoked`` and
    ``user_watermarks`` directly.

    It honours no TTL: the reads ignore the stored TTL, so an entry never
    expires here. The deadline rule ``TestEntriesStopRevokingAtTheirDeadline``
    pins is not observable through this double. A test that needs an entry to
    expire must use a real store, as ``test_revocation_store_contract.py`` does.

    Subclasses ``ITokenRevocationStore`` on purpose. The #767 bug was a store
    that silently did not implement the interface — the resulting
    AttributeError was swallowed by the then fail-open request-path check — so
    a duck-typed double is exactly the shape to avoid here: adding an interface
    method must break these tests loudly at instantiation instead of quietly
    reading as "not revoked". The check fails closed since #1478 and does NOT
    classify an ``AttributeError`` as a store read failure, so the symptom
    would now be an opaque refusal rather than a silent one — still worth
    catching at construction.
    """

    def __init__(self) -> None:
        self.revoked: dict[str, int] = {}
        self.claimed: set[str] = set()
        self.user_watermarks: dict[str, tuple[float, int]] = {}

    async def add_revoked_token(self, jti: str, ttl: int) -> None:
        # Never shortens an entry (#2764), as the production stores.
        self.revoked[jti] = max(ttl, self.revoked.get(jti, 0))

    async def is_revoked(self, jti: str) -> bool:
        return jti in self.revoked

    async def claim_token(self, jti: str, ttl: int) -> RefreshClaim:
        # No await between the read and the write: atomic on one event loop.
        if jti in self.claimed:
            return RefreshClaim.ALREADY_REDEEMED
        if jti in self.revoked:
            return RefreshClaim.REVOKED
        self.revoked[jti] = ttl
        self.claimed.add(jti)
        return RefreshClaim.CLAIMED

    async def revoke_user_tokens_before(
        self, user_id: str, revoked_at: float, ttl: int, *, sweep: bool = True
    ) -> None:
        # Kept only above the new value and within the window ahead of the
        # later of it and the clock (#2050), as the production stores keep it.
        stored = self.user_watermarks.get(user_id, (revoked_at, ttl))[0]
        bound = (
            max(revoked_at, time.time()) + REVOCATION_MONOTONE_WINDOW.total_seconds()
        )
        if not revoked_at < stored <= bound:
            stored = revoked_at
        self.user_watermarks[user_id] = (stored, ttl)

    async def is_user_revoked(self, user_id: str, basis: RevocationBasis) -> bool:
        # The production rule itself, so the double cannot diverge from it.
        entry = self.user_watermarks.get(user_id)
        return entry is not None and _watermark_covers(entry[0], basis)

    async def cleanup_expired(self) -> int:
        return 0

    async def count_user_watermarks(self) -> int:
        return len(self.user_watermarks)


async def asgi_request(app, method: str, path: str, **kwargs):
    """Issue one request against an ASGI app over httpx's in-process transport.

    Used by the API-layer regression modules instead of
    ``fastapi.testclient.TestClient``, which creates a fresh event loop per
    request; async fakeredis-backed infrastructure elsewhere in this suite then
    raises "bound to a different event loop", surfacing as a confusing
    unrelated error rather than as the behaviour under test.

    (Multipart uploads are the documented exception — TESTING_STANDARDS.md
    calls for ``TestClient`` there.)
    """
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


# ---------------------------------------------------------------------------
# JWT forging for AuthService verification tests (#853)
# ---------------------------------------------------------------------------
#
# ``AuthService`` mints nothing. It used to carry a second, independent signing
# surface — ``generate_access_token`` / ``generate_refresh_token`` /
# ``generate_token_pair`` — that took a subject id and an ``organization_id``
# string and signed them verbatim, bypassing ``resolve_enterprise_claim``
# (#850). It reached no route and was removed in #853; ``IJWTTokenGenerator`` is
# the one mint path.
#
# Its verification, revocation and identity-extraction half is very much alive
# (the auth middleware, the tenant binder and the optional-auth dependency all
# call it), and testing it needs tokens whose claims the test controls —
# including claims no legitimate mint would ever emit. These helpers forge such
# tokens directly, in test code, signed with whatever key the service under test
# verifies against.
#
# They are deliberately NOT a mint: they are unreachable from production, take no
# account object, and make no claim to be safe. Nothing in ``faultmaven/`` may
# call them. A production caller that needs a token uses ``IJWTTokenGenerator``.
#
# **They MUST mirror the claim set the live generators emit.** A forger is a
# stand-in for production, and a stand-in that emits a shape production never
# emits makes every test built on it agree about a token no deployment will ever
# see. The concrete trap this rule exists for: the removed mint emitted
# ``permissions`` and `AuthenticatedUser.from_jwt_claims` reads ``permissions``,
# but both live generators emit ``scopes`` and no ``permissions`` at all — so in
# production ``AuthenticatedUser.permissions`` is always ``[]``. Forging
# ``permissions`` would keep any check that read that field green in every test
# and denying every real caller in production.
# `test_token_forger_shape_parity.py` pins the key sets equal; keep both in step.


#: The scopes both live generators put in every access token, verbatim
#: (`jwt_token_generator.py`, HS256 and RS256 `generate_access_token`).
LIVE_ACCESS_TOKEN_SCOPES = [
    "openid",
    "profile",
    "email",
    "cases:read",
    "cases:write",
    "knowledge:read",
]


def sign_claims_for(auth_service, claims: Dict[str, Any]) -> str:
    """Sign an arbitrary claim dict with the key ``auth_service`` verifies with.

    Mirrors the service's own key selection (RS256 private key when configured,
    otherwise the HS256 secret) so a forged token passes signature validation
    and the test can exercise what comes after it.
    """
    import jwt as _jwt

    algorithm = auth_service._algorithm
    if algorithm == "RS256" and auth_service._private_key:
        key = auth_service._private_key
    else:
        key = auth_service._settings.security.jwt_secret_key.get_secret_value()
    return _jwt.encode(claims, key, algorithm=algorithm)


def forge_access_token(
    auth_service,
    *,
    user_id: str,
    enterprise_id: str,
    organization_id: Optional[str] = None,
    email: str,
    roles: List[str],
    username: Optional[str] = None,
    auth_mode: Optional[str] = None,
    scopes: Optional[List[str]] = None,
    expires_in_minutes: Optional[int] = None,
) -> str:
    """Forge an access token ``auth_service.verify_token`` accepts.

    The claim set is the live generators' access payload, key for key. There is
    deliberately **no** ``permissions`` claim and deliberately **is** a ``scopes``
    one: that is what production emits, so that is what tests must see.

    ``auth_mode`` follows the same split the generators hardcode — the HS256
    generator is the local one and stamps ``"local"``, the RS256 generator is the
    OAuth one and stamps ``"oauth"`` — derived here from the algorithm the
    service verifies with. ``username`` defaults to ``user_id``; the live mint
    takes ``user.username``, so pass it explicitly when a test reads that claim.

    Unlike the live mint, the tenancy claims are whatever the caller passes:
    forging exists to control claims, including ones
    ``resolve_enterprise_claim`` would never produce.

    The two claims follow the live mint's SHAPE, though, because a forger whose
    shape drifts stops testing the thing it stands in for (``ADR-017``, and
    ``test_token_forger_shape_parity``): ``enterprise_id`` — the isolation claim
    the binder refuses a token without — is required, and ``organization_id`` —
    billing attribution — is OMITTED when it is falsy, because absence is how
    "this account is in no organization" is spelled. Pass ``organization_id=""``
    and you still get no claim; to forge a token carrying an *empty* claim, use
    ``sign_claims_for`` directly and say so.
    """
    from datetime import timedelta

    if expires_in_minutes is None:
        expires_in_minutes = auth_service._settings.auth.jwt_access_token_expire_minutes
    if auth_mode is None:
        auth_mode = "oauth" if auth_service._algorithm == "RS256" else "local"

    now = datetime.now(timezone.utc)
    tenancy = {"enterprise_id": enterprise_id}
    if organization_id:
        tenancy["organization_id"] = organization_id
    return sign_claims_for(
        auth_service,
        {
            "sub": user_id,
            "username": user_id if username is None else username,
            "email": email,
            **tenancy,
            "roles": roles,
            "scopes": (
                list(LIVE_ACCESS_TOKEN_SCOPES) if scopes is None else list(scopes)
            ),
            "exp": int((now + timedelta(minutes=expires_in_minutes)).timestamp()),
            "iat": int(now.timestamp()),
            REVOCATION_BASIS_CLAIM: now.timestamp(),
            "iss": auth_service._settings.security.jwt_issuer,
            "aud": auth_service._settings.security.jwt_audience,
            "jti": str(uuid4()),
            "type": "access",
            "auth_mode": auth_mode,
        },
    )


def forge_refresh_token(
    auth_service,
    *,
    user_id: str,
    enterprise_id: str,
    organization_id: Optional[str] = None,
    expires_in_days: Optional[int] = None,
) -> str:
    """Forge a refresh token ``auth_service.verify_token`` accepts.

    Same tenancy shape as :func:`forge_access_token`, for the same reason: both
    live generators put BOTH claims in the refresh payload as well, so a rotation
    forged without them tests a chain production never mints.
    """
    from datetime import timedelta

    if expires_in_days is None:
        expires_in_days = auth_service._settings.auth.jwt_refresh_token_expire_days

    now = datetime.now(timezone.utc)
    tenancy = {"enterprise_id": enterprise_id}
    if organization_id:
        tenancy["organization_id"] = organization_id
    return sign_claims_for(
        auth_service,
        {
            "sub": user_id,
            **tenancy,
            "iss": auth_service._settings.security.jwt_issuer,
            "aud": auth_service._settings.security.jwt_audience,
            "iat": int(now.timestamp()),
            REVOCATION_BASIS_CLAIM: now.timestamp(),
            "exp": int((now + timedelta(days=expires_in_days)).timestamp()),
            "jti": str(uuid4()),
            "type": "refresh",
        },
    )


def request_with_authorization(authorization: Optional[str] = None) -> "Request":
    """A real ``Request`` carrying (or omitting) an ``Authorization`` header.

    The auth and tenant dependencies read the header off the request rather
    than declaring it as a ``Header(...)`` parameter — declaring it made
    FastAPI attach a 422 response to every operation that depends on them,
    including ones with no parameters at all (#880 residual). Tests that
    exercise those dependencies directly therefore need a request object, and
    building a genuine one keeps them honest: a stand-in with a ``.headers``
    dict would pass even if the production code started relying on something
    else the real type provides.
    """
    from starlette.requests import Request

    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": headers,
        }
    )


class InMemorySessionStore(ISessionStore):
    """A loop-free, dict-backed ``ISessionStore`` for the real
    ``AuthSessionService``, where a Redis client cannot go (#1855).

    A FakeRedis client binds to the first event loop that touches it, so a
    module-scoped app, or a test that calls ``asyncio.run`` per step, cannot
    share one. Sessions are held as copies, as Redis holds bytes, and one past
    its ``expires_at`` reads as gone, as Redis drops a key whose TTL lapsed.
    ``mutate_session`` reads and writes with no ``await`` between, so it
    compares and writes in one step. ``test_contract_signature_conformance.py``
    holds every method to ``RedisSessionStore``'s signature. The plain keys
    (``get``/``set``) are a namespace apart; what nothing here drives raises.
    """

    def __init__(self, session_ttl_seconds: int = 1800):
        self.session_ttl_seconds = session_ttl_seconds
        self.sessions: Dict[str, SessionContext] = {}
        self.values: Dict[str, Any] = {}
        self.client_index: Dict[tuple, str] = {}

    def _live(self, session_id: str) -> Optional[SessionContext]:
        session = self.sessions.get(session_id)
        expires_at = session and session.expires_at
        if expires_at and datetime.now(timezone.utc) > expires_at:
            del self.sessions[session_id]
            return None
        return session and session.model_copy(deep=True)

    def _write(self, session_id: str, session: SessionContext) -> None:
        session.expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=self.session_ttl_seconds
        )
        self.sessions[session_id] = session.model_copy(deep=True)

    async def get_session(self, session_id, validate=True):
        return self._live(session_id)

    async def save(self, session):
        self._write(session.session_id, session)

    async def mutate_session(self, session_id, mutate):
        current = self._live(session_id)
        written = mutate(current) if current else None
        if written:
            self._write(session_id, written)
        return written

    async def delete_session(self, session_id):
        return self.sessions.pop(session_id, None) is not None

    async def list_sessions(self, user_id):
        live = (self._live(session_id) for session_id in list(self.sessions))
        mine = [s for s in live if s and s.user_id == user_id]
        return sorted(mine, key=lambda s: s.created_at)

    async def find_by_user_and_client(self, user_id, client_id):
        return self.client_index.get((user_id, client_id))

    async def index_session_by_client(self, user_id, client_id, session_id, ttl):
        self.client_index[(user_id, client_id)] = session_id

    async def remove_client_index(self, user_id, client_id):
        self.client_index.pop((user_id, client_id), None)

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ttl=None):
        self.values[key] = value

    async def delete(self, key):
        return self.values.pop(key, None) is not None

    async def exists(self, key):
        return key in self.values

    async def extend_ttl(self, key, ttl=None):
        raise NotImplementedError("InMemorySessionStore does not model TTLs")

    async def increment_counter(self, key, ttl=None):
        raise NotImplementedError("InMemorySessionStore does not model counters")

    async def delete_keys_holding(self, match, value):
        raise NotImplementedError("InMemorySessionStore does not model key scans")


def in_memory_session_service():
    """The real ``AuthSessionService`` over an ``InMemorySessionStore``."""
    from faultmaven.modules.auth.domain.services.auth_session_service import (
        AuthSessionService,
    )

    return AuthSessionService(session_store=InMemorySessionStore())


def uncomposed_auth_service():
    """The ``AuthService`` for an app a test serves without composing it.

    Composition publishes ``app.state.auth_service``. An app built in a test, or
    served without its lifespan, has none, and ``get_auth_service`` then
    refuses every request with 503 instead of building a stand-in per request
    (#2103); the tenant binder is a global dependency, so that is every route.
    This is the service the stand-in built: from the current settings, with no
    revocation store.
    """
    from faultmaven.modules.auth.domain.services.auth_service import AuthService

    return AuthService()


class TokenIsAccountAuthService:
    """An ``auth_service`` for limiter tests: the bearer token is the account.

    ``verify_token`` returns ``{"sub": token}``, plus a ``service_channel`` for a
    token in ``slack``. A token starting ``invalid`` is refused as the real
    service refuses one.
    """

    def __init__(self, slack=()):
        self._slack = frozenset(slack)

    def verify_token(self, token: str, token_type: str = "access"):
        from faultmaven.modules.auth.domain.services.auth_service import (
            AuthenticationError,
        )

        if token.startswith("invalid"):
            raise AuthenticationError("Invalid token", error_code="INVALID_TOKEN")
        claims = {"sub": token, "type": token_type}
        if token in self._slack:
            claims["service_channel"] = "slack"
        return claims


def log_field(record, name):
    """Read a structured field off a captured log record, wherever this stack put it.

    Fields passed to a structlog logger arrive as keys of the event dict in
    ``record.msg``; fields passed to a plain stdlib logger via ``extra`` arrive
    as record attributes. Checking only one of the two silently finds nothing
    and turns an assertion into a tautology.
    """
    if isinstance(record.msg, dict) and name in record.msg:
        return record.msg[name]
    return record.__dict__.get(name)


class _AnyGeneration:
    """Equal to every non-empty generation: what :func:`admit_every_parent`
    maps each parent to."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and bool(other)

    def __hash__(self) -> int:
        return 0


#: The generation a fixture chunk carries when the test is not about it (#2388).
TEST_GENERATION = "7e57" * 8


class _AnyRow:
    """Admits any generation and, having no row, leaves a chunk its own labels."""

    generation = _AnyGeneration()

    def labelled(self, metadata) -> dict:
        return dict(metadata)


async def admit_every_parent(parent_ids) -> dict:
    """A KB ``admit`` callback (``AdmitParents``) that admits every parent, at
    whatever generation its chunk carries (a chunk with none is still dropped).

    For a test of something other than row-checked retrieval (#2397): a filter,
    a ranking, an embedder fault. The admission check itself is pinned by
    ``tests/integration/modules/knowledge/test_row_checked_retrieval_2397.py``
    and ``test_vector_generation_2388.py``.
    """
    return {parent: _AnyRow() for parent in parent_ids}
