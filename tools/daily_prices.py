"""
Make the packed file with every item's last 90 days of prices, for the app to download (core.DAILY_URL).

  python tools/daily_prices.py daily-prices.json.gz                      # updates the file, or makes it
  python tools/daily_prices.py daily-prices.json.gz --first              # from nothing: downloads 90 days (about 350 MB)

Reads the file there is, adds the days it doesn't have from relics.run (one a day) and writes it back. Run once a day by
.github/workflows/daily-prices.yml. Exit code 0 = written, 3 = nothing new, 1 = relics.run has no file for yesterday yet.
"""
import argparse
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402


def newest(db):
    return db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("file")
    ap.add_argument("--first", action="store_true", help="download all 90 days")
    args = ap.parse_args()
    core.setup_logging()
    core.daily_say["to"] = print
    core.DAILY_URL = ""                                  # (this is what makes that file)
    core.STEADY_ROLLOVER_UTC = 2                         # relics.run has the new day at 02:22, before the app asks for it
    if args.first:
        core.DAILY_FILL = core.DAILY_DAYS
    with tempfile.TemporaryDirectory() as tmp:
        core.DAILY_DB = os.path.join(tmp, "daily.db")
        before = None
        if os.path.exists(args.file):
            with open(args.file, "rb") as f:
                raw = f.read()
            db = core._daily_db()
            core._daily_unpack(db, raw)
            before = newest(db)
            db.close()
        if not core.daily_ready("pc"):
            print("No prices for yesterday yet, the file stays as it is.")
            return 1
        db = core._daily_db()
        now = newest(db)
        db.close()
        if now == before:
            print(f"Already has {core._day_name(now)}.")
            return 3
        raw = core.daily_pack()
        with open(args.file + ".tmp", "wb") as f:
            f.write(raw)
        os.replace(args.file + ".tmp", args.file)
        print(f"{core._day_name(now)}: {len(raw) / 1e6:.1f} MB")
        return 0


if __name__ == "__main__":
    sys.exit(main())
