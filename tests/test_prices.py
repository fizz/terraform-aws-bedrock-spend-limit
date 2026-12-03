"""Unit tests for scripts/prices.py. No AWS calls.

The fixtures are products cut from real get-products output for us-gov-east-1 and
us-gov-west-1, with their PriceList entries left as the JSON strings the API returns.

Run: python -I tests/test_prices.py
"""

import contextlib
import importlib.util
import io
import json
import pathlib
import unittest

HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("prices", HERE.parent / "scripts" / "prices.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)


def fixture(service, region):
    return json.loads((HERE / "fixtures" / f"{service}-{region}.json").read_text())["PriceList"]


def quiet(fn, *args):
    """fn's result and what it printed to stderr."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        return fn(*args), err.getvalue()


class Parse(unittest.TestCase):
    east = pr.parse("AmazonBedrock", fixture("AmazonBedrock", "us-gov-east-1"))
    west = pr.parse("AmazonBedrock", fixture("AmazonBedrock", "us-gov-west-1"))
    claude = pr.parse("AmazonBedrockFoundationModels", fixture("AmazonBedrockFoundationModels", "us-gov-east-1"))

    def test_keys_drop_the_provider(self):
        self.assertEqual(set(self.east), {"gpt-5.4", "grok-4.6", "gpt-oss-120b", "titan-embedding-v2-text"})
        self.assertEqual(set(self.west), {"gpt-5.4", "gpt-5.6-terra", "nova-lite", "titan-embedding-v2-text"})

    def test_claude_keys_come_from_the_model_name(self):
        self.assertEqual(set(self.claude), {"claude-opus-5-5", "claude-3-haiku", "claude-sonnet-4-5", "claude-haiku-5-5"})

    def test_per_1m_passes_through(self):
        self.assertEqual(self.east["gpt-5.4"], {"input": 3.3, "output": 19.8, "cache_read": 0.33})

    def test_per_1k_becomes_per_1m(self):
        self.assertEqual(self.east["grok-4.6"], {"input": 2.64, "output": 7.92, "cache_read": 0.66})

    def test_standard_tier_only(self):
        # The fixture also has global-standard (2.40) and flex (1.32) input for grok-4.6,
        # batch for gpt-oss-120b, long-ctx for terra and haiku, and 1h cache writes.
        self.assertEqual(self.east["gpt-oss-120b"], {"input": 0.18, "output": 0.72})
        self.assertEqual(self.west["gpt-5.6-terra"], {"input": 2.64, "output": 15.84, "cache_read": 0.264, "cache_write": 3.3})
        self.assertEqual(self.claude["claude-haiku-5-5"], {"input": 0.12, "output": 0.6})

    def test_classify_rejects_every_other_tier(self):
        # Most of these are cheaper than standard, so the parsed prices alone would not show them leaking in.
        for usagetype in (
            "UGE1-xai.grok-4.6-mantle-input-tokens-global-standard",
            "UGE1-xai.grok-4.6-mantle-input-tokens-flex",
            "UGE1-xai.grok-4.6-mantle-input-tokens-priority",
            "UGE1-gpt-oss-120b-input-tokens-batch",
            "UGW1-openai.gpt-5.6-terra-mantle-input-tokens-long-ctx-standard",
            "UGW1-moonshotai.kimi-k3-mantle-cache-write-tokens-30m-global-standard",
            "UGE1-MP:UGE1_cache_write_tokens_1h_standard-Units",
            "UGE1-MP:UGE1_CacheWrite1hInputTokenCount-Units",
            "UGE1-MP:UGE1_InputTokenCount_Batch-Units",
            "UGW1-NovaMultiModalEmbeddings-input-audio-second",
            "UGE1-Guardrail-ContentPolicyUnitsConsumed",
        ):
            self.assertIsNone(pr.classify(usagetype), usagetype)

    def test_classify_accepts_standard(self):
        self.assertEqual(pr.classify("UGE1-xai.grok-4.6-mantle-input-tokens-standard"), ("xai.grok-4.6", "input"))
        self.assertEqual(pr.classify("UGE1-gpt-oss-120b-output-tokens"), ("gpt-oss-120b", "output"))
        self.assertEqual(pr.classify("UGW1-NovaPro-cache-read-input-token-count"), ("NovaPro", "cache_read"))
        self.assertEqual(pr.classify("UGW1-openai.gpt-5.6-terra-mantle-cache-write-tokens-30m-standard"), ("openai.gpt-5.6-terra", "cache_write"))
        self.assertEqual(pr.classify("UGE1-MP:UGE1_CacheReadInputTokenCount-Units")[1], "cache_read")

    def test_claude_both_usage_type_spellings(self):
        self.assertEqual(self.claude["claude-opus-5-5"], {"input": 4.8, "output": 24.0, "cache_read": 0.24, "cache_write": 6.0})
        self.assertEqual(self.claude["claude-3-haiku"], {"input": 0.3, "output": 1.5})
        self.assertEqual(self.claude["claude-sonnet-4-5"], {"input": 3.6, "output": 18.0, "cache_write": 4.5})

    def test_non_token_products_are_skipped(self):
        # Guardrail text units and Nova embeddings priced per audio second.
        self.assertNotIn("guardrail", " ".join(self.east))
        self.assertNotIn("nova-multi-modal-embeddings", self.west)

    def test_camel_case_stem_is_split(self):
        self.assertEqual(self.west["nova-lite"], {"input": 0.072, "output": 0.288})

    def test_same_model_twice_keeps_the_higher_price(self):
        def product(usagetype, usd):
            dim = {"unit": "1M tokens", "pricePerUnit": {"USD": usd}}
            return {"product": {"attributes": {"usagetype": usagetype}}, "terms": {"OnDemand": {"t": {"priceDimensions": {"d": dim}}}}}

        parsed = pr.parse("AmazonBedrock", [product("UGE1-gpt-oss-20b-input-tokens", "0.07"), product("UGE1-openai.gpt-oss-20b-mantle-input-tokens-standard", "0.084")])
        self.assertEqual(parsed, {"gpt-oss-20b": {"input": 0.084}})


class Merge(unittest.TestCase):
    def test_higher_price_wins_and_is_reported(self):
        merged, err = quiet(pr.merge, {"us-gov-east-1": {"m": {"input": 1.0, "output": 2.0}}, "us-gov-west-1": {"m": {"input": 1.5, "output": 2.0}}})
        self.assertEqual(merged, {"m": {"input": 1.5, "output": 2.0}})
        self.assertIn("m input is 1.5 in us-gov-west-1 and 1.0 in us-gov-east-1; keeping 1.5", err)
        self.assertNotIn("output", err)

    def test_order_does_not_matter(self):
        merged, _ = quiet(pr.merge, {"us-gov-west-1": {"m": {"input": 1.0}}, "us-gov-east-1": {"m": {"input": 1.5}}})
        self.assertEqual(merged, {"m": {"input": 1.5}})

    def test_one_region_model_applies_to_all(self):
        by_region = {
            "us-gov-east-1": pr.parse("AmazonBedrock", fixture("AmazonBedrock", "us-gov-east-1")),
            "us-gov-west-1": pr.parse("AmazonBedrock", fixture("AmazonBedrock", "us-gov-west-1")),
        }
        merged, err = quiet(pr.merge, by_region)
        self.assertIn("gpt-5.6-terra", merged)  # us-gov-west-1 only
        self.assertIn("grok-4.6", merged)  # us-gov-east-1 only
        self.assertEqual(merged["gpt-5.4"]["input"], 3.3)  # the same in both, no warning
        self.assertNotIn("gpt-5.4", err)
        # Real data: Titan Text Embeddings V2 is 0.03 in us-gov-east-1 and 0.11 in us-gov-west-1.
        self.assertEqual(merged["titan-embedding-v2-text"], {"input": 0.11})
        self.assertIn("titan-embedding-v2-text input is 0.11 in us-gov-west-1 and 0.03 in us-gov-east-1", err)


class Complete(unittest.TestCase):
    def test_entries_need_input_and_output(self):
        kept, err = quiet(pr.complete, {"embed": {"input": 0.11}, "chat": {"input": 1.0, "output": 2.0}})
        self.assertEqual(kept, {"chat": {"input": 1.0, "output": 2.0}})
        self.assertIn("skipped embed", err)

    def test_no_default_entry(self):
        kept, _ = quiet(pr.complete, pr.parse("AmazonBedrock", fixture("AmazonBedrock", "us-gov-east-1")))
        self.assertNotIn("default", kept)


if __name__ == "__main__":
    unittest.main()
