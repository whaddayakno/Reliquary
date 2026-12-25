"""
Make the small file with how many people sell each relic, prime part and prime set on warframe.market, for the app to download
(Trade Chat's Popular and "Most sellers first").

  python tools/seller_counts.py seller-counts.json

warframe.market only tells it one item at a time, so this takes about 10 minutes. Run once a day by
.github/workflows/daily-prices.yml. Exit code 0 = written, 3 = already made today, 1 = too few of them could be counted.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

WHOLE = 0.95            # fewer than this share of the items counted: warframe.market was down, keep yesterday's file
LEAST = 1000            # (there are about 1,600)


def wanted(catalogue):
    """Every item Trade Chat can list: relics, prime parts and prime sets."""
    return [it["slug"] for it in catalogue if "relic" in (it.get("tags") or []) or core.is_prime_part(it, True)]


def made(path):
    """When the file there is was made, 0 without one."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)["made"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("file")
    args = ap.parse_args(argv)
    core.setup_logging()
    now = int(time.time())
    if made(args.file) // core.DAY == now // core.DAY:
        print("Already made today.")
        return 3
    slugs, sellers = wanted(core.fetch_catalogue("pc")), {}

    def handle(slug, reply):
        if "data" in reply:
            sellers[slug] = core.count_sellers(reply)["sellers"]
    core._fetch_many(slugs, lambda slug: core.get(f"/orders/item/{slug}", "pc"), handle, lambda: None,
                     lambda done, total: done % 200 == 0 and print(f"{done} of {total}", flush=True))
    if len(sellers) < max(LEAST, WHOLE * len(slugs)):
        print(f"Only {len(sellers)} of {len(slugs)} counted, the file stays as it is.")
        return 1
    about = "Visible sell orders per item on warframe.market (PC). made: seconds since 1970."
    with open(args.file + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump({"about": about, "made": now, "sellers": dict(sorted(sellers.items()))}, f, separators=(",", ":"))
    os.replace(args.file + ".tmp", args.file)
    print(f"{len(sellers)} items counted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
