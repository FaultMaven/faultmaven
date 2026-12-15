"""The LLM model spec: one data file owns each provider's default model and
picker list, the price table and the context-window table (#3435).

The packaged ``llm_model_spec.toml`` is read once per process. A file that
does not parse, or names an unknown field, raises :class:`ModelSpecError`,
which refuses the settings build in every mode. Format:
``docs/architecture/specifications/llm-configuration-design.md`` §"The model
spec file".

The matching rules stay with their readers (``infrastructure/llm/pricing.py``,
``utils/model_context.py``). Stdlib only at import, so both can import it
from the hot path.
"""

from __future__ import annotations

import functools
import math
import re
import tomllib
from dataclasses import dataclass
from datetime import date
from importlib import resources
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
}
_BUCKETS = ("input", "output", "cache_read", "cache_write")
_WINDOW_FIELDS = {"context_window", "response_reserve"}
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


@dataclass(frozen=True)
class ModelSpec:
    """The model spec, read from its file."""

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
    for bucket, value in _table(row, source, where, set(_BUCKETS)).items():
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


def _check_raw(raw: dict, source: str, known: set) -> None:
    """Every key and value of the file, as read."""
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
# Build
# ---------------------------------------------------------------------------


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
    """The rules that hold across tables. That a closed catalogue prices every
    model it lists needs the price matcher, so pricing checks it
    (``refuse_unpriced_listed_models``), on the settings build."""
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
        if provider.open_catalogue or provider.zero_cost:
            continue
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


def _spec_from_raw(raw: dict, source: str) -> ModelSpec:
    _check_raw(raw, source, set(raw.get("providers", {})))
    return _build(raw, source)


@functools.lru_cache(maxsize=None)
def load_model_spec() -> ModelSpec:
    """The packaged spec, read once per process."""
    files = resources.files("faultmaven.config")
    text = files.joinpath(PACKAGED_SPEC).read_text("utf-8")
    return _spec_from_raw(_parse(text, PACKAGED_SPEC), PACKAGED_SPEC)


def active_model_spec() -> ModelSpec:
    """The spec this process runs on."""
    return load_model_spec()
