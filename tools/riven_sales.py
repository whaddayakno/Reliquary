"""
Make the file with likely sales of single rivens, for the app to download: what buyers pay for (core.riven_paid).

  python tools/riven_sales.py riven-sales.json.gz        # needs pyarrow

warframe.market never says that a riven was sold: the listing is just gone. A likely sale (likely) is one that was
- looked up and really gone ("verified"), not only out of sight,
- not listed again by the same seller,
- not one of 4 or more that seller took down within 6 hours,
- not dearer than the dearest one of that weapon that was really traded that week, by Warframe's own weekly file (possible).
Of those about 2 in 3 are sold, the others were taken down. The price is what was asked.

Listings: https://huggingface.co/datasets/LLukas22/wf-riven-data (CC BY-NC-SA 4.0), its tables "gone", "auctions"
and "attributes". What the file has already stays for KEEP days, the last REDO are made again, as a riven can be listed again the day after. No player
names go in.

Run once a day by .github/workflows/daily-prices.yml. Exit code 0 = written, 3 = nothing new, 1 = yesterday isn't there yet.
"""
import collections
import datetime as dt
import gzip
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import riven_prices as prices  # noqa: E402
from riven_prices import core, date_of, number  # noqa: E402

STATS = {url: name for name, url in core._WFM_STATS.items() if name != "Attack Speed"}        # (the same one as Fire Rate)

KEEP = 90               # days in the file (a weapon has only some 16 rolled ones in 6 weeks)
REDO = 2
CLEAR_OUT = 4           # this many of one seller's gone within CLEAR_HOURS either way: taken down, not sold
CLEAR_HOURS = 6
LEAST = 300             # weapons a whole file has
GONE = ["auction_id", "riven_id", "weapon_slug", "reason", "last_price", "direct_sell", "owner_name", "detected_at"]
SEEN = ["auction_id", "riven_id", "owner_name", "re_rolls", "created", "scraped_at"]
ROLL = ["auction_id", "attribute", "positive", "scraped_at"]
ABOUT = {"about": "Per weapon, likely sales of single rivens on warframe.market (PC), newest first: [day the listing was gone, "
                  "plat asked, rerolls, positives, negatives]: numbers in stats. A guess: about 1 in 3 were only taken down. "
                  "Days are counted from 1970.",
         "source": prices.SOURCE, "license": prices.LICENSE}


def table(date, name, columns):
    """A day's table, None if that day isn't there."""
    import pyarrow
    import pyarrow.parquet
    files = prices.day_files(date, name)
    if not files:
        return None
    return pyarrow.concat_tables([pyarrow.parquet.read_table(io.BytesIO(core.http_bytes(url, timeout=120)), columns=columns,
                                                             partitioning=None) for url in files])


def likely(gone, seen, rolls):
    """{day: {slug: [[day, plat, rerolls, positives, negatives]]}} from rows of "gone" and an iterable of rows of "auctions" for the
    same days and the one before. rolls: rolls_of's."""
    last = {}                                                  # each listing once: when it was last found gone
    for g in gone:
        if g["direct_sell"] and (g["auction_id"] not in last or g["detected_at"] > last[g["auction_id"]]["detected_at"]):
            last[g["auction_id"]] = g
    times = collections.defaultdict(list)
    for g in last.values():
        times[g["owner_name"]].append(g["detected_at"])
    near = dt.timedelta(hours=CLEAR_HOURS)
    info, listed = {}, collections.defaultdict(dict)
    for s in seen:                                             # the same listing many times
        i, at = s["auction_id"], s["scraped_at"]
        if i not in info or at > info[i]["scraped_at"]:
            info[i] = s
        spot = listed[s["riven_id"], s["owner_name"]]
        spot[i] = max(at, spot.get(i, at))
    out = collections.defaultdict(lambda: collections.defaultdict(list))
    for i, g in last.items():
        s, at = info.get(i), g["detected_at"]
        if i not in rolls or g["reason"] != "verified" or (g["last_price"] or 0) <= 1 or s is None or s["scraped_at"] > at or \
                not re.fullmatch(r"[a-z0-9_&()-]{1,60}", g["weapon_slug"] or ""):
            continue
        if sum(abs(t - at) <= near for t in times[g["owner_name"]]) >= CLEAR_OUT:
            continue
        if any(j != i and info[j]["created"] > s["created"] and when > s["scraped_at"]
               for j, when in listed[g["riven_id"], g["owner_name"]].items()):
            continue                                           # listed again
        day = number(at.astimezone(dt.timezone.utc).date())
        out[day][g["weapon_slug"]].append((at, [day, int(g["last_price"]), int(s["re_rolls"] or 0), *rolls[i]]))
    return {day: {slug: [row for _, row in sorted(rows, key=lambda x: x[0], reverse=True)] for slug, rows in by.items()}
            for day, by in out.items()}


def seen_rows(dates, wanted):
    """The rows of "auctions" for the rivens in `wanted`, one day after the other: all of them don't fit in memory."""
    import pyarrow
    import pyarrow.compute as pc
    ids = pyarrow.array(sorted(wanted), pyarrow.string())
    for date in dates:
        t = table(date, "auctions", SEEN)
        if t is None:
            continue
        t = t.filter(pc.is_in(t["riven_id"].cast(pyarrow.string()), value_set=ids))
        keys = [c for c in SEEN if c != "scraped_at"]
        t = t.group_by(keys).aggregate([("scraped_at", "max")]).rename_columns(keys + ["scraped_at"])
        print(f"{date}: {t.num_rows} listings")
        yield from t.to_pylist()


