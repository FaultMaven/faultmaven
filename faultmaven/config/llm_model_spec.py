"""The LLM model spec: one data file owns each provider's default model and
picker list, the price table and the context-window table (#3435).

The packaged ``llm_model_spec.toml`` is always read; an operator file named by
``LLM_MODEL_SPEC_FILE`` is merged over it and never replaces it. A file that
does not parse, or names an unknown provider or field, raises
:class:`ModelSpecError`, which refuses the settings build in every mode. Each
file is read once per process. Format and merge rules:
``docs/architecture/specifications/llm-configuration-design.md`` §"The model
spec file".

The settings validator is the one reader that passes a path. Every other
reader calls :func:`active_model_spec`: the path of the installed settings,
which ``config/settings.py`` hands over each time it installs them.

The matching rules stay with their readers (``infrastructure/llm/pricing.py``,
``utils/model_context.py``). Stdlib only at import, so both can import it
from the hot path.
"""

from __future__ import annotations

import functools
import math
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

PACKAGED_SPEC = "llm_model_spec.toml"

#: The response reserve of a context window that names none.
DEFAULT_RESPONSE_RESERVE = 6_000

_TOP_LEVEL = {
    "providers",
    "prices",
    "price_inherits",
    "price_changes",
    "context_windows",
}
_PROVIDER_FIELDS = {
    "default_model",
    "models",
    "open_catalogue",
    "zero_cost",
    "context_window_fallback",
    "role_defaults",
}
#: The roles a provider may name a default model for (#3436, R3).
_ROLE_DEFAULT_ROLES = {"classifier", "synthesis"}
_BUCKETS = ("input", "output", "cache_read", "cache_write")
_WINDOW_FIELDS = {"context_window", "response_reserve"}
#: How deep the operator file merges per section: a row below this depth (a
#: price row, a dated change, a context window) is replaced whole.
_ROW_DEPTH = {"prices": 1, "price_changes": 2, "context_windows": 0}
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class ModelSpecError(RuntimeError):
    """A model spec file that cannot be used. The message names the file,
    the key path and the reason, never the file's content. Not a
    ``ValueError``: raised in a settings validator, pydantic would wrap one
    into an error that echoes the settings' input, API keys included."""


@dataclass(frozen=True)
class TokenRates:
    """USD per 1,000,000 tokens, per bucket. All buckets disjoint."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0


@dataclass(frozen=True)
class ModelWindow:
    """A model's context window and recommended response reserve, in tokens."""

    context_window: int
    response_reserve: int = DEFAULT_RESPONSE_RESERVE


@dataclass(frozen=True)
class ProviderModels:
    """One provider's default model, picker list and catalogue flags."""

    default_model: Optional[str]
    models: Tuple[str, ...]
    open_catalogue: bool
    zero_cost: bool
    context_window_fallback: Optional[str]
    #: The model a role runs on this provider when it names none (#3436, R3).
    role_defaults: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelSpec:
    """The model spec: the packaged file, with the operator file over it."""

    providers: Mapping[str, ProviderModels]
    prices: Mapping[str, Mapping[str, TokenRates]]
    price_inherits: Mapping[str, str]
    price_changes: Mapping[str, Mapping[str, Tuple[Tuple[date, TokenRates], ...]]]
    context_windows: Mapping[str, ModelWindow]
    source: str

    def rates_on(self, today: date) -> Dict[str, Dict[str, TokenRates]]:
        """Each provider's price table as it stands on ``today``: its own rows
        with their dated changes applied, over the rows it inherits."""

        def own(provider: str) -> Dict[str, TokenRates]:
            table = dict(self.prices.get(provider, {}))
            for key, changes in self.price_changes.get(provider, {}).items():
                for effective, rates in changes:
                    if today >= effective:
                        table[key] = rates
            return table

        tables = {}
        for provider in self.providers:
            table = (
                dict(own(self.price_inherits[provider]))
                if provider in self.price_inherits
                else {}
            )
            table.update(own(provider))
            if table or provider in self.prices or provider in self.price_inherits:
                tables[provider] = table
        return tables

    def zero_cost_providers(self) -> frozenset:
        return frozenset(name for name, p in self.providers.items() if p.zero_cost)


# ---------------------------------------------------------------------------
# Validation of one file's raw table
# ---------------------------------------------------------------------------


def _fail(source: str, where: str, reason: str) -> ModelSpecError:
    return ModelSpecError(f"{source}: {where}: {reason}")


def _table(value: Any, source: str, where: str, allowed: Optional[set] = None) -> dict:
    if not isinstance(value, dict):
        raise _fail(source, where, "must be a table")
    if allowed is not None:
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise _fail(source, where, f"unknown field(s) {', '.join(unknown)}")
    return value


