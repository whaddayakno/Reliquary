"""
Make the files with every weapon's trash riven price, for the app to download.

  python tools/riven_prices.py riven-history.json.gz riven-prices.json        # needs pyarrow

riven-history.json.gz (core.RIVEN_URL): per weapon what the cheapest unrolled rivens are offered at, the trash price made from
that (core.riven_trash) for every day so far, and what unrolled ones sold for each week. What's in it already stays; the days
and weeks it doesn't have are added, all of them when there's no file yet (a few minutes).
riven-prices.json: the cheapest riven of each weapon, whatever its rolls. Only for apps from before 2.47.

- Listings: https://huggingface.co/datasets/LLukas22/wf-riven-data (CC BY-NC-SA 4.0), warframe.market's rivens looked up
  4-5 times a day, one file of about 12 MB per day (UTC). Each time counts one price per seller who's online; the middle one
  of the day is the price, as they change a lot within hours. Prices that aren't meant (1p, "send me an offer") are left
  out: core.riven_real.
- Sales: Warframe's own weekly file of what rivens were traded for (WEEKLY), out on Mondays. It only has the last week, the
  ones before come from https://github.com/CloudeaSoft/warframe-weekly-rivens-archive (MIT).

Run once a day by .github/workflows/daily-prices.yml. Exit code 0 = written, 3 = nothing new, 1 = yesterday isn't there yet.
"""
import collections
import datetime as dt
import gzip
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
WEEKLY = "https://www-static.warframe.com/repos/weeklyRivensPC.json"
ARCHIVE = "https://raw.githubusercontent.com/CloudeaSoft/warframe-weekly-rivens-archive/main/data/PC/{year}_W{week:02}_weeklyRivensPC.json"
FIRST_DAY = dt.date(2026, 11, 5)       # the first day with every weapon
FIRST_WEEK = dt.date(2025, 10, 6)      # every week since then is in the archive
AGAIN = 7                              # a day or week that wasn't there is asked for again this many days / weeks
COLUMNS = ["scraped_at", "platform", "source", "weapon_slug", "buyout_price", "visible", "closed", "private", "owner_status",
           "owner_id", "re_rolls"]
WHOLE = 0.8            # fewer weapons than this share of the file before's (or of LEAST): cut off or broken
LEAST = 400
LICENSE = "CC BY-NC-SA 4.0, https://creativecommons.org/licenses/by-nc-sa/4.0/"
SOURCE = f"https://huggingface.co/datasets/{DATASET}, summarized by Reliquary"
ABOUT = {"about": "Per weapon, from warframe.market (PC). asks: what the cheapest unrolled rivens are offered at, one per seller who's "
                  f"online (offline: 1 if nobody is). trash: the middle one of the {core.RIVEN_ASKS} cheapest, for each of days. sold: the middle price "
                  "unrolled ones were traded for in the week before each of weeks. Days are counted from 1970.",
         "source": SOURCE + ". Sales: Digital Extremes' weekly riven file, older weeks from "
                            "https://github.com/CloudeaSoft/warframe-weekly-rivens-archive",
         "license": LICENSE}
OLD_ABOUT = {"about": "Per weapon: the least anyone online asked for a riven on warframe.market (PC), the least of the next seller, "
                      "and 1 if only offline sellers had one. The middle one of that day's 4-5 looks.",
             "source": SOURCE, "license": LICENSE}

number = lambda date: (date - dt.date(1970, 1, 1)).days
date_of = lambda day: dt.date(1970, 1, 1) + dt.timedelta(days=day)


