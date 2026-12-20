"""Engines the harness scores, behind one small interface.

``main`` is the shared secret grammar on the checked-out tree
(``secret_patterns``). Any other engine is a Python file or module that
exposes ``find_secrets(text)``, returning objects with ``start``, ``end`` and
``type`` (or ``entity_type``) or ``(start, end, type)`` tuples, and
optionally ``redact(text, mark)`` with ``mark(span, value) -> str``; without
it the harness writes the marks itself. An engine that counts its own work
exposes ``steps(text) -> int`` (the whole-call cap's counter, plan 7 §3 BD);
one with a whole-call cap exposes ``find_secrets_capped(text, cap)``, or takes
``cap=`` in ``find_secrets`` (the spans it writes when the cap is ``cap``), and ``reached_cap(text) -> bool``
(whether the call at its real cap stopped reading).

    --engine main
    --engine path/to/candidate.py
    --engine package.module
"""

from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import inspect
import pathlib
from dataclasses import dataclass
from typing import Any, Callable, Optional

from tests.eval.redaction_acceptance.styles import MarkFn, apply

Span = tuple[int, int, str]
#: Types a grammar row does not score: network identifiers, not credentials.
NETWORK_TYPES = frozenset({"IP_ADDRESS", "MAC_ADDRESS", "IP", "MAC"})


@dataclass
class Engine:
    name: str
    find: Callable[[str], list[Span]]
    redact: Callable[[str, MarkFn], str]
    steps: Optional[Callable[[str], int]] = None
    find_capped: Optional[Callable[[str, int], list[Span]]] = None
    reached_cap: Optional[Callable[[str], bool]] = None
    token_prefix_re: Any = None
    shape_parts: Any = None
    cap: Optional[int] = None  # the whole-call cap, when the module names one

    def credential_spans(self, text: str) -> list[Span]:
        return [s for s in self.find(text) if s[2] not in NETWORK_TYPES]


def _as_span(obj: Any) -> Span:
    if isinstance(obj, tuple):
        return int(obj[0]), int(obj[1]), str(obj[2])
    kind = getattr(obj, "type", None) or getattr(obj, "entity_type")
    return int(obj.start), int(obj.end), str(kind)


def main_engine() -> Engine:
    from faultmaven.infrastructure.security import secret_patterns as sp

    patterns = sp.SANITIZER_PATTERNS
    sp.prepare(patterns)

    def find(text: str) -> list[Span]:
        return [_as_span(s) for s in sp.find_redaction_spans(text, patterns) or ()]

    def redact(text: str, mark: MarkFn) -> str:
        return sp.redact_spans(text, patterns, lambda s, v: mark(s.entity_type, v))

    return Engine("main", find, redact)


def module_engine(module: Any, name: str) -> Engine:
    find_secrets = module.find_secrets
    own_redact = getattr(module, "redact", None)

    def find(text: str) -> list[Span]:
        return [_as_span(s) for s in find_secrets(text)]

    def redact(text: str, mark: MarkFn) -> str:
        if own_redact is None:
            return apply(text, find(text), mark)
        return own_redact(text, lambda s, v: mark(_as_span(s)[2], v))

    capped = getattr(module, "find_secrets_capped", None)
    if capped is None and "cap" in inspect.signature(find_secrets).parameters:

        def capped(text: str, cap: int) -> Any:
            return find_secrets(text, cap=cap)

    def find_capped(text: str, cap: int) -> list[Span]:
        return [_as_span(s) for s in capped(text, cap)]

    return Engine(
        name,
        find,
        redact,
        getattr(module, "steps", None),
        find_capped if capped is not None else None,
        getattr(module, "reached_cap", None),
        getattr(module, "TOKEN_PREFIX_RE", None),
        getattr(module, "SHAPE_PARTS", None),
        getattr(module, "CAP", None),
    )


def secrets_engine() -> Engine:
    """The single-pass finder (plan 7), judged by its own shape table's
    prefix rule. It has no parts table: the runbook gate reads it from stage
    C, so the parts half of ``shape_spans`` is not applied before then."""
    from faultmaven.infrastructure.security.secrets import engine, shapes

    return dataclasses.replace(
        module_engine(engine, "secrets"),
        token_prefix_re=shapes.TOKEN_PREFIX_RE,
        shape_parts={},
    )


def load(spec: str) -> Engine:
    if spec == "main":
        return main_engine()
    if spec == "secrets":
        return secrets_engine()
    path = pathlib.Path(spec)
    if path.suffix == ".py" and path.exists():
        loader = importlib.util.spec_from_file_location(path.stem, path)
        assert loader is not None and loader.loader is not None
        module = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(module)
        return module_engine(module, path.stem)
    return module_engine(importlib.import_module(spec), spec)
