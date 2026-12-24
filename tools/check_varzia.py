"""
What Varzia starting to sell a prime does to its price (core.VARZIA_DROP): two weeks before each of her rounds against two weeks into it, and
half a year later. The app shows these numbers, so run this again when there are more rounds, and add them to ROUNDS.

  python tools/check_varzia.py             # needs reliquary_price_history.db (tools/backfill_history.py)
"""
import os
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

# The day each round ended and what it was; "-" = the New Year ones, with many at once. A round starts when the one before it ends.
ROUNDS = """
2022-11-03 EquinoxWukong
2022-12-01 ValkyrSaryn
2023-01-05 -
2023-02-02 VoltLoki
2023-03-02 AtlasVauban
2023-04-06 NekrosOberon
2023-05-04 MagRhino
2023-06-02 NekrosOberon
2023-07-06 InarosAsh
2023-08-03 BansheeMirage
2023-09-07 FrostMag
2023-10-05 EquinoxWukong
2023-11-02 ZephyrChroma
2023-12-21 NezhaOctavia
2024-02-15 -
2024-03-14 BansheeMirage
2024-04-11 TitaniaGara
2024-05-09 InarosAsh
2024-06-06 EquinoxWukong
2024-07-04 ZephyrChroma
2024-08-01 HarrowNekros
2024-08-29 MesaLimbo
2024-09-26 NezhaOctavia
2024-10-24 NovaTrinity
2024-11-21 GarudaKhora
2024-12-12 IvaraOberon
2025-02-13 -
2025-03-13 InarosAsh
2025-04-10 NidusSaryn
2025-05-08 BansheeMirage
2025-06-05 NekrosOberon
2025-07-03 RevenantBaruuk
2025-07-31 TitaniaGara
2025-08-28 EquinoxWukong
2025-09-25 ZephyrChroma
2025-10-23 MagNova
2025-11-20 NezhaOctavia
2025-12-18 WispHildryn
2026-02-19 -
2026-03-19 AtlasVauban
2026-04-16 NovaTrinity
2026-05-14 GaussGrendel
2026-06-11 RhinoNyx
2026-07-09 EquinoxWukong
2026-08-06 TitaniaGara
2026-09-03 RevenantBaruuk
2026-10-01 BansheeMirage
2026-10-29 ProteaIvara
2026-11-26 NidusSaryn
2027-01-07 SevagothHydroid
"""
LEAST = 8      # plat


def rounds():
    """[(the day it started, its primes)]"""
    listed = [line.split() for line in ROUNDS.strip().splitlines()]
    waves = {names.split()[0]: names.split() for _out, _shut, names in core.PRIME_WAVES}
    out = []
    for (start, _names), (_end, names) in zip(listed, listed[1:]):
        frames = core._pack_frames(f"MPV{names}PrimeDualPack") if names != "-" else []
        out.append((core._day_of(start), {k for f in frames for k in (waves.get(f) or [f, *core.VARZIA_WITH[f].split()])}))
    return [r for r in out if r[1]]


def main():
    db = sqlite3.connect(core.PRICE_HISTORY_DB)
    prices = {}
    for slug, day, price in db.execute("SELECT slug, day, avg FROM daily WHERE platform = 'pc' AND avg > 0 AND slug LIKE '%\\_prime\\_%' ESCAPE '\\' "
                                       "AND slug NOT LIKE '%#%' AND slug NOT LIKE '%\\_relic' ESCAPE '\\'"):
        prices.setdefault(slug, {})[day] = price
    for a_set in (True, False):
        for later in (14, 180):
            moves, down, seen = [], 0, 0
            for start, primes in rounds():
                got = [b / a for a, b in ((core._near_price(d, start - 14), core._near_price(d, start + later)) for s, d in prices.items()
                                          if s.endswith("_set") == a_set and core.prime_key(s) in primes) if a and b and a >= LEAST]
                if got:
                    moves, down, seen = moves + got, down + (statistics.median(got) < 1), seen + 1
            print(f"{'sets ' if a_set else 'parts'} from 2 weeks before to {later:3} days in: {statistics.median(moves) - 1:+.0%}, "
                  f"{sum(m < 1 for m in moves) / len(moves):.0%} got cheaper ({len(moves)} prices), down in {down} of {seen} rounds")


if __name__ == "__main__":
    main()
