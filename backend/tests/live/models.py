"""Which Claude model the live run uses, what it costs, and where its key
comes from.

The run uses the cheapest model. Prices are list prices per million tokens,
read from https://platform.claude.com/docs/en/about-claude/pricing on
2026-11-15; update the table when they change.
"""
from __future__ import annotations

import os

# model -> (input, output) in USD per million tokens (standard, uncached).
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),   # prompts up to 100,000 tokens
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),  # the app's default (AI_MODEL)
    "claude-opus-5-5": (4.00, 20.00),
}
PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_READ_ON = "2026-11-15"

CHEAPEST = min(PRICES, key=lambda name: PRICES[name])
APP_DEFAULT = "claude-sonnet-4-6"

# Where the key is looked for, in order. The first name exists because a
# variable called ANTHROPIC_API_KEY would also be picked up by other tools in
# the same environment (a coding assistant, for one).
KEY_VARIABLES = ("JABTRACKER_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")
API_URL = "https://api.anthropic.com"


def api_key() -> str:
    for name in KEY_VARIABLES:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def available() -> bool:
    return bool(api_key())


def model() -> str:
    """The model for this run: the cheapest, unless LIVE_CLAUDE_MODEL says otherwise."""
    return (os.environ.get("LIVE_CLAUDE_MODEL") or "").strip() or CHEAPEST


def cost_usd(model_name: str, input_tokens: int, output_tokens: int) -> float | None:
    """List-price cost of a call, or None for a model without a known price."""
    for known, (input_price, output_price) in PRICES.items():
        if model_name == known or model_name.startswith(f"{known}-"):
            return (input_tokens * input_price + output_tokens * output_price) / 1_000_000
    return None


def usd(amount: float | None) -> str:
    if amount is None:
        return "price unknown"
    return f"${amount:.4f}" if amount < 1 else f"${amount:.2f}"
