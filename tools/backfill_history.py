"""
Fill Reliquary's price history with every day relics.run has (warframe.market's daily statistics, PC, back
to Sep 2021), so the price graph reaches back years instead of 90 days. Mods, arcanes and the rest get one day a
week (reliquary_price_weeks.db), which "Good to sell now" reads too.

  python tools/backfill_history.py            # download what's missing (resumes where it stopped)
  python tools/backfill_history.py --archive  # only re-read the files already downloaded, no network

One day a week across all years comes first, then every day of the last year, then the year before, and so
on. Each file is ~3-4 MB (~6 GB for all of it) and kept gzipped in reliquary_history_archive/ (~350 KB a
day). Ctrl+C stops; run it again to carry on.
"""
import argparse
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--archive", action="store_true", help="only re-import days already downloaded")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between downloads (default 2)")
    args = ap.parse_args()
    core.setup_logging()
    print("Loading the item list from warframe.market...")
    catalogue = core.fetch_catalogue("pc")
    days = core.backfill_days()
    if args.archive:
        days = [d for d in days if os.path.exists(core.archive_file(d))]
    t0 = time.time()

    def progress(n, total, day, note):
        rate = (time.time() - t0) / n
        print(f"[{n}/{total}] {day}: {note}   (~{(total - n) * rate / 60:.0f} min left)", flush=True)

    stop = threading.Event()
    try:
        got = core.backfill_history(catalogue, days, delay=args.delay, progress=progress, stop=stop)
    except KeyboardInterrupt:
        print("Stopped. Run it again to carry on.")
        return
    print(f"Done: {got['downloaded']} downloaded, {got['from_archive']} from the archive, "
          f"{got['missing']} days relics.run doesn't have, {got['failed']} failed (run again to retry).")


if __name__ == "__main__":
    main()
