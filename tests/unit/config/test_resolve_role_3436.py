"""One resolver decides each role's provider and model (#3436 part a).

``resolve_role`` is the only owner of the rule: every call site, gate and
report reads it, so a reader cannot judge a pair the engine never sends (the
class of #2142, #3440 and the ``da`` row under a structured-output pin). Built
from real ``LLMSettings`` read from the environment, never a ``Mock``: a Mock
invents whatever attribute it is asked for.
"""

import ast
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from faultmaven.config.investigation_capability import (
    resolve_investigation_capability,
    resolve_schema_capacity,
)
from faultmaven.config.llm_model_spec import active_model_spec
from faultmaven.config.role_routing import (
    provider_models,
    resolve_role,
    resolve_role_routing,
)
from faultmaven.config.settings import LLM_ROLES, LLMSettings
from faultmaven.config.thinking_off import _sent_routes

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_PAIR_VARS = {
    f"{role}_{half}".upper() for role in LLM_ROLES for half in ("provider", "model")
}


@pytest.fixture
def env(monkeypatch):
    """A clean role environment: every pair variable unset."""
    for var in list(os.environ):
        if var.upper() in _PAIR_VARS:
            monkeypatch.delenv(var, raising=False)

    def build(**shape) -> LLMSettings:
        for key, value in shape.items():
            monkeypatch.setenv(key, value)
        return LLMSettings()

    return build


def D(provider: str) -> str:
    """The provider's spec default model."""
    return active_model_spec().providers[provider].default_model or ""


LITE = "gemini-3.5-flash-lite"

#: (shape, role, (provider, model, provider_field, model_field)) — R3.
CASES = [
    # chat: CHAT_MODEL, else the spec default (no variable names it).
    ({}, "chat", ("gemini", D("gemini"), "chat_provider", "")),
    (
        {"CHAT_MODEL": "g-chat"},
        "chat",
        ("gemini", "g-chat", "chat_provider", "chat_model"),
    ),
    ({"CHAT_PROVIDER": "local"}, "chat", ("local", "", "chat_provider", "")),
    ({"CHAT_MODEL": "  "}, "chat", ("gemini", D("gemini"), "chat_provider", "")),
    # Unset roles follow chat (R4); the used provider's role default first.
    ({}, "classifier", ("gemini", LITE, "chat_provider", "")),
    ({"CHAT_MODEL": "g-chat"}, "synthesis", ("gemini", LITE, "chat_provider", "")),
    ({}, "knowledge", ("gemini", D("gemini"), "chat_provider", "")),
    (
        {"CHAT_MODEL": "g-chat"},
        "knowledge",
        ("gemini", "g-chat", "chat_provider", "chat_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai", "CHAT_MODEL": "o-chat"},
        "synthesis",
        ("openai", "o-chat", "chat_provider", "chat_model"),
    ),
    # A role's own provider stays put when the anchor moves.
    (
        {"CHAT_PROVIDER": "openai", "SYNTHESIS_PROVIDER": "gemini"},
        "synthesis",
        ("gemini", LITE, "synthesis_provider", ""),
    ),
    (
        {
            "CHAT_PROVIDER": "openai",
            "CHAT_MODEL": "o-chat",
            "KNOWLEDGE_PROVIDER": "anthropic",
        },
        "knowledge",
        ("anthropic", D("anthropic"), "knowledge_provider", ""),
    ),
    # A role's own model wins over every default.
    (
        {"KNOWLEDGE_MODEL": "g-kn"},
        "knowledge",
        ("gemini", "g-kn", "chat_provider", "knowledge_model"),
    ),
    (
        {"CLASSIFIER_MODEL": "g-cl"},
        "classifier",
        ("gemini", "g-cl", "chat_provider", "classifier_model"),
    ),
    # structured_output with neither variable is chat's route whole.
    (
        {"CHAT_PROVIDER": "openai", "CHAT_MODEL": "o-chat"},
        "structured_output",
        ("openai", "o-chat", "chat_provider", "chat_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
        "structured_output",
        ("anthropic", D("anthropic"), "structured_output_provider", ""),
    ),
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_MODEL": "o-so"},
        "structured_output",
        ("openai", "o-so", "chat_provider", "structured_output_model"),
    ),
    # da with neither variable is structured_output's route whole (#2142).
    (
        {"CHAT_PROVIDER": "openai", "CHAT_MODEL": "o-chat"},
        "da",
        ("openai", "o-chat", "chat_provider", "chat_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
        "da",
        ("anthropic", D("anthropic"), "structured_output_provider", ""),
    ),
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_MODEL": "o-so"},
        "da",
        ("openai", "o-so", "chat_provider", "structured_output_model"),
    ),
    # DA_MODEL alone runs the tool loop on chat's provider: it is sent.
    (
        {"CHAT_PROVIDER": "openai", "DA_MODEL": "o-da"},
        "da",
        ("openai", "o-da", "chat_provider", "da_model"),
    ),
    (
        {
            "CHAT_PROVIDER": "openai",
            "STRUCTURED_OUTPUT_MODEL": "o-so",
            "DA_MODEL": "o-da",
        },
        "da",
        ("openai", "o-da", "chat_provider", "da_model"),
    ),
    (
        {"CHAT_PROVIDER": "anthropic", "DA_PROVIDER": "openai", "DA_MODEL": "o-da"},
        "da",
        ("openai", "o-da", "da_provider", "da_model"),
    ),
    (
        {
            "CHAT_PROVIDER": "openai",
            "STRUCTURED_OUTPUT_PROVIDER": "anthropic",
            "DA_PROVIDER": "groq",
        },
        "da",
        ("groq", D("groq"), "da_provider", ""),
    ),
    # A chain role's own provider set to chat's runs chat's model.
    (
        {"CHAT_PROVIDER": "openai", "CHAT_MODEL": "o-chat", "DA_PROVIDER": "openai"},
        "da",
        ("openai", "o-chat", "da_provider", "chat_model"),
    ),
    # Local has no default model.
    (
        {"CHAT_PROVIDER": "local", "CHAT_MODEL": "llama"},
        "knowledge",
        ("local", "llama", "chat_provider", "chat_model"),
    ),
    (
        {"CHAT_PROVIDER": "cohere", "CLASSIFIER_PROVIDER": "local"},
        "classifier",
        ("local", "", "classifier_provider", ""),
    ),
]


