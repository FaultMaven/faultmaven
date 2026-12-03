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
    from faultmaven.config.deployment_coherence import validate_deployment_coherence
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

    # Skipped in test environments (pytest / SKIP_SERVICE_CHECKS), which boot
    # the app without real credentials.
    if _is_test_environment(settings):
        return

    from faultmaven.config.investigation_capability import (
        validate_investigation_tooling,
        validate_structured_output_capacity,
        warn_best_effort_enforcement,
    )
    from faultmaven.config.llm_validation import validate_llm_provider_credentials
    from faultmaven.infrastructure.llm.providers.registry import get_registry

    # An LLM provider explicitly chosen, with its credential. There is no
    # default provider: a silent default would only fail later, mid-turn, with
    # an opaque error.
    validate_llm_provider_credentials(settings)

    # The investigation route's model (resolve_investigation_route) can call
    # tools: the engine
    # needs them to gather evidence (search_file, deep_analysis), and
    # concluding without reaching the evidence is the premature-conclusion
    # failure we guarantee against. Explicit opt-out:
    # ALLOW_TOOLLESS_INVESTIGATION (degraded/offline).
    validate_investigation_tooling(settings, get_registry())

    # Second capability axis: can the resolved structured-output model SERVE
    # the engine's response schemas? A constrained-decoding backend can reject
    # the larger stage schemas outright, and it does so only once a case
    # reaches that stage -- so without this gate an incompatible model runs
    # several turns of a live investigation and then fails every remaining
    # turn. Fails open when capacity is unmeasured; no opt-out flag, because
    # there is no degraded mode that still records investigation state.
    validate_structured_output_capacity(settings, get_registry())

    # Third, ADVISORY axis: schema-enforcement class per resolved role. Warns
    # (never blocks) when investigation/chat resolve to a model whose response
    # schemas are only requested in-prompt (BEST_EFFORT) -- the degraded-state
    # failure is otherwise silent and discovered from broken investigations,
    # not from boot. Classifier/synthesis roles are exempt by design.
    if advisories:
        warn_best_effort_enforcement(settings, get_registry())
        # Fourth advisory: a role whose model a thinking-off request may not
        # reach, because its control is unmeasured (#3238). Also reported on
        # GET /admin/config/status as llm_thinking_off_delivered.
        from faultmaven.config.thinking_off import warn_undelivered_thinking_off

        warn_undelivered_thinking_off(settings.llm, get_registry())
