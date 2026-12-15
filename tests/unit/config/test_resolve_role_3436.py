"""One resolver decides each role's provider and model (#3436 part a).

``resolve_role`` is the only owner of the rule: every call site, gate and
report reads it, so a reader cannot judge a pair the engine never sends (the
class of #2142, #3440 and the ``da`` row under a structured-output pin). Built
from real ``LLMSettings`` read from the environment, never a ``Mock``: a Mock
invents whatever attribute it is asked for.
"""

import ast
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from faultmaven.config.investigation_capability import (
    resolve_investigation_capability,
    resolve_schema_capacity,
)
from faultmaven.config.role_routing import resolve_role, resolve_role_routing
from faultmaven.config.settings import LLM_MODEL_TASKS, LLMProvider, LLMSettings
from faultmaven.config.thinking_off import _sent_routes

pytestmark = [pytest.mark.unit, pytest.mark.llm]

_ROLE_VARS = re.compile(r"^([A-Z]+_)?(PROVIDER|MODEL|[A-Z_]+_MODEL|[A-Z_]+_PROVIDER)$")


@pytest.fixture
def env(monkeypatch):
    """A clean role environment, with literal base models for the providers
    the shapes use, so no expectation depends on the spec file's defaults."""
    for var in list(os.environ):
        if _ROLE_VARS.match(var) or var == "LOCAL_LLM_MODEL":
            monkeypatch.delenv(var, raising=False)
    for key, value in {
        "GEMINI_MODEL": "g-base",
        "OPENAI_MODEL": "o-base",
        "ANTHROPIC_MODEL": "a-base",
        "GROQ_MODEL": "q-base",
        "COHERE_MODEL": "c-base",
    }.items():
        monkeypatch.setenv(key, value)

    def build(**shape) -> LLMSettings:
        for key, value in shape.items():
            monkeypatch.setenv(key, value)
        return LLMSettings()

    return build


LITE = "gemini-3.5-flash-lite"

#: (shape, role, (provider, model, provider_field, model_field)).
CASES = [
    # Shipped defaults: no role is pinned, every role follows chat (R4).
    ({}, "chat", ("gemini", "g-base", "provider", "gemini_model")),
    (
        {},
        "classifier",
        ("gemini", LITE, "provider", "gemini_classifier_model"),
    ),
    ({}, "knowledge", ("gemini", "g-base", "provider", "gemini_model")),
    ({}, "da", ("gemini", "g-base", "provider", "gemini_model")),
    # The anchor moves the unset roles and leaves a set one put.
    (
        {"CHAT_PROVIDER": "openai"},
        "synthesis",
        ("openai", "o-base", "provider", "openai_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai", "SYNTHESIS_PROVIDER": "gemini"},
        "synthesis",
        ("gemini", LITE, "synthesis_provider", "gemini_synthesis_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai"},
        "knowledge",
        ("openai", "o-base", "provider", "openai_model"),
    ),
    # A per-task model on a pinned role.
    (
        {
            "CHAT_PROVIDER": "anthropic",
            "DA_PROVIDER": "openai",
            "OPENAI_DA_MODEL": "o-da",
        },
        "da",
        ("openai", "o-da", "da_provider", "openai_da_model"),
    ),
    # A per-task model on an unpinned role follows the provider used.
    (
        {"CHAT_PROVIDER": "openai", "OPENAI_KNOWLEDGE_MODEL": "o-kn"},
        "knowledge",
        ("openai", "o-kn", "provider", "openai_knowledge_model"),
    ),
    # {P}_DA_MODEL without DA_PROVIDER never reaches the wire (#2142).
    (
        {"CHAT_PROVIDER": "openai", "OPENAI_DA_MODEL": "o-da"},
        "da",
        ("openai", "o-base", "provider", "openai_model"),
    ),
    # {P}_CHAT_MODEL is never sent: the chat provider is built on its base.
    (
        {"GEMINI_CHAT_MODEL": "g-old"},
        "chat",
        ("gemini", "g-base", "provider", "gemini_model"),
    ),
    # A structured-output pin carries schema calls, and da without DA_PROVIDER.
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
        "structured_output",
        ("anthropic", "a-base", "structured_output_provider", "anthropic_model"),
    ),
    (
        {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
        "da",
        ("anthropic", "a-base", "structured_output_provider", "anthropic_model"),
    ),
    (
        {
            "CHAT_PROVIDER": "openai",
            "STRUCTURED_OUTPUT_PROVIDER": "anthropic",
            "DA_PROVIDER": "groq",
        },
        "da",
        ("groq", "q-base", "da_provider", "groq_model"),
    ),
    # Local has one model and ignores per-task keys.
    (
        {"CHAT_PROVIDER": "local", "LOCAL_LLM_MODEL": "llama"},
        "knowledge",
        ("local", "llama", "provider", "local_model"),
    ),
    (
        {
            "CHAT_PROVIDER": "cohere",
            "MULTIMODAL_PROVIDER": "local",
            "LOCAL_LLM_MODEL": "llama",
        },
        "multimodal",
        ("local", "llama", "multimodal_provider", "local_model"),
    ),
    # Nothing configures a model.
    ({"CHAT_PROVIDER": "local"}, "chat", ("local", "", "provider", "")),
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
        ({}, "chat", {}),
        ({}, "classifier", {"model": LITE}),
        ({"CHAT_PROVIDER": "openai"}, "knowledge", {"model": "o-base"}),
        ({}, "structured_output", {}),
        ({}, "da", {}),
        (
            {"STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
            "structured_output",
            {"provider_override": "anthropic", "model": "a-base"},
        ),
        (
            {"STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
            "da",
            {"provider_override": "anthropic", "model": "a-base"},
        ),
        (
            {"CHAT_PROVIDER": "local", "CLASSIFIER_PROVIDER": "gemini"},
            "classifier",
            {"model": LITE, "provider_override": "gemini"},
        ),
    ],
)
def test_route_kwargs(env, shape, role, kwargs):
    """What a routed call passes: unpinned structured output and da name no
    model, so the chat chain answers with its own; a pin is landed."""
    assert resolve_role(env(**shape), role).route_kwargs() == kwargs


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
    {"CHAT_PROVIDER": "openai", "OPENAI_DA_MODEL": "o-da"},
    {"CHAT_PROVIDER": "openai", "STRUCTURED_OUTPUT_PROVIDER": "anthropic"},
    {"CHAT_PROVIDER": "anthropic", "DA_PROVIDER": "openai", "OPENAI_DA_MODEL": "o-da"},
    {
        "CHAT_PROVIDER": "local",
        "LOCAL_LLM_MODEL": "llama",
        "GEMINI_CHAT_MODEL": "g-old",
    },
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
        for role in LLM_MODEL_TASKS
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
_ROLES = "|".join(t for t in LLM_MODEL_TASKS if t != "chat")
_PROVIDERS = "|".join(p.value for p in LLMProvider)
_ROLE_FIELD = re.compile(
    rf"^(({_ROLES})_provider|({_PROVIDERS})_({'|'.join(LLM_MODEL_TASKS)})_model)$"
)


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
            and _ROLE_FIELD.match(node.args[1].value)
        ):
            found.append((node.lineno, node.args[1].value))
        if not (isinstance(node, ast.Attribute) and _ROLE_FIELD.match(node.attr)):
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
    assert _role_field_reads("x = llm.openai_da_model") == [(1, "openai_da_model")]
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
