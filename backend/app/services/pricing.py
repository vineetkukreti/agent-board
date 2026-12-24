"""Turn token counts into USD using config/pricing.json.

A model missing from the price list is reported as unpriced. It is never charged at
another model's rate, because a wrong dollar figure looks exactly like a right one.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

PRICING_FILE = Path(__file__).parent.parent.parent / "config" / "pricing.json"
PRICING: dict = json.loads(PRICING_FILE.read_text())

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass
class SessionCost:
    cost_usd: float  # covers the priced requests only
    unpriced_tokens: int
    tokens: dict[str, int]
    breakdown: list[dict]  # per model: tokens, cost and the rates that were applied

    @property
    def reported_cost(self) -> float | None:
        """The cost to show, or None when nothing could be priced."""
        return None if self.unpriced_tokens and not self.cost_usd else self.cost_usd


def _prompt_tokens(usage: dict) -> int:
    return usage["input_tokens"] + usage["cache_read_tokens"] + usage["cache_write_tokens"]


def find_rates(usage: dict, *, is_total: bool = False) -> dict | None:
    """Rates for one request, or None if the price list can't answer.

    Only first-party model IDs match, optionally with a snapshot date or Claude Code's
    "[1m]" suffix. IDs from Bedrock or Vertex don't, since those platforms set their
    own prices. ``is_total`` means the counts add up an unknown number of requests.
    """
    if usage.get("speed") not in (None, "standard"):
        return None  # fast mode costs more and isn't in the price list
    model = re.sub(r"(-\d{8})?(\[1m\])?$", "", usage.get("model") or "")
    rates = PRICING["models"].get(model)
    if not rates:
        return None
    long_prompt = rates.get("long_prompt")
    if long_prompt and _prompt_tokens(usage) > long_prompt["above_prompt_tokens"]:
        # The higher price applies per request, so a session total can't be placed.
        return None if is_total else long_prompt
    return rates


def _cost(usage: dict, rates: dict) -> float:
    write_1h = usage.get("cache_write_1h_tokens", 0)
    return (
        usage["input_tokens"] * rates["input_per_1m"]
        + usage["output_tokens"] * rates["output_per_1m"]
        + usage["cache_read_tokens"] * rates["cache_read_per_1m"]
        + (usage["cache_write_tokens"] - write_1h) * rates["cache_write_per_1m"]
        + write_1h * rates["cache_write_1h_per_1m"]
    ) / 1_000_000


def price_session(requests: list[dict], *, is_total: bool = False) -> SessionCost:
    """Price each request separately, then add them up per model and rate."""
    groups: dict[tuple, dict] = {}
    for usage in requests:
        rates = find_rates(usage, is_total=is_total)
        applied = {k: v for k, v in rates.items() if k.endswith("_per_1m")} if rates else None
        key = (usage.get("model"), usage.get("speed"), json.dumps(applied))
        group = groups.setdefault(key, {
            "model": usage.get("model"),
            **dict.fromkeys(TOKEN_FIELDS, 0),
            "cost_usd": 0.0 if applied else None,
            "rates": applied,
            "price_list": PRICING["as_of"] if applied else None,
        })
        for field in TOKEN_FIELDS:
            group[field] += usage[field]
        if applied:
            group["cost_usd"] += _cost(usage, rates)

    breakdown = [g for g in groups.values() if any(g[f] for f in TOKEN_FIELDS)]
    total = sum(g["cost_usd"] or 0 for g in breakdown)
    for group in breakdown:
        if group["cost_usd"] is not None:
            group["cost_usd"] = round(group["cost_usd"], 6)
    return SessionCost(
        cost_usd=round(total, 6),
        unpriced_tokens=sum(g[f] for g in breakdown if g["rates"] is None for f in TOKEN_FIELDS),
        tokens={f: sum(g[f] for g in breakdown) for f in TOKEN_FIELDS},
        breakdown=breakdown,
    )