def _model_key(key: str, source: str, where: str) -> None:
    if not key or key != key.strip().lower():
        raise _fail(
            source, f"{where}.{key!r}", "a key must be non-empty and lower-case"
        )


def _number(value: Any, source: str, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail(source, where, "must be a number")
    if not math.isfinite(value) or value < 0:
        raise _fail(source, where, "must be finite and at least 0")


def _check_rates(row: Any, source: str, where: str) -> None:
    row = _table(row, source, where, set(_BUCKETS))
    missing = [bucket for bucket in ("input", "output") if bucket not in row]
    if missing:
        raise _fail(source, where, f"needs {' and '.join(missing)}")
    for bucket, value in row.items():
        _number(value, source, f"{where}.{bucket}")


def _check_window(row: Any, source: str, where: str) -> None:
    row = _table(row, source, where, _WINDOW_FIELDS)
    for name in _WINDOW_FIELDS & set(row):
        if (
            isinstance(row[name], bool)
            or not isinstance(row[name], int)
            or row[name] < 0
        ):
            raise _fail(source, f"{where}.{name}", "must be a whole number of tokens")
    if not row.get("context_window"):
        raise _fail(source, where, "needs a positive context_window")
    if row.get("response_reserve", DEFAULT_RESPONSE_RESERVE) >= row["context_window"]:
        raise _fail(source, where, "response_reserve must be below context_window")


def _check_provider(row: Any, source: str, where: str) -> None:
    row = _table(row, source, where, _PROVIDER_FIELDS)
    for name in ("default_model", "context_window_fallback"):
        if name in row and (not isinstance(row[name], str) or not row[name].strip()):
            raise _fail(source, f"{where}.{name}", "must be a non-empty string")
    for name in ("open_catalogue", "zero_cost"):
        if name in row and not isinstance(row[name], bool):
            raise _fail(source, f"{where}.{name}", "must be true or false")
    models = row.get("models", [])
    if not isinstance(models, list) or not all(
        isinstance(m, str) and m.strip() for m in models
    ):
        raise _fail(source, f"{where}.models", "must be a list of non-empty strings")
    defaults = _table(
        row.get("role_defaults", {}),
        source,
        f"{where}.role_defaults",
        _ROLE_DEFAULT_ROLES,
    )
    for role, model in defaults.items():
        if not isinstance(model, str) or not model.strip():
            raise _fail(
                source, f"{where}.role_defaults.{role}", "must be a non-empty string"
            )


def _check_raw(raw: dict, source: str, known: set) -> None:
    """Every key and value of one file, before any merge."""
    _table(raw, source, "top level", _TOP_LEVEL)

    def provider_table(section: str) -> dict:
        table = _table(raw.get(section, {}), source, section)
        unknown = sorted(set(table) - known)
        if unknown:
            raise _fail(source, section, f"unknown provider(s) {', '.join(unknown)}")
        return table

    for name, row in provider_table("providers").items():
        _check_provider(row, source, f"providers.{name}")
    for name, rows in provider_table("prices").items():
        for key, row in _table(rows, source, f"prices.{name}").items():
            _model_key(key, source, f"prices.{name}")
            _check_rates(row, source, f"prices.{name}.{key!r}")
    for name, target in provider_table("price_inherits").items():
        if not isinstance(target, str):
            raise _fail(source, f"price_inherits.{name}", "must name a provider")
    for name, keys in provider_table("price_changes").items():
        for key, changes in _table(keys, source, f"price_changes.{name}").items():
            _model_key(key, source, f"price_changes.{name}")
            for when, row in _table(
                changes, source, f"price_changes.{name}.{key!r}"
            ).items():
                where = f"price_changes.{name}.{key!r}.{when!r}"
                try:
                    date.fromisoformat(when)
                except ValueError:
                    when = ""
                if not _ISO_DATE.fullmatch(when):
                    raise _fail(source, where, "the key must be a YYYY-MM-DD date")
                _check_rates(row, source, where)
    for key, row in _table(
        raw.get("context_windows", {}), source, "context_windows"
    ).items():
        _model_key(key, source, "context_windows")
        _check_window(row, source, f"context_windows.{key!r}")


# ---------------------------------------------------------------------------
# Merge and build
# ---------------------------------------------------------------------------


def _deep_merge(base: dict, over: dict, depth: int = -1) -> dict:
    """``over`` merged into a copy of ``base``: tables key by key down to
    ``depth`` levels (-1: every level), lists as a union in order, any other
    value replaced."""
    merged = dict(base)
    for key, value in over.items():
        if depth and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value, depth - 1)
        elif isinstance(value, list) and isinstance(merged.get(key), list):
            merged[key] = merged[key] + [v for v in value if v not in merged[key]]
        else:
            merged[key] = value
    return merged


