"""
Makes core.LONG_TERM, what a prime's price does in the next 3 and 6 months, and tests it: goes through Reliquary's saved prices since Sep 2021
and compares each prime's price with its own 90 and 180 days later, by where it was in its life (core.prime_stage).

  python tools/check_long_term.py             # needs reliquary_price_history.db (tools/backfill_history.py). Only reads it

Two tests: the same table made without the last two years, on those; and each release or vaulting with only the other ones. The lines after them
are core.LONG_TERM. Last: what "Good to sell now" picked while the table said up, the reason for core.hold_signal.
"""
import bisect
import os
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

# When Varzia sold the primes of core.PRIME_WAVES (their frame's name; the frame's weapons come with it)
VARZIA = """2023-06-02 2023-07-06 inaros
2023-11-02 2023-12-21 nezha octavia
2023-12-21 2024-01-04 ivara
2024-02-01 2024-02-15 ivara
2024-03-14 2024-04-11 titania gara
2024-04-11 2024-05-09 inaros
2024-07-04 2024-08-01 harrow
2024-08-29 2024-09-26 nezha octavia
2024-10-24 2024-11-21 garuda khora
2024-11-21 2024-12-12 ivara
2025-01-09 2025-02-13 gara titania
2025-02-13 2025-03-13 inaros
2025-03-13 2025-04-10 nidus
2025-06-05 2025-07-03 revenant baruuk
2025-07-03 2025-07-31 titania gara
2025-10-23 2025-11-20 nezha octavia
2025-11-20 2025-12-18 wisp hildryn
2025-12-18 2026-01-15 inaros
2026-01-15 2026-02-19 harrow ivara garuda khora
2026-02-12 2026-02-19 inaros
2026-04-16 2026-05-14 gauss grendel
2026-07-09 2026-08-06 titania gara
2026-08-06 2026-09-03 revenant baruuk
2026-10-01 2026-10-29 protea ivara
2026-10-29 2026-11-26 nidus
2026-11-26 2027-01-07 sevagoth"""
UNTIL = {"new": (3, 14, 30, 60, 90, 150, 240, 330, 450, 540), "due": (540, 620, 700), "vaulted": (0, 15, 30, 45, 60, 75, 90, 120, 180),
         "varzia": (-21, 0, 15, 30, 45, 60, 90)}
RIGHT = 0.8              # of the guesses for a stage have to go the right way when tested on ones they weren't made from
STEP = 5                 # days between one look at a price and the next


def varzia_windows():
    """{frame: [(the day Varzia began to sell it, the day she stopped)]}"""
    sold = {}
    for line in VARZIA.splitlines():
        a, b, *names = line.split()
        for k in names:
            sold.setdefault(k, []).append((core._day_of(a), core._day_of(b)))
    return sold


def known_then(k, released, vaulted, windows, today):
    """What core.prime_stage would have been told on that day: (vaulted, dates)."""
    inside = next((b for a, b in windows if a <= today < b), None)
    dates = {"released": {k: released}, "vaulted": {k: vaulted} if vaulted and vaulted <= today else {},
             "left": {k: max(b for _a, b in windows if b <= today)} if any(b <= today for _a, b in windows) else {}}
    core._resurgence = {"until": inside and inside * core.DAY}
    return core.RESURGENCE if inside else bool(dates["vaulted"]), dates


def looks(db):
    """[(is it a set, stage, day of it, days ahead, which wave, the day, price then / price now)]"""
    sold, out = varzia_windows(), []
    for n, (released, vaulted, names) in enumerate(core.PRIME_WAVES):
        released, vaulted = core._day_of(released), vaulted and core._day_of(vaulted)
        windows = sold.get(names.split()[0], [])
        for k in names.split():
            days = {}
            for slug, d, p in db.execute("SELECT slug, day, avg FROM daily WHERE platform = 'pc' AND slug > ? AND slug < ? AND avg > 0 ORDER BY slug, day",
                                         (f"{k}_prime_", f"{k}_prime_~")):
                days.setdefault(slug, ([], []))[0].append(d)
                days[slug][1].append(p)
            for slug, (ds, ps) in days.items():
                def price(a, b):
                    got = ps[bisect.bisect_left(ds, a):bisect.bisect_right(ds, b)]
                    return statistics.mean(got) if len(got) >= 3 else None
                for today in range(ds[0] + 6, ds[-1] - 90, STEP):
                    now = price(today - 6, today)
                    if not now or now < core.LONG_MIN:
                        continue
                    at = core.prime_stage(k, *known_then(k, released, vaulted, windows, today), today)
                    for h in core.LONG_AHEAD if at else ():
                        then = price(today + h - 5, today + h + 5) if today + h + 5 <= ds[-1] else None
                        if then:
                            out.append((slug.endswith("_set"), *at, h, n, today, then / now))
    return out


