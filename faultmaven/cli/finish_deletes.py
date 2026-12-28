"""Finish the case and document deletes that stopped after their mark, in every
enterprise.

For a deployment that keeps the records of its deletes in the object store
(``TENANT_PROVIDER=multi``): the API holds no key that can list them, so this
runs on a schedule as its own process, with the API's settings and the two
``DELETION_RECORDS_LIST_*`` keys. It refuses settings the API refuses as a
deployment (``validate_deployment_coherence``). It is one pass of
``faultmaven/infrastructure/tasks/finish_deletes.py``.

Exit codes
----------
| 0 | the pass ran; a case with work in flight is left for the next one |
| 1 | refused (nothing done), the records could not be listed, or a delete failed |
| 2 | argparse usage error |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import sys
from typing import Any, Optional

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.utils.exception_name import exception_log_name

#: argparse's ``description``. A literal: ``python -OO`` strips docstrings.
_SUMMARY = (
    "Finish the case and document deletes that stopped after their mark: one pass "
    "over the records in the object store (TENANT_PROVIDER=multi)."
)


def refusal(settings: Any) -> Optional[str]:
    """Why these settings cannot run a pass, by variable; ``None`` when they can."""
    from faultmaven.providers.tenancy.factory import BUILTIN_MULTI, coerce_provider_name

    if coerce_provider_name(settings.providers.tenant_provider) != BUILTIN_MULTI:
        return (
            "the records are in the deployment's own database, and the API "
            "finishes the deletes itself."
        )
    if settings.server.skip_service_checks:
        return "under SKIP_SERVICE_CHECKS a delete clears fewer stores than the API's."
    store = settings.deletion_records
    wrong = store.refusals()
    for name in ("list_access_key_id", "list_secret_access_key"):
        if not getattr(store, name):
            wrong.append(f"DELETION_RECORDS_{name.upper()} is not set")
    return f"{'; '.join(wrong)}." if wrong else None


async def finish_deletes() -> int:
    """Run the pass. Returns the process exit code."""
    from faultmaven.config.deployment_coherence import (
        DeploymentCoherenceError,
        validate_deployment_coherence,
    )
    from faultmaven.config.settings import get_settings
    from faultmaven.container import container
    from faultmaven.infrastructure.persistence.rls_role_guard import (
        assert_app_db_role_enforces_rls,
    )
    from faultmaven.infrastructure.tasks import finish_deletes as task

    settings = get_settings()
    if why := refusal(settings):
        print(f"❌ Refusing to run: {why}", file=sys.stderr)
        return 1
    try:
        validate_deployment_coherence(settings)
        await container.initialize()
        await assert_app_db_role_enforces_rls(is_multi_tenant=True)
    except DeploymentCoherenceError as exc:
        print(f"❌ Refusing to run: {refusal_text(exc)}", file=sys.stderr)
        return 1
    try:
        done = await task.finish_deletes(
            container.get_service("deletion_records"),
            {
                "case": container.get_case_service(),
                "document": container.get_knowledge_service(),
            },
        )
    except Exception as exc:  # noqa: BLE001 - only the listing raises
        name = exception_log_name(exc)
        print(f"❌ The records could not be listed: {name}", file=sys.stderr)
        return 1
    print(
        f"Finished: {done.finished}  Left for the next run: {done.later}  "
        f"Nothing to do: {done.nothing}  Failed: {done.failed}"
    )
    return 1 if done.failed else 0


def main() -> None:
    """Console entrypoint (``fm-finish-deletes``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    argparse.ArgumentParser(prog="fm-finish-deletes", description=_SUMMARY).parse_args()

    require_persistent_database_or_exit()

    sys.exit(run_with_container(finish_deletes()))