def _merge_overlay(packaged: dict, overlay: dict) -> dict:
    """The overlay over the packaged file. An overlay price row drops the
    packaged dated changes for that row unless the overlay states its own:
    otherwise a packaged change would replace the operator's rate on its date."""
    changes = {p: dict(keys) for p, keys in packaged.get("price_changes", {}).items()}
    for provider, rows in overlay.get("prices", {}).items():
        for key in rows:
            changes.get(provider, {}).pop(key, None)
    merged = {**packaged, "price_changes": changes}
    for section, table in overlay.items():
        merged[section] = _deep_merge(
            merged.get(section, {}), table, _ROW_DEPTH.get(section, -1)
        )
    return merged


def _rates(row: dict) -> TokenRates:
    return TokenRates(**{bucket: float(row.get(bucket, 0.0)) for bucket in _BUCKETS})


def _build(raw: dict, source: str) -> ModelSpec:
    providers = {
        name: ProviderModels(
            default_model=row.get("default_model"),
            models=tuple(row.get("models", ())),
            open_catalogue=row.get("open_catalogue", False),
            zero_cost=row.get("zero_cost", False),
            context_window_fallback=row.get("context_window_fallback"),
            role_defaults=row.get("role_defaults", {}),
        )
        for name, row in raw.get("providers", {}).items()
    }
    spec = ModelSpec(
        providers=providers,
        prices={
            p: {k: _rates(row) for k, row in rows.items()}
            for p, rows in raw.get("prices", {}).items()
        },
        price_inherits=dict(raw.get("price_inherits", {})),
        price_changes={
            p: {
                k: tuple(
                    sorted(
                        (date.fromisoformat(d), _rates(row)) for d, row in dated.items()
                    )
                )
                for k, dated in keys.items()
            }
            for p, keys in raw.get("price_changes", {}).items()
        },
        context_windows={
            k: ModelWindow(
                row["context_window"],
                row.get("response_reserve", DEFAULT_RESPONSE_RESERVE),
            )
            for k, row in raw.get("context_windows", {}).items()
        },
        source=source,
    )
    _check_across(spec, source)
    return spec


def _check_across(spec: ModelSpec, source: str) -> None:
    """The rules that hold across tables, on the merged spec. That a closed
    catalogue prices every model it lists needs the price matcher, so pricing
    checks it (``refuse_unpriced_listed_models``), on the settings build."""
    for name, target in spec.price_inherits.items():
        if (
            target not in spec.providers
            or target == name
            or target in spec.price_inherits
        ):
            raise _fail(
                source,
                f"price_inherits.{name}",
                "must name another provider that inherits from none",
            )
    for name, provider in spec.providers.items():
        fallback = provider.context_window_fallback
        if fallback is not None and fallback not in spec.context_windows:
            raise _fail(
                source,
                f"providers.{name}.context_window_fallback",
                "names no context_windows key",
            )
        if provider.open_catalogue:
            if provider.role_defaults:
                raise _fail(
                    source,
                    f"providers.{name}.role_defaults",
                    "an open catalogue names no role default",
                )
            continue
        for role, model in provider.role_defaults.items():
            if model not in provider.models:
                raise _fail(
                    source,
                    f"providers.{name}.role_defaults.{role}",
                    "a role default must be in the provider's models",
                )
        if (
            provider.default_model is not None
            and provider.default_model not in provider.models
        ):
            raise _fail(
                source,
                f"providers.{name}.default_model",
                "a closed catalogue's default must be in its models",
            )


def _parse(text: str, source: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ModelSpecError(f"{source}: not valid TOML ({exc})") from None


def load_model_spec(overlay_path: Optional[str] = None) -> ModelSpec:
    """The packaged spec with the file at ``overlay_path`` merged over it; a
    blank path is none."""
    return _load((overlay_path or "").strip() or None)


@functools.lru_cache(maxsize=None)
def _load(overlay_path: Optional[str]) -> ModelSpec:
    files = resources.files("faultmaven.config")
    raw = _parse(files.joinpath(PACKAGED_SPEC).read_text("utf-8"), PACKAGED_SPEC)
    known = set(raw.get("providers", {}))
    _check_raw(raw, PACKAGED_SPEC, known)
    if overlay_path is None:
        return _build(raw, PACKAGED_SPEC)
    try:
        text = Path(overlay_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ModelSpecError(
            f"{overlay_path}: cannot be read ({type(exc).__name__})"
        ) from None
    overlay = _parse(text, overlay_path)
    _check_raw(overlay, overlay_path, known)
    return _build(_merge_overlay(raw, overlay), overlay_path)


_installed_path: Optional[str] = None


def set_installed_spec_file(path: Optional[str]) -> None:
    """Called by ``config/settings.py`` only, as it installs settings."""
    global _installed_path
    _installed_path = path


def active_model_spec() -> ModelSpec:
    """The spec the installed settings name; the packaged one before any are
    installed."""
    return load_model_spec(_installed_path)
