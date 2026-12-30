from .model_pricing import CREDIT_TO_USD, DEFAULT_RATE, RATES


def compute_spend(model: str, deltas: dict):
    """Credits and USD for one usage block.

    Codex `output_tokens` already includes `reasoning_output_tokens`, so
    reasoning is charged as part of output and not again on its own.
    """
    r = RATES.get(model.lower(), DEFAULT_RATE)
    credits = round(
        (deltas["input"] * r["ri"]
         + deltas["output"] * r["ro"]
         + deltas["cache_read"] * r["rc"]) / 1_000_000,
        6,
    )
    cost = round(credits * CREDIT_TO_USD, 6)
    return {"credits": credits, "cost_usd": cost}
