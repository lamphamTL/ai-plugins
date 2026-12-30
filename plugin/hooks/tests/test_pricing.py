import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hosts.claude.compute_spend import compute_spend as claude_spend
from hosts.codex.compute_spend import compute_spend as codex_spend

M = 1_000_000


def _claude_deltas(input=0, output=0, cache_write_5m=0, cache_write_1h=0, cache_read=0):
    return {
        "input": input,
        "output": output,
        "cache_write_5m": cache_write_5m,
        "cache_write_1h": cache_write_1h,
        "cache_read": cache_read,
    }


def _codex_deltas(input=0, output=0, cache_read=0, reasoning=0):
    return {"input": input, "output": output, "cache_read": cache_read, "reasoning": reasoning}


class ClaudeComputeSpendTests(unittest.TestCase):
    def test_sonnet_5_5_prices_every_token_category(self):
        deltas = _claude_deltas(input=M, output=M, cache_write_5m=M, cache_write_1h=M, cache_read=M)
        self.assertEqual(claude_spend("claude-sonnet-5-5", deltas)["cost_usd"], 18.60)

    def test_longest_prefix_wins(self):
        deltas = _claude_deltas(input=M, output=M)
        self.assertEqual(claude_spend("claude-opus-5-5", deltas)["cost_usd"], 24)
        self.assertEqual(claude_spend("claude-opus-5", deltas)["cost_usd"], 30)

    def test_5_6_models_priced_like_5_5(self):
        deltas = _claude_deltas(input=M, output=M, cache_write_5m=M, cache_write_1h=M, cache_read=M)
        self.assertEqual(claude_spend("claude-opus-5-6", deltas), claude_spend("claude-opus-5-5", deltas))
        self.assertEqual(claude_spend("claude-sonnet-5-6", deltas), claude_spend("claude-sonnet-5-5", deltas))

    def test_dated_id_resolves_to_family(self):
        deltas = _claude_deltas(input=M, output=M)
        self.assertEqual(claude_spend("claude-haiku-4-5-20251001", deltas)["cost_usd"], 6)

    def test_unknown_model_uses_sonnet_5_5_default(self):
        deltas = _claude_deltas(input=M, output=M, cache_read=M)
        self.assertEqual(claude_spend("claude-unknown-9", deltas)["cost_usd"], 12.10)

    def test_sonnet_5_is_fixed_at_standard_price(self):
        deltas = _claude_deltas(input=M, output=M, cache_read=M)
        self.assertEqual(claude_spend("claude-sonnet-5", deltas)["cost_usd"], 12.20)


class CodexComputeSpendTests(unittest.TestCase):
    def test_known_model_credits_and_usd(self):
        spend = codex_spend("gpt-6.1-terra", _codex_deltas(input=M, output=M, cache_read=M))
        self.assertEqual(spend, {"credits": 151.25, "cost_usd": 6.05})

    def test_reasoning_is_part_of_output_and_not_charged_again(self):
        # Codex output_tokens already includes reasoning_output_tokens.
        spend = codex_spend("gpt-6.1-terra", _codex_deltas(output=M, reasoning=M))
        self.assertEqual(spend["credits"], 125)

    def test_auto_review_uses_gpt_5_3_codex_rate(self):
        deltas = _codex_deltas(input=M, output=M, cache_read=M)
        self.assertEqual(codex_spend("codex-auto-review", deltas), codex_spend("gpt-5.3-codex", deltas))
        self.assertEqual(codex_spend("codex-auto-review", deltas)["credits"], 398.125)

    def test_unknown_model_uses_gpt_6_2_sol_default(self):
        spend = codex_spend("gpt-unknown", _codex_deltas(input=M, output=M, cache_read=M))
        self.assertEqual(spend["credits"], 302.5)


if __name__ == "__main__":
    unittest.main()
