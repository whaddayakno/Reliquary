"""
Make the file with which riven rolls change hands: rivens one player had listed on warframe.market and another one listed later.

  python tools/riven_hands.py riven-hands.json.gz        # needs pyarrow

A listing that's gone can be sold or just taken down, but a riven that's listed by somebody else was really traded. It has no prices: nobody knows what it went
for. Only the last WEEKS weeks count, all of them worked out again every day (changed), because what people want changes with every update. Left out:
- the first one still had it listed over a day after the other one put it up,
- 3 or more that went from one player to the same other one, or some that went back too: mostly one player with two accounts.
A riven that was traded on more than once counts once. A reroll makes it another riven.

Listings: https://huggingface.co/datasets/LLukas22/wf-riven-data (CC BY-NC-SA 4.0), its tables "gone", "auctions" and "attributes". No player names go in.

Run once a day by .github/workflows/daily-prices.yml. Exit code 0 = written, 3 = nothing new, 1 = yesterday isn't there yet.
"""
import collections
import concurrent.futures
import datetime as dt
import gzip
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import riven_prices as prices  # noqa: E402
import riven_sales as sales  # noqa: E402
from riven_prices import core, date_of, number  # noqa: E402

WEEKS = 8
SAME_TWO = 3            # so many from one player to the same other one don't count
STILL_HAD = dt.timedelta(days=1)
LEAST = 100             # weapons a whole file has
GONE = ["auction_id", "riven_id", "weapon_slug", "owner_name", "created", "last_seen"]
SEEN = ["auction_id", "riven_id", "weapon_slug", "owner_name", "created", "scraped_at"]
ABOUT = {"about": f"Per weapon, rivens that changed hands on warframe.market (PC) in the last {WEEKS} weeks, newest first: [day the next one listed it, positives, negatives, "
                  "the riven]: numbers in stats. Rivens that one player had listed and another one later. Days are counted from 1970.",
         "source": prices.SOURCE, "license": prices.LICENSE}


def changed(listings):
    """{riven_id: (day, slug)} of the ones that changed hands. listings: [{"auction_id", "riven_id", "weapon_slug", "owner_name", "created", "last_seen"}], what's gone and what's still there."""
    start, by = min((x["last_seen"] for x in listings), default=None), collections.defaultdict(dict)
    for x in listings:                                         # (a listing can be in there a few times: its last look counts)
        was = by[x["riven_id"]].get(x["auction_id"])
        if was is None or x["last_seen"] > was["last_seen"]:
            by[x["riven_id"]][x["auction_id"]] = x
    moves = []
    for riven, all_of_it in by.items():
        had, last = set(), None                                # (who had it, the listing before)
        for x in sorted(all_of_it.values(), key=lambda x: x["created"]):
            if last is not None and x["owner_name"] not in had and x["created"] >= start:       # (from before that, nobody knows who had it first)
                moves.append((riven, x["weapon_slug"], x["created"], last["last_seen"], last["owner_name"], x["owner_name"]))
            had.add(x["owner_name"])
            last = x
    pairs, out = collections.Counter(m[4:] for m in moves), {}
    for riven, slug, at, seen, seller, buyer in moves:
        if pairs[seller, buyer] < SAME_TWO and not pairs[buyer, seller] and seen - at <= STILL_HAD and re.fullmatch(r"[a-z0-9_&()-]{1,60}", slug or ""):
            day = number(at.astimezone(dt.timezone.utc).date())
            out[riven] = max(out.get(riven, (0, "")), (day, slug))
    return out


def listings_of(dates):
    """(the rows of every day of "gone" plus the last day of "auctions", that day), ([], None) without any."""
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        tables = dict(zip(dates, pool.map(lambda date: sales.table(date, "gone", GONE), dates)))
    newest = max((date for date, t in tables.items() if t is not None), default=None)
    if newest is None:
        return [], None
    out = [row for t in tables.values() if t is not None for row in t.to_pylist()]
    now = sales.table(newest, "auctions", SEEN)
    if now is None:
        return [], None
    keys = [c for c in SEEN if c != "scraped_at"]
    now = now.group_by(keys).aggregate([("scraped_at", "max")]).rename_columns([*keys, "last_seen"])
    return out + now.to_pylist(), newest


def load(path):
    """(the last day in the file, {riven_id: (positives, negatives)}), (None, {}) without one. Raises ValueError when it's broken."""
    if not os.path.exists(path):
        return None, {}
    try:
        with gzip.open(path) as f:
            got = json.loads(f.read())
        names = got["stats"]
        return int(got["day"]), {row[3]: ([names[i] for i in row[1]], [names[i] for i in row[2]]) for rows in got["weapons"].values() for row in rows}
    except (OSError, EOFError, KeyError, TypeError, IndexError) as e:
        raise ValueError(f"{path}: {e}") from e


def pack(moved, rolls, last):
    """riven-hands.json.gz's bytes. moved: changed's, rolls: {riven_id: (positives, negatives)}."""
    weapons, names = collections.defaultdict(list), sorted(sales.STATS.values())
    at = {name: n for n, name in enumerate(names)}
    for riven, (day, slug) in sorted(moved.items(), key=lambda x: (-x[1][0], x[0])):
        if riven in rolls and last - 7 * WEEKS < day <= last:
            pos, neg = rolls[riven]
            weapons[slug].append([day, [at[s] for s in pos], [at[s] for s in neg], riven])
    if len(weapons) < LEAST:
        raise SystemExit(f"Only {len(weapons)} weapons, the file stays as it is.")
    return gzip.compress(json.dumps({"format": 1, "day": last, **ABOUT, "stats": names, "weapons": dict(sorted(weapons.items()))}, separators=(",", ":")).encode(), 9, mtime=0)


def main(path, today=None):
    core.setup_logging()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    last = number(today) - 1
    before, rolls = load(path)
    if before is not None and before >= last:
        print(f"Already has {date_of(last)}.")
        return 3
    dates = [date_of(d) for d in range(max(last - 7 * WEEKS, number(prices.FIRST_DAY)), last + 1)]
    listings, newest = listings_of(dates)
    if newest is None or before is not None and number(newest) <= before:
        print("No riven listings for the last days.")
        return 1
    moved = changed(listings)
    # the stats of the ones that weren't in the file yet: from the day the next one listed it, or the day after
    new = {riven for riven in moved if riven not in rolls}
    of = {x["auction_id"]: x["riven_id"] for x in listings if x["riven_id"] in new}
    days = sorted({date_of(day + k) for riven, (day, _slug) in moved.items() if riven in new for k in (0, 1)} & set(dates))
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for got in pool.map(lambda date: sales.rolls_of([date], of), days):
            for auction, roll in got.items():
                rolls.setdefault(of[auction], roll)
    print(f"{len(moved)} changed hands, {sum(r in rolls for r in moved)} with their stats")
    prices.write(path, pack(moved, rolls, number(newest)))
    return 0 if number(newest) == last else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip())
    sys.exit(main(sys.argv[1]))
