"""
Make the small file with every weapon's trash riven price, for the app to download (core.RIVEN_URL).

  python tools/riven_prices.py riven-prices.json        # needs pyarrow

From https://huggingface.co/datasets/LLukas22/wf-riven-data (CC BY-NC-SA 4.0): the riven listings of warframe.market, looked
up 4-5 times a day, one file of about 12 MB per day (UTC). Each time counts the lowest price of a seller who's online; the
middle one of the day is the price, as the lowest changes a lot within hours. Prices that aren't meant (1p, "send me an
offer") are left out: core.riven_real. Run once a day by
.github/workflows/daily-prices.yml. Exit code 0 = written, 3 = nothing new, 1 = yesterday isn't there yet.
"""
import collections
import datetime as dt
import io
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

DATASET = "LLukas22/wf-riven-data"
COLUMNS = ["scraped_at", "platform", "source", "weapon_slug", "buyout_price", "visible", "closed", "private", "owner_status",
           "owner_id"]
WHOLE = 0.8            # fewer weapons than this share of the file before's (or of LEAST): cut off or broken
LEAST = 400
ABOUT = {"about": "Per weapon: the least anyone online asked for a riven on warframe.market (PC), the least of the next seller, "
                  "and 1 if only offline sellers had one. The middle one of that day's 4-5 looks.",
         "source": f"https://huggingface.co/datasets/{DATASET}, summarized by Reliquary",
         "license": "CC BY-NC-SA 4.0, https://creativecommons.org/licenses/by-nc-sa/4.0/"}


def day_files(day):
    """The addresses of a day's files, [] if that day isn't there."""
    folder = f"auctions/date={day}"
    try:
        found = json.loads(core.http_bytes(f"https://huggingface.co/api/datasets/{DATASET}/tree/main/{urllib.parse.quote(folder)}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return [f"https://huggingface.co/datasets/{DATASET}/resolve/main/{urllib.parse.quote(f['path'])}" for f in found
            if f.get("type") == "file" and f["path"].endswith(".parquet")]


def read_rows(raw):
    import pyarrow.parquet
    return pyarrow.parquet.read_table(io.BytesIO(raw), columns=COLUMNS).to_pylist()


def lowest(rows):
    """{slug: [low, next seller's low] or [.., .., 1] when only offline sellers had one} from a day's listings."""
    looks = collections.defaultdict(lambda: {True: collections.defaultdict(dict), False: collections.defaultdict(dict)})
    for r in rows:
        price, slug = r["buyout_price"], r["weapon_slug"]
        if "price_asc" not in (r["source"] or "") or r["platform"] != "pc" or not price or price < 1 or not r["visible"] or \
                r["closed"] or r["private"] or not re.fullmatch(r"[a-z0-9_&()-]{1,60}", slug):
            continue                                           # (the other looks are for the dearest or the newest)
        sellers = looks[slug][r["owner_status"] != "offline"][r["scraped_at"]]
        sellers[r["owner_id"]] = min(price, sellers.get(r["owner_id"], price))
    middle = lambda prices: int(statistics.median_low(prices)) if prices else None
    out = {}
    for slug, by in sorted(looks.items()):
        online = bool(by[True])
        looked = [core.riven_real(sorted(sellers.values())) for sellers in by[online].values()]
        out[slug] = [middle([p[0] for p in looked]), middle([p[1] for p in looked if len(p) > 1])] + ([] if online else [1])
    return out


def main(path, today=None):
    core.setup_logging()
    before, had = None, {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            before, had = core.riven_day_check(json.load(f))
    last = (today or dt.datetime.now(dt.timezone.utc).date()) - dt.timedelta(days=1)
    for back in range(core.RIVEN_LATE):
        day = last - dt.timedelta(days=back)
        if before is not None and core._day_name(before) >= str(day):
            print(f"Already has {core._day_name(before)}" + (", yesterday isn't there yet." if back else "."))
            return 1 if back else 3
        files = day_files(day)
        if files:
            break
    else:
        print("No riven listings for the last days.")
        return 1
    weapons = lowest(row for url in files for row in read_rows(core.http_bytes(url, timeout=120)))
    if len(weapons) < max(LEAST, len(had)) * WHOLE:
        raise SystemExit(f"Only {len(weapons)} weapons for {day}, the file stays as it is.")
    data = {"format": 1, "day": str(day), **ABOUT, "weapons": weapons}
    core.riven_day_check(data)                                 # the app can read it
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    print(f"{day}: {len(weapons)} weapons, {os.path.getsize(path) / 1000:.0f} KB")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip())
    sys.exit(main(sys.argv[1]))
