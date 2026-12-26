"""Enterprise Repository - SQLAlchemy ORM Implementation.

Implements IEnterpriseRepository for the top-tier tenant (Enterprise),
which owns SSO/SAML config, billing, plan tier, and contains
organizations.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from faultmaven.infrastructure.persistence.models import EnterpriseModel
from faultmaven.models.interfaces_user import (
    Enterprise,
    EnterprisePlanTier,
    IEnterpriseRepository,
)

logger = logging.getLogger(__name__)


def _parse_settings(raw) -> dict:
    """Parse settings from DB (TEXT in SQLite, JSONB in PostgreSQL)."""
    if isinstance(raw, str):
        return json.loads(raw) if raw else {}
    if raw is None:
        return {}
    return raw


def _folded_domain(domain):
    """The domain as it is STORED: case-folded, or ``None``.

    ``enterprises.domain``'s uniqueness is on the raw column, and only the
    get-or-create writer folded — so ``Acme.com`` and ``acme.com`` were two
    enterprises for one company, each invisible to the other's sign-ups, and
    the second one is the shape a hand-written admin write produces. A domain is
    case-insensitive; folding it on every write is what makes the column mean
    what the index enforces.
    """
    if not domain:
        return None
    return domain.casefold()


def _serialize_settings(settings: dict) -> str:
    """Serialize settings dict for JsonBlob (TEXT on SQLite, JSONB on PG)."""
    return json.dumps(settings or {})


def _model_to_domain(model: EnterpriseModel) -> Enterprise:
    return Enterprise(
        enterprise_id=model.enterprise_id,
        name=model.name,
        slug=model.slug,
        plan_tier=EnterprisePlanTier(model.plan_tier),
        max_members=model.max_members,
        max_cases=model.max_cases,
        billing_email=model.billing_email,
        domain=model.domain,
        settings=_parse_settings(model.settings),
        created_at=model.created_at,
        updated_at=model.updated_at,
        deleted_at=model.deleted_at,
    )


class PostgreSQLEnterpriseRepository(IEnterpriseRepository):
    """SQLAlchemy ORM enterprise repository.

    Despite the name, works with both SQLite and PostgreSQL via the
    SQLAlchemy abstraction (matches the convention used by
    PostgreSQLOrganizationRepository / PostgreSQLUserRepository).
    """

    def __init__(self, db_session: AsyncSession):
        self.db = db_session

    async def create_enterprise(self, enterprise: Enterprise) -> Enterprise:
        model = EnterpriseModel(
            enterprise_id=enterprise.enterprise_id,
            name=enterprise.name,
            slug=enterprise.slug,
            plan_tier=enterprise.plan_tier.value,
            max_members=enterprise.max_members,
            max_cases=enterprise.max_cases,
            billing_email=enterprise.billing_email,
            domain=_folded_domain(enterprise.domain),
            settings=_serialize_settings(enterprise.settings),
            created_at=enterprise.created_at,
            updated_at=enterprise.updated_at,
        )
        self.db.add(model)
        await self.db.commit()
        logger.info(
            "Created enterprise: %s (%s)",
            enterprise.enterprise_id,
            enterprise.name,
        )
        return enterprise

    async def get_enterprise(self, enterprise_id: str) -> Optional[Enterprise]:
        stmt = select(EnterpriseModel).where(
            EnterpriseModel.enterprise_id == enterprise_id,
            EnterpriseModel.deleted_at.is_(None),
        )
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return _model_to_domain(model) if model else None

    async def get_enterprise_by_slug(self, slug: str) -> Optional[Enterprise]:
        """LIVE rows only, through the shared lookup — see ``tenant_bootstrap``."""
        from faultmaven.infrastructure.persistence.tenant_bootstrap import (
            find_live_enterprise_by_slug,
        )

        model = await find_live_enterprise_by_slug(self.db, slug)
        return _model_to_domain(model) if model else None

    async def find_live_by_domain(self, domain: str) -> Optional[Enterprise]:
        """See :meth:`IEnterpriseRepository.find_live_by_domain`."""
        if not domain:
            return None
        stmt = select(EnterpriseModel).where(
            EnterpriseModel.domain == domain.casefold(),
            EnterpriseModel.deleted_at.is_(None),
        )
        result = await self.db.execute(stmt)
        model = result.scalar_one_or_none()
        return _model_to_domain(model) if model else None

    async def get_or_create_for_domain(
        self, *, domain: str, name: str, slug: str
    ) -> Enterprise:
        """See :meth:`IEnterpriseRepository.get_or_create_for_domain`.

        Delegates the row rule to ``tenant_bootstrap`` — the module that owns
        what "already exists" means for every tenant row — rather than carrying
        a second copy of the live-rows-only predicate here.
        """
        from faultmaven.infrastructure.persistence.tenant_bootstrap import (
            get_or_create_enterprise_for_domain,
        )

        try:
            model, _ = await get_or_create_enterprise_for_domain(
                self.db, domain=domain, name=name, slug=slug
            )
            await self.db.commit()
        except IntegrityError:
            # A simultaneous sign-up from the domain may have created it. The live
            # row says so, never the driver's text.
            await self.db.rollback()
            winner = await self.find_live_by_domain(domain)
            if winner is None:
                raise
            return winner
        return _model_to_domain(model)

    async def update_enterprise(self, enterprise: Enterprise) -> bool:
        enterprise.updated_at = datetime.now(timezone.utc)
        stmt = (
            update(EnterpriseModel)
            .where(
                EnterpriseModel.enterprise_id == enterprise.enterprise_id,
                EnterpriseModel.deleted_at.is_(None),
            )
            .values(
                name=enterprise.name,
                slug=enterprise.slug,
                plan_tier=enterprise.plan_tier.value,
                max_members=enterprise.max_members,
                max_cases=enterprise.max_cases,
                billing_email=enterprise.billing_email,
                domain=_folded_domain(enterprise.domain),
                settings=_serialize_settings(enterprise.settings),
                updated_at=enterprise.updated_at,
            )
        )
        result = await self.db.execute(stmt)
        await self.db.commit()
        return (result.rowcount or 0) > 0
