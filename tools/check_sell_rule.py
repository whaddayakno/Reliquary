"""
How well "Good to sell now" (core.sell_signal) would have done: goes back through the saved prices, asks it every four weeks what was good to
sell then with only what was known on that day, and looks at the price 3 to 5 weeks later.

  python tools/check_sell_rule.py             # needs reliquary_price_history.db and reliquary_price_weeks.db (tools/backfill_history.py)
"""
import bisect
import multiprocessing
import os
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402


def one(job):
    """[(kind of item, what the rule said, price later / price then)] of one item."""
    name, points, start, relic = job
    a_set = name == "sets"
    out, days = [], [d for d, *_ in points]
    for today in range(start + 7 * 60, days[-1] - 35, 28):
        n = bisect.bisect_right(days, today)
        now = points[:n]
        if not now or today - now[-1][0] > 6:
            continue
        if relic:
            sig, price = core._sell_of_relic(now, 6, today, start), None
            recent = [(p, k) for d, p, k in now if today - 14 < d]
            price = core._middle_sale(recent) if sum(k for _p, k in recent) >= core.SELL_RELIC_SALES else 0
            if price < 3:
                continue
        else:
            price = now[-1][1]
            sig = core._sell_of_item(now, price, today, start, a_set)
            if price < core.SELL_MIN or sum(k for d, _p, k in now if d > today - 7) < core.SELL_SALES:
                continue
        then = [(p, k) for d, p, k in points[n:] if today + 21 <= d <= today + 35]
        if then:
            later = core._middle_sale(then) if relic else statistics.median(p for p, _k in then)
            why = (sig or {}).get("why", "")
            kind = "all-time" if why.startswith("all-time") else (sig or {}).get("kind", "none")
            out.append((name, kind if kind != "high" or sig["top"] else "past its top", later / price))
    return out


def jobs():
    old, weeks = sqlite3.connect(core.PRICE_HISTORY_DB), sqlite3.connect(core.PRICE_WEEKS_DB)
    start = weeks.execute("SELECT MIN(day) FROM weeks").fetchone()[0]
    items = {}
    for slug, d, p, n in weeks.execute("SELECT slug, day, avg, volume FROM weeks WHERE slug LIKE '%#%' ORDER BY slug, day"):
        items.setdefault(slug, []).append((d, p, (n or 0) * 7))           # (one day stands for its week)
    for slug, points in items.items():
        yield "mods, arcanes, other", points, start, False
    items = {}
    for slug, d, avg, med, n in old.execute("SELECT slug, day, avg, median, volume FROM daily WHERE platform = 'pc' AND slug NOT LIKE '%#%'"):
        items.setdefault(slug, []).append((d, med if slug.endswith("_relic") else avg, n or 0))
    for slug, points in items.items():
        kind = "relics" if slug.endswith("_relic") else "sets" if slug.endswith("_set") else "prime parts"
        yield kind, [p for p in points if p[1]], start, kind == "relics"


def main():
    with multiprocessing.Pool() as pool:
        got = [x for rows in pool.imap_unordered(one, jobs(), 20) for x in rows]
    for name in ("mods, arcanes, other", "prime parts", "sets", "relics", "everything but relics"):
        rows = [x for x in got if x[0] == name or name.startswith("everything") and x[0] != "relics"]
        for kind in ("any", "good to sell", "high", "past its top", "all-time", "new", "low"):
            r = [q for _n, k, q in rows if kind == "any" or k == kind or kind == "good to sell" and k in ("high", "past its top", "all-time", "new")]
            if r:
                share = lambda f: f"{sum(map(f, r)) / len(r):.0%}"
                print(f"{name:22}{kind:14}{len(r):7,} times   lower a month later {share(lambda q: q < 1):>4}   over 10% lower {share(lambda q: q < 0.9):>4}"
                      f"   over 10% higher {share(lambda q: q > 1.1):>4}   middle change {statistics.median(r) - 1:+.0%}")


if __name__ == "__main__":
    main()
