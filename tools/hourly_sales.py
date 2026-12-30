"""
Keep what sold in every hour on warframe.market, and make the small file with the hours most stuff sells in for the app to download (core.HOURS_URL).

  python tools/hourly_sales.py folder            the folder has the files there are, the new ones are written there too

warframe.market only shows the last 48 hours. WarStonks (github.com/Py-xxx/WSHistory) saves them for every item once a night, a file per day, so this
only reads those files from GitHub and asks warframe.market nothing. A day is there about 2 days later.
Writes hourly-sales-YYYY-MM.json.gz (what sold, a file per month) and busy-hours.json (the last 8 weeks added up), only the ones that changed.
Exit code 0 = written, 3 = nothing new, 1 = it didn't work, nothing was changed.
"""
import argparse
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import sys
import time
import zlib
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

INDEX = "https://github.com/Py-xxx/WSHistory/releases/download/manifest/hourly-manifest.json"
FILES = "https://github.com/Py-xxx/WSHistory/releases/download/"        # (only from there, whatever the index says)
CREDIT = "Sales: warframe.market. Collected every night by WarStonks, github.com/Py-xxx/WSHistory"
MOST = 20_000_000       # bytes in one day's file, unpacked it's about 4 MB
WEEKS = 8               # the small file adds up this many: enough days for every hour, and summer time moves out of it
KIND = ("mod_rank", "subtype", "amber_stars", "cyan_stars")


def index():
    """{day: its entry} of the days there are, only whole ones."""
    got = json.loads(core.http_bytes(INDEX, timeout=60))
    if got.get("schema") != 1:
        raise ValueError(f"their list is in a new shape: {got.get('schema')}")
    return {d["day"]: d["files"]["closed"] for d in got["days"] if re.fullmatch(r"\d{4}-\d\d-\d\d", d["day"]) and d["coverage_hours"] == 24}


def day_sales(day, entry):
    """{"item|rank|subtype|stars|stars": [[hour, sold, average price], ...]} of one day."""
    if not entry["url"].startswith(FILES) or ".." in entry["url"]:
        raise ValueError(f"{day} is somewhere else: {entry['url']}")
    raw = core.http_bytes(entry["url"], timeout=120)
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError(f"{day} came broken")
    with gzip.open(io.BytesIO(raw)) as f:
        text = f.read(MOST + 1)
    if len(text) > MOST:
        raise ValueError(f"{day} is too big")
    got = json.loads(text)
    if got.get("schema") != 1 or got["day"] != day:
        raise ValueError(f"{day} is in a new shape")
    at = {name: n for n, name in enumerate(got["columns"])}
    out = {}
    for row in got["rows"]:
        when, sold, price = row[at["datetime"]], row[at["volume"]], row[at["wa_price"]]
        if row[at["domain"]] != "48hours" or row[at["order_type"]] != "closed" or when[:10] != day or not sold or price is None:
            continue
        kind = "|".join("" if row[at[c]] is None else str(row[at[c]]) for c in KIND)
        out.setdefault(f"{row[at['item_id']]}|{kind}", []).append([int(when[11:13]), int(sold), round(float(price), 1)])
    if len(out) < 500:                                  # (about 2,500 items sell on a day)
        raise ValueError(f"only {len(out)} items sold on {day}")
    return out


def month_file(folder, month):
    return os.path.join(folder, f"hourly-sales-{month}.json.gz")


def read_month(folder, month):
    """A month's days: {day: day_sales}. One that can't be read ends it here: it's never replaced by an empty one."""
    path = month_file(folder, month)
    if not os.path.exists(path):
        return {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)["days"]


def write(path, data):
    """data as a small JSON file, packed when it's a .gz. The old file stays until the new one is whole."""
    text = json.dumps(data, separators=(",", ":")).encode()
    with open(path + ".tmp", "wb") as f:
        f.write(gzip.compress(text, mtime=0) if path.endswith(".gz") else text)
    os.replace(path + ".tmp", path)


def busy_hours(days):
    """
    The small file's numbers from {day: day_sales}: "sold" = sales in an average hour, for the 168 hours of a week from Monday 00:00 UTC (null: no such
    day yet), "price" = what things go for in each of the day's 24 hours next to their own middle price of that day (1.01 = 1% more).
    """
    sold, times, off = [0] * 168, [0] * 168, [[] for _ in range(24)]
    for day, items in days.items():
        first = date.fromisoformat(day).weekday() * 24
        for h in range(24):
            times[first + h] += 1
        for hours in items.values():
            for h, n, _price in hours:
                sold[first + h] += n
            prices = sorted(p for _h, _n, p in hours)
            middle = prices[len(prices) // 2]
            if len(prices) >= 6 and middle >= 10:       # (sold in enough hours, and 1p up or down isn't a lot)
                for h, _n, p in hours:
                    off[h].append(p / middle)
    middle = lambda got: sum(got[len(got) // 10:-(len(got) // 10) or None]) / len(got[len(got) // 10:-(len(got) // 10) or None])      # (without the oddest)
    return {"sold": [round(n / t, 1) if t else None for n, t in zip(sold, times)],
            "price": [round(middle(sorted(got)), 4) if len(got) >= 50 else None for got in off]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("folder")
    args = ap.parse_args(argv)
    core.setup_logging()
    try:
        there = index()
        months = {}

        def month(name):
            if name not in months:
                months[name] = read_month(args.folder, name)
            return months[name]
        new = [day for day in sorted(there) if day not in month(day[:7])]
        if not new:
            print("Nothing new.")
            return 3
        for day in new:
            month(day[:7])[day] = day_sales(day, there[day])
            print(day, flush=True)
        last = date.fromisoformat(max(d for days in months.values() for d in days))
        for back in range(0, WEEKS * 7 + 1, 7):         # (months the index no longer has, or with nothing new)
            month(date.fromordinal(last.toordinal() - back).isoformat()[:7])
        recent = {d: got for days in months.values() for d, got in days.items() if last.toordinal() - date.fromisoformat(d).toordinal() < WEEKS * 7}
        numbers = busy_hours(recent)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, EOFError, zlib.error, http.client.HTTPException) as e:
        print(f"That didn't work, the files stay as they are: {e}")
        return 1
    for name in sorted({day[:7] for day in new}):
        write(month_file(args.folder, name), {"about": "What sold on warframe.market (PC) per hour, UTC. Per day, item id|rank|subtype|amber|cyan stars: "
                                                       "[hour, how many, average price].", "credit": CREDIT, "days": dict(sorted(months[name].items()))})
    write(os.path.join(args.folder, "busy-hours.json"),
          {"about": "How much sells on warframe.market (PC) in every hour of the week from Monday 00:00 UTC, and prices per hour of the day next to the day's.",
           "credit": CREDIT, "made": int(time.time()), "from": min(recent), "to": max(recent), "days": len(recent), **numbers})
    print(f"{len(new)} new days, {len(recent)} in busy-hours.json.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
