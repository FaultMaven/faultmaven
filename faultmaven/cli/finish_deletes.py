"""Finish the case and document deletes that stopped after their mark, delete again
those that a restore brought back, in every enterprise, and erase the tenants that
``fm-erase-tenant`` marked.

For a deployment that keeps the records of its deletes in the object store
(``TENANT_PROVIDER=multi``): the API holds no key that can list them, so this
runs on a schedule as its own process, with the API's settings and the two
``DELETION_RECORDS_LIST_*`` keys. It refuses settings the API refuses as a
deployment (``validate_deployment_coherence``). It is one pass of
``faultmaven/infrastructure/tasks/finish_deletes.py``, then one of
``replay_deletes.py`` beside it. ``erase_tenants.py`` closes its tenants before both,
so that neither can keep one open, and does the rest after them.

``--before-start`` closes the tenants and runs the second alone, for an API start that
waits for it. It always ends: composing the stores, reading the records and every
store call after that have a time limit each, and a call that hangs in a thread, or
holds the event loop, ends with the process. An operator's order
(``DELETION_REPLAY_SKIP_UNTIL`` and ``_REASON``) passes it before anything opens.

Exit codes
----------
| 0 | the pass ran; a case with work in flight, or a tenant whose erasure is not
      finished, is left for the next one, or for the operator when its line says that
      its row was gone first or that no record names an account. Before a start also:
      one failed, but it is closed (rule 2 of ``replay_deletes.py``), a document's
      record is damaged, or a tenant's names an enterprise that is not a personal
      tenant or an account by no account id; or it was skipped |
| 1 | refused (nothing done), the records could not be read or one not written, a
      store cannot be used, or a delete or an erasure failed or was refused (before a
      start: is not closed) |
| 2 | argparse usage error |
"""

from __future__ import annotations

# First: the process outputs go through the log chain from here on (#2888).
from faultmaven.cli import _log_chain  # isort: skip

import argparse
import os
import sys
import threading
import time
from typing import Any, Optional

from faultmaven.cli._container import run_with_container
from faultmaven.cli._database_gate import require_persistent_database_or_exit
from faultmaven.cli._refusal import refusal_text
from faultmaven.config.tls_root_set import apply_root_set
from faultmaven.utils.exception_name import exception_log_name

#: argparse's ``description``. A literal: ``python -OO`` strips docstrings.
_SUMMARY = (
    "Finish the case and document deletes that stopped after their mark, delete again "
    "those that a restore brought back, and erase the tenants that fm-erase-tenant "
    "marked: one pass over the records in the object store (TENANT_PROVIDER=multi)."
)

#: Before a start: how long the stores may take to be composed, the records to be
#: read, all of them, and the process to end once its work is done.
COMPOSE_SECONDS = 180
READ_SECONDS = 120
EXIT_SECONDS = 15


def _end_within(seconds: float, code: int, why: str = "") -> threading.Timer:
    """End the process with ``code`` after ``seconds``, unless cancelled. From a
    thread, as a client can hold the event loop while it is built, and Python's
    own exit joins every worker thread."""

    def end() -> None:
        if why:
            print(f"❌ {why}", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)

    timer = threading.Timer(seconds, end)
    timer.daemon = True
    timer.start()
    return timer


def skipped(replay: Any) -> Optional[int]:
    """The exit code an operator's order gives ``--before-start``: 0 while one is in
    force, 1 for one that cannot stand; ``None`` to run."""
    try:
        end = replay.skip_end()
    except ValueError:
        print(
            "❌ Refusing to run: DELETION_REPLAY_SKIP_UNTIL must be a time with its UTC "
            "offset, at most 24 hours ahead, and DELETION_REPLAY_SKIP_REASON say why.",
            file=sys.stderr,
        )
        return 1
    if replay.skip_in_force():
        reason = replay.skip_reason.strip()
        print(f"Skipped until {end.isoformat()}, by order: {reason}")
        return 0
    if end:
        lapsed = f"DELETION_REPLAY_SKIP_UNTIL lapsed at {end.isoformat()}"
        print(f"⚠️ {lapsed}: running as usual.", file=sys.stderr)
    return None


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


