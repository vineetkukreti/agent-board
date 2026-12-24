"""Expected dollar amounts are worked out by hand from the published price list."""

import pytest

from app.services.pricing import PRICING, find_rates, price_session


def usage(model, input=0, output=0, read=0, write=0, write_1h=0, speed=None):
    return {
        "model": model, "speed": speed, "input_tokens": input, "output_tokens": output,
        "cache_read_tokens": read, "cache_write_tokens": write, "cache_write_1h_tokens": write_1h,
    }


def test_each_token_type_has_its_own_rate():
    M = 1_000_000
    # Opus 5.6: 4 input + 20 output + 0.20 read + 5 (5m write) + 8 (1h write)
    cost = price_session([usage("claude-opus-5-6", M, M, M, 2 * M, M)])
    assert cost.cost_usd == pytest.approx(37.20)
    assert cost.unpriced_tokens == 0


@pytest.mark.parametrize("model", [
    "claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-haiku-4-5[1m]",
])
def test_snapshot_and_context_suffixes_use_the_base_model(model):
    assert price_session([usage(model, output=1_000_000)]).cost_usd == 5


@pytest.mark.parametrize("model", [
    None, "", "sonnet", "gpt-5", "claude-opus-4-60", "claude-opus-99",
    "us.anthropic.claude-opus-4-6-v1", "claude-opus-4-5@20251101",
])
def test_unknown_models_are_unpriced(model):
    cost = price_session([usage(model, 100, 50, 25, 25)])
    assert cost.cost_usd == 0
    assert cost.unpriced_tokens == 200
    assert cost.reported_cost is None


def test_fast_mode_is_unpriced():
    assert find_rates(usage("claude-opus-5-6", 1, speed="fast")) is None
    assert find_rates(usage("claude-opus-5-6", 1, speed="standard")) is not None


def test_long_prompt_price_applies_per_request_not_to_the_session():
    short = usage("claude-haiku-5-5", 60_000, 1_000)
    # Two short requests stay on the low rate although they add up to 120K.
    assert price_session([short, short]).cost_usd == pytest.approx(2 * (0.006 + 0.0005))
    # Cache reads count towards the prompt length.
    long = usage("claude-haiku-5-5", 1_000, 1_000, read=100_000)
    assert price_session([long]).cost_usd == pytest.approx(0.0005 + 0.0025 + 0.005)


def test_a_session_total_that_could_be_either_rate_is_unpriced():
    assert price_session([usage("claude-haiku-5-5", 120_000)], is_total=True).reported_cost is None
    assert price_session([usage("claude-haiku-5-5", 100_000)], is_total=True).cost_usd == 0.01


def test_mixed_session_prices_what_it_can_and_records_the_rates():
    cost = price_session([
        usage("claude-sonnet-4-6", 1_000_000), usage("mystery", 700), usage("claude-sonnet-4-6", 1_000_000),
    ])
    assert (cost.cost_usd, cost.unpriced_tokens, cost.reported_cost) == (6, 700, 6)
    priced, unpriced = cost.breakdown
    assert priced["input_tokens"] == 2_000_000
    assert priced["rates"]["input_per_1m"] == 3
    assert priced["price_list"] == PRICING["as_of"]
    assert unpriced["cost_usd"] is None and unpriced["rates"] is None


def test_no_usage_costs_nothing_and_is_not_unpriced():
    cost = price_session([usage(None)])
    assert (cost.reported_cost, cost.unpriced_tokens, cost.breakdown) == (0, 0, [])


def test_every_listed_model_is_complete():
    needed = {f"{k}_per_1m" for k in ("input", "output", "cache_read", "cache_write", "cache_write_1h")}
    for name, rates in PRICING["models"].items():
        for table in filter(None, (rates, rates.get("long_prompt"))):
            assert needed <= table.keys(), name
