"""The LLM model spec file: packaged, strictly read, and an operator file merged
over it (#3435)."""

from __future__ import annotations

import re
import tomllib
import traceback
from dataclasses import replace
from datetime import date
from importlib import resources
from pathlib import Path

import pytest

from faultmaven.config import settings as settings_module
from faultmaven.config.llm_model_spec import (
    PACKAGED_SPEC,
    ModelSpecError,
    ModelWindow,
    TokenRates,
    active_model_spec,
    load_model_spec,
)
from faultmaven.config.role_routing import resolve_role
from faultmaven.config.settings import LLMProvider, LLMSettings
from faultmaven.infrastructure.llm import pricing
from faultmaven.infrastructure.llm.pricing import rates_in
from faultmaven.infrastructure.llm.providers.registry import PROVIDER_SCHEMA

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]


def _packaged_raw() -> dict:
    text = (
        resources.files("faultmaven.config").joinpath(PACKAGED_SPEC).read_text("utf-8")
    )
    return tomllib.loads(text)


@pytest.fixture
def overlay(tmp_path):
    """Write ``text`` to a new operator spec file and return its path. A new
    file each time: a path is read once per process."""
    written = []

    def write(text: str) -> str:
        written.append(text)
        path = tmp_path / f"spec{len(written)}.toml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    return write


# ---------------------------------------------------------------------------
# The packaged file
# ---------------------------------------------------------------------------


def test_packaged_file_ships_in_the_wheel():
    assert _packaged_raw()["providers"]
    package_data = tomllib.loads((_REPO / "pyproject.toml").read_text())["tool"][
        "setuptools"
    ]["package-data"]["faultmaven.config"]
    assert PACKAGED_SPEC in package_data


def test_packaged_providers_are_the_known_providers():
    names = set(load_model_spec().providers)
    assert names == set(PROVIDER_SCHEMA)
    assert names == {p.value for p in LLMProvider} - {LLMProvider.NOT_SET.value}


def test_every_closed_catalogue_offers_its_default_and_prices_its_models():
    """The picker never offers a model whose spend reports as $0, and never
    pre-selects one absent from its own list."""
    spec = load_model_spec()
    tables = spec.rates_on(date.today())
    for name, provider in spec.providers.items():
        if provider.open_catalogue:
            continue
        assert provider.models, name
        assert provider.default_model in provider.models, name
        for model in provider.models:
            assert rates_in(tables[name], model) is not None, (name, model)


def test_every_default_is_priced():
    """A deployment that changed nothing reports its spend, open catalogues
    included."""
    spec = load_model_spec()
    tables = spec.rates_on(date.today())
    for name, provider in spec.providers.items():
        if provider.default_model:
            assert rates_in(tables[name], provider.default_model) is not None, name


def test_open_catalogues_are_the_three_that_cannot_be_enumerated():
    spec = load_model_spec()
    assert {n for n, p in spec.providers.items() if p.open_catalogue} == {
        "azure",
        "openrouter",
        "local",
    }
    assert spec.providers["local"].default_model is None


def test_the_rules_provider_table_names_each_spec_default():
    """The agent rules show each default beside the provider's notes; the
    file owns it, so a changed default fails here until the row follows."""
    rules = (_REPO / ".claude/rules/llm-providers.md").read_text()
    rows = [line.split("|") for line in rules.splitlines() if line.startswith("| ")]
    header = [cell.strip() for cell in rows[0]]
    column = header.index("Default model")
    for name, provider in load_model_spec().providers.items():
        if provider.default_model is None:
            continue
        key = PROVIDER_SCHEMA[name]["api_key_var"]
        row = [r for r in rows if f"`{key}`" in r[2]]
        assert len(row) == 1, name
        assert provider.default_model in row[0][column], (name, row[0][column])


def test_an_inheriting_provider_own_rows_apply_over_the_inherited(overlay):
    spec = load_model_spec(
        overlay("[prices.openrouter.'claude-opus-5-5']\ninput = 9.0\noutput = 1.0\n")
    )
    table = spec.rates_on(date.today())["openrouter"]
    assert table["claude-opus-5-5"] == TokenRates(input=9.0, output=1.0)
    assert table["claude-sonnet-4-6"] == spec.prices["anthropic"]["claude-sonnet-4-6"]


