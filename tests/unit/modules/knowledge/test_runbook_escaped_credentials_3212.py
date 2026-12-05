"""#3212: the shape scan reads JSON-escaped text through the shared grammar's
decoded reading, and judges what it finds as written, its escapes decoded.
An escaped URL is judged as its unescaped twin: a placeholder or a URL with
no password is a warning, never a block, and a real password is refused."""

from __future__ import annotations

import pytest

from faultmaven.modules.knowledge.domain.services.runbook_validator import (
    find_security_hazards,
)

pytestmark = [pytest.mark.unit, pytest.mark.knowledge_base, pytest.mark.security]

URLS = [
    ("redis:\\/\\/user:<password>@db:6379", False),
    ("postgres:\\/\\/app@db:5432\\/x", False),
    ("mongodb:\\/\\/admin:xxxxx@db", False),
    ("redis:\\/\\/user:hunter2pw@db:6379", True),
    ("postgres:\\/\\/app:S3cr3tpw@db:5432\\/x", True),
]


@pytest.mark.parametrize("url,real", URLS)
def test_an_escaped_url_is_judged_as_its_unescaped_twin(url, real):
    escaped = '{"log":"{\\"url\\":\\"' + url + '\\"}"}'
    twin = '{"url":"' + url.replace("\\/", "/") + '"}'
    errors, warnings = find_security_hazards(escaped)
    assert (bool(errors), bool(warnings)) == (real, not real)
    assert (errors, warnings) == find_security_hazards(twin)


#: The delta's runbook: a credential-masking sed (`\/\/`) and, in another
#: block or on the same line, `\"` that is shell, not JSON. Only a run holding
#: an escaped quote is decoded. The grammar reads the `\/` spelling (#3291),
#: so the sed is judged as its `|`-delimited twin: a warning, never refused.
_SED = 'sed -E "s/postgres:\\/\\/([^:]+):([^@]+)@/postgres:\\/\\/\\1:***@/g" app.log'
_SED_TWIN = 'sed -E "s|postgres://([^:]+):([^@]+)@|postgres://\\1:***@|g" app.log'


@pytest.mark.parametrize(
    "body",
    [
        f"```bash\n{_SED}\n```\n\n```bash\n"
        'kubectl exec api -- sh -c "echo \\"ready\\""\n```\n',
        f'```bash\n{_SED} && echo \\"done\\"\n```\n',
    ],
)
def test_a_credential_masking_sed_beside_shell_quotes_is_not_refused(body):
    runbook = "# Mask credentials\n\n" + body
    errors, warnings = find_security_hazards(runbook)
    twin_errors, twin_warnings = find_security_hazards(runbook.replace(_SED, _SED_TWIN))
    assert (errors, len(warnings)) == (twin_errors, len(twin_warnings)) == ([], 1)