@pytest.mark.parametrize("shape,role,expected", CASES)
def test_resolve_role(env, shape, role, expected):
    route = resolve_role(env(**shape), role)
    assert (
        route.provider,
        route.model,
        route.provider_field,
        route.model_field,
    ) == expected


@pytest.mark.parametrize(
    "shape,role,kwargs",
    [
        ({"CHAT_MODEL": "g-chat"}, "chat", {}),
        ({}, "classifier", {"model": LITE}),
        ({"CHAT_PROVIDER": "openai"}, "knowledge", {"model": D("openai")}),
        ({"CHAT_MODEL": "g-chat"}, "structured_output", {}),
        ({"CHAT_MODEL": "g-chat"}, "da", {}),
        ({"STRUCTURED_OUTPUT_MODEL": "g-so"}, "structured_output", {"model": "g-so"}),
        ({"STRUCTURED_OUTPUT_MODEL": "g-so"}, "da", {"model": "g-so"}),
        ({"DA_MODEL": "g-da"}, "da", {"model": "g-da"}),
        (
            {"STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
            "structured_output",
            {"provider_override": "anthropic", "model": D("anthropic")},
        ),
        (
            {"STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
            "da",
            {"provider_override": "anthropic", "model": D("anthropic")},
        ),
        (
            {"CHAT_PROVIDER": "local", "CLASSIFIER_PROVIDER": "gemini"},
            "classifier",
            {"model": LITE, "provider_override": "gemini"},
        ),
    ],
)
def test_route_kwargs(env, shape, role, kwargs):
    """What a routed call passes: structured output and da name no model
    unless their own variable does, so the chat chain answers with its own;
    a pin is landed."""
    assert resolve_role(env(**shape), role).route_kwargs() == kwargs


@pytest.mark.parametrize(
    "shape,name,models",
    [
        ({}, "gemini", [D("gemini"), LITE]),
        (
            {"CHAT_MODEL": "g-chat", "KNOWLEDGE_MODEL": "g-kn"},
            "gemini",
            ["g-chat", LITE, "g-kn"],
        ),
        ({}, "openai", [D("openai")]),
        (
            {"CHAT_PROVIDER": "openai", "DA_PROVIDER": "anthropic", "DA_MODEL": "a-da"},
            "anthropic",
            [D("anthropic"), "a-da"],
        ),
        ({"CHAT_PROVIDER": "openai"}, "local", []),
        ({"CHAT_PROVIDER": "local", "CHAT_MODEL": "llama"}, "local", ["llama"]),
        (
            {
                "CHAT_PROVIDER": "openai",
                "CLASSIFIER_PROVIDER": "local",
                "CLASSIFIER_MODEL": "small",
            },
            "local",
            ["small"],
        ),
    ],
)
def test_provider_models(env, shape, name, models):
    """The registry builds a provider with the chat model (or its spec
    default) first, then each role's model resolved onto it (R5); a provider
    with none is not built."""
    assert provider_models(env(**shape), name) == models


class _Recorder:
    """A registry whose every provider answers yes and records what it was
    asked about."""

    def __init__(self):
        self.asked: dict = {}

    def get_provider(self, name):
        def ask(kind):
            def probe(model):
                self.asked[kind] = (name, model)
                return True

            return probe

        return SimpleNamespace(
            supports_tool_calling=ask("tools"),
            supports_engine_response_schemas=ask("schemas"),
            thinking_off_delivered=lambda model: True,
        )


AGREEMENT_SHAPES = [
    {},
    {"CHAT_PROVIDER": "openai", "DA_MODEL": "o-da"},
    {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
    {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_MODEL": "o-so"},
    {"CHAT_PROVIDER": "anthropic", "DA_PROVIDER": "openai", "DA_MODEL": "o-da"},
    {"CHAT_PROVIDER": "local", "CHAT_MODEL": "llama", "SYNTHESIS_MODEL": "s"},
]


@pytest.mark.parametrize(
    "shape", AGREEMENT_SHAPES, ids=lambda s: ",".join(s) or "defaults"
)
def test_every_reader_names_the_resolved_pair(env, shape):
    """The admin report, the tooling and schema gates and the thinking-off
    walk name the pair ``resolve_role`` names, for every role they judge."""
    llm = env(**shape)
    pair = {
        role: (resolve_role(llm, role).provider, resolve_role(llm, role).model)
        for role in LLM_ROLES
    }

    rows = {row.role: (row.provider, row.model) for row in resolve_role_routing(llm)}
    assert rows == pair

    registry = _Recorder()
    settings = SimpleNamespace(llm=llm)
    capability = resolve_investigation_capability(settings, registry)
    assert (
        (capability.provider, capability.model) == pair["da"] == registry.asked["tools"]
    )
    capacity = resolve_schema_capacity(settings, registry)
    assert (capacity.provider, capacity.model) == pair["structured_output"]

    walked = {role: (provider, model) for role, provider, model in _sent_routes(llm)}
    assert walked.pop("investigation") == pair["da"]
    assert walked == {role: pair[role] for role in walked}


#: Where a role's provider or model field may be read: its definition, the
#: resolver, and the admin write path, which writes the anchor fields.
_ALLOWED = {
    "faultmaven/config/settings.py",
    "faultmaven/config/role_routing.py",
    "faultmaven/config/llm_config_overrides.py",
}
_ROLE_FIELDS = {
    f"{role}_{half}" for role in LLM_ROLES[1:] for half in ("provider", "model")
}


def _role_field_reads(source: str) -> list:
    """``(line, field)`` for each role field read off an LLM settings object
    (``<x>.llm.<field>``, ``llm.<field>``, ``llm_settings.<field>``) and for
    every ``getattr`` naming a role field literally."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in _ROLE_FIELDS
        ):
            found.append((node.lineno, node.args[1].value))
        if not (isinstance(node, ast.Attribute) and node.attr in _ROLE_FIELDS):
            continue
        receiver = node.value
        if (isinstance(receiver, ast.Attribute) and receiver.attr == "llm") or (
            isinstance(receiver, ast.Name) and receiver.id in ("llm", "llm_settings")
        ):
            found.append((node.lineno, node.attr))
    return found


def test_the_guard_bites():
    assert _role_field_reads("x = settings.llm.structured_output_provider") == [
        (1, "structured_output_provider")
    ]
    assert _role_field_reads("x = llm.da_model") == [(1, "da_model")]
    assert _role_field_reads('x = getattr(s, "da_provider", None)') == [
        (1, "da_provider")
    ]
    assert _role_field_reads("x = self.deps.da_provider") == []


def test_only_the_resolver_reads_role_fields():
    """A role field read anywhere else is a second rule that can drift."""
    root = Path(__file__).resolve().parents[3]
    offenders = []
    for path in sorted((root / "faultmaven").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel in _ALLOWED:
            continue
        for line, field in _role_field_reads(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}:{line} {field}")
    assert offenders == [], "read the role through resolve_role: " + ", ".join(
        offenders
    )
