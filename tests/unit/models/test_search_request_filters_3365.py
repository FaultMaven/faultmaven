"""``SearchRequest.filters`` holds string values only (#3365)."""

import pytest
from pydantic import ValidationError

from faultmaven.models.common import SearchRequest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "value",
    [["runbook"], [["runbook"]], {"$in": ["runbook"]}, 7, 1.5, True, None],
    ids=["list", "nested-list", "dict", "int", "float", "bool", "null"],
)
def test_a_non_string_filter_value_is_refused(value):
    with pytest.raises(ValidationError):
        SearchRequest(query="disk full", filters={"document_type": value})


def test_string_filter_values_are_accepted():
    request = SearchRequest(
        query="disk full", filters={"document_type": "runbook", "category": "db"}
    )

    assert request.filters == {"document_type": "runbook", "category": "db"}


def test_filters_may_be_omitted():
    assert SearchRequest(query="disk full").filters is None
