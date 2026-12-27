"""The case data routes that never did anything are not served (#3564).

``GET /cases/{case_id}/data`` answered an empty list for a case with files, the
read of one item answered an invented record, and the ``DELETE`` answered 204
and deleted nothing. The two POSTs answered 410.
"""

import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from faultmaven.api.v1.auth_dependencies import require_authentication
from faultmaven.modules.case.api.routes.router import router as case_router

pytestmark = pytest.mark.integration

REMOVED = [
    ("GET", "/api/v1/cases/{case_id}/data"),
    ("POST", "/api/v1/cases/{case_id}/data"),
    ("GET", "/api/v1/cases/{case_id}/data/{data_id}"),
    ("DELETE", "/api/v1/cases/{case_id}/data/{data_id}"),
    ("POST", "/api/v1/cases/{case_id}/queries"),
]

#: What replaced them. A served one refuses an anonymous caller with 401, so a
#: 404 below is an absent route, not an unmounted router.
SERVED_INSTEAD = [
    ("GET", "/api/v1/cases/{case_id}/uploaded-files"),
    ("GET", "/api/v1/cases/{case_id}/uploaded-files/{file_id}"),
    ("POST", "/api/v1/cases/{case_id}/turns"),
]

CONTRACT = Path(__file__).resolve().parents[3] / "docs/reference/api/openapi.json"


def _refuse():
    raise HTTPException(status_code=401)


@pytest.mark.parametrize(
    "method,path,status",
    [(*operation, 404) for operation in REMOVED]
    + [(*operation, 401) for operation in SERVED_INSTEAD],
)
async def test_an_anonymous_call_finds_no_route(method, path, status):
    app = FastAPI()
    app.include_router(case_router, prefix="/api/v1")
    app.dependency_overrides[require_authentication] = _refuse
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.request(method, path)

    assert response.status_code == status, response.text


def test_the_contract_does_not_publish_them():
    published = {
        (method.upper(), path)
        for path, item in json.loads(CONTRACT.read_text())["paths"].items()
        for method in item
    }

    assert published.isdisjoint(REMOVED)
    assert published.issuperset(SERVED_INSTEAD)
