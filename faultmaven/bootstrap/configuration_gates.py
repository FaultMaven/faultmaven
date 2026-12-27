"""Every startup refusal the configuration alone decides, in one order (#2281).

Two callers run :func:`validate_configuration`:

* the web lifespan, first thing, before composition;
* ``run_server``, before uvicorn starts, whenever it supervises children:
  several workers, or the reloader (``RELOAD``). Refused only in a child's
  lifespan, a configuration the launcher could have refused starts the
  children anyway: uvicorn's supervisor restarts a worker that exits during
  startup forever, and its reloader outlives the child it started (#2669).
  With one process and no reloader the launcher leaves it to that process,
  whose refusal stops uvicorn: the lifespan's (exit status 3), or, for a
  wildcard CORS origin, ``setup_middleware``'s as the app is imported (a
  traceback and exit status 1, as before #2281).

What only a built client or a live server can tell (a Redis that does not
answer, an unreachable database) is refused later, in composition; with several
workers each one retries it, as it would retry a server that is not up yet.
Under cloud the LLM configuration needs the database too, which holds the
overrides that decide it: composition applies them and then runs
``config/llm_gates.validate_llm_configuration``, and ``run_server`` asks
composition for that verdict once, before it supervises children, so there an
unreachable database stops the launcher too (#3434).
"""

from __future__ import annotations

from typing import Any


def validate_configuration(settings: Any, *, advisories: bool = True) -> None:
    """Refuse a configuration no server process may run; each gate relies on
    the ones before it.

    ``advisories=False`` skips the schema-enforcement advisory, a warning that
    refuses nothing, so a launcher that validates before the workers do does
    not print it twice. Warnings a gate logs on its way to an answer (the
    standalone coherence warning, the tool-less degraded warning, the provider
    registry's initialisation) print in both.

    Each gate is imported where it runs, so a test that replaces one on its
    module replaces it here too.
    """
    from faultmaven.bootstrap.composition import _is_test_environment
    from faultmaven.config.deployment_coherence import (
        require_deletion_record_store,
        validate_deployment_coherence,
    )
    from faultmaven.config.persistent_database import require_persistent_database
    from faultmaven.config.protection import refuse_wildcard_cors_on_a_deployed_box
    from faultmaven.config.worker_stores import refuse_configured_per_process_stores
    from faultmaven.infrastructure.observability.opik_sdk import (
        refuse_content_capture,
    )
    from faultmaven.infrastructure.security.pseudonym_key import (
        resolve_pseudonym_key,
    )

    # No trace content capture without a verified retention bound (#2616 K0).
    # opik_sdk.configure refuses it too, but only in each worker, which uvicorn
    # would restart forever.
    refuse_content_capture(settings)

    # The running config must match DEPLOYMENT_MODE (ADR-004): a cloud
    # deployment must present cloud identity, never silently run as standalone.
    validate_deployment_coherence(settings)

    # A multi-tenant API has somewhere to record a delete (ADR-022).
    require_deletion_record_store(settings)

    # A persistent database (fm#1647). An empty or in-memory DATABASE_URL used
    # to boot as far as the enterprise seed and die there as "Critical
    # bootstrap failure". Before resolve_pseudonym_key, which creates the data
    # directory and writes the key file, so a refused boot leaves nothing on
    # disk; and outside the test-environment skip below, because no test boots
    # the app without a database.
    require_persistent_database(settings)

    # Several server processes over a SQLite database or a store the
    # configuration alone makes process-local (#2269, #2281): before anything
    # is written, migrated, seeded or opened. What only the built clients can
    # tell is refused inside composition (faultmaven/config/worker_stores.py).
    refuse_configured_per_process_stores(settings)

    # No wildcard CORS origin on a deployed box. Also checked where the CORS
    # middleware is installed, which runs as the app is imported: in each
    # worker, after the launcher's chance to refuse it once.
    refuse_wildcard_cors_on_a_deployed_box(settings)

    # A pseudonym key redaction may use. Resolving is what creates the
    # standalone key file, so the first redaction of the process is never the
    # thing that writes it. In cloud an unset key raises: generating one per
    # pod would give each replica a different placeholder for the same value,
    # and discovering that mid-request -- the regex pass runs on every sanitize
    # call, whatever PROTECTION_SANITIZE_PII says -- would surface as scattered
    # 500s rather than a refusal to start (#971).
    resolve_pseudonym_key(settings)

    from faultmaven.config.role_routing import log_role_routing

    # What each LLM role runs, before the gates so a refused start still names
    # it. Under cloud the stored overrides change it, so composition logs it
    # once it has applied them; the launcher's pass (no advisories) logs it
    # only when the gates refuse, below (#3450).
    if advisories and not settings.is_cloud:
        log_role_routing(settings.llm)

    # Skipped in test environments (pytest / SKIP_SERVICE_CHECKS), which boot
    # the app without real credentials. Under cloud the stored overrides outrank
    # the environment, and only the database holds them: composition asks once
    # it has applied them (#3434).
    if _is_test_environment(settings) or settings.is_cloud:
        return

    from faultmaven.config.llm_gates import validate_llm_configuration

    try:
        validate_llm_configuration(settings, advisories=advisories)
    except Exception:
        if not advisories:
            # The launcher's refusal ends the start before any worker logs the
            # routing, so it names what it refused (#3450).
            log_role_routing(settings.llm)
        raise