def there(url, timeout=60):
    """What's at an address, None if there's nothing."""
    try:
        return core.http_bytes(url, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def day_files(day, table="auctions"):
    """The addresses of a day's files, [] if that day isn't there."""
    folder = f"{table}/date={day}"
    found = json.loads(there(f"https://huggingface.co/api/datasets/{DATASET}/tree/main/{urllib.parse.quote(folder)}") or b"[]")
    return [f"https://huggingface.co/datasets/{DATASET}/resolve/main/{urllib.parse.quote(f['path'])}" for f in found
            if f.get("type") == "file" and f["path"].endswith(".parquet")]


def read_rows(raw):
    import pyarrow.parquet
    return pyarrow.parquet.read_table(io.BytesIO(raw), columns=COLUMNS).to_pylist()


def looks(rows, unrolled):
    """{slug: ([each look's prices, one per seller, cheapest first], only offline sellers?)} from a day's listings."""
    seen = collections.defaultdict(lambda: {True: collections.defaultdict(dict), False: collections.defaultdict(dict)})
    for r in rows:
        price, slug = r["buyout_price"], r["weapon_slug"]
        if "price_asc" not in (r["source"] or "") or r["platform"] != "pc" or not price or price < 1 or not r["visible"] or \
                r["closed"] or r["private"] or not re.fullmatch(r"[a-z0-9_&()-]{1,60}", slug) or unrolled and r["re_rolls"]:
            continue                                           # (the other looks are for the dearest or the newest)
        sellers = seen[slug][r["owner_status"] != "offline"][r["scraped_at"]]
        sellers[r["owner_id"]] = min(price, sellers.get(r["owner_id"], price))
    return {slug: ([core.riven_real(sorted(s.values())) for s in by[bool(by[True])].values()], not by[True])
            for slug, by in sorted(seen.items())}


def lowest(rows):
    """{slug: [low, next seller's low] or [.., .., 1] when only offline sellers had one}: riven-prices.json."""
    middle = lambda prices: int(statistics.median_low(prices)) if prices else None
    return {slug: [middle([p[0] for p in looked]), middle([p[1] for p in looked if len(p) > 1])] + ([1] if offline else [])
            for slug, (looked, offline) in looks(rows, False).items()}


def asks(rows):
    """{slug: (the cheapest unrolled ones' prices that day, only offline sellers?)}: the middle one of all looks for the cheapest,
    for the second... as long as half of the looks had that many. One more than the trash price needs: one may be yours."""
    out = {}
    for slug, (looked, offline) in looks(rows, True).items():
        places = [[p[n] for p in looked if len(p) > n] for n in range(core.RIVEN_ASKS + 1)]
        out[slug] = (sorted(int(statistics.median_low(p)) for p in places if p and 2 * len(p) >= len(looked)), offline)
    return out


def weekly_rows(raw, veiled=False):
    """The rows for one weapon each of one of Warframe's weekly files, which isn't quite JSON, with "slug". veiled: the ones without a weapon too, slug ""."""
    text = raw.decode("utf-8")
    try:
        data = json.loads(text)
    except ValueError:
        text = re.sub(r"^(\s*)(\w+):", r'\1"\2":', text, flags=re.M)
        text = re.sub(r"'([^'\n]*)'(?=,?\s*$)", lambda m: json.dumps(m[1]), text, flags=re.M)
        data = json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
    return [{**r, "slug": weekly_slug(r.get("compatibility") or "")} for r in data if r.get("compatibility") or veiled]


def weekly_slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower().replace("&", "and")).strip("_")


def weekly_sold(raw):
    """{slug: the middle price unrolled ones were traded for} from one of Warframe's weekly files."""
    out = {r["slug"]: int(r["median"] + 0.5) for r in weekly_rows(raw) if not r.get("rerolled") and (r.get("median") or 0) >= 1}
    if len(out) < LEAST * WHOLE:
        raise ValueError(f"weekly file: only {len(out)} weapons")
    return out


def weekly_file(date, monday):
    """The weekly file that came out on the Monday `date`, None if it isn't there. monday: the last one."""
    year, week, _ = date.isocalendar()
    return there(WEEKLY if date == monday else ARCHIVE.format(year=year, week=week))