# ---------------------------------------------------------------------------
# Strict reading: each operator file below is refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change, reason",
    [
        ("[prices.mistral.'m']\ninput = 1.0\n", "unknown provider(s) mistral"),
        ("[providers.openai]\ncolour = 'blue'\n", "unknown field(s) colour"),
        ("[models]\nx = 1\n", "unknown field(s) models"),
        ("[prices.openai.'gpt-9']\nprice = 1.0\n", "unknown field(s) price"),
        (
            "[context_windows.'gpt-9']\ncontext_window = 9\nwidth = 1\n",
            "unknown field(s) width",
        ),
        # The bare-key trap: unquoted, this is the key "gpt-5" holding "6-luna".
        (
            "[prices.openai]\ngpt-5.6-luna = { input = 1.0 }\n",
            "unknown field(s) 6-luna",
        ),
        ("[prices.openai.'GPT-9']\ninput = 1.0\n", "lower-case"),
        ("[prices.openai.'gpt-9']\noutput = 1.0\ninput = true\n", "must be a number"),
        ("[prices.openai.'gpt-9']\noutput = 1.0\ninput = -1.0\n", "at least 0"),
        ("[prices.openai.'gpt-9']\noutput = 1.0\ninput = nan\n", "at least 0"),
        (
            "[price_changes.openai.'gpt-6-luna'.'2027-1-1']\ninput = 1.0\n",
            "YYYY-MM-DD",
        ),
        (
            "[context_windows.'gpt-9']\ncontext_window = 9000\n"
            "response_reserve = 9000\n",
            "below",
        ),
        ("[context_windows.'gpt-9']\ncontext_window = 1.5\n", "whole number"),
        ("[prices.openai.'gpt-9']\ninput = 1.0\n", "needs output"),
        (
            "[price_changes.gemini.'gemini-3.7-flash'.'2027-02-01']\noutput = 1.0\n",
            "needs input",
        ),
        ("[context_windows.'gpt-4o']\nresponse_reserve = 1_000\n", "positive"),
        ("[providers.openai]\nopen_catalogue = 'yes'\n", "true or false"),
        ("[providers.openai]\nmodels = 'gpt-9'\n", "list of non-empty strings"),
        ("[price_inherits]\nazure = 'mistral'\n", "another provider"),
        ("[price_inherits]\nazure = 'openrouter'\n", "another provider"),
        (
            "[providers.openai]\ndefault_model = 'gpt-9'\n",
            "default must be in its models",
        ),
        (
            "[providers.anthropic]\ncontext_window_fallback = 'nope'\n",
            "names no context_windows key",
        ),
    ],
)
def test_a_bad_table_is_refused(overlay, change, reason):
    path = overlay(change)
    with pytest.raises(ModelSpecError, match=re.escape(reason)) as refused:
        load_model_spec(path)
    assert str(refused.value).startswith(f"{path}: ")


def test_a_listed_model_with_no_price_refuses_the_settings(monkeypatch, overlay):
    """The picker never offers a model whose spend reads $0."""
    path = overlay("[providers.openai]\nmodels = ['gpt-9']\n")
    reason = f"{path}: providers.openai.models: no price for gpt-9"
    with pytest.raises(ModelSpecError, match=re.escape(reason)):
        _settings(monkeypatch, LLM_MODEL_SPEC_FILE=path)
    monkeypatch.delenv("LLM_MODEL_SPEC_FILE")
    _settings(monkeypatch)


def test_text_that_is_not_toml_is_refused(overlay):
    path = overlay("not = [toml\n")
    with pytest.raises(ModelSpecError, match=re.escape(f"{path}: not valid TOML")):
        load_model_spec(path)


def test_a_file_that_cannot_be_read_is_refused(tmp_path):
    missing = str(tmp_path / "absent.toml")
    with pytest.raises(ModelSpecError) as refused:
        load_model_spec(missing)
    assert str(refused.value) == f"{missing}: cannot be read (FileNotFoundError)"


# ---------------------------------------------------------------------------
# The operator file merges over the packaged one
# ---------------------------------------------------------------------------


def test_tables_merge_by_key_and_lists_by_union(overlay):
    packaged = load_model_spec()
    spec = load_model_spec(
        overlay(
            "[providers.azure]\nmodels = ['gpt-6-luna-1', 'my-deployment']\n"
            "[prices.azure.'my-deployment']\ninput = 1.0\noutput = 2.0\n"
            "[context_windows.'my-deployment']\ncontext_window = 64_000\n"
        )
    )
    listed = packaged.providers["azure"].models
    assert spec.providers["azure"].models == (
        *listed,
        *(m for m in ("gpt-6-luna-1", "my-deployment") if m not in listed),
    )
    assert spec.providers["azure"].default_model == "gpt-6-luna-1"
    assert spec.prices["azure"]["my-deployment"] == TokenRates(1.0, 2.0)
    assert spec.prices["azure"]["gpt-6-luna"] == packaged.prices["azure"]["gpt-6-luna"]
    assert spec.context_windows["my-deployment"] == ModelWindow(64_000)
    assert spec.context_windows["gpt-4o"] == packaged.context_windows["gpt-4o"]
    # A row is replaced whole, read as in the packaged file: the packaged
    # cache buckets do not survive.
    spec = load_model_spec(
        overlay("[prices.openai.'gpt-4o']\ninput = 3.0\noutput = 11.0\n")
    )
    assert spec.prices["openai"]["gpt-4o"] == TokenRates(3.0, 11.0)


