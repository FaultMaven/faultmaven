"""An over-long runbook refusal leads with its security findings (#3016).

Invariant: ``validate_content`` lists the security findings before every
other, and the upload 422's message carries as many whole findings as fit
within ``MAX_DETAIL_CHARS`` (prefix, separators and suffix counted), ending a
cut with how many it left out and what to do again: upload, or save on an
edit. A message within the bound is unchanged.

Mutation: run ``_validate_security`` last again and the order tests fail;
join every error into the message again and the bound tests fail.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from faultmaven.api.exception_handlers import MAX_DETAIL_CHARS
from faultmaven.modules.knowledge.api import routes
from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    RunbookValidator,
    enforce_runbook_quality,
)
from faultmaven.modules.knowledge.exceptions import RunbookQualityError
from tests.unit.modules.knowledge.test_runbook_body_refused_not_rewritten_2012 import (  # noqa: E501
    _body_with,
    _client,
)

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]

PREFIX = "Runbook does not meet quality standards"
CREDENTIAL = (
    f"Security: hardcoded credential: a password on line {_body_with('')[1]} "
    "(PASSWORD). Replace it with a placeholder such as <PASSWORD>, and rotate the "
    "credential."
)
_SUFFIX_RE = re.compile(
    r" … and (\d+) more (findings?); fix these and upload again to see the rest\.$"
)
#: Thirty findings of 100 characters: past the bound on any route.
_MANY = [f"Finding {i:02d}: " + "x" * 88 for i in range(30)]


def _long_body() -> str:
    """A credential in Step 1 and 24 causes missing their sub-fields: about
    70 findings, four times the bound."""
    body, _ = _body_with('password = "hunter2-prod"')
    causes = "".join(
        f"\n### Cause {c}: Broken {c}\n**Statement:** x\n"
        for c in "BCDEFGHIJKLMNOPQRSTUVWXY"
    )
    return body.replace("### Cause Z", causes + "\n### Cause Z", 1)


def _message(errors: list[str]) -> str:
    return routes.runbook_quality_detail(RunbookQualityError(errors, []))["message"]


def _assert_whole_findings(message: str, errors: list[str]) -> int:
    """The message is the prefix, the first k findings whole, and the suffix
    naming the rest; returns k."""
    cut = _SUFFIX_RE.search(message)
    assert cut, message[-200:]
    shown = message[: cut.start()]
    prefixes = [
        PREFIX + (": " + "; ".join(errors[:k]) if k else "") for k in range(len(errors))
    ]
    assert shown in prefixes, shown[-200:]
    kept = prefixes.index(shown)
    assert int(cut.group(1)) == len(errors) - kept
    assert cut.group(2) == ("finding" if len(errors) - kept == 1 else "findings")
    return kept


def test_validate_content_lists_the_security_findings_first():
    result = RunbookValidator().validate_content(_long_body())

    assert len(result.errors) > 20
    assert result.errors[0] == CREDENTIAL


def test_an_over_long_message_keeps_whole_findings_within_the_bound():
    errors = RunbookValidator().validate_content(_long_body()).errors
    assert len(PREFIX + ": " + "; ".join(errors)) > MAX_DETAIL_CHARS

    message = _message(errors)

    assert len(message) <= MAX_DETAIL_CHARS
    assert message.startswith(f"{PREFIX}: {CREDENTIAL}; ")
    kept = _assert_whole_findings(message, errors)
    # As many as fit: one more whole finding would pass the bound.
    assert len(message) + len(errors[kept]) + 2 > MAX_DETAIL_CHARS


def test_a_first_finding_too_long_to_fit_leaves_the_prefix_and_the_count():
    errors = ["x" * MAX_DETAIL_CHARS, "short"]

    message = _message(errors)

    assert message == (
        PREFIX + " … and 2 more findings; fix these and upload again to see the rest."
    )


def test_a_join_of_exactly_the_bound_is_the_whole_message():
    head = f"{PREFIX}: a; "
    errors = ["a", "b" * (MAX_DETAIL_CHARS - len(head))]

    assert _message(errors) == head + errors[1]


def test_the_suffix_counts_toward_the_bound():
    """The second finding fits within the bound without the suffix, but not
    with it, so it is left out: a cut that did not count the suffix keeps it
    and passes the bound."""
    head = f"{PREFIX}: a; "
    errors = ["a", "b" * (MAX_DETAIL_CHARS - len(head)), "c"]

    message = _message(errors)

    assert len(message) <= MAX_DETAIL_CHARS
    assert _assert_whole_findings(message, errors) == 1


def test_one_finding_left_out_is_named_in_the_singular():
    """Only the last finding is left out: the suffix says "1 more finding",
    and the shorter singular is what lets the second finding fit."""
    head = f"{PREFIX}: a; "
    suffix = " … and 1 more finding; fix these and upload again to see the rest."
    errors = ["a", "b" * (MAX_DETAIL_CHARS - len(head) - len(suffix)), "c" * 100]

    message = _message(errors)

    assert message == head + errors[1] + suffix
    assert len(message) <= MAX_DETAIL_CHARS
    assert _assert_whole_findings(message, errors) == 2


@pytest.mark.parametrize(
    "errors", [[], [CREDENTIAL], [CREDENTIAL, "Missing section: Applicability"]]
)
def test_a_message_within_the_bound_is_as_before(errors):
    reasons = "; ".join(errors)

    assert _message(errors) == PREFIX + (f": {reasons}" if reasons else "")


def test_the_upload_422_names_the_credential_and_the_count():
    async def upload_document(content, **_):
        enforce_runbook_quality(content)  # the service's gate
        return {"document_id": "kb_x"}

    response = _client(SimpleNamespace(upload_document=upload_document)).post(
        "/api/v1/knowledge/documents",
        data={"title": "T", "document_type": "runbook", "scope": "personal"},
        files={"file": ("rb.md", _long_body().encode(), "text/markdown")},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert len(detail) <= MAX_DETAIL_CHARS
    assert detail.startswith(f"{PREFIX}: {CREDENTIAL}; ")
    assert _SUFFIX_RE.search(detail), detail[-200:]


def test_the_edit_422_says_save_again(monkeypatch):
    """The edit route runs the security half and renders the same message,
    with its own verb (R3 on #3016)."""

    async def update_document_metadata(document_id, **updates):
        raise RunbookQualityError(_MANY)

    service = SimpleNamespace(
        get_document=AsyncMock(
            return_value={"document_id": "kb_x", "owner_id": "user-1"}
        ),
        update_document_metadata=update_document_metadata,
    )
    monkeypatch.setattr(routes, "_authorize_document_write", AsyncMock())

    response = _client(service).put(
        "/api/v1/knowledge/documents/kb_x", json={"content": "x"}
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert len(detail) <= MAX_DETAIL_CHARS
    assert detail.startswith(f"{PREFIX}: {_MANY[0]}; ")
    assert detail.endswith("more findings; fix these and save again to see the rest.")
