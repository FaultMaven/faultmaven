"""Which provider and model each capability role actually runs on.

Each role is a ``<ROLE>_PROVIDER`` and ``<ROLE>_MODEL`` pair (``CHAT_PROVIDER``
and ``CHAT_MODEL`` for the anchor), all shipped unset, so a role follows
``CHAT_PROVIDER`` until it is set (#3436, R3/R4). An admin surface that lists
only the anchor therefore omits every role set elsewhere, and one that listed
only the explicitly-set roles would mislead differently — the inherited ones
would simply be absent (#1206). This module answers the whole question for
every role: the provider,
the model, the environment key each came from, whether the value was set for
that role or inherited from the anchor, and whether the provider it names is
actually initialized.

:func:`resolve_role` is the one owner of that resolution (#3436): every call
site, gate and report reads it, so what is reported is what is sent.

That last one is not decoration. ``ProviderRegistry.route_request`` refuses a
``provider_override`` naming a provider it did not build, and startup refuses
that configuration first (``validate_role_providers``); a row reporting
``provider_initialized=False`` names the role whose calls cannot be sent.

Pure and read-only: nothing here writes settings.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Collection, Dict, List, Mapping, Optional, Tuple

from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.settings import LLM_ROLES

logger = logging.getLogger(__name__)

#: The value came from the environment (``.env``, or the shipped default for
#: that key). Same spelling as ``get_config_source_map`` uses, so one response
#: carries one provenance vocabulary.
SOURCE_ENV = "env-default"

#: The value came from a dashboard-written override in ``config_overrides``.
SOURCE_OVERRIDE = "admin-override"

#: No key was set for this role, so it follows ``CHAT_PROVIDER``.
SOURCE_INHERITED = "inherited"

#: No variable names the model: it is the model spec file's default.
SOURCE_SPEC_DEFAULT = "spec-default"

#: The role whose provider IS the anchor (``CHAT_PROVIDER``).
_ANCHOR_ROLE = "chat"
_ANCHOR_FIELD = "chat_provider"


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
    named each: ``model_field`` is ``"<role>_model"``, ``"chat_model"``, or
    ``""`` when the model spec file supplied the model."""

    role: str
    provider: str
    model: str
    provider_field: str
    model_field: str

    @property
    def pinned(self) -> bool:
        """A role setting named the provider, so the call is landed on it."""
        return self.provider_field != _ANCHOR_FIELD

    @property
    def own_model(self) -> bool:
        """A role's own ``<ROLE>_MODEL`` named the model."""
        return self.model_field not in ("", "chat_model")

    @property
    def distinct(self) -> bool:
        """The role's own provider or own model names the route, so it can
        differ from chat's; a gate judging what chat sends must judge it too."""
        return self.pinned or self.own_model

    def route_kwargs(self) -> Dict[str, str]:
        """What a routed call for this role passes. Structured output and da
        name no model unless their own variable does, so the chat chain
        answers with its own; a pin is landed with ``provider_override``."""
        if self.role == _ANCHOR_ROLE:
            return {}
        sends_model = self.role not in _CHAIN_ROLES or self.own_model
        kwargs = {"model": self.model} if sends_model and self.model else {}
        if self.pinned:
            kwargs["provider_override"] = self.provider
            if self.model:
                kwargs["model"] = self.model
        return kwargs


#: Roles whose calls name no model unless their own variable does: the chat
#: chain answers them.
_CHAIN_ROLES = ("structured_output", "da")


def _spec_default(provider: str) -> str:
    spec = active_model_spec().providers.get(provider)
    return (spec.default_model if spec else None) or ""


def _role_default(provider: str, role: str) -> str:
    spec = active_model_spec().providers.get(provider)
    return spec.role_defaults.get(role, "") if spec else ""


