"""Which provider and model each capability role actually runs on.

The role fields (``CLASSIFIER_PROVIDER``, ``SYNTHESIS_PROVIDER``,
``MULTIMODAL_PROVIDER``, ``DA_PROVIDER``, ``KNOWLEDGE_PROVIDER``,
``STRUCTURED_OUTPUT_PROVIDER``, ``CODE_PROVIDER``) are resolved in two
different ways and neither is visible from the anchor alone:

* three of them ship **pinned** to gemini, so they stay put when
  ``CHAT_PROVIDER`` moves — that is what makes an A/B comparison of the anchor
  a controlled one; and
* the rest ship **unset**, so they follow ``CHAT_PROVIDER`` and move with it.

An admin surface that lists only the anchor therefore reports a configuration
that omits load-bearing routing, and one that listed only the explicitly-set
roles would mislead differently — the inherited ones would simply be absent
(#1206). This module answers the whole question for every role: the provider,
the model, the environment key each came from, whether the value was set for
that role or inherited from the anchor, and whether the provider it names is
actually initialized.

:func:`resolve_role` is the one owner of that resolution (#3436): every call
site, gate and report reads it, so what is reported is what is sent.

That last one is not decoration. ``ProviderRegistry.route_request`` honours a
``provider_override`` only when that provider is in ``self._providers``;
otherwise it logs a warning and falls back to the normal routing chain. So a
pin whose credential is missing is reported as configured everywhere while
something else answers the calls — reporting the pin without saying it is
inert would be a new version of the same lie.

Pure and read-only: nothing here writes settings, and ``_ALLOWED_OVERRIDES``
(what an admin may change from the dashboard) is untouched.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Collection, Dict, List, Mapping, Optional, Tuple

from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.settings import LLM_MODEL_TASKS, LLMProvider

logger = logging.getLogger(__name__)

#: The value came from the environment (``.env``, or the shipped default for
#: that key). Same spelling as ``get_config_source_map`` uses, so one response
#: carries one provenance vocabulary.
SOURCE_ENV = "env-default"

#: The value came from a dashboard-written override in ``config_overrides``.
SOURCE_OVERRIDE = "admin-override"

#: No key was set for this role, so it follows ``CHAT_PROVIDER``.
SOURCE_INHERITED = "inherited"

#: Nothing configures this at all — the resolved model is the empty string.
SOURCE_UNSET = "unset"

#: The role whose provider IS the anchor. Its settings field is ``provider``
#: (env ``CHAT_PROVIDER``), not ``chat_provider``, and its override key is
#: ``primary_provider`` — three spellings for one thing, which is why this is
#: named once here rather than special-cased at each use.
_ANCHOR_ROLE = "chat"
_ANCHOR_ENV_KEY = "CHAT_PROVIDER"
_ANCHOR_OVERRIDE_KEY = "primary_provider"


@dataclass(frozen=True)
class ResolvedRole:
    """What one capability role resolves to, and where each half came from."""

    role: str
    provider: str
    model: str
    provider_source: str
    model_source: str
    provider_key: str
    model_key: str
    provider_initialized: bool
    model_listed: Optional[bool]

    @property
    def inherited(self) -> bool:
        """The role follows ``CHAT_PROVIDER`` rather than naming a provider."""
        return self.provider_source == SOURCE_INHERITED


def _provider_name(value) -> str:
    """The wire name of a provider, whether it arrives as enum or string."""
    return value.value if hasattr(value, "value") else str(value)


@dataclass(frozen=True)
class RoleRoute:
    """The provider and model one role sends to, and the settings fields that
    named each (``model_field`` is ``""`` when nothing configures a model)."""

    role: str
    provider: str
    model: str
    provider_field: str
    model_field: str

    @property
    def pinned(self) -> bool:
        """A role setting named the provider, so the call is landed on it."""
        return self.provider_field != "provider"

    def route_kwargs(self) -> Dict[str, str]:
        """What a routed call for this role passes. Structured output and da
        pass nothing unpinned, so the chat chain answers with its own model;
        a pin is landed with ``provider_override`` (no fallback chain)."""
        if self.role == _ANCHOR_ROLE:
            return {}
        kwargs = {} if self.role in _CHAIN_ROLES else {"model": self.model}
        if self.pinned:
            kwargs["provider_override"] = self.provider
            if self.model:
                kwargs["model"] = self.model
        return kwargs


#: Roles whose unpinned calls name no model: the chat chain answers them.
_CHAIN_ROLES = ("structured_output", "da")


def _model_field(llm, role: str, provider: str) -> str:
    """The field naming *role*'s model on *provider*: local's one model; else
    the per-task ``{provider}_{role}_model`` (never sent for chat); else the
    base ``{provider}_model``; ``""`` when none is set."""
    if provider == LLMProvider.LOCAL.value:
        return "local_model" if getattr(llm, "local_model", None) else ""
    per_task = f"{provider}_{role}_model"
    if role != _ANCHOR_ROLE and getattr(llm, per_task, None):
        return per_task
    base = f"{provider}_model"
    return base if getattr(llm, base, None) else ""


def resolve_role(llm, role: str) -> RoleRoute:
    """The provider and model *role* sends to, read from *llm*.

    A role's own ``{ROLE}_PROVIDER`` names its provider, else it follows
    ``CHAT_PROVIDER``. ``da`` with no ``DA_PROVIDER`` sends as structured
    output, as a whole pair (the tool loop's route, #2142).
    """
    if role == "da" and getattr(llm, "da_provider", None) is None:
        return replace(resolve_role(llm, "structured_output"), role="da")
    field = "provider" if role == _ANCHOR_ROLE else f"{role}_provider"
    value = getattr(llm, field, None)
    if value is None:
        field, value = "provider", llm.provider
    provider = _provider_name(value)
    model_field = _model_field(llm, role, provider)
    model = (getattr(llm, model_field, None) or "") if model_field else ""
    return RoleRoute(role, provider, model, field, model_field)


def _model_provenance(route: RoleRoute, sources: Mapping[str, str]) -> Tuple[str, str]:
    """``(model_key, model_source)``: the environment key that named the model
    and whether a dashboard override wrote it. Per-task keys are not in
    ``_ALLOWED_OVERRIDES``, so they are environment only."""
    if not route.model_field:
        return "", SOURCE_UNSET
    if route.model_field == "local_model":
        return "LOCAL_LLM_MODEL", sources.get("local_model", SOURCE_ENV)
    if route.model_field == f"{route.provider}_model":
        return route.model_field.upper(), sources.get(route.model_field, SOURCE_ENV)
    return route.model_field.upper(), SOURCE_ENV


def model_listed(provider: str, model: str) -> Optional[bool]:
    """Whether *model* is in *provider*'s list in the model spec (#3435):
    ``True`` listed; ``False`` not listed on a closed catalogue; ``None`` when
    there is no model, or an open catalogue does not list it, so nothing was
    checked. The exact id, after stripping whitespace."""
    model = (model or "").strip()
    provider_models = active_model_spec().providers.get(provider)
    if not model or provider_models is None:
        return None
    if model in provider_models.models:
        return True
    return None if provider_models.open_catalogue else False


def unlisted_models(llm) -> Dict[Tuple[str, str], List[str]]:
    """Each (provider, model) a role runs that its closed catalogue does not
    list, with the roles running it."""
    found: Dict[Tuple[str, str], List[str]] = {}
    for row in resolve_role_routing(llm):
        if row.model_listed is False:
            found.setdefault((row.provider, row.model), []).append(row.role)
    return found


def describe_unlisted(provider: str, model: str, roles: List[str]) -> str:
    return f"{model} on {provider} ({', '.join(roles)})"


def warn_unlisted_models(llm) -> None:
    """Advisory startup check: one WARNING per unlisted (provider, model).
    Never a refusal: a provider can serve a model the spec does not list."""
    for (provider, model), roles in unlisted_models(llm).items():
        logger.warning(
            "Model %s is not in the provider's list in the model spec file: "
            "the dashboard picker does not offer it, and its price and context "
            "window may be unknown. List it in an operator spec file "
            "(LLM_MODEL_SPEC_FILE), or choose a listed model.",
            describe_unlisted(provider, model, roles),
        )


def resolve_role_routing(
    llm,
    config_sources: Optional[Mapping[str, str]] = None,
    initialized_providers: Optional[Collection[str]] = None,
) -> List[ResolvedRole]:
    """Resolve every capability role, in :data:`LLM_MODEL_TASKS` order.

    Args:
        llm: the ``LLMSettings`` instance to read, with any admin overrides
            already applied to it (``apply_overrides_to_settings`` mutates it
            in place, so this sees effective values, not ``.env`` values).
        config_sources: provenance per overridable key, as
            ``get_config_source_map`` returns it. A key absent from the map is
            reported as :data:`SOURCE_ENV`. Passing the map rather than
            hardcoding "role keys are never overridable" is deliberate: if the
            write half of #1206 ever adds a role key to ``_ALLOWED_OVERRIDES``,
            this reports it as an override without being edited.
        initialized_providers: the providers the registry actually built
            (``get_provider_status()`` keys). A role whose provider is not in
            it has its ``provider_initialized`` reported False — the pin is
            inert and calls fall back to the chain. ``None`` means the caller
            could not ask, and every row reports False rather than claiming a
            reachability nobody measured.
    """
    sources = config_sources or {}
    live = set(initialized_providers or ())

    rows: List[ResolvedRole] = []

    for role in LLM_MODEL_TASKS:
        route = resolve_role(llm, role)
        provider, model = route.provider, route.model
        if role == _ANCHOR_ROLE:
            provider_key = _ANCHOR_ENV_KEY
            provider_source = sources.get(_ANCHOR_OVERRIDE_KEY, SOURCE_ENV)
        elif route.provider_field == f"{role}_provider":
            provider_key = route.provider_field.upper()
            provider_source = sources.get(route.provider_field, SOURCE_ENV)
        else:
            provider_key = (
                _ANCHOR_ENV_KEY if not route.pinned else route.provider_field.upper()
            )
            provider_source = SOURCE_INHERITED
        model_key, model_source = _model_provenance(route, sources)

        rows.append(
            ResolvedRole(
                role=role,
                provider=provider,
                model=model,
                provider_source=provider_source,
                model_source=model_source,
                provider_key=provider_key,
                model_key=model_key,
                provider_initialized=provider in live,
                model_listed=model_listed(provider, model),
            )
        )

    return rows
