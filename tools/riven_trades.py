"""
Keep everything Warframe says about what rivens were traded for, and make the small file with it that the app downloads (Rivens, What to roll).

  python tools/riven_trades.py <folder>

riven-trades-pc.json.gz, -ps4, -xb1, -swi: Warframe's own weekly report of that platform, every week there is, with all its numbers: per weapon the middle price, the average, how
far prices spread, the least, the most and how popular it is, for rolled and unrolled rivens, and for veiled ones by type. It has no stats and no names of players.
riven-rolled.json.gz: from the PC one, only the rolled ones of the last KEEP weeks. That's what the app gets.

The report comes out on Mondays and only has the last week. The ones before come from https://github.com/CloudeaSoft/warframe-weekly-rivens-archive (MIT): most weeks from March
2019 to April 2020, a few until the fall of 2025, and all of them since. What's in the files already stays; weeks they don't have are added when the archive has them.

Run once a day by .github/workflows/daily-prices.yml. Exit code 0 = PC written, 3 = nothing new for PC, 1 = PC's week isn't there yet. The other platforms only print a warning.
"""
import datetime as dt
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import riven_prices as prices  # noqa: E402
from riven_prices import core, number  # noqa: E402

PLATFORMS = ("PC", "PS4", "XB1", "SWI")
WEEKLY = "https://www-static.warframe.com/repos/weeklyRivens{platform}.json"
ARCHIVE = "https://raw.githubusercontent.com/CloudeaSoft/warframe-weekly-rivens-archive/main/data/{platform}/{week}_weeklyRivens{platform}.json"
DATES = "https://warframe-weekly-rivens-archive.pages.dev/dates.json"      # {platform: ["2019_W13", ...]}: the weeks the archive has
FIELDS = ("median", "avg", "stddev", "min", "max", "pop")
KEEP = 24               # weeks in the app's file: a weapon that rarely trades needs that many (core.riven_top_price)
WHOLE = {"PC": 330, "PS4": 60, "XB1": 60, "SWI": 5}         # weapons with rolled rivens a new week has at least, or it's cut off
SOURCE = "Digital Extremes' weekly riven file, older weeks from https://github.com/CloudeaSoft/warframe-weekly-rivens-archive (MIT)"
ALL_ABOUT = {"about": "What rivens were traded for in Warframe on one platform in the week before each of weeks (days counted from 1970). rolled, unrolled: per weapon, veiled: per type of "
                      "riven, one row per week with the numbers in fields, null without trades. pop: how much it's traded, 100 = the most. names: each weapon's name in the report and its "
                      "type of riven. skipped: weeks the archive only has an empty file or another week's for.", "source": SOURCE}
ABOUT = {"about": "Per weapon, what rolled rivens were traded for on PC in the week before each of weeks (days counted from 1970): "
                  "[the middle price, the average, how far prices spread (standard deviation), the most, popularity: 100 = the most traded].", "source": SOURCE}
KINDS = ("rolled", "unrolled", "veiled")

monday_of = lambda week: dt.date.fromisocalendar(int(week[:4]), int(week[6:]), 1)          # "2019_W13"
week_of = lambda date: "{}_W{:02}".format(*date.isocalendar()[:2])


def read_week(raw):
    """{"rolled": {slug: numbers}, "unrolled": ..., "veiled": {type: numbers}, "names": {slug: [name, type]}} of one of Warframe's weekly files."""
    out = {k: {} for k in (*KINDS, "names")}
    for r in prices.weekly_rows(raw, True):
        row = [r.get(k) or 0 for k in FIELDS]
        if not all(isinstance(v, (int, float)) for v in row):
            raise ValueError(f"weekly file: an odd row, {str(r)[:80]}")
        row = [round(v, 2) if v % 1 else int(v) for v in row]
        if not r["slug"]:
            out["veiled"][r["itemType"] + (" (rolled)" if r.get("rerolled") else "")] = row
        else:
            out["rolled" if r.get("rerolled") else "unrolled"][r["slug"]] = row
            out["names"][r["slug"]] = [r["compatibility"], r["itemType"]]
    return out


