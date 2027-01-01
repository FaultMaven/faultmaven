"""Unit tests for LLM cost estimation (faultmaven.infrastructure.llm.pricing).

Cost is the unit the token-spend incident was noticed in, so the price math,
the disjoint-bucket contract, and the honest unknown-model handling are all
load-bearing. This module is dependency-free, so these tests run anywhere.
"""

from datetime import date

import pytest

from faultmaven.infrastructure.llm import pricing
from faultmaven.infrastructure.llm.pricing import (
    estimate_cost_usd,
    lookup_rates,
    rate_status,
    reload_rates,
)


@pytest.mark.unit
class TestEstimateCostUsd:
    def test_known_model_prices_each_bucket(self):
        # anthropic claude-sonnet-4-6: input 3 / output 15 / read 0.30 / write 3.75
        # per 1M. Feed 1M of each bucket so the cost equals the summed rates.
        cost, priced = estimate_cost_usd(
            "anthropic",
            "claude-sonnet-4-6",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(3.0 + 15.0 + 0.30 + 3.75)

    def test_input_only(self):
        cost, priced = estimate_cost_usd(
            "anthropic", "claude-sonnet-4-6", input_tokens=500_000
        )
        assert priced is True
        assert cost == pytest.approx(1.5)  # 0.5M * $3/1M

    def test_unknown_model_is_unpriced_not_free(self):
        # An unknown model must be reported unpriced so cost under-counting is
        # visible — never silently treated as $0.
        cost, priced = estimate_cost_usd(
            "anthropic", "claude-from-the-future", input_tokens=1_000_000
        )
        assert cost == 0.0
        assert priced is False

    def test_unknown_provider_is_unpriced(self):
        cost, priced = estimate_cost_usd("acme-llm", "whatever", input_tokens=100)
        assert (cost, priced) == (0.0, False)

    def test_zero_cost_provider_is_priced_free(self):
        # Self-hosted providers are KNOWN to be free: priced=True, cost=0. This
        # keeps them out of the unpriced-calls counter.
        cost, priced = estimate_cost_usd("local", "llama3.2", input_tokens=1_000_000)
        assert cost == 0.0
        assert priced is True

    def test_huggingface_is_priced_by_its_row_not_as_free(self):
        # The HF router bills each call through the serving provider (#2111):
        # the default model prices from its row, and an unlisted model is
        # unpriced (visible), never a known-free $0.
        assert rate_status("huggingface", "llama3.2") == "unpriced"
        cost, priced = estimate_cost_usd(
            "huggingface",
            "meta-llama/Llama-3.3-70B-Instruct",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(0.74 + 0.74)
        cost, priced = estimate_cost_usd(
            "huggingface", "some-org/unlisted-model", input_tokens=1_000_000
        )
        assert (cost, priced) == (0.0, False)

    def test_substring_match_handles_prefixed_model_id(self):
        # OpenRouter / dated-snapshot ids still resolve via substring match.
        cost, priced = estimate_cost_usd(
            "anthropic", "anthropic/claude-sonnet-4-6-20260101", input_tokens=1_000_000
        )
        assert priced is True
        assert cost == pytest.approx(3.0)

    def test_low_confidence_provider_suffix_is_normalized(self):
        # The registry renames fallbacks to e.g. "anthropic (low-confidence)";
        # pricing must still resolve them.
        rates = lookup_rates("anthropic (low-confidence)", "claude-sonnet-4-6")
        assert rates is not None
        assert rates.input == 3.0

    @pytest.mark.parametrize(
        "model",
        ["gpt-6-luna", "gpt-5.6-luna", "gpt-5.4-mini", "gpt-4.1-mini", "gpt-4o"],
    )
    def test_openai_family_cache_read_cheaper_than_input(self, model):
        """The property, asserted per model rather than as arithmetic on one
        hardcoded rate — this test previously encoded gpt-5.4-mini's input as
        0.15, which was gpt-4o-mini's number, and kept passing while the rate
        it asserted was wrong."""
        rates = lookup_rates("openai", model)
        assert rates is not None
        assert 0 < rates.cache_read < rates.input

    def test_cost_sums_disjoint_buckets(self):
        """The arithmetic the parametrized test above no longer pins: buckets
        are disjoint and simply sum."""
        cost, priced = estimate_cost_usd(
            "openai",
            "gpt-5.6-luna",
            input_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(0.20 + 0.02)

    def test_gemini_3_1_flash_lite_is_priced(self):
        cost, priced = estimate_cost_usd(
            "gemini",
            "gemini-3.1-flash-lite",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        assert priced is True
        # 0.25 (input) + 1.50 (output) + 0.025 (cache_read)
        assert cost == pytest.approx(1.775)

    @pytest.mark.parametrize("model", ["gemini-3.7-flash", "gemini-3.8-flash"])
    @pytest.mark.parametrize(
        "today, expected",
        [
            # Google's introductory rate, $0.75 in / $3.75 out / $0.075 cache
            # read per 1M, runs through 2026-12-31 for both 3.7 and 3.8.
            (date(2026, 12, 31), 0.75 + 3.75 + 0.075),
            # The standard rate, $1.50 / $7.50 / $0.15, from the next day.
            (date(2027, 1, 1), 1.50 + 7.50 + 0.15),
        ],
    )
    def test_gemini_3_7_flash_priced_at_the_rate_of_the_day(
        self, monkeypatch, model, today, expected
    ):
        # The day is the test's, never the clock's: read from the clock, the
        # introductory case failed for everyone once 2027 began.
        class _Day(date):
            @classmethod
            def today(cls):
                return today

        monkeypatch.setattr(pricing, "date", _Day)
        reload_rates()
        try:
            cost, priced = estimate_cost_usd(
                "gemini",
                model,
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                cache_read_tokens=1_000_000,
            )
        finally:
            monkeypatch.undo()
            reload_rates()
        assert priced is True
        assert cost == pytest.approx(expected)

    def test_gemini_3_5_flash_lite_specific_rate_wins_over_3_5_flash(self):
        # "gemini-3.5-flash" is a substring of "gemini-3.5-flash-lite" — the
        # substring scan is longest-match-wins, so the specific -lite key
        # beats the flash key it contains for dated variants too, or the
        # classifier/synthesis model prices at the 5x-higher flash rate.
        rates = lookup_rates("gemini", "gemini-3.5-flash-lite")
        assert rates is not None
        assert rates.input == 0.30 and rates.output == 2.50
        dated = lookup_rates("gemini", "gemini-3.5-flash-lite-001")
        assert dated is not None and dated.input == 0.30

    def test_longest_match_wins_for_operator_override_variants(self, monkeypatch):
        # LLM_PRICING_OVERRIDES merges via dict.update, appending operator
        # keys AFTER every built-in — no ordering discipline can make a more
        # specific operator key precede a built-in in the scan. Longest-match
        # is what makes the override's dated variant price at the override
        # rate instead of substring-matching the built-in gemini-3.7-flash.
        monkeypatch.setenv(
            pricing._OVERRIDES_ENV,
            '{"gemini": {"gemini-3.7-flash-lite": {"input": 0.1, "output": 0.4}}}',
        )
        reload_rates()
        try:
            dated = lookup_rates("gemini", "gemini-3.7-flash-lite-preview-01")
            assert dated is not None
            assert dated.input == 0.1 and dated.output == 0.4
        finally:
            monkeypatch.delenv(pricing._OVERRIDES_ENV)
            reload_rates()

    @pytest.mark.parametrize("model", ["gemini-3.7-flash", "gemini-3.8-flash"])
    def test_gemini_3_7_flash_standard_rate_applies_from_2027(self, model):
        # The introductory→standard switch is mechanized: _build_rates
        # resolves the spec's dated price changes against today's date, so a process
        # started in January 2027 prices at $1.50/$7.50 with no code edit —
        # and stays priced=True either way (the unpriced counter can't catch
        # a stale-but-present entry, which is why this is date-driven).
        from datetime import date

        before = pricing._build_rates(date(2026, 12, 31))
        assert before["gemini"][model].input == 0.75
        after = pricing._build_rates(date(2027, 1, 1))
        entry = after["gemini"][model]
        assert entry.input == 1.50 and entry.output == 7.50
        assert entry.cache_read == 0.15

    def test_operator_override_beats_scheduled_rate_change(self, monkeypatch):
        # An operator pin wins before AND after the scheduled date — the
        # schedule applies over defaults, overrides apply over both.
        from datetime import date

        monkeypatch.setenv(
            pricing._OVERRIDES_ENV,
            '{"gemini": {"gemini-3.7-flash": {"input": 9.9, "output": 9.9}}}',
        )
        try:
            after = pricing._build_rates(date(2027, 6, 1))
            assert after["gemini"]["gemini-3.7-flash"].input == 9.9
        finally:
            monkeypatch.delenv(pricing._OVERRIDES_ENV)
        reload_rates()

    def test_gemini_3_5_flash_official_rates(self):
        # Corrected 2026-08-26 from a stale 0.15/0.60 to Google's published
        # $1.50 in / $9.00 out / $0.15 cache read per 1M.
        rates = lookup_rates("gemini", "gemini-3.5-flash")
        assert rates is not None
        assert rates.input == 1.50 and rates.output == 9.0

    def test_deepseek_v4_flash_full_path_uses_specific_rate_not_generic(self):
        # The served id is a full path; the specific deepseek-v4-flash rate must
        # win over the generic "deepseek" ($0.90) substring fallback.
        rates = lookup_rates("fireworks", "accounts/fireworks/models/deepseek-v4-flash")
        assert rates is not None
        assert rates.input == 0.14 and rates.output == 0.28
        cost, priced = estimate_cost_usd(
            "fireworks",
            "accounts/fireworks/models/deepseek-v4-flash",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        assert priced is True
        # 0.14 + 0.28 + 0.03 — NOT the generic 0.90/0.90
        assert cost == pytest.approx(0.45)

    def test_generic_deepseek_still_falls_back(self):
        # An unknown deepseek variant still resolves to the generic rate.
        rates = lookup_rates("fireworks", "accounts/fireworks/models/deepseek-v9")
        assert rates is not None and rates.input == 0.90

    def test_default_anthropic_model_claude_sonnet_4_5_is_priced(self):
        # claude-sonnet-4-5 is the default Anthropic model (CHAT_PROVIDER=anthropic);
        # it must be priced so real runs don't report 100% unpriced calls. Feed 1M
        # of each bucket so cost equals the summed Sonnet-tier rates, and confirm
        # Anthropic cache WRITES (nonzero on Anthropic explicit caching) are billed.
        cost, priced = estimate_cost_usd(
            "anthropic",
            "claude-sonnet-4-5",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(3.0 + 15.0 + 0.30 + 3.75)

    def test_a_write_with_no_published_rate_bills_as_input(self):
        """gpt-5.4-mini publishes no write premium (its row's cache_write is
        0.0). A write reported for it is ordinary input, never free."""
        rates = lookup_rates("openai", "gpt-5.4-mini")
        assert rates is not None and rates.cache_write == 0.0
        cost, priced = estimate_cost_usd(
            "openai", "gpt-5.4-mini", cache_write_tokens=1_000_000
        )
        assert priced is True
        assert cost == pytest.approx(rates.input)

    def test_gpt_5_6_luna_is_priced(self):
        """gpt-5.6-luna is offered in the OpenAI picker; short-context rates
        per developers.openai.com/api/docs/pricing."""
        rates = lookup_rates("openai", "gpt-5.6-luna")
        assert rates is not None
        assert rates.input == 0.20 and rates.output == 1.20
        assert rates.cache_read == 0.02 and rates.cache_write == 0.25
        cost, priced = estimate_cost_usd(
            "openai",
            "gpt-5.6-luna",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(0.20 + 1.20 + 0.02 + 0.25)

    @pytest.mark.parametrize(
        ("provider", "model"),
        [
            ("openai", "gpt-6-luna"),
            ("openai", "gpt-6-luna-2026-09-22"),
            ("azure", "gpt-6-luna-1"),
        ],
    )
    def test_gpt_6_luna_is_priced_at_its_own_rate(self, provider, model):
        """gpt-6-luna-1 is the Azure chat deployment, so an unpriced row
        reports every turn at $0. Its rates are below gpt-5.6-luna's on every
        bucket, so it must not fall through to that row either."""
        rates = lookup_rates(provider, model)
        assert rates is not None
        assert (rates.input, rates.output) == (0.10, 0.50)
        assert (rates.cache_read, rates.cache_write) == (0.01, 0.125)
        cost, priced = estimate_cost_usd(
            provider,
            model,
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        assert priced is True
        assert cost == pytest.approx(0.10 + 0.50 + 0.01 + 0.125)

    def test_gpt_5_4_mini_uses_its_own_rate_not_gpt_4o_minis(self):
        """Regression: the gpt-5.4-mini row carried gpt-4o-mini's numbers
        (0.15/0.60), under-reporting it 5x on input and 7.5x on output.
        The two models must not share a rate."""
        five = lookup_rates("openai", "gpt-5.4-mini")
        four = lookup_rates("openai", "gpt-4o-mini")
        assert five is not None and four is not None
        assert five.input == 0.75 and five.output == 4.50
        assert (five.input, five.output) != (four.input, four.output)

    def test_supported_openai_model_gpt_5_4_mini_is_priced(self):
        # gpt-5.4-mini remains a supported (non-default) OpenAI model and must
        # stay priced so a deployment that pins it doesn't report ~$0.
        _, priced = estimate_cost_usd(
            "openai",
            "gpt-5.4-mini",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
        )
        assert priced is True

    def test_supported_openai_model_gpt_4_1_mini_is_priced(self):
        # gpt-4.1-mini remains a supported (non-default) OpenAI model and must
        # stay priced so runs that select it don't report ~$0 cost.
        cost, priced = estimate_cost_usd(
            "openai",
            "gpt-4.1-mini",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        assert priced is True
        # 0.40 (input) + 1.60 (output) + 0.10 (cache_read)
        assert cost == pytest.approx(2.10)

    def test_dated_gpt_4_1_mini_snapshot_matches(self):
        # Dated snapshot ids (e.g. gpt-4.1-mini-2025-04-14) must substring-match.
        rates = lookup_rates("openai", "gpt-4.1-mini-2025-04-14")
        assert rates is not None
        assert rates.input == 0.40


@pytest.mark.unit
class TestPricingOverrides:
    def test_env_override_merges_over_defaults(self, monkeypatch):
        monkeypatch.setenv(
            "LLM_PRICING_OVERRIDES",
            '{"acme": {"turbo": {"input": 1.0, "output": 2.0}}}',
        )
        reload_rates()
        try:
            cost, priced = estimate_cost_usd(
                "acme", "turbo", input_tokens=1_000_000, output_tokens=1_000_000
            )
            assert priced is True
            assert cost == pytest.approx(3.0)
        finally:
            monkeypatch.delenv("LLM_PRICING_OVERRIDES", raising=False)
            reload_rates()

    def test_invalid_override_json_is_ignored(self, monkeypatch):
        monkeypatch.setenv("LLM_PRICING_OVERRIDES", "not-json{")
        reload_rates()
        try:
            # Defaults must still work; the bad env var is ignored, not fatal.
            _, priced = estimate_cost_usd(
                "anthropic", "claude-sonnet-4-6", input_tokens=1
            )
            assert priced is True
        finally:
            monkeypatch.delenv("LLM_PRICING_OVERRIDES", raising=False)
            reload_rates()


@pytest.mark.unit
class TestVersionedModelKeys:
    """A Claude id must never bill at another version's rate.

    Two failures are possible, and only one is visible:

    * no rate resolves -> the model is unpriced, cost 0.0 with priced=False,
      which the metering layer counts on the unpriced counter. Honest
      under-reporting; this is the module's designed failure.
    * another version's rate resolves -> the model is priced WRONGLY, and
      nothing anywhere says so. Strictly worse.

    Substring keys produced the second one repeatedly: claude-opus-4 priced
    4-5..4-8 at $15/$75 (#1359), claude-opus-5 priced claude-opus-5-5, and
    claude-fable-5-2 priced every dated claude-fable-5 id (#2881). Claude ids
    are now priced by parsed version, so these pin both directions.
    """

    # Every Opus generation that repriced to $5 in / $25 out (4.5 onward).
    REPRICED_OPUS = [
        "claude-opus-4-5",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-opus-5",
    ]
    # Ids the ORIGINAL $15 / $75 rate is still correct for.
    ORIGINAL_OPUS = [
        "claude-opus-4",
        "claude-opus-4-1",
        "claude-opus-4-20250514",
    ]

    @pytest.mark.parametrize("model", REPRICED_OPUS)
    def test_repriced_opus_generations_are_not_billed_at_the_old_rate(self, model):
        # The generic "claude-opus-4" key carries the ORIGINAL $15/$75. Every
        # generation from 4.5 on must beat it (or, for opus-5, be reachable at
        # all -- "claude-opus-4" is not a substring of "claude-opus-5").
        rates = lookup_rates("anthropic", model)
        assert rates is not None, f"{model} must resolve to a rate"
        assert rates.input == pytest.approx(5.0), model
        assert rates.output == pytest.approx(25.0), model

    @pytest.mark.parametrize("model", ORIGINAL_OPUS)
    def test_original_opus_keeps_its_own_rate(self, model):
        # The generic key is not wrong, only version-blind: it stays correct
        # for the ids it was written for. Longest-match is what lets both
        # coexist, so deleting it would UNPRICE these rather than fix them.
        rates = lookup_rates("anthropic", model)
        assert rates is not None, model
        assert rates.input == pytest.approx(15.0), model
        assert rates.output == pytest.approx(75.0), model

    @pytest.mark.parametrize("model", REPRICED_OPUS)
    def test_dated_snapshots_resolve_to_their_own_version(self, model):
        """A dated id is the case that exercises version parsing.

        An exact key short-circuits before parsing, so asserting on the bare
        id proves nothing. A dated snapshot has no exact key, and for the 4-x
        ids "claude-opus-4" ($15/$75) is also a prefix of it.
        """
        dated = f"{model}-20260401"
        rates = lookup_rates("anthropic", dated)
        assert rates is not None, dated
        assert rates.input == pytest.approx(5.0), dated
        assert rates.output == pytest.approx(25.0), dated

    def test_haiku_key_is_versioned_and_priced_at_the_published_rate(self):
        # The bare "claude-haiku" key this replaced was fully version-blind
        # and carried $0.80/$4.00, under-reporting the shipped picker model.
        rates = lookup_rates("anthropic", "claude-haiku-4-5-20251001")
        assert rates is not None
        assert (rates.input, rates.output) == pytest.approx((1.0, 5.0))

    def test_a_future_haiku_generation_reads_as_unpriced_not_stale(self):
        """The trade this module makes: visibly wrong beats quietly wrong.

        A bare "claude-haiku" key would hand the 4.5 rate to every later
        generation with priced=True, which no counter can see. Unpriced is
        the designed, visible failure instead.
        """
        assert lookup_rates("anthropic", "claude-haiku-5") is None

    # (input, output, cache_read, cache_write) per 1M, from Anthropic's
    # pricing page (Haiku 5.5: the prompts-up-to-100K tier).
    CLAUDE_5X = {
        "claude-opus-5": (5.0, 25.0, 0.50, 6.25),
        "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
        "claude-sonnet-5": (2.0, 10.0, 0.20, 2.50),
        "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.50),
        "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
        "claude-fable-5": (10.0, 50.0, 1.0, 12.50),
        "claude-fable-5-1": (10.0, 50.0, 0.25, 12.50),
        "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0),
        "claude-mythos-5": (10.0, 50.0, 1.0, 12.50),
        "claude-mythos-5-1": (10.0, 50.0, 0.25, 12.50),
        "claude-mythos-5-2": (8.0, 40.0, 0.20, 10.0),
    }

    @staticmethod
    def _spellings(model):
        """Every spelling a deployment may configure for one version: bare,
        dated (Anthropic, Vertex), and OpenRouter's catalog id, which writes
        the minor with a dot (anthropic/claude-opus-5.5)."""
        dotted = model[: model.rfind("-")] + "." + model[model.rfind("-") + 1 :]
        minor_named = model.count("-") == 3
        return [
            ("anthropic", model),
            ("anthropic", f"{model}-20260901"),
            ("anthropic", f"{model}@20260901"),
            ("openrouter", f"anthropic/{model}"),
            ("openrouter", f"anthropic/{dotted if minor_named else model}"),
        ]

    @pytest.mark.parametrize("model", sorted(CLAUDE_5X))
    def test_claude_5x_priced_at_their_own_rates(self, model):
        for provider, model_id in self._spellings(model):
            rates = lookup_rates(provider, model_id)
            assert rates is not None, (provider, model_id)
            assert (
                rates.input,
                rates.output,
                rates.cache_read,
                rates.cache_write,
            ) == pytest.approx(self.CLAUDE_5X[model]), (provider, model_id)

    @pytest.mark.parametrize("provider", ["anthropic", "openrouter"])
    @pytest.mark.parametrize(
        "model_id",
        [
            # A version with no row: not the shorter version it starts with.
            "claude-opus-5-6",
            "claude-opus-5.6",
            "anthropic/claude-opus-5.6",
            "claude-haiku-5",
            "claude-haiku-5-20261001",
            # A suffix the grammar does not know (OpenRouter's half-price
            # batch variant) is not the full-price model.
            "anthropic/claude-opus-5.5:batch",
        ],
    )
    def test_an_unpriced_version_never_takes_a_neighbours_rate(
        self, provider, model_id
    ):
        assert lookup_rates(provider, model_id) is None

    def test_dated_fable_5_is_fable_5_not_fable_5_2(self):
        # "claude-fable-5-2" is a substring of claude-fable-5-2026MMDD, which
        # billed every dated Fable 5 id at Fable 5.2's rate.
        rates = lookup_rates("anthropic", "claude-fable-5-20260301")
        assert rates is not None
        assert (rates.input, rates.cache_read) == pytest.approx((10.0, 1.0))

    def test_openrouter_routes_opus_at_the_same_published_rate(self):
        # Same model, same rate, different path to it -- pricing only the
        # direct path would leave an Opus 5 deployment reporting $0 purely
        # for reaching Anthropic through the gateway.
        for model in ("anthropic/claude-opus-5", "anthropic/claude-opus-4-6"):
            rates = lookup_rates("openrouter", model)
            assert rates is not None, model
            assert (rates.input, rates.output) == pytest.approx((5.0, 25.0)), model


@pytest.mark.unit
class TestGroqStrictModelPricing:
    """Groq's gpt-oss models — its only STRICT structured-output models.

    They are in the dashboard picker (registry.PROVIDER_SCHEMA), so
    test_provider_schema_invariants::test_every_offered_model_is_priced
    already requires a rate to exist. These pin the VALUES and the
    non-collision, which that test cannot see.
    """

    def test_gpt_oss_models_are_priced_through_the_openai_prefix(self):
        # The picker and a Groq model setting both use the "openai/"-prefixed id; the
        # keys are the bare names, matched by substring like the claude-* keys.
        rates_20b = lookup_rates("groq", "openai/gpt-oss-20b")
        rates_120b = lookup_rates("groq", "openai/gpt-oss-120b")
        assert rates_20b is not None and rates_120b is not None
        assert (rates_20b.input, rates_20b.output) == pytest.approx((0.075, 0.30))
        assert (rates_120b.input, rates_120b.output) == pytest.approx((0.15, 0.60))

    def test_20b_and_120b_do_not_collide(self):
        # "gpt-oss-20b" must not be read out of "gpt-oss-120b" (it is not a
        # substring — "oss-120b" vs "oss-20b" — but that is a spelling
        # accident worth pinning, since a collision would bill the 120b model
        # at the 20b rate with no signal).
        assert lookup_rates("groq", "openai/gpt-oss-120b") != lookup_rates(
            "groq", "openai/gpt-oss-20b"
        )

    def test_llama_models_keep_their_rates(self):
        # The two pre-existing groq rows must be untouched by the additions.
        rates = lookup_rates("groq", "llama-3.3-70b-versatile")
        assert (rates.input, rates.output) == pytest.approx((0.59, 0.79))
        rates = lookup_rates("groq", "llama-3.1-8b-instant")
        assert (rates.input, rates.output) == pytest.approx((0.05, 0.08))