def resolve_role(llm, role: str) -> RoleRoute:
    """The provider and model *role* sends to, read from *llm* (#3436, R3).

    chat: ``CHAT_PROVIDER``; its model ``CHAT_MODEL``, else that provider's
    spec default. Another role: its own provider, else chat's; its own model,
    else the used provider's spec role default (classifier and synthesis),
    else chat's model when on chat's provider, else that provider's spec
    default. Structured output with neither variable set is chat's route
    whole; da with neither set is structured output's route whole (the tool
    loop's route, #2142).
    """
    if role == _ANCHOR_ROLE:
        provider = _provider_name(llm.chat_provider)
        if llm.chat_model:
            return RoleRoute(
                role, provider, llm.chat_model, _ANCHOR_FIELD, "chat_model"
            )
        return RoleRoute(role, provider, _spec_default(provider), _ANCHOR_FIELD, "")
    own_provider = getattr(llm, f"{role}_provider", None)
    own_model = getattr(llm, f"{role}_model", None)
    if role in _CHAIN_ROLES and own_provider is None and not own_model:
        whole = "chat" if role == "structured_output" else "structured_output"
        return replace(resolve_role(llm, whole), role=role)
    chat = resolve_role(llm, _ANCHOR_ROLE)
    if own_provider is None:
        provider, provider_field = chat.provider, _ANCHOR_FIELD
    else:
        provider, provider_field = _provider_name(own_provider), f"{role}_provider"
    if own_model:
        return RoleRoute(role, provider, own_model, provider_field, f"{role}_model")
    if role not in _CHAIN_ROLES and _role_default(provider, role):
        model = _role_default(provider, role)
        return RoleRoute(role, provider, model, provider_field, "")
    if provider == chat.provider:
        return RoleRoute(role, provider, chat.model, provider_field, chat.model_field)
    return RoleRoute(role, provider, _spec_default(provider), provider_field, "")


def provider_models(llm, name: str) -> List[str]:
    """The models the registry builds provider *name* with (#3436, R5): the
    chat model first when *name* is chat's provider, else its spec default,
    then every role's model resolved onto *name*. Empty: not built."""
    chat = resolve_role(llm, _ANCHOR_ROLE)
    first = chat.model if name == chat.provider else _spec_default(name)
    models = [first] if first else []
    for role in LLM_ROLES[1:]:
        route = resolve_role(llm, role)
        if route.provider == name and route.model and route.model not in models:
            models.append(route.model)
    return models


def _model_provenance(route: RoleRoute, sources: Mapping[str, str]) -> Tuple[str, str]:
    """``(model_key, model_source)``: the variable that named the model and
    whether a dashboard override wrote it; a spec default has no variable."""
    if not route.model_field:
        return "", SOURCE_SPEC_DEFAULT
    return route.model_field.upper(), sources.get(route.model_field, SOURCE_ENV)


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


#: A provider value that names no provider: ``CHAT_PROVIDER=NOT_SET``.
_NO_PROVIDER = ("", "None", "NOT_SET")


def describe_role_routing(llm, stored_keys: Collection[str] = ()) -> str:
    """Every role's provider, model and their sources, as one line (#3450).

    The same rows and provenance vocabulary as ``GET /admin/llm/config``
    ``role_routing``, so a pod's log and the dashboard compare field by field.
    ``stored_keys`` are the settings a dashboard override supplied; any other
    is the environment's. Provider names and model ids only: no credential can
    reach it. Reachability (``provider_initialized``) is not this line's
    question, so no registry is asked.
    """
    rows = resolve_role_routing(
        llm, config_sources={key: SOURCE_OVERRIDE for key in stored_keys}
    )
    parts = []
    for row in rows:
        provider = "unset" if row.provider in _NO_PROVIDER else row.provider
        model = row.model or "unset"
        parts.append(
            f"{row.role}={provider}/{model} "
            f"(provider {row.provider_source}, model {row.model_source})"
        )
    return "; ".join(parts)


def log_role_routing(llm, stored_keys: Collection[str] = ()) -> None:
    """Log :func:`describe_role_routing` at INFO, once per serving process at
    startup (#3450). A hot reload folds the same text into its own line."""
    logger.info("LLM role routing: %s", describe_role_routing(llm, stored_keys))


def resolve_role_routing(
    llm,
    config_sources: Optional[Mapping[str, str]] = None,
    initialized_providers: Optional[Collection[str]] = None,
) -> List[ResolvedRole]:
    """Resolve every capability role, in :data:`LLM_ROLES` order.

    Args:
        llm: the ``LLMSettings`` instance to read, its stored rows applied
            (``apply_stored_rows``), so this sees effective values.
        config_sources: provenance per storable key, as
            ``get_config_source_map`` returns it. A key absent from the map is
            reported as :data:`SOURCE_ENV`.
        initialized_providers: the providers the registry actually built
            (``get_provider_status()`` keys). A role whose provider is not in
            it has its ``provider_initialized`` reported False — the pin is
            refused: its calls are not sent. ``None`` means the caller
            could not ask, and every row reports False rather than claiming a
            reachability nobody measured.
    """
    sources = config_sources or {}
    live = set(initialized_providers or ())

    rows: List[ResolvedRole] = []

    for role in LLM_ROLES:
        route = resolve_role(llm, role)
        provider, model = route.provider, route.model
        if role == _ANCHOR_ROLE or route.provider_field == f"{role}_provider":
            provider_key = route.provider_field.upper()
            provider_source = sources.get(route.provider_field, SOURCE_ENV)
        else:
            provider_key = route.provider_field.upper()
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
