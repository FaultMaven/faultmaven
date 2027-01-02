"""Schema Converter - Pydantic to OpenAI Function Schema

This module provides utilities to convert Pydantic models into OpenAI-compatible
function calling schemas for structured output enforcement.

Design Reference: docs/architecture/RESPONSE_FORMAT_INTEGRATION_SPEC.md
"""

import copy
import inspect
import logging
from typing import Any, Dict, Iterable, Iterator, Type, get_args, get_origin

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema

from faultmaven.utils.exception_name import exception_log_name

logger = logging.getLogger(__name__)


class _WithoutPropertyTitles(GenerateJsonSchema):
    """Pydantic's schema without the title it makes for each property."""

    def field_title_should_be_set(self, schema: Any) -> bool:
        return False


def response_schema(model: Type[BaseModel]) -> Dict[str, Any]:
    """The JSON schema of *model* as a model provider is sent it.

    A property's automatic title repeats its key, so it is left out. The title
    of a class stays: a request names its format by the root's, and the prompt
    uses two of the others.
    """
    return model.model_json_schema(schema_generator=_WithoutPropertyTitles)


def _inline_refs(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve every ``$ref`` against a top-level ``$defs`` block and drop ``$defs``.

    Pydantic v2 emits nested-model schemas as ``$ref`` references into a
    sibling ``$defs`` map. Some OpenAI-compatible providers (Fireworks
    observed; their server-side ``referencing`` library raises
    ``AttributeError("'NoneType' object has no attribute 'lookup'")`` on
    these refs) fail to dereference these when the schema is passed as a
    tool's ``parameters``. Inlining is the universal fix: any JSON-Schema
    validator accepts a schema with no ``$ref``/``$defs`` at all.

    The function is non-mutating (returns a deep copy), handles arbitrary
    nesting (refs that reference defs that reference defs), and detects
    recursive references — raising rather than looping. None of the
    project's structured-output schemas are recursive; if that changes,
    the caller needs a different strategy (e.g., bounded inlining depth).
    """
    schema = copy.deepcopy(schema)
    defs = schema.pop("$defs", None)
    if not defs:
        return schema

    def resolve(node: Any, in_progress: set[str]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                key = ref[len("#/$defs/") :]
                if key in in_progress:
                    raise ValueError(
                        f"Recursive $ref to '{key}' cannot be inlined. "
                        f"This schema is not safe for providers that require "
                        f"flat schemas. Consider a non-recursive design."
                    )
                target = defs.get(key)
                if target is None:
                    # Leave the $ref intact — caller's responsibility. We
                    # don't fabricate a placeholder; an unresolvable ref
                    # signals a malformed schema upstream.
                    return node
                # Merge: inline the resolved target, but preserve any
                # sibling keys on the $ref node (e.g. description overrides).
                resolved = resolve(target, in_progress | {key})
                if not isinstance(resolved, dict):
                    return resolved
                merged = {k: v for k, v in node.items() if k != "$ref"}
                # $ref siblings win over the resolved target (Pydantic
                # convention: title/description on the use-site override
                # the definition).
                out = {**resolved, **merged}
                return out
            return {k: resolve(v, in_progress) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(item, in_progress) for item in node]
        return node

    return resolve(schema, set())


class StrictSchemaUnsupported(Exception):
    """A schema cannot be expressed under OpenAI's strict subset.

    Raised rather than returned-as-None so a caller cannot fall through to
    "``strict: true`` with the untransformed schema", which is the request the
    API rejects outright — and which fm#1051 found already being sent.
    """


#: JSON-Schema keywords this rewrite drops.
#:
#: Two kinds, and only the first is about the API refusing them:
#:
#: 1. ``uniqueItems`` — measured rejected outright: ``400 Invalid schema for
#:    response_format 'r': In context=('properties', 'tags'), 'uniqueItems' is
#:    not permitted.`` (gpt-4o-mini and gpt-5.6-luna, 2026-09-17). It was
#:    MISSING from this list, so a schema emitting it would have been a 400.
#:    None of the six response schemas do, so adding it closes a latent case
#:    rather than changing behaviour.
#: 2. ``default``, ``examples``, ``format`` — accepted, but dropped on purpose.
#:    ``default`` is meaningless once every property is required; ``examples``
#:    is documentation; ``format`` is a *coercion* rather than a narrowing
#:    (``format: date-time`` on a summary field measured turning the answer
#:    into a timestamp on both OpenAI models), and nothing in the engine wants
#:    that.
#:
#: The **narrowing** keywords are NOT dropped any more (fm#355).
#: ``minimum``/``maximum``/``minLength``/``maxLength``/``minItems``/``maxItems``/
#: ``pattern`` decide which documents validate, so dropping them asked the model
#: for a value range the Pydantic model then rejected client-side — the engine's
#: ``likelihood: float = Field(ge=0, le=1)`` fields reached the wire as bare
#: numbers and came back as ``95``. Measured accepted on gpt-4o-mini and
#: gpt-5.6-luna (``maxLength: 20`` → a 20-character answer, ``pattern:
#: ^[a-z ]+$`` → lowercase) and on gemini-3.7-flash / gemini-3.5-flash /
#: gemini-3.5-flash-lite via both ``responseSchema`` and
#: ``functionDeclarations`` (2026-09-17). The old comment here called them
#: "descriptive rather than structural"; they are the opposite, which is what
#: made the claim costly. See ``GeminiProvider._GEMINI_UNSUPPORTED_FIELDS``
#: for how hard each one bites on Gemini — ``minimum``/``maximum`` are
#: enforced, ``maxLength`` is honoured rather than hard-enforced, so the
#: client-side checks stay.
#:
#: ``exclusiveMinimum``/``exclusiveMaximum`` stay dropped: OpenAI accepts them,
#: but they are absent from Gemini's ``Schema`` type, and no engine schema emits
#: them — so carrying them would be an unmeasured wire change for no gain.
_STRICT_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "default",
        "examples",
        "format",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "uniqueItems",
    }
)


def to_strict_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Rewrite a Pydantic JSON schema into OpenAI's strict-mode subset.

    OpenAI enforces a schema natively only when the schema obeys three rules
    that Pydantic's output does not:

    1. every object carries ``additionalProperties: false``;
    2. every property appears in ``required`` — strict mode has no notion of an
       optional key, so a formerly-optional field becomes required-but-nullable
       (``anyOf: [T, {"type": "null"}]``);
    3. only a subset of validation keywords is accepted.

    **Why this is worth the transformation.** Without it the engine asks for
    enforcement it does not get: ``pydantic_to_openai_function`` emitted no
    ``strict`` key at all, so on a STRICT provider the schema tool was plain
    function calling — the model could omit a required field, the engine dropped
    the whole ``state_updates`` payload, and the turn advanced nothing. That is
    the BEST_EFFORT failure mode occurring on a provider documented as STRICT
    (fm#1051).

    Raises:
        StrictSchemaUnsupported: when the schema contains a construct the subset
            cannot express. The only one the project ever hit is a **free-form
            object** — a ``Dict[str, Any]`` field, which arrives as an object
            with no ``properties``. Strict mode would require
            ``additionalProperties: false`` on it, producing an object that can
            never hold a key, so every value it was supposed to carry would be
            structurally guaranteed absent. Refusing keeps such a schema on the
            unenforced path, which is worse than strict but far better than
            silently emptied.

            **No production schema reaches this today** (fm#1057): all six
            response schemas were given declared shapes and are strictly
            enforced. The valve is what keeps a schema that later grows a
            free-form field from being sent WITH a ``strict: true`` the API
            rejects outright; ``test_schema_strict_mode.py`` exercises it
            against a synthetic model.

            The second construct is a **recursive** ``$ref``. The rewrite
            inlines ``$defs`` (below) and a self-referencing definition cannot
            be inlined, so on the single-shot ``response_format`` path it is
            refused the same way rather than escaping as a bare ``ValueError``
            that the caller's fallback does not catch. The tool path is NOT
            covered by this wrap: :func:`pydantic_to_openai_function` inlines
            for itself before calling here, so a recursive schema raises the
            bare ``ValueError`` there and no handler in ``_build_schema_tool``
            catches it. No shipped response schema is recursive, so that is a
            latent hazard, not a reachable one; making the tool path degrade
            is a separate change (a fallback to the unenforced tool inside
            ``_build_schema_tool``, not a different exception class here).

    **``$defs`` are inlined first, not marked in place.** Pydantic emits every
    nested model as a ``$ref`` into a sibling ``$defs`` map. Walking only the
    root's ``properties`` marked the root and left every definition untouched —
    23 unmarked objects in ``InvestigationResponse_Diagnosis`` — and OpenAI
    answers that with ``400 Invalid schema for response_format ...
    'additionalProperties' is required to be supplied and to be false``. The
    tool converter never hit it because :func:`pydantic_to_strict_openai_tools`
    inlines through :func:`_inline_refs` before calling here; the single-shot
    ``response_format`` path (:mod:`structured_output_capability`) passes the
    raw ``model_json_schema()`` and did not. Inlining here, rather than adding a
    second walker over ``$defs``, means both callers reach the same flat shape
    through the same marking code. The two still inline separately (the tool
    path first, in :func:`pydantic_to_openai_function`; this path here), so
    what cannot drift is the strict marking, not the inlining itself.
    """
    try:
        schema = _inline_refs(schema)
    except ValueError as exc:
        raise StrictSchemaUnsupported(
            f"{schema.get('title', 'root')} cannot be flattened for strict "
            f"mode: {exc}"
        ) from exc

    def convert(node: Any, path: str) -> Any:
        if isinstance(node, list):
            return [convert(item, path) for item in node]
        if not isinstance(node, dict):
            return node

        out = {k: v for k, v in node.items() if k not in _STRICT_UNSUPPORTED_KEYWORDS}

        if out.get("type") == "object" or "properties" in out:
            # The discriminator is the PRESENCE of `properties`, not whether it
            # is non-empty. A model with no fields emits `"properties": {}` and
            # is perfectly expressible — it accepts exactly `{}`. A free-form
            # `Dict[str, Any]` emits no `properties` key at all, and that is the
            # one strict mode cannot represent.
            if "properties" not in out:
                raise StrictSchemaUnsupported(
                    f"{path or 'root'} is a free-form object (no declared "
                    "properties). Strict mode requires additionalProperties: "
                    "false, which would make it permanently empty."
                )
            properties = out["properties"]
            required = set(out.get("required", []))
            converted: Dict[str, Any] = {}
            for prop_name, prop_schema in properties.items():
                child = convert(
                    prop_schema, f"{path}.{prop_name}" if path else prop_name
                )
                if prop_name not in required:
                    # Optional becomes required-but-nullable. `null` is the wire
                    # spelling of "the model had nothing for this"; the Python
                    # side must tolerate it (see schemas.NullTolerantModel).
                    child = _nullable(child)
                converted[prop_name] = child
            out["properties"] = converted
            out["required"] = list(properties.keys())
            out["additionalProperties"] = False

        for key in ("items", "anyOf", "oneOf", "allOf", "prefixItems"):
            if key in out:
                out[key] = convert(out[key], path)

        return out

    # `_inline_refs` already returned a deep copy; `convert` never mutates.
    return convert(schema, "")


def _nullable(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Widen a property schema to admit ``null``, without double-wrapping."""
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if any(b.get("type") == "null" for b in branches if isinstance(b, dict)):
            return schema
        return {**schema, "anyOf": [*branches, {"type": "null"}]}

    if schema.get("type") == "null":
        return schema

    # Everything structural moves INTO the branch; only the annotations stay
    # outside, so they still describe the property as a whole.
    #
    # The split must be "annotations out" rather than "known structural keys
    # in": an allowlist of `type`/`enum`/`const`/`items` silently left
    # `properties`, `required` and `additionalProperties` as siblings of the
    # union, producing a branch of bare `{"type": "object"}` — an object with no
    # declared properties, which is the one shape strict mode rejects. Any
    # nested-model field with a default hit it.
    _ANNOTATIONS = ("title", "description")
    inner = {k: v for k, v in schema.items() if k not in _ANNOTATIONS}
    outer = {k: v for k, v in schema.items() if k in _ANNOTATIONS}
    if not inner:
        return schema
    return {**outer, "anyOf": [inner, {"type": "null"}]}


def pydantic_to_openai_function(
    model: Type[BaseModel],
    name: str = None,
    description: str = None,
) -> Dict[str, Any]:
    """Convert Pydantic model to OpenAI function calling schema

    Args:
        model: Pydantic model class
        name: Function name (defaults to model name)
        description: Function description (defaults to model docstring)

    Returns:
        OpenAI function schema dict

    Example:
        >>> schema = pydantic_to_openai_function(
        ...     ConsultantResponse,
        ...     name="respond_consultant",
        ...     description="Respond in consultant mode"
        ... )
        >>> # Use with OpenAI:
        >>> tools = [{"type": "function", "function": schema}]
    """
    if name is None:
        name = model.__name__

    if description is None:
        description = model.__doc__ or f"{model.__name__} response"

    # Get JSON schema from Pydantic. Pydantic v2 emits nested-model
    # references via a sibling $defs block + $ref pointers. Some
    # OpenAI-compatible providers (Fireworks observed) fail to dereference
    # those when the schema is passed as a tool's parameters — their
    # server-side resolver raises an AttributeError on the lookup.
    # Inlining all refs eliminates that whole class of bug and keeps the
    # tool's parameters schema self-contained.
    schema = _inline_refs(response_schema(model))

    # Convert to OpenAI function format
    function_schema = {
        "name": name,
        "description": description.strip(),
        "parameters": {
            "type": "object",
            "properties": schema.get("properties", {}),
            "required": schema.get("required", []),
        },
    }

    return function_schema


def pydantic_to_openai_tools(
    model: Type[BaseModel],
    name: str = None,
    description: str = None,
) -> list[Dict[str, Any]]:
    """Convert Pydantic model to OpenAI tools format

    This is a convenience wrapper that returns the format expected by
    the OpenAI API's tools parameter.

    Args:
        model: Pydantic model class
        name: Function name (defaults to model name)
        description: Function description (defaults to model docstring)

    Returns:
        List containing single tool dict in OpenAI format

    Example:
        >>> tools = pydantic_to_openai_tools(ConsultantResponse)
        >>> response = await route_model_call(
        ...     llm_provider,
        ...     prompt=prompt,
        ...     tools=tools,
        ...     tool_choice="required"
        ... )
    """
    function_schema = pydantic_to_openai_function(model, name, description)

    return [
        {
            "type": "function",
            "function": function_schema,
        }
    ]


def pydantic_to_strict_openai_tools(
    model: Type[BaseModel],
    name: str = None,
    description: str = None,
) -> list[Dict[str, Any]]:
    """``pydantic_to_openai_tools`` with native schema enforcement requested.

    Adds ``strict: true`` to the function definition and rewrites its parameters
    into OpenAI's strict subset, so the provider constrains generation instead of
    merely being asked nicely in the prompt.

    Falls back to the ordinary non-strict tool when the schema cannot be
    expressed strictly (see :func:`to_strict_schema`). No shipped response
    schema is in that category today — all six were given declared shapes in
    fm#1057 — so the fallback is the valve for a schema that later grows a
    free-form field. Returning a working unenforced tool is correct here: strict
    is an improvement to pursue where it is available, not a precondition for
    the turn running at all.

    The fallback catches only :class:`StrictSchemaUnsupported`. A recursive
    schema never reaches it on this path: :func:`pydantic_to_openai_tools`
    inlines ``$defs`` itself and raises a bare ``ValueError`` before the strict
    rewrite runs, so recursion fails the call rather than degrading it. Not a
    live hazard (nothing shipped is recursive), and not fixed by retyping that
    error — degrading here would need a fallback in the caller.
    """
    tools = pydantic_to_openai_tools(model, name, description)
    function = tools[0]["function"]
    try:
        function["parameters"] = to_strict_schema(function["parameters"])
    except StrictSchemaUnsupported as exc:
        logger.info(
            "strict_schema_unavailable: %s is not expressible in OpenAI's strict "
            "subset, so its tool stays unenforced (%s)",
            model.__name__,
            exception_log_name(exc),
        )
        return tools
    function["strict"] = True
    return tools


def omit_schema_properties(
    schema: Dict[str, Any], names: Iterable[str]
) -> Dict[str, Any]:
    """A copy of *schema* without the top-level properties *names* (#1770).

    The names leave ``properties`` and ``required``, and every ``$defs`` entry
    no longer referenced, transitively, from what remains is pruned, so no
    trace of the dropped fields is sent. A tool dict (``{"function":
    {"parameters": ...}}``) is reduced through its ``function.parameters``;
    one without parameters has nothing to omit. *names* is never a ``str``.
    """
    if isinstance(names, str):
        raise TypeError("names must be an iterable of property names, not a str")
    names = frozenset(names)
    out = copy.deepcopy(schema)
    function = out.get("function")
    target = function.get("parameters") if isinstance(function, dict) else out
    if not isinstance(target, dict):
        return out
    for name in names:
        target.get("properties", {}).pop(name, None)
    if isinstance(target.get("required"), list):
        target["required"] = [r for r in target["required"] if r not in names]
    defs = target.get("$defs")
    if not isinstance(defs, dict):
        return out

    def refs(node: Any) -> Iterator[str]:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                yield ref[len("#/$defs/") :]
            for value in node.values():
                yield from refs(value)
        elif isinstance(node, list):
            for value in node:
                yield from refs(value)

    live: set[str] = set()
    pending = list(refs({k: v for k, v in target.items() if k != "$defs"}))
    while pending:
        key = pending.pop()
        if key not in live and key in defs:
            live.add(key)
            pending.extend(refs(defs[key]))
    target["$defs"] = {key: value for key, value in defs.items() if key in live}
    return out


def create_json_mode_format() -> Dict[str, str]:
    """Create response_format for simple JSON mode

    This enables JSON mode without strict schema validation.
    Compatible with more models but less reliable than json_schema mode.

    Returns:
        Response format dict for JSON mode

    Example:
        >>> response_format = create_json_mode_format()
        >>> response = await route_model_call(
        ...     llm_provider,
        ...     prompt=prompt,
        ...     response_format=response_format
        ... )
    """
    return {"type": "json_object"}