def table(got):
    """core.LONG_TERM from those looks, and how many of each cell went its way."""
    out, notes = {}, {}
    for a_set in (True, False):
        for stage, edges in UNTIL.items():
            for h in core.LONG_AHEAD:
                cells = []
                for lo, hi in zip(edges, edges[1:]):
                    rows = [(w, q) for s, st, d, ahead, w, _t, q in got if (s, st, ahead) == (a_set, stage, h) and lo <= d < hi]
                    waves, r = len({w for w, _q in rows}), sorted(q for _w, q in rows)
                    up = sum(q > 1 for q in r) / len(r) if r else 0.5
                    sure = waves >= 5 and max(up, 1 - up) >= core.LONG_SURE
                    at = lambda f: round(r[min(len(r) - 1, int(f * len(r)))], 2)
                    cells.append((hi, at(0.1), at(0.5), at(0.9)) if sure else (hi, None, None, None))
                    notes[a_set, stage, h, hi] = waves, len(r), up
                if any(c[1] for c in cells):
                    out[a_set, stage, h] = cells
    return out, notes


def main():
    db = sqlite3.connect(f"file:{core.PRICE_HISTORY_DB}?mode=ro", uri=True)
    got = looks(db)
    made, notes = table(got)
    print("how many went up, of how many releases or vaultings:")
    for (a_set, stage, h, hi), (waves, n, up) in notes.items():
        print(f"  {'set ' if a_set else 'part'} {stage:8} until day {hi:4} +{h:3}: {up:4.0%} of {n:5} looks, {waves:2} waves")
    cut = max(t for *_x, t, _q in got) - 730
    before, _n = table([x for x in got if x[5] + x[3] < cut])
    print(f"\ntested on the two years from {core._day_name(cut)}, with only what was known before:")
    test([x for x in got if x[5] >= cut], lambda wave: before)
    without = {w: table([x for x in got if x[4] != w])[0] for w in {x[4] for x in got}}
    print("\neach release or vaulting tested with only the other ones:")
    right = test(got, without.get)
    print(f"\ncore.LONG_TERM (left out: what went the right way less than {RIGHT:.0%} of the time in that last test):")
    for key, cells in made.items():
        if right.get(key, 0) >= RIGHT:
            print(f"    {key}: {[tuple(c) for c in cells]},")
    held(db)


def test(looked, known):
    """How right the table is on these looks. known(which wave) -> the table to use for it. Returns {key of core.LONG_TERM: how many went the
    right way}."""
    out = {}
    for a_set in (True, False):
        for stage in UNTIL:
            for h in core.LONG_AHEAD:
                tries = []                               # (which wave, the guess, what it was)
                for s, st, d, ahead, w, _t, q in looked:
                    if (s, st, ahead) == (a_set, stage, h):
                        cell = next((c for c in known(w).get((a_set, stage, h), ()) if d < c[0]), None)
                        if cell and cell[1]:
                            tries.append((w, cell, q))
                if tries:
                    share = lambda f: sum(f(c, q) for _w, c, q in tries) / len(tries)
                    out[a_set, stage, h] = share(lambda c, q: (q > 1) == (c[2] > 1))
                    print(f"  {'set ' if a_set else 'part'} {stage:8} +{h:3}: {len(tries):5} guesses on {len({w for w, *_x in tries}):2} waves, right way "
                          f"{out[a_set, stage, h]:4.0%}, inside the range {share(lambda c, q: c[1] <= q <= c[3]):4.0%}, "
                          f"off by {share(lambda c, q: abs(c[2] - q) / q):4.0%}")
    return out


def held(db):
    """What was good to sell by its past prices (core.sell_signal) but projected to go up: was it dearer later?"""
    sold, got = varzia_windows(), {}
    start = db.execute("SELECT MIN(day) FROM daily WHERE platform = 'pc'").fetchone()[0]
    for released, vaulted, names in core.PRIME_WAVES:
        released, vaulted = core._day_of(released), vaulted and core._day_of(vaulted)
        windows = sold.get(names.split()[0], [])
        for k in names.split():
            items = {}
            for slug, d, p, n in db.execute("SELECT slug, day, avg, volume FROM daily WHERE platform = 'pc' AND slug > ? AND slug < ? AND avg > 0 "
                                            "ORDER BY slug, day", (f"{k}_prime_", f"{k}_prime_~")):
                items.setdefault(slug, []).append((d, p, n or 0))
            for slug, points in items.items():
                days, a_set = [d for d, *_x in points], slug.endswith("_set")
                for today in range(max(days[0], start + 420), days[-1] - 30, 7):
                    n = bisect.bisect_right(days, today)
                    now = points[n - 1][1]
                    if today - days[n - 1] > 3 or now < core.SELL_MIN:
                        continue
                    guess = core.long_term(slug, now, *known_then(k, released, vaulted, windows, today), now=(today + 0.5) * core.DAY)
                    sig = core._sell_of_item(points[:n], now, today, start, a_set)
                    if not sig or not sig["good"] or core.hold_signal(sig, guess)["kind"] != "hold":
                        continue
                    for ahead in (28, 90, 180):
                        then = [p for d, p, _n in points[n:] if abs(d - today - ahead) <= 5]
                        if then:
                            got.setdefault((a_set, ahead), []).append(statistics.mean(then) / now)
    print("\ngood to sell by past prices, but projected to go up:")
    for (a_set, ahead), r in sorted(got.items(), reverse=True):
        print(f"  {'set ' if a_set else 'part'} +{ahead:3}: dearer {sum(q > 1 for q in r) / len(r):4.0%} of {len(r)} looks, middle change {statistics.median(r) - 1:+.0%}")


if __name__ == "__main__":
    main()