def load(path):
    """({day: a week as read_week has it, without names}, names, the days to skip) of a file that's there. Raises ValueError when it's broken: starting over would hide that."""
    if not os.path.exists(path):
        return {}, {}, set()
    try:
        with open(path, "rb") as f:
            data = json.loads(gzip.decompress(f.read()))
        if data["format"] != 1 or tuple(data["fields"]) != FIELDS or not data["weeks"] or data["weeks"] != sorted(set(data["weeks"])):
            raise ValueError("not a file this version knows")
        if any(len(rows) != len(data["weeks"]) for k in KINDS for rows in data[k].values()):
            raise ValueError("an odd row")
        return {day: {k: {who: rows[n] for who, rows in data[k].items() if rows[n]} for k in KINDS} for n, day in enumerate(data["weeks"])}, data["names"], set(data["skipped"])
    except (KeyError, TypeError, OSError, EOFError) as e:
        raise ValueError(f"{path}: {e!r}") from e


def pack_all(weeks, names, skipped=()):
    days = sorted(weeks)
    table = {k: {who: [weeks[d][k].get(who) for d in days] for who in sorted({who for d in days for who in weeks[d][k]})} for k in KINDS}
    return gzip.compress(json.dumps({"format": 1, **ALL_ABOUT, "fields": FIELDS, "weeks": days, "skipped": sorted(skipped), "names": dict(sorted(names.items())), **table}, separators=(",", ":")).encode(), 9, mtime=0)


def pack(weeks):
    """The app's file."""
    days, at = sorted(weeks)[-KEEP:], [FIELDS.index(k) for k in ("median", "avg", "stddev", "max", "pop")]
    row = lambda r: [r[n] for n in at] if r and r[0] > 0 and r[-1] > 0 else None
    rows = {slug: [row(weeks[d]["rolled"].get(slug)) for d in days] for slug in sorted({slug for d in days for slug in weeks[d]["rolled"]})}
    return gzip.compress(json.dumps({"format": 2, **ABOUT, "weeks": days, "weapons": {s: r for s, r in rows.items() if any(r)}}, separators=(",", ":")).encode(), 9, mtime=0)


def same(path, raw):
    """Is there a file with just this in it already?"""
    try:
        with open(path, "rb") as f:
            return gzip.decompress(f.read()) == gzip.decompress(raw)
    except (OSError, EOFError):
        return False


def add_weeks(platform, weeks, names, skipped, archived, monday):
    """Put the weeks that aren't there yet in. True if anything changed."""
    new = False
    for date in sorted({monday_of(w) for w in archived} | {monday}):
        day = number(date)
        if day in weeks or day in skipped or date > monday:
            continue
        try:
            raw = prices.there((WEEKLY if date == monday else ARCHIVE).format(platform=platform, week=week_of(date)))
            got = read_week(raw) if raw else None
            if got and date == monday and len(got["rolled"]) < WHOLE[platform]:
                raise ValueError(f"only {len(got['rolled'])} weapons")
        except (OSError, ValueError) as e:
            print(f"::warning::{platform}, the week before {date}: {e}")
            continue
        if not got:
            continue
        named, before = got.pop("names"), max((d for d in weeks if d < day), default=None)
        if not got["rolled"] or got == weeks.get(before):
            if date != monday:                                                    # (the last one: this week's isn't out yet)
                skipped.add(day)
                new = True
            continue
        names.update(named)
        weeks[day], new = got, True
    return new


def main(folder, today=None):
    core.setup_logging()
    today = today or dt.datetime.now(dt.timezone.utc).date()
    monday, code = today - dt.timedelta(days=today.weekday()), 1
    try:
        archived = json.loads(prices.there(DATES) or b"{}")
    except (OSError, ValueError) as e:
        print(f"::warning::The archive's list of weeks: {e}")
        archived = {}
    for platform in PLATFORMS:
        path = os.path.join(folder, f"riven-trades-{platform.lower()}.json.gz")
        try:
            weeks, names, skipped = load(path)
            new = add_weeks(platform, weeks, names, skipped, archived.get(platform) or (), monday)
            if new:
                prices.write(path, pack_all(weeks, names, skipped))
                print(f"{platform}: {len(weeks)} weeks")
            if platform == "PC":
                small = os.path.join(folder, "riven-rolled.json.gz")
                raw = pack(weeks) if weeks else None
                if raw and not same(small, raw):
                    prices.write(small, raw)
                    new = True
                code = (0 if new else 3) if number(monday) in weeks else 1
        except (OSError, ValueError) as e:
            if platform == "PC":
                raise
            print(f"::warning::{platform}: {e}")
    return code


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip())
    sys.exit(main(sys.argv[1]))