def rolls_of(dates, wanted):
    """{auction_id: (positives, negatives)} of the listings in `wanted`, as last seen. Not those with a stat that isn't known."""
    import pyarrow
    import pyarrow.compute as pc
    ids, last, out = pyarrow.array(sorted(wanted), pyarrow.string()), {}, {}
    for date in dates:
        t = table(date, "attributes", ROLL)
        if t is None:
            continue
        t = t.filter(pc.is_in(t["auction_id"].cast(pyarrow.string()), value_set=ids))
        for r in t.group_by(ROLL[:3]).aggregate([("scraped_at", "max")]).to_pylist():
            i, at = r["auction_id"], r["scraped_at_max"]
            if i not in last or at > last[i]:
                last[i], out[i] = at, ([], [])
            if at == last[i]:
                out[i][not r["positive"]].append(STATS.get(r["attribute"]))
    return {i: (sorted(pos), sorted(neg)) for i, (pos, neg) in out.items() if None not in pos + neg and 2 <= len(pos) <= 3 and len(neg) <= 1}


def dearest(first, today):
    """{the Monday it came out: {(slug, rolled?): the most one was traded for in the week before}}, for the days since `first`."""
    monday, out = today - dt.timedelta(days=today.weekday()), {}
    date = first + dt.timedelta(days=7 - first.weekday())
    while date <= monday:
        try:
            raw = prices.weekly_file(date, monday)
            if raw:
                out[number(date)] = {(r["slug"], bool(r["rerolled"])): r["max"] for r in prices.weekly_rows(raw) if r.get("max")}
        except (OSError, ValueError, KeyError) as e:
            print(f"::warning::Dearest of the week before {date}: {e}")
        date += dt.timedelta(days=7)
    return out


def possible(slug, row, weeks):
    """Was one of this weapon really traded for that much? weeks: dearest's. Without that week's file yet, any week's counts."""
    day, plat, rolls = row[:3]
    monday = day - (day + 3) % 7 + 7                           # (day 0 was a Thursday)
    known = [weeks[monday]] if monday in weeks else list(weeks.values())
    return not known or plat <= max(w.get((prices.weekly_slug(slug), rolls > 0), 0) for w in known)


def load(path):
    """{day: {slug: rows}} of the file, {} without one. Raises ValueError when it's broken."""
    out = collections.defaultdict(lambda: collections.defaultdict(list))
    if os.path.exists(path):
        with open(path, "rb") as f:
            for slug, rows in core.riven_sales_check(f.read())[1].items():
                for row in rows:
                    out[row[0]][slug].append([*row[:3], list(row[3]), list(row[4])])
    return out


def pack(days, last, weeks):
    """riven-sales.json.gz's bytes, checked as the app does. weeks: dearest's."""
    weapons, names = collections.defaultdict(list), sorted(STATS.values())
    at = {name: n for n, name in enumerate(names)}
    for day in sorted(days, reverse=True):
        if last - KEEP < day <= last:
            for slug, rows in days[day].items():
                weapons[slug] += [[*r[:3], [at[s] for s in r[3]], [at[s] for s in r[4]]] for r in rows if possible(slug, r, weeks)]
    if len(weapons) < LEAST:
        raise SystemExit(f"Only {len(weapons)} weapons, the file stays as it is.")
    raw = gzip.compress(json.dumps({"format": 2, "day": last, **ABOUT, "stats": names, "weapons": dict(sorted(weapons.items()))},
                                   separators=(",", ":")).encode(), 9, mtime=0)
    core.riven_sales_check(raw)
    return raw


def main(path, today=None):
    core.setup_logging()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    last = number(today) - 1
    before = None
    if os.path.exists(path):
        with open(path, "rb") as f:
            before = core.riven_sales_check(f.read())[0]
    if before is not None and before >= last:
        print(f"Already has {date_of(last)}.")
        return 3
    days = load(path)
    first = max(last - KEEP + 1, number(prices.FIRST_DAY)) if before is None else max(last - KEEP + 1, before - REDO + 2)
    dates = [date_of(d) for d in range(first - 1, last + 1)]                  # (and the day before, for what's near it)
    tables = {date: table(date, "gone", GONE) for date in dates}
    newest = max((number(date) for date, t in tables.items() if t is not None), default=None)
    if newest is None or before is not None and newest <= before:
        print("No riven listings for the last days.")
        return 1
    gone = [row for t in tables.values() if t is not None for row in t.to_pylist()]
    wanted = {g["riven_id"] for g in gone if g["reason"] == "verified" and g["riven_id"]}
    rolls = rolls_of(dates, {g["auction_id"] for g in gone if g["reason"] == "verified"})
    got = likely(gone, seen_rows(dates, wanted), rolls)
    for day in range(first, newest + 1):
        days[day] = got.get(day, {})
    print(f"{sum(len(rows) for day in range(first, newest + 1) for rows in days[day].values())} likely sales")
    prices.write(path, pack(days, newest, dearest(date_of(newest - KEEP + 1), today)))
    return 0 if newest == last else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip())
    sys.exit(main(sys.argv[1]))
