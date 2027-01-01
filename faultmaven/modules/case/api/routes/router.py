"""Aggregate case-API router (fm#1707).

Includes every sub-router in this package, in the same order the routes were
registered on the single ``case/api/routes.py`` router before the split, so
the served route table and ``openapi.json`` are unchanged (A6). This module
carries no prefix of its own: each sub-router already declares
``APIRouter(prefix="/cases", tags=["cases"])`` (FastAPI 0.136 raises "Prefix
and path cannot be both empty" if the prefix sat only here, because
``create_case``/``list_cases`` register on path ``""``).
"""

from fastapi import APIRouter, Depends

from faultmaven.api.middleware.idempotency import declare_replay_case_from_path
from faultmaven.modules.case.api.routes.cases import router as cases_router
from faultmaven.modules.case.api.routes.conversation import (
    router as conversation_router,
)
from faultmaven.modules.case.api.routes.driver import router as driver_router
from faultmaven.modules.case.api.routes.evidence import router as evidence_router
from faultmaven.modules.case.api.routes.reports import router as reports_router
from faultmaven.modules.case.api.routes.runbook_use import router as runbook_use_router
from faultmaven.modules.case.api.routes.sharing import router as sharing_router

# A keyed POST's cached answer is indexed by the case its path names, so the
# case delete erases it (#2624).
router = APIRouter(dependencies=[Depends(declare_replay_case_from_path)])
router.include_router(cases_router)
router.include_router(conversation_router)
router.include_router(reports_router)
router.include_router(evidence_router)
router.include_router(sharing_router)
router.include_router(driver_router)
router.include_router(runbook_use_router)
