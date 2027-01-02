"""The LLM configurations no server may run, refused in one place (#3434).

Asked of settings that are final: the environment's under standalone, the
environment's with the stored overrides applied under cloud. Startup asks
before it builds the container (``bootstrap/configuration_gates.py`` under
standalone, ``bootstrap/composition.py`` under cloud), and a dashboard save
asks before it writes (``llm_config_overrides.save_and_reload``), so a save
cannot store a configuration the next start would refuse.
"""

from __future__ import annotations

from typing import Any


class LLMConfigurationRefused(ValueError):
    """A save would store an LLM configuration the next start refuses.

    Its text is the gate's reason, which names settings and never a value of a
    credential, so a route may answer with it.
    """


def validate_llm_configuration(settings: Any, *, advisories: bool = True) -> None:
    """Refuse an LLM configuration no server process may run, then print the
    schema-enforcement and thinking-off advisories (``advisories=False`` skips
    them: they refuse nothing).

    ``settings`` must be final: under cloud, with the stored overrides applied.
    The caller skips it in test environments, which boot the app without real
    credentials.
    """
    from faultmaven.config.investigation_capability import (
        warn_best_effort_enforcement,
    )
    from faultmaven.infrastructure.llm.providers.registry import get_registry

    refuse_unusable_llm_configuration(settings, get_registry())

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
        # Fifth advisory: a role whose model its closed catalogue does not
        # list (#3435). Also reported on GET /admin/config/status as
        # llm_models_listed.
        from faultmaven.config.role_routing import warn_unlisted_models

        warn_unlisted_models(settings.llm)


def refuse_unusable_llm_configuration(settings: Any, registry: Any) -> None:
    """Refuse an LLM configuration the engine cannot run on.

    ``registry`` must be built from ``settings``. Each gate is imported where
    it runs, so a test that replaces one on its module replaces it here too.
    """
    from faultmaven.config.investigation_capability import (
        validate_investigation_tooling,
        validate_structured_output_capacity,
    )
    from faultmaven.config.llm_validation import (
        validate_llm_provider_credentials,
        validate_role_providers,
    )

    # An LLM provider explicitly chosen, with its credential. There is no
    # default provider: a silent default would only fail later, mid-turn, with
    # an opaque error.
    validate_llm_provider_credentials(settings)
    # Every role set to a provider of its own, with what that provider needs
    # and built by the registry: a call to it never falls through (#3436, R4).
    validate_role_providers(settings, registry)

    # The investigation route's model (resolve_role(llm, "da")) can call
    # tools: the engine
    # needs them to gather evidence (search_file, deep_analysis), and
    # concluding without reaching the evidence is the premature-conclusion
    # failure we guarantee against. Explicit opt-out:
    # ALLOW_TOOLLESS_INVESTIGATION (degraded/offline).
    validate_investigation_tooling(settings, registry)

    # Second capability axis: can the resolved structured-output model SERVE
    # the engine's response schemas? A constrained-decoding backend can reject
    # the large investigating schema outright, and it does so only once a case
    # reaches INVESTIGATING -- so without this gate an incompatible model runs
    # several turns of a live investigation and then fails every remaining
    # turn. Fails open when capacity is unmeasured; no opt-out flag, because
    # there is no degraded mode that still records investigation state.
    validate_structured_output_capacity(settings, registry)
