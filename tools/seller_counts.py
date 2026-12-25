"""
Make the small file with how many people sell each relic, prime part and prime set on warframe.market, for the app to download
(Trade Chat's Popular and "Most sellers first", and what sells fast or slow). Mods and arcanes that sell are in there too, unranked and maxed.

  python tools/seller_counts.py seller-counts.json                                  count them
  python tools/seller_counts.py seller-counts.json --keep seller-history.json.gz    put that file's counts with the ones of the days before

warframe.market only tells it one item at a time, so counting takes about 17 minutes. Run once a day by
.github/workflows/daily-prices.yml. Exit code 0 = written, 3 = that day is in there already, 1 = it didn't work, nothing was changed.
"""
import argparse
import gzip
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


def ranked(catalogue):
    """{slug: its max rank} of the mods and arcanes that sell. Without the day's price file that isn't known: all of them."""
    items = [it for it in catalogue if it.get("maxRank") and {"mod", "arcane_enhancement"} & set(it.get("tags") or [])]
    if core.daily_ready("pc"):
        week, db = core._day_name(core.daily_newest("pc") - 6), core._daily_db()
        try:
            sold = lambda it, rank: sum(d.get("volume") or 0 for d in core._daily_sales(db, it.get("id")) if d["datetime"] >= week and (d.get("mod_rank") or 0) == rank)
            items = [it for it in items if max(sold(it, 0), sold(it, it["maxRank"])) >= core.MANY_SOLD]
        finally:
            db.close()
    return {it["slug"]: it["maxRank"] for it in items}


def made(path):
    """When the file there is was made, 0 without one."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)["made"]
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def write(path, data):
    """data as a small JSON file, packed when it's a .gz. The old file stays until the new one is whole."""
    text = json.dumps(data, separators=(",", ":")).encode()
    with open(path + ".tmp", "wb") as f:
        f.write(gzip.compress(text, mtime=0) if path.endswith(".gz") else text)
    os.replace(path + ".tmp", path)


def keep(path, history):
    """
    The counts in `path` as one more day in `history`, a file per month: {"days": [days since 1970], "sellers": {slug: [one count per day]},
    "ranked": {slug: [[unranked, maxed] per day]}}, null for a day without a count.
    """
    with open(path, encoding="utf-8") as f:
        new = json.load(f)
    old = {"days": [], "sellers": {}, "ranked": {}}
    if os.path.exists(history):                          # (one that can't be read ends it here: it's never replaced by an empty one)
        with gzip.open(history, "rt", encoding="utf-8") as f:
            old = json.load(f)
    day, n = new["made"] // core.DAY, len(old["days"])
    if day in old["days"]:
        print("That day is in there already.")
        return 3
    for kind in ("sellers", "ranked"):
        rows, now = old[kind], new.get(kind) or {}
        old[kind] = {slug: [*rows.get(slug, [None] * n), now.get(slug)] for slug in sorted({*rows, *now})}
    write(history, {"about": "Visible sell orders per item on warframe.market (PC), one count a day. ranked: mods and arcanes, [unranked, maxed].",
                    "days": [*old["days"], day], "sellers": old["sellers"], "ranked": old["ranked"]})
    print(f"{n + 1} days in {os.path.basename(history)}.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--keep", metavar="HISTORY", help="put the file's counts with the ones of the days before, instead of counting")
    args = ap.parse_args(argv)
    core.setup_logging()
    if args.keep:
        return keep(args.file, args.keep)
    now = int(time.time())
    if made(args.file) // core.DAY == now // core.DAY:
        print("Already made today.")
        return 3
    catalogue = core.fetch_catalogue("pc")
    slugs, tops, sellers, ranks = wanted(catalogue), ranked(catalogue), {}, {}

    def handle(slug, reply):
        if "data" in reply and slug in tops:
            ranks[slug] = core.count_ranked(reply, tops[slug])
        elif "data" in reply:
            sellers[slug] = core.count_sellers(reply)["sellers"]
    core._fetch_many([*slugs, *tops], lambda slug: core.get(f"/orders/item/{slug}", "pc"), handle, lambda: None,
                     lambda done, total: done % 200 == 0 and print(f"{done} of {total}", flush=True))
    if len(sellers) < max(LEAST, WHOLE * len(slugs)):
        print(f"Only {len(sellers)} of {len(slugs)} counted, the file stays as it is.")
        return 1
    about = "Visible sell orders per item on warframe.market (PC). made: seconds since 1970. ranked: mods and arcanes, [unranked, maxed]."
    write(args.file, {"about": about, "made": now, "sellers": dict(sorted(sellers.items())), "ranked": dict(sorted(ranks.items()))})
    print(f"{len(sellers)} items counted, and {len(ranks)} of {len(tops)} mods and arcanes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
