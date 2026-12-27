"""The case data routes that never did anything are not served (#3564).

``GET /cases/{case_id}/data`` answered an empty list for a case with files, the
read of one item answered an invented record, and the ``DELETE`` answered 204
and deleted nothing. The two POSTs answered 410.
"""

import json
from pathlib import Path

import pytest

from faultmaven.api.route_enumeration import iter_served_routes

pytestmark = pytest.mark.integration

REMOVED = {
    ("GET", "/api/v1/cases/{case_id}/data"),
    ("POST", "/api/v1/cases/{case_id}/data"),
    ("GET", "/api/v1/cases/{case_id}/data/{data_id}"),
    ("DELETE", "/api/v1/cases/{case_id}/data/{data_id}"),
    ("POST", "/api/v1/cases/{case_id}/queries"),
}

#: What replaced them, so an empty table cannot pass.
SERVED_INSTEAD = {
    ("GET", "/api/v1/cases/{case_id}/uploaded-files"),
    ("GET", "/api/v1/cases/{case_id}/uploaded-files/{file_id}"),
    ("POST", "/api/v1/cases/{case_id}/turns"),
}

CONTRACT = Path(__file__).resolve().parents[3] / "docs/reference/api/openapi.json"


def test_the_app_does_not_serve_them():
    from faultmaven.main import app

    served = {
        (method, route.path)
        for route in iter_served_routes(app)
        for method in route.methods
    }

    assert served & REMOVED == set()
    assert SERVED_INSTEAD <= served


def test_the_contract_does_not_publish_them():
    published = {
        (method.upper(), path)
        for path, item in json.loads(CONTRACT.read_text())["paths"].items()
        for method in item
    }

    assert published & REMOVED == set()
    assert SERVED_INSTEAD <= published