def test_an_operator_window_row_is_read_whole(overlay):
    """Its reserve is the default, never the packaged row's."""
    spec = load_model_spec(
        overlay("[context_windows.'claude']\ncontext_window = 7_000\n")
    )
    assert spec.context_windows["claude"] == ModelWindow(7_000)


def test_a_blank_path_is_the_packaged_spec():
    assert load_model_spec(" ") is load_model_spec(None) is load_model_spec()


def test_an_operator_price_drops_the_packaged_dated_change(overlay):
    """Else the packaged change would replace the operator's rate on its date."""
    after = date(2027, 1, 2)
    spec = load_model_spec(
        overlay("[prices.gemini.'gemini-3.7-flash']\ninput = 0.5\noutput = 2.0\n")
    )
    assert spec.rates_on(after)["gemini"]["gemini-3.7-flash"] == TokenRates(0.5, 2.0)
    packaged = load_model_spec().rates_on(after)["gemini"]["gemini-3.8-flash"]
    assert spec.rates_on(after)["gemini"]["gemini-3.8-flash"] == packaged


def test_an_operator_dated_change_is_kept(overlay):
    change = "[price_changes.gemini.'gemini-3.7-flash'.'2027-02-01']\n"
    change += "input = 0.7\noutput = 2.5\n"
    spec = load_model_spec(
        overlay(
            "[prices.gemini.'gemini-3.7-flash']\ninput = 0.5\noutput = 2.0\n" + change
        )
    )
    rates = spec.rates_on(date(2027, 1, 15))["gemini"]["gemini-3.7-flash"]
    assert rates == TokenRates(0.5, 2.0)
    rates = spec.rates_on(date(2027, 2, 1))["gemini"]["gemini-3.7-flash"]
    assert rates == TokenRates(0.7, 2.5)
    # With no operator row: the packaged row, its change, then the operator's.
    spec, packaged = load_model_spec(overlay(change)), load_model_spec()
    for day in (date(2026, 12, 31), date(2027, 1, 15)):
        assert (
            spec.rates_on(day)["gemini"]["gemini-3.7-flash"]
            == packaged.rates_on(day)["gemini"]["gemini-3.7-flash"]
        )
    rates = spec.rates_on(date(2027, 2, 1))["gemini"]["gemini-3.7-flash"]
    assert rates == TokenRates(0.7, 2.5)


# ---------------------------------------------------------------------------
# Settings: defaults come from the spec
# ---------------------------------------------------------------------------


def _settings(monkeypatch, **env):
    for name in [f.upper() for f in LLMSettings.model_fields if f.endswith("_model")]:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return LLMSettings()


def test_unset_and_blank_models_take_the_spec_default(monkeypatch):
    spec = load_model_spec()
    for chat_model, expected in (
        ("", spec.providers["openai"].default_model),
        ("gpt-5.4-mini", "gpt-5.4-mini"),
    ):
        llm = _settings(monkeypatch, CHAT_PROVIDER="openai", CHAT_MODEL=chat_model)
        assert resolve_role(llm, "chat").model == expected
    # A role with a spec role default takes it, not the chat model.
    llm = _settings(monkeypatch, CHAT_PROVIDER="gemini", CHAT_MODEL="")
    assert resolve_role(llm, "classifier").model == (
        spec.providers["gemini"].role_defaults["classifier"]
    )


def test_a_spec_that_cannot_be_used_refuses_the_settings(monkeypatch, overlay):
    """Refused as itself, never wrapped into an error echoing the input."""
    path = overlay("[prices.mistral.'m']\ninput = 1.0\noutput = 1.0\n")
    planted = "-".join(["sk", "planted", str(3435)])  # not in this source text
    with pytest.raises(ModelSpecError, match="unknown provider") as raised:
        _settings(monkeypatch, OPENAI_API_KEY=planted, LLM_MODEL_SPEC_FILE=path)
    assert planted not in "".join(traceback.format_exception(raised.value))