def add_weeks(weeks, today):
    """Put the weeks that aren't in {day it came out: {slug: plat}} there. A source that's down is tried again tomorrow."""
    monday = today - dt.timedelta(days=today.weekday())
    first = max(FIRST_WEEK, monday - dt.timedelta(weeks=AGAIN)) if weeks else FIRST_WEEK
    for n in range((monday - first).days // 7 + 1):
        date = first + dt.timedelta(weeks=n)
        if number(date) in weeks:
            continue
        try:
            raw = weekly_file(date, monday)
            if raw:
                got = weekly_sold(raw)
                if date != monday or got != weeks.get(max(weeks, default=None)):        # (not last week's again)
                    weeks[number(date)] = got
        except (OSError, ValueError) as e:
            print(f"::warning::Sales of the week before {date}: {e}")


def load(path):
    """What riven-history.json.gz has: ({day: {slug: trash}}, {day: {slug: sold}}, {slug: (asks, offline)}). Raises ValueError when
    it's broken: starting over would hide that."""
    if not os.path.exists(path):
        return {}, {}, {}
    with open(path, "rb") as f:
        raw = f.read()
    _, weapons = core.riven_file_check(raw)
    data = json.loads(gzip.decompress(raw))
    trash, sold = {d: {} for d in data["days"]}, {d: {} for d in data["weeks"]}
    for slug, row in weapons.items():
        for kept, got in (trash, row["trash"]), (sold, row["sold"]):
            for d, plat in got:
                kept[d][slug] = plat
    return trash, sold, {slug: (row["asks"], row["offline"]) for slug, row in weapons.items()}


def pack(trash, sold, now):
    """riven-history.json.gz's bytes, checked as the app does."""
    days, weeks = sorted(trash), sorted(sold)
    data = {"format": 2, "day": days[-1], **ABOUT, "days": days, "weeks": weeks, "weapons": {
        slug: {"asks": now.get(slug, ([], False))[0], **({"offline": 1} if now.get(slug, ([], False))[1] else {}),
               "trash": [trash[d].get(slug) for d in days], "sold": [sold[d].get(slug) for d in weeks]}
        for slug in sorted({slug for d in days for slug in trash[d]})}}
    raw = gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 9, mtime=0)
    core.riven_file_check(raw)
    return raw


def write(path, raw):
    with open(path + ".tmp", "wb") as f:
        f.write(raw)
    os.replace(path + ".tmp", path)
    print(f"{os.path.basename(path)}: {len(raw) / 1000:.0f} KB")


def main(path, old_path, today=None):
    core.setup_logging()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    last = today - dt.timedelta(days=1)
    trash, sold, now = load(path)
    before = max(trash, default=None)
    old_day = ""
    if os.path.exists(old_path):
        with open(old_path, encoding="utf-8") as f:
            old_day = json.load(f).get("day") or ""
    if before == number(last) and old_day >= str(last):
        print(f"Already has {last}.")
        return 3
    first = max(FIRST_DAY, date_of(before - AGAIN)) if trash else FIRST_DAY
    newest = None
    for n in range((last - first).days, -1, -1):                       # newest first: that one has to be right
        date = first + dt.timedelta(days=n)
        if number(date) in trash and (date != last or old_day >= str(last)):
            continue
        files = day_files(date)
        if not files:
            continue
        rows = [row for url in files for row in read_rows(core.http_bytes(url, timeout=120))]
        got = asks(rows)
        whole = len(got) >= max(LEAST, len(now)) * WHOLE
        if newest is None and (before is None or number(date) >= before):
            if not whole:
                raise SystemExit(f"Only {len(got)} weapons for {date}, the files stay as they are.")
            newest, now = date, got
            if str(date) > old_day:
                write(old_path, json.dumps({"format": 1, "day": str(date), **OLD_ABOUT, "weapons": lowest(rows)},
                                           separators=(",", ":")).encode())
        if whole:
            trash[number(date)] = {slug: core.riven_trash(a) for slug, (a, _) in got.items() if a}
            print(f"{date}: {len(got)} weapons")
    if newest is None:
        print("No riven listings for the last days.")
        return 1
    add_weeks(sold, today)
    write(path, pack(trash, sold, now))
    return 0 if newest == last else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__.strip())
    sys.exit(main(sys.argv[1], sys.argv[2]))
