# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3"]
# ///
"""Write Bedrock token prices from the AWS Price List as JSON, for the module's prices input.

Prices are USD per 1M tokens at the standard on-demand rate: input, output, and cache_read
and cache_write where the model has them. Batch, flex, priority, global, long-context and
one-hour cache-write rates are left out, as the module counts standard rates.

Keys are text found in the Bedrock model ID. Claude models come from the
AmazonBedrockFoundationModels service and are keyed by their name ("Claude Opus 5.5" is
"claude-opus-5-5"). Every other model comes from AmazonBedrock and is keyed by the model
in its usage type, without the provider ("openai.gpt-5.4" is "gpt-5.4").

With more than one Region, a model listed in only one of them applies to all, and where
the Regions disagree the higher price wins, so the limit never under-counts. Each
disagreement is printed.

The file has no "default" entry. Set that in the consumer, to the most expensive model
you allow, so an unlisted model cannot slip past the limit.

The Price List API answers only in us-east-1, with commercial credentials, for any Region.

Usage: uv run scripts/prices.py OUT.json REGION [REGION ...]

    prices = merge(jsondecode(file("${path.module}/prices.json")), { default = { ... } })
"""

import argparse
import json
import re
import sys
from pathlib import Path

SERVICES = ("AmazonBedrockFoundationModels", "AmazonBedrock")
PER_MILLION = {"1K tokens": 1000, "1M tokens": 1}

# The token type follows the model in the usage type, in one of two spellings:
# "xai.grok-4.6-mantle-input-tokens-standard" or "MP:UGE1_cache_read_tokens_standard-Units",
# and on older Claude models "MP:UGE1_CacheReadInputTokenCount-Units".
TOKEN = re.compile(r"(?i)[-_](?:mantle-)?(input|output|cache[-_]?read|cache[-_]?write)(?=[-_]|tokencount|inputtokencount)")
# Words in the rest of the usage type that only describe the token type.
FILLER = {"", "tokens", "token", "count", "input", "units", "tokencount", "inputtokencount", "standard", "30m"}


def classify(usagetype):
    """(model stem, field) for a standard on-demand token rate, else None.

    The stem is the usage type before the token type, without the Region prefix.
    """
    usage = re.sub(r"^[A-Z]{2,4}\d-", "", usagetype)
    found = TOKEN.search(usage)
    if not found:
        return None
    field = re.sub(r"^cache[-_]?", "cache_", found.group(1).lower())
    words = re.split(r"[-_]", usage[found.end() :].lower())
    if any(w not in FILLER for w in words):
        return None  # batch, flex, priority, global, long-ctx, 1h, or not tokens at all (audio seconds, images)
    return usage[: found.start()], field


def key_for(service, attrs, stem):
    """The text to look for in the Bedrock model ID."""
    if service == "AmazonBedrockFoundationModels":
        return re.sub(r"[ .]+", "-", attrs["model"].strip().lower())
    stem = re.sub(r"([a-z])([A-Z])", r"\1-\2", stem).lower()  # NovaLite -> nova-lite
    return re.sub(r"^[a-z]+\.", "", stem)  # drop the provider: openai.gpt-5.4 -> gpt-5.4


def parse(service, price_list):
    """{key: {field: USD per 1M}} from get-products PriceList entries (JSON strings or dicts).

    Two products for the same model and field (a model on the Mantle endpoint and off it)
    keep the higher price.
    """
    prices = {}
    for raw in price_list:
        product = json.loads(raw) if isinstance(raw, str) else raw
        attrs = product["product"]["attributes"]
        hit = classify(attrs.get("usagetype", ""))
        if not hit:
            continue
        stem, field = hit
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dim in term["priceDimensions"].values():
                scale = PER_MILLION.get(dim.get("unit"))
                if scale is None:
                    print(f"skipped {attrs['usagetype']}: unit {dim.get('unit')!r}", file=sys.stderr)
                    continue
                usd = round(float(dim["pricePerUnit"]["USD"]) * scale, 6)
                entry = prices.setdefault(key_for(service, attrs, stem), {})
                entry[field] = max(entry.get(field, 0.0), usd)
    return prices


def merge(by_region):
    """One map from {region: prices}, taking the higher price where Regions disagree."""
    merged, seen = {}, {}
    for region, prices in sorted(by_region.items()):
        for key, fields in prices.items():
            for field, usd in fields.items():
                entry = merged.setdefault(key, {})
                if field in entry and entry[field] != usd:
                    print(
                        f"warning: {key} {field} is {usd} in {region} and {entry[field]} in {seen[key, field]};"
                        f" keeping {max(usd, entry[field])}",
                        file=sys.stderr,
                    )
                if usd >= entry.get(field, 0.0):
                    entry[field], seen[key, field] = usd, region
    return merged


def complete(prices):
    """Drop entries without both input and output, which the module rejects."""
    for key in sorted(k for k, v in prices.items() if not {"input", "output"} <= v.keys()):
        print(f"skipped {key}: has {sorted(prices[key])}, needs input and output", file=sys.stderr)
        del prices[key]
    return prices


def fetch(service, region):
    """Every product of one service in one Region, and the newest publication date."""
    import boto3

    client = boto3.client("pricing", region_name="us-east-1")
    products = []
    for page in client.get_paginator("get_products").paginate(
        ServiceCode=service,
        Filters=[{"Type": "TERM_MATCH", "Field": "regionCode", "Value": region}],
    ):
        products.extend(json.loads(raw) for raw in page["PriceList"])
    published = max((p.get("publicationDate", "") for p in products), default="")
    return products, published


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", type=Path, help="JSON file to write")
    ap.add_argument("regions", nargs="+", help="Regions to price, e.g. us-gov-east-1 us-gov-west-1")
    args = ap.parse_args()

    by_region = {}
    for region in args.regions:
        by_region[region] = {}
        for service in SERVICES:
            products, published = fetch(service, region)
            parsed = parse(service, products)
            print(f"{region} {service}: {len(products)} products, {len(parsed)} models, published {published or '-'}")
            for key, fields in parsed.items():
                entry = by_region[region].setdefault(key, {})
                for field, usd in fields.items():
                    entry[field] = max(entry.get(field, 0.0), usd)
        if not by_region[region]:
            sys.exit(f"the Price List has no Bedrock token prices for {region}")

    prices = complete(merge(by_region))
    args.out.write_text(json.dumps(prices, indent=2, sort_keys=True) + "\n")
    print(f"{args.out}: {len(prices)} models from {', '.join(args.regions)}")


if __name__ == "__main__":
    main()