@pytest.fixture
def install(monkeypatch):
    """Install settings naming an operator file; reset them afterwards."""

    def installed(path: str):
        class _Installed:
            llm = _settings(monkeypatch, LLM_MODEL_SPEC_FILE=path)

        settings_module.install_settings(_Installed)
        return _Installed

    monkeypatch.delenv("LLM_PRICING_OVERRIDES", raising=False)
    settings_module.reset_settings()
    pricing.reload_rates()
    yield installed
    settings_module.reset_settings()
    pricing.reload_rates()


def test_readers_follow_the_installed_settings(install, overlay):
    """Before any settings are installed the process runs the packaged spec;
    after, the file they name, and pricing rebuilds its table."""
    assert active_model_spec() is load_model_spec()
    assert pricing.lookup_rates("openai", "gpt-4o").input == 2.50

    path = overlay("[prices.openai.'gpt-4o']\ninput = 7.0\noutput = 1.0\n")
    install(path)
    assert active_model_spec() is load_model_spec(path)
    assert pricing.lookup_rates("openai", "gpt-4o").input == 7.0

    settings_module.reset_settings()
    assert active_model_spec() is load_model_spec()
    assert pricing.lookup_rates("openai", "gpt-4o").input == 2.50


def test_only_installing_settings_moves_the_spec(monkeypatch, install, overlay):
    """A building ``get_settings`` installs; a bare build (a hot-reload
    candidate) does not."""
    path = overlay("[prices.openai.'gpt-4o']\ninput = 7.0\noutput = 1.0\n")

    class _Built:
        llm = _settings(monkeypatch, LLM_MODEL_SPEC_FILE=path)

    monkeypatch.setattr(settings_module, "build_settings", lambda: _Built)
    assert settings_module.build_settings() is _Built
    assert active_model_spec() is load_model_spec()
    assert settings_module.get_settings() is _Built
    assert active_model_spec() is load_model_spec(path)


def test_registry_runs_the_spec_default_behind_an_empty_model(monkeypatch):
    """A dashboard override can store an empty model after validation."""
    from faultmaven.infrastructure.llm.providers.registry import ProviderRegistry

    settings = _settings(monkeypatch, OPENAI_API_KEY="sk-test")

    class _Settings:
        llm = settings

    object.__setattr__(settings, "openai_model", "")
    registry = ProviderRegistry(settings=_Settings)
    config = registry._create_provider_config("openai", PROVIDER_SCHEMA["openai"])
    assert config.default_model == load_model_spec().providers["openai"].default_model


# ---------------------------------------------------------------------------
# The environment still wins over the file
# ---------------------------------------------------------------------------


def test_pricing_env_map_wins_over_the_files(monkeypatch, install, overlay):
    install(overlay("[prices.openai.'gpt-4o']\ninput = 5.0\noutput = 1.0\n"))
    monkeypatch.setenv(
        "LLM_PRICING_OVERRIDES", '{"openai": {"gpt-4o": {"input": 7.0}}}'
    )
    pricing.reload_rates()
    assert pricing.lookup_rates("openai", "gpt-4o") == TokenRates(input=7.0)
    assert pricing.lookup_rates("openai", "gpt-4o-mini").input == 0.15


def test_window_env_map_wins_over_the_files(monkeypatch, install, overlay):
    from faultmaven.utils import model_context

    install(overlay("[context_windows.'gpt-4o']\ncontext_window = 100_000\n"))
    monkeypatch.setattr(model_context, "_configured_target", lambda: 32_000)
    monkeypatch.setattr(model_context, "_get_overrides", lambda: {})
    budget = model_context.resolve_model_budget("openai", "gpt-4o")
    assert budget.context_window == 100_000
    monkeypatch.setattr(
        model_context, "_get_overrides", lambda: {"gpt-4o": ModelWindow(20_000, 2_000)}
    )
    budget = model_context.resolve_model_budget("openai", "gpt-4o")
    assert (budget.context_window, budget.prompt_target) == (20_000, 18_000)


def test_an_operator_default_is_the_route(monkeypatch, overlay, install):
    path = overlay(
        "[providers.local]\ndefault_model = 'llama3.2'\n"
        "[providers.openai]\ndefault_model = 'gpt-5.4-mini'\n"
    )
    for provider, model in (("local", "llama3.2"), ("openai", "gpt-5.4-mini")):
        monkeypatch.setenv("CHAT_PROVIDER", provider)
        llm = install(path).llm
        assert resolve_role(llm, "chat").model == model
        assert "chat_model" not in llm.model_fields_set