async def finish_deletes(composing: Optional[threading.Timer] = None) -> int:
    """Run the passes. Returns the process exit code. ``composing``: a start waits
    for this one, and it is what ends the process if the stores are never composed."""
    from faultmaven.bootstrap.data_init import (
        SchemaBehindModelsError,
        verify_schema_tables,
    )
    from faultmaven.config.deployment_coherence import (
        DeploymentCoherenceError,
        validate_deployment_coherence,
    )
    from faultmaven.config.settings import get_settings
    from faultmaven.container import container
    from faultmaven.container.providers.services import llm_trace_eraser
    from faultmaven.infrastructure.deletion_records.base import BeforeStart
    from faultmaven.infrastructure.persistence.rls_role_guard import (
        assert_app_db_role_enforces_rls,
    )
    from faultmaven.infrastructure.tasks import erase_tenants as tenants
    from faultmaven.infrastructure.tasks import finish_deletes as task
    from faultmaven.infrastructure.tasks import replay_deletes as replay

    settings = get_settings()
    if why := refusal(settings):
        print(f"❌ Refusing to run: {why}", file=sys.stderr)
        return 1
    try:
        validate_deployment_coherence(settings)
        if composing:  # an API refused for its schema restarts without this command
            await verify_schema_tables()
        await container.initialize()
        await assert_app_db_role_enforces_rls(is_multi_tenant=True)
    except (DeploymentCoherenceError, SchemaBehindModelsError) as exc:
        print(f"❌ Refusing to run: {refusal_text(exc)}", file=sys.stderr)
        return 1
    records = container.get_service("deletion_records")
    finishers = {
        "case": container.get_case_service(),
        "document": container.get_knowledge_service(),
    }

    async def revoke(user_id: str) -> None:
        await container.get_auth_service().revoke_user_tokens(user_id)

    start, reading, done = None, None, task.Pass()
    if composing:
        composing.cancel()
        start = BeforeStart()
        why = "The deletion records were not read in time"
        reading = _end_within(READ_SECONDS, 1, why)
    began = time.monotonic()
    try:
        erasures = await records.list_erasures()
        if not start:
            closed = await tenants.close_tenants(erasures, revoke)
            done = await task.finish_deletes(records, finishers)
            print(
                f"Finished: {done.finished}  Left for the next run: {done.later}  "
                f"Nothing to do: {done.nothing}  Failed: {done.failed}"
            )
        listed = await records.list_completed()
    except Exception as exc:  # noqa: BLE001 - only reading the records raises
        name = exception_log_name(exc)
        print(f"❌ The deletion records could not be read: {name}", file=sys.stderr)
        return 1
    finally:
        if reading:
            reading.cancel()
    if start and _print_ends(await tenants.close_tenants(erasures, revoke, start)):
        return 1
    try:
        again = await replay.replay_deletes(listed, finishers, start)
    except replay.ReplayStopped as exc:
        print(f"❌ The replay stopped: {refusal_text(exc)}", file=sys.stderr)
        if not start:
            _print_ends(closed)
        return 1
    print(
        f"Replayed: {again.replayed}  Marked, left for the next run: {again.later}  "
        f"Failed: {again.failed}  Seconds: {time.monotonic() - began:.1f}"
    )
    if start and start.kept_traces:
        print(f"Cases that kept their LLM traces: {len(start.kept_traces)}")
    if start:
        return 0
    erasers = tenants.Erasers(
        records=records,
        deletes=finishers,
        traces=llm_trace_eraser(settings),
        vectors=container.get_service("knowledge_vector_store"),
        files=container.get_service("file_storage_service"),
        sessions=container.get_service("session_store"),
        provider=container.get_service("sso_identity_provider"),
    )
    left = _print_ends(await tenants.erase_tenants(erasures, closed, erasers))
    return 1 if done.failed or again.failed or left else 0


def _print_ends(ends: Any) -> bool:
    """One line for each tenant, by id; whether one failed."""
    for id, end in ends.items():
        print(f"Tenant {id}: {end.text}")
    return any(end.failed for end in ends.values())


async def _before_start(composing: threading.Timer) -> int:
    code = 1
    try:
        code = await finish_deletes(composing)
        return code
    finally:
        _end_within(EXIT_SECONDS, code)


def main() -> None:
    """Console entrypoint (``fm-finish-deletes``)."""
    _log_chain.install_command_logging()
    apply_root_set()
    parser = argparse.ArgumentParser(prog="fm-finish-deletes", description=_SUMMARY)
    parser.add_argument(
        "--before-start",
        action="store_true",
        help=(
            "Only close the tenants being erased and delete again what a restore "
            "brought back; an API start waits for it."
        ),
    )
    before_start = parser.parse_args().before_start
    require_persistent_database_or_exit()

    if before_start:
        from faultmaven.config.settings import get_settings

        if (code := skipped(get_settings().deletion_replay)) is not None:
            sys.exit(code)
        why = "The stores were not composed in time"
        run = _before_start(_end_within(COMPOSE_SECONDS, 1, why))
    else:
        run = finish_deletes()
    sys.exit(run_with_container(run))
