"""Token/cost accounting shared by triage and judge."""

from __future__ import annotations

import logging

from dealwatch.config import Models
from dealwatch.storage import Storage

log = logging.getLogger(__name__)

# USD per 1M tokens (input, output). Source: Anthropic pricing, 2026-11.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
WEB_SEARCH_USD = 10.00 / 1000  # per search

# (input tokens, output tokens, web searches) per call on the Claude backend. The judge's input is
# mostly web search results fed back into the context.
# shortcut: estimates, never measured; replace with real averages after a
# `--dry-run --live --provider anthropic` run.
CLAUDE_PER_CALL = {"triage": (2_000, 400, 0), "judge": (45_000, 3_000, 4)}


def claude_equivalent(calls: dict, models: Models) -> float:
    """What these triages and judgments would cost on the Claude API (USD), whatever ran them."""
    total = 0.0
    for purpose, model in (("triage", models.triage), ("judge", models.judge)):
        n = calls.get(purpose, {}).get("count", 0)
        inp, out, searches = CLAUDE_PER_CALL[purpose]
        price_in, price_out = PRICES.get(model, PRICES["claude-sonnet-5-5"])
        total += n * ((inp * price_in + out * price_out) / 1e6 + searches * WEB_SEARCH_USD)
    return total


def record_usage(storage: Storage, purpose: str, response) -> float:
    """Log tokens and estimated cost of one response; returns the cost in USD."""
    usage = response.usage
    model = getattr(response, "model", "") or ""
    inp = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    cached = getattr(usage, "cache_read_input_tokens", 0) or 0
    out = usage.output_tokens or 0
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
    price_in, price_out = PRICES.get(model, PRICES["claude-sonnet-5-5"])  # unknown -> pessimistic
    cost = (inp * price_in + cached * price_in * 0.1 + out * price_out) / 1e6
    cost += searches * WEB_SEARCH_USD
    storage.log_api_call(
        purpose=purpose,
        model=model,
        input_tokens=inp + cached,
        output_tokens=out,
        web_searches=searches,
        cost_usd=cost,
    )
    log.info(
        "Chamada à API",
        extra={
            "fields": {
                "purpose": purpose,
                "model": model,
                "input_tokens": inp + cached,
                "output_tokens": out,
                "web_searches": searches,
                "cost_usd": round(cost, 5),
            }
        },
    )
    return cost
