#!/usr/bin/env python3
"""
List Warframe prime parts whose warframe.market price is above a threshold,
plus the relics each part drops from.

Data sources (stdlib only, no login):
  warframe.market v2 API
    GET /v2/items                     -> item catalogue (tags, ducats, vaulted - incl. relics)
    GET /v2/orders/item/{slug}/top    -> top 5 buy + top 5 sell orders from ONLINE users
  DE's official drop tables, as JSON by WFCD
    https://drops.warframestat.us/data/relics.json  -> what each relic contains + chances

Caches (next to this script):
  reliquary_price_cache.json   prices per part; drives the skip rules below
  reliquary_drop_tables.json  relic contents; refreshed once every 24h

Skip rules (per part, based on its last saved price):
  saved within --reuse minutes (any price)            -> use saved price, no request
  saved within 7 days  and price < threshold - week   -> skip
  saved within 30 days and price < threshold - month  -> skip
  otherwise                                           -> check live

CLI usage (the GUI is reliquary_gui.py):
  python reliquary_core.py 40
  python reliquary_core.py 40 --relics              # list relics under each part
  python reliquary_core.py 40 --relics --farmable   # only relics that still drop
  python reliquary_core.py 40 --by buy | --by avg
  python reliquary_core.py 40 --full                # ignore cache
  python reliquary_core.py 40 --week-margin 15 --month-margin 30 --reuse 0
  python reliquary_core.py 40 --sets --csv out.csv --platform pc

Owned relics (which of YOUR relics contain a part worth >= threshold):
  python reliquary_core.py 40 --mine my_relics.txt   # any text list: "Axi A1 x3", "3x Lith G1", ...
  python reliquary_core.py 40 --mine                 # use the list saved from the GUI
  python reliquary_core.py 40 --mine --all           # also show relics below the threshold
  python reliquary_core.py 40 --alecaframe TOKEN     # pull relics live from AlecaFrame (token remembered)
  python reliquary_core.py 40 --alecaframe           # ...using the saved token
"""
import argparse
import csv
import http.client
import json
import logging
import logging.handlers
import os
import re
import statistics
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import urllib.error
import urllib.parse
import urllib.request

__version__ = "2.41.0"

# Where the app looks for new releases (shows "⬆ Version X available"); "" = no check.
GITHUB_REPO = "whaddayakno/Reliquary"

API = "https://api.warframe.market/v2"
RELICS_URL = "https://drops.warframestat.us/data/relics.json"
DELAY = 0.35    # minimum gap between request *starts*: ~3 req/s, warframe.market's informal rate limit
WORKERS = 3     # requests in flight at once, so network latency doesn't eat into that budget


class RateLimiter:
    """Hands out request slots at most every `interval` seconds, across all threads."""

    def __init__(self, interval=None):
        self.interval = interval                     # None: DELAY as it is now
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self):
        """Sleep until this caller's slot; returns the slot (a time.monotonic() value)."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + (DELAY if self.interval is None else self.interval)
        if slot > now:
            time.sleep(slot - now)
        return slot

DAY = 86400
# Where caches/settings live: next to the .exe when built with PyInstaller, else next to this script.
# (A one-file exe unpacks to a temp folder each run, so __file__ would lose everything on exit.)
HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CACHE_FILE = os.path.join(HERE, "reliquary_price_cache.json")
RELIC_CACHE_FILE = os.path.join(HERE, "reliquary_drop_tables.json")
LOG_FILE = os.path.join(HERE, "Reliquary.log")
UA = f"reliquary/{__version__}"

logger = logging.getLogger("reliquary")
_file_lock = threading.RLock()  # GUI thread and background worker both write settings/cache files


def migrate_old_files():
    """
    The app used to be called 'Prime Prices' and stored its files as wfm_*.json etc.
    Rename any of those to the new names (only where the new file doesn't exist yet), so
    settings, the relic list and saved prices carry over. Returns the list of files renamed.
    """
    moves = [("wfm_settings.json", SETTINGS_FILE), ("wfm_my_relics.txt", INVENTORY_FILE),
             ("wfm_price_cache.json", CACHE_FILE), ("wfm_relics_cache.json", RELIC_CACHE_FILE),
             ("PrimePrices.log", LOG_FILE)]
    done = []
    for old_name, new in moves:
        old = os.path.join(os.path.dirname(new), old_name)
        if os.path.exists(old) and not os.path.exists(new):
            try:
                os.replace(old, new)
                done.append(f"{old_name} -> {os.path.basename(new)}")
            except OSError:
                pass  # file in use / read-only: the app just starts fresh for that file
    return done


def setup_logging(level=logging.INFO):
    """Log to Reliquary.log next to the app (max ~1 MB x 2), so friends can send it when something breaks."""
    if logger.handlers:
        return logger
    logger.setLevel(level)
    try:
        h = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    except OSError:  # read-only folder etc. - run without a log rather than crash
        h = logging.NullHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    logger.addHandler(h)
    logger.info("---- Reliquary %s started (Python %s, %s) ----", __version__, sys.version.split()[0], sys.platform)
    return logger


class Stopped(Exception):
    pass


# ---------- HTTP ----------

def _retry_after(e, default):
    """Seconds a 429 / 503 asks us to wait (Retry-After), within reason; else default."""
    try:
        return min(10.0, max(float(e.headers.get("Retry-After")), default))   # capped: Stop has to wait it out
    except (AttributeError, TypeError, ValueError):
        return default


def http_json(url, headers=None, retries=5, timeout=30):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA, **(headers or {})})
    backoff = 2
    for _ in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait_s = _retry_after(e, backoff)
                logger.warning("HTTP %s from %s - retrying in %ss", e.code, url, wait_s)
                time.sleep(wait_s)
                backoff *= 2
                continue
            if e.code == 404:
                logger.info("404 for %s", url)
                return None
            logger.error("HTTP %s from %s", e.code, url)
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, ValueError) as e:
            # ValueError: a page that isn't JSON (an error page from a proxy / Cloudflare); HTTPException: cut off
            logger.warning("Network error for %s: %s - retrying in %ss", url, e, backoff)
            time.sleep(backoff)
            backoff *= 2
    logger.error("Giving up on %s after %d tries", url, retries)
    return None


def get(path, platform):
    return http_json(API + path, {"Platform": platform, "Language": "en"})


# ---------- JSON file helpers ----------

def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path, data):
    with _file_lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)  # atomic: an interrupted run can't corrupt the file


def _update_json(path, fn):
    """Read-modify-write a JSON file without another thread's write slipping in between."""
    with _file_lock:
        data = _read_json(path, {})
        fn(data)
        _write_json(path, data)


def load_cache(platform):
    return _read_json(CACHE_FILE, {}).get(platform, {})


def clear_price_cache(platform=None):
    """Forget saved prices (one platform, or all) so the next search checks everything live."""
    if platform is None:
        _write_json(CACHE_FILE, {})
        return
    _update_json(CACHE_FILE, lambda d: d.pop(platform, None))


def save_cache(platform, entries):
    _update_json(CACHE_FILE, lambda d: d.__setitem__(platform, dict(entries)))


# ---------- catalogue ----------

def fetch_catalogue(platform):
    cat = get("/items", platform)
    if not cat or "data" not in cat:
        raise RuntimeError("Couldn't fetch the item list from warframe.market")
    load_resurgence()   # so relic_vaulted_map knows what Varzia sells right now
    return cat["data"]


# ---------- Prime Resurgence (Varzia) ----------
# Vaulted relics Varzia sells for Aya for a few weeks at a time. They're "vaulted", yet anyone can get them,
# so their parts are cheap until the rotation ends. The worldstate lists her stock by game path, and
# warframe.market's catalogue gives each relic's game path (gameRef), so they match exactly.

RESURGENCE = "resurgence"            # the 'vaulted' value for a relic (or part) Varzia sells right now
RESURGENCE_FILE = os.path.join(HERE, "reliquary_resurgence.json")
RESURGENCE_URL = "https://api.warframestat.us/pc/vaultTrader/?language=en"   # same stock on every platform
RESURGENCE_MAX_AGE = 6 * 3600
_resurgence = {"refs": [], "until": None}


def _projection_ref(path):
    """Varzia's '/Lotus/StoreItems/Types/Game/Projections/T1VoidProjectionXBronze' -> the relic's gameRef."""
    path = path.replace("/StoreItems/", "/")
    return re.sub(r"(Bronze|Silver|Gold|Platinum)$", "", path)


def load_resurgence(now=None):
    """Varzia's current relics, from a saved copy if it's recent, else the worldstate. Never raises: if it
    can't be had, nothing is marked as Resurgence. Returns {"refs": [gameRef, ...], "until": epoch or None}."""
    global _resurgence
    now = now or time.time()
    saved = _read_json(RESURGENCE_FILE, {})
    current = lambda d: bool(d.get("until")) and d["until"] > now
    if current(saved) and now - saved.get("fetched", 0) < RESURGENCE_MAX_AGE:
        _resurgence = saved
        return saved
    try:
        reply = http_json(RESURGENCE_URL, retries=1, timeout=15)
        if not isinstance(reply, dict) or not reply.get("expiry"):   # no answer / an error object: keep the saved list
            raise OSError("no usable reply")
        refs = sorted({_projection_ref(i.get("uniqueName") or "") for i in reply.get("inventory") or []
                       if "/Projections/" in (i.get("uniqueName") or "")})
        data = {"refs": refs, "until": _iso_ts(reply.get("expiry")) or None, "fetched": now}
        _write_json(RESURGENCE_FILE, data)
    except Exception as e:  # noqa: BLE001 - a missing Resurgence list must never stop a search
        logger.info("Resurgence list unavailable: %s", e)
        data = saved
    _resurgence = data if current(data) else {"refs": [], "until": None}
    return _resurgence


def resurgence_until_text():
    """'Jan 7' - when Varzia's current relics leave."""
    until = _resurgence.get("until")
    return time.strftime("%b %d", time.localtime(until)).replace(" 0", " ") if until else ""


def is_prime_part(item, include_sets):
    tags = set(item.get("tags") or [])
    slug = item.get("slug", "")
    if "prime" not in tags:
        return False
    if tags & {"mod", "relic", "arcane_enhancement"}:  # Primed mods, relics etc.
        return False
    is_set = item.get("setRoot") or "set" in tags or slug.endswith("_set")
    return include_sets or not is_set


def name_of(item):
    return (item.get("i18n") or {}).get("en", {}).get("name") or item["slug"]


# ---------- relics ----------

def norm(name):
    """Normalise item names so drop-table and market names line up."""
    n = re.sub(r"\s+", " ", name.lower().strip())
    return n[:-len(" blueprint")] if n.endswith(" blueprint") else n


def load_relic_data(max_age=DAY, log=print):
    """Relic contents from DE's drop tables (via WFCD). Cached for a day; falls back to a stale copy."""
    cached = _read_json(RELIC_CACHE_FILE, None)
    if cached and time.time() - cached.get("ts", 0) < max_age:
        return cached["relics"]
    log("Downloading relic drop tables...")
    try:
        data = http_json(RELICS_URL, timeout=60)
        relics = (data or {}).get("relics")
        if relics:
            _write_json(RELIC_CACHE_FILE, {"ts": time.time(), "relics": relics})
            return relics
    except Exception as e:  # noqa: BLE001 - any failure -> use stale copy
        log(f"Relic download failed ({e}); using saved copy if there is one")
    if cached:
        return cached["relics"]
    log("No relic data available - relic columns will be empty")
    return []


def rarity_from_intact(chance):
    if chance >= 20:
        return "Common"
    if chance >= 5:
        return "Uncommon"
    return "Rare"


def relic_vaulted_map(catalogue):
    """{'axi a1': True/False/RESURGENCE} from warframe.market's catalogue (relic items carry a 'vaulted'
    flag); relics Varzia sells right now are RESURGENCE."""
    out = {}
    varzia = set(_resurgence.get("refs") or ())
    for it in catalogue:
        if "relic" in (it.get("tags") or []):
            n = name_of(it).lower()
            v = RESURGENCE if varzia and it.get("gameRef") in varzia else bool(it.get("vaulted"))
            out[n[:-len(" relic")] if n.endswith(" relic") else n] = v
    return out


def relic_contents(relics):
    """{'Axi A1': {state: {item name: chance %}}} from the drop tables."""
    per_relic = {}
    for r in relics:
        tier, rname, state = r.get("tier"), r.get("relicName"), r.get("state")
        if not (tier and rname and state):
            continue  # upstream occasionally has broken records
        d = per_relic.setdefault(f"{tier} {rname}", {}).setdefault(state, {})
        for rw in r.get("rewards") or []:
            if rw.get("itemName"):
                d[rw["itemName"]] = rw.get("chance", 0)
    return per_relic


def build_relic_index(relics, catalogue):
    """
    Return {normalised part name: [ {relic, rarity, intact, radiant, vaulted}, ... ]}.
    """
    vmap = relic_vaulted_map(catalogue)
    vaulted_by_name = {f"{k} relic": v for k, v in vmap.items()}
    per_relic = relic_contents(relics)

    index = {}
    for relic, states in per_relic.items():
        intact = states.get("Intact") or next(iter(states.values()))
        radiant = states.get("Radiant", {})
        v = vaulted_by_name.get(f"{relic} relic".lower())
        for item_name, chance in intact.items():
            index.setdefault(norm(item_name), []).append({
                "relic": relic,
                "rarity": rarity_from_intact(chance),
                "intact": chance,
                "radiant": radiant.get(item_name),
                "vaulted": v,  # True / False / None (unknown)
            })
    tier_order = {"Lith": 0, "Meso": 1, "Neo": 2, "Axi": 3, "Requiem": 4}

    def sort_key(e):
        t, _, n = e["relic"].partition(" ")
        m = re.match(r"([A-Za-z]*)(\d*)", n)
        return (e["vaulted"] is True, tier_order.get(t, 9), m.group(1), int(m.group(2) or 0))

    for lst in index.values():
        lst.sort(key=sort_key)
    return index


def part_vaulted(relics, item=None):
    """
    Is a prime part vaulted? True when none of the relics containing it still drop, False when at least
    one does, None when no relic was found. warframe.market only reliably flags relics as vaulted (not
    parts), so this is worked out from the relics; its own flag is used only if no relic matched.
    """
    known = [r["vaulted"] for r in relics if r["vaulted"] is not None]
    if known:
        if False in known:
            return False
        return RESURGENCE if RESURGENCE in known else True
    flag = (item or {}).get("vaulted")
    return None if flag is None else bool(flag)


class _VaultedText(dict):
    """True -> 'Yes', False -> 'No', None -> '?', RESURGENCE -> 'Resurgence to Jan 7'."""
    def __missing__(self, key):
        if key == RESURGENCE:
            until = resurgence_until_text()
            return f"Resurgence to {until}" if until else "Resurgence"
        raise KeyError(key)


VAULTED_TEXT = _VaultedText({True: "Yes", False: "No", None: "?"})
VAULTED_CSV = {True: "yes", False: "no", None: "", RESURGENCE: "resurgence"}


# ---------- scanning ----------

# A price based on fewer online orders than this is "thin": one undercutter or lowball buy order can make
# it look far cheaper than it is, so it's never used to skip a part and is marked with * in the results.
MIN_SELLERS = 3
MIN_BUYERS = 2
MIN_SALES = 3        # steady price: fewer completed sales than this in the last week = treat with caution
STEADY_MAX_AGE = 30  # days: a steady price from older sales than this isn't used


SUMMARY_FORMAT = 2  # 2: 'avg' ignores sellers asking far more than the cheapest


def avg_ceiling(cheapest):
    """Sellers asking more than this aren't counted in 'avg': one seller at 80p next to one at 22p
    would otherwise make a 22p part look like a 51p one."""
    return max(cheapest * 1.5, cheapest + 5)


def summarize(top):
    sells = sorted(o["platinum"] for o in top["data"].get("sell", []))
    buys = sorted((o["platinum"] for o in top["data"].get("buy", [])), reverse=True)
    near = [p for p in sells[:3] if p <= avg_ceiling(sells[0])] if sells else []
    return {
        "fmt": SUMMARY_FORMAT,
        "sell": sells[0] if sells else None,
        "avg": round(sum(near) / len(near), 1) if near else None,
        "buy": buys[0] if buys else None,
        "n_sell": len(sells),  # the API returns at most 5 of each
        "n_buy": len(buys),
    }


THIN_NOTE = (f"* = price based on fewer than {MIN_SELLERS} online sellers (or {MIN_BUYERS} buyers) - "
             f"treat with caution.\n↓ = lowered to what the part is really worth: its set's price minus the "
             f"set's other parts (sellers asked more, but the whole set costs about that)")


def order_count(entry, metric):
    """How many orders (or, for the steady price, sales last week) the saved price was based on (None = unknown)."""
    return (entry or {}).get({"buy": "n_buy", "steady": "n_steady"}.get(metric, "n_sell"))


def is_thin(entry, metric):
    n = order_count(entry, metric)
    need = {"buy": MIN_BUYERS, "steady": MIN_SALES}.get(metric, MIN_SELLERS)
    return n is None or n < need


def entry_ts(entry, metric):
    """When the saved price for this metric was checked: the steady price has its own time."""
    return (entry or {}).get("ts_steady" if metric == "steady" else "ts")


TREND_DAYS = 14      # Trend: today's 7-day average vs the one two weeks earlier
STEADY_FORMAT = 4    # 2: + trend; 3: + price drops / jumps (shift) and the 30-day average (outlook);
                     # 4: + new primes (released).
                     # Older saved Steady prices are checked again (once) to get them

# A shift: the price moved to a new level in the last few days and stayed there (an update made a prime
# easier to get, an unvault...). The 7-day average still mixes in the old price for a week, so after a shift
# the steady price is the average of the days since it instead.
SHIFT_MIN = 0.25      # at least 25% away from the two weeks before
SHIFT_DAYS = 10       # looked for in the last 10 days of the history
SHIFT_KEEP = 0.15     # every day since must stay at least 15% away from the old price
SHIFT_CALM = 0.2      # and the two weeks before must have been calm (within 20%): a step, not a slow slide
OUTLOOK_DIP = 0.12    # 7-day average this far from the 30-day one (without a shift) = a dip / spike


# New primes: price vs the average of their first two days, by days since release (median part). Measured on
# Citrine, Steflos and Corufell Prime (released Sep 23 2026, 15 parts, 81 days of sales): they lost half by day 14
# and ~70% by day 81. Parts varied: a month after day 5 they were at 47-75% of their day-5 price.
NEW_PRIME_CURVE = [(1, 1.0), (3, 0.80), (5, 0.76), (7, 0.64), (10, 0.56), (14, 0.49), (21, 0.48), (30, 0.45),
                   (45, 0.40), (60, 0.32), (81, 0.28)]
NEW_PRIME_DAYS = 60       # 'new' while its sales history started this recently (and inside the 90-day window)
NEW_PRIME_FRESH = 30      # until then the price is the last 2 days, not a 7-day average that lags the fall


NEW_PRIME_VOLUME = 20     # sales a day, on average: a release sells hundreds; a rarely traded old part doesn't


def _release_day(days, latest, now):
    """When a new prime came out (its first day of sales), or None. New = the history starts well inside the
    90-day window, less than NEW_PRIME_DAYS ago, with sales every day since and plenty of them - an old part
    that just sells rarely has gaps and low volume instead."""
    if not days or not latest:
        return None
    first = _iso_ts(days[0].get("datetime"))
    span = round((latest - first) / DAY) + 1
    if not (latest - first < NEW_PRIME_DAYS * DAY and first > (latest or now) - 85 * DAY):
        return None
    if len(days) < min(span, 3) or len(days) < span - 1:          # gaps: a rarely traded part
        return None
    if statistics.mean(d.get("volume") or 0 for d in days) < NEW_PRIME_VOLUME:
        return None
    return first


def new_prime_curve(age):
    """NEW_PRIME_CURVE at `age` days since release, in between points by straight lines."""
    pts = NEW_PRIME_CURVE
    if age <= pts[0][0]:
        return pts[0][1]
    for (d0, r0), (d1, r1) in zip(pts, pts[1:]):
        if age <= d1:
            return r0 + (r1 - r0) * (age - d0) / (d1 - d0)
    return pts[-1][1]


def new_prime_estimate(price, age, ahead):
    """What a new prime part at `price`, `age` days after release, may be worth `ahead` days later."""
    return price * new_prime_curve(age + ahead) / new_prime_curve(age)


def _day_price(d):
    """One day's price for shift detection: the median sale (the moving average smooths a jump away)."""
    for k in ("median", "avg_price", "moving_avg"):
        if d.get(k) is not None:
            return d[k]
    return None


def find_shift(days):
    """
    The earliest of the last SHIFT_DAYS days from which every day's price stayed SHIFT_MIN+ away from the two
    calm weeks before, in the same direction: {"day": epoch, "pct": -45, "price": average since}, or None.
    Needs 2+ days after the jump, so one odd day isn't a shift.
    """
    pts = [(_iso_ts(d.get("datetime")), _day_price(d)) for d in days if _day_price(d) is not None]
    for k in range(min(SHIFT_DAYS, len(pts) - 7), 1, -1):      # longest run first: the earliest jump
        post, pre = [p for _, p in pts[-k:]], [p for _, p in pts[-k - 14:-k]]
        if len(pre) < 5:
            continue
        before = statistics.median(pre)
        if before <= 0 or (max(pre) - min(pre)) / before > SHIFT_CALM:
            continue
        drop = all(p <= before * (1 - SHIFT_KEEP) for p in post)
        rise = all(p >= before * (1 + SHIFT_KEEP) for p in post)
        now_level = statistics.mean(post[-3:])                   # where it's settled (it may still be sliding)
        pct = (now_level - before) / before
        if (drop or rise) and abs(pct) >= SHIFT_MIN:
            return {"day": pts[-k][0], "pct": round(pct * 100), "price": round(now_level, 1)}
    return None


def summarize_stats(payload, now=None):
    """
    Steady price from warframe.market's price history (/v1/items/{slug}/statistics): the 7-day moving average
    of completed sales on the latest day that has one (like AlecaFrame's prices, which lag fresh listings
    instead of jumping with them). n_steady = sales in the last 7 days.
    trend = % change from the same 7-day average TREND_DAYS earlier (None if there's no price then).
    """
    now = now or time.time()
    days = ((payload or {}).get("statistics_closed") or {}).get("90days") or []
    value = lambda d: d.get("moving_avg") if d.get("moving_avg") is not None else d.get("median")
    recent = [d for d in days if now - _iso_ts(d.get("datetime")) <= STEADY_MAX_AGE * DAY]
    steady = latest = None
    for d in reversed(recent):
        if value(d) is not None:
            steady, latest = round(value(d), 1), _iso_ts(d.get("datetime"))
            break
    week = sum(d.get("volume") or 0 for d in recent if now - _iso_ts(d.get("datetime")) <= 7 * DAY)
    # a brand-new prime (its history starts well inside the 90 days): falls fast, so no 'shift' - and its price
    # is the last couple of days, since a 7-day average lags the fall
    released = _release_day(days, latest, now)
    shift = None if released else find_shift(days)
    if shift and latest:             # a new price level: the 7-day average still remembers the old one
        steady = shift["price"]
    if released and latest and (latest - released) / DAY < NEW_PRIME_FRESH:
        last2 = [p for p in (_day_price(d) for d in days[-2:]) if p is not None]
        if last2:
            steady = round(statistics.mean(last2), 1)
    # the 30-day average before the last week, for the outlook (is the price now a dip or a spike?)
    month = [value(d) for d in days if value(d) is not None
             and 7 * DAY < (latest or now) - _iso_ts(d.get("datetime")) <= 37 * DAY]
    trend = None
    if steady:
        # the day closest to TREND_DAYS before the latest price (within 3 days of it)
        then = [(abs(latest - TREND_DAYS * DAY - _iso_ts(d.get("datetime"))), value(d)) for d in days
                if value(d) is not None]
        then = [v for gap, v in sorted(then, key=lambda x: x[0]) if gap <= 3 * DAY][:1]
        if then and then[0] > 0:
            trend = round((steady - then[0]) / then[0] * 100)
    return {"steady": int(steady) if steady is not None and steady == int(steady) else steady, "n_steady": week,
            "trend": trend, "fmt_steady": STEADY_FORMAT, "steady_day": latest, "shift": shift,
            "released": released,
            "month_avg": round(statistics.mean(month), 1) if len(month) >= 10 else None}


# Backtested on warframe.market's history (120 parts worth 8p+, Sep-Dec 2026), 2 weeks ahead:
#   7-day average 12%+ under the 30-day one -> higher 2 weeks later only 44% of the time (20%+ under: 28%),
#   so a dip is NOT a sign of a bounce; 12%+ over -> lower 2 weeks later 69% of the time;
#   a shift (new level) -> still at least halfway at the new level 2 weeks later 60% of the time.
# Day-to-day moves are mostly noise: no rule beat "it stays about where it is".
OUTLOOK_DIP_UP = 44
OUTLOOK_SPIKE_DOWN = 69


def outlook(entry, vaulted=None):
    """
    What a part's price is likely to do next, from its saved Steady price: (short text, explanation, kind).
    kind: 'resurgence', 'new', 'drop', 'jump', 'falling', 'high', 'steady' or '' (not known).
    Varzia (Prime Resurgence) first: that's the one big, dated thing ahead. Then a recent shift (a new
    level), then how far it is from its 30-day average - with how often that meant something (see above).
    """
    e = entry or {}
    if vaulted == RESURGENCE:
        until = resurgence_until_text()
        return (f"Resurgence → {until}" if until else "Resurgence",
                "In Prime Resurgence" + (f" until {until}" if until else "") +
                ". Price is usually low while Varzia has it and goes up after.", "resurgence")
    if e.get("released") and e.get("steady"):
        ago = max(0, round((time.time() - e["released"]) / DAY))
        # the price is from steady_day: its day number since release (release day = day 1)
        age = round(((e.get("steady_day") or time.time()) - e["released"]) / DAY) + 1
        if ago <= NEW_PRIME_DAYS:
            when = time.strftime("%b %d", time.gmtime(e["released"])).replace(" 0", " ")
            p = e["steady"]
            est = lambda ahead: round(new_prime_estimate(p, age, ahead))
            return (f"↓ new: ~{est(14)}p in 2 wk",
                    f"Released {when}. New primes drop fast. Last release (Citrine, Steflos, Corufell) lost "
                    f"about half in 2 weeks and ~70% by day 80. Going off that, from {p:g}p now: ~{est(14)}p in "
                    f"2 weeks, ~{est(30)}p in a month, ~{est(60)}p in 2 months. Only one release to go off, so "
                    f"it's a rough guess.",
                    "new")
    shift = e.get("shift")
    if shift:
        when = time.strftime("%b %d", time.gmtime(shift["day"])).replace(" 0", " ")
        pct = shift["pct"]
        word = "Dropped" if pct < 0 else "Went up"
        return (f"{'▼' if pct < 0 else '▲'}{abs(pct)}% {when}",
                f"{word} {abs(pct)}% around {when} and stayed there. Price shown is since then.",
                "drop" if pct < 0 else "jump")
    steady, month = e.get("steady"), e.get("month_avg")
    if steady is None or not month:
        return "", "", ""
    gap = (steady - month) / month
    if gap <= -OUTLOOK_DIP:
        return (f"↓ falling ({round(gap * 100)}%)",
                f"{abs(round(gap * 100))}% under its 30 day avg ({month:g}p). Dips like this were back up "
                f"2 weeks later only {OUTLOOK_DIP_UP}% of the time.", "falling")
    if gap >= OUTLOOK_DIP:
        return (f"↑ high (+{round(gap * 100)}%)",
                f"{round(gap * 100)}% over its 30 day avg ({month:g}p). Spikes like this came back down "
                f"within 2 weeks {OUTLOOK_SPIKE_DOWN}% of the time.", "high")
    return "Steady", f"Within {round(OUTLOOK_DIP * 100)}% of its 30 day avg ({month:g}p).", "steady"


def _iso_ts(text):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def skewed_avg(entry):
    """A price saved before 'avg' ignored far-off sellers, whose avg is far above its cheapest seller."""
    return (entry.get("fmt", 1) < SUMMARY_FORMAT and entry.get("avg") is not None
            and entry.get("sell") is not None and entry["avg"] > avg_ceiling(entry["sell"]))


# Steady is a 7-day average of completed sales from a daily history: it only changes when the history gains a
# day, so a saved one is reused until then (steady_fresh). An explicit 0 (↻ Refresh) still re-checks.
STEADY_ROLLOVER_UTC = 2   # hour (UTC) by which warframe.market has added yesterday to its daily history


def steady_rollover(now=None):
    """When the daily price history last gained a day: today at STEADY_ROLLOVER_UTC (or yesterday's, if earlier)."""
    now = now or time.time()
    t = now - now % DAY + STEADY_ROLLOVER_UTC * 3600
    return t if now >= t else t - DAY


def steady_fresh(entry, now=None):
    """A saved Steady price is current until the history gains a day: fetched since the last rollover, or it
    already has yesterday's point. (It's a daily figure - checking more often gets the same number back.)"""
    now = now or time.time()
    fetched = entry_ts(entry, "steady") or 0
    return fetched >= steady_rollover(now) or (entry.get("steady_day") or 0) >= now - now % DAY - DAY


def decide(entry, metric, threshold, week_margin, month_margin, reuse_secs, now):
    """Return 'reuse', 'skip' or 'fetch' for one cached entry."""
    steady = metric == "steady"
    if not entry or entry_ts(entry, metric) is None or (not steady and skewed_avg(entry)):
        return "fetch"  # (skewed: check it again so 'avg' is worked out the new way)
    age = now - entry_ts(entry, metric)
    old_format = steady and entry.get("fmt_steady", 1) < STEADY_FORMAT   # saved before Trend: get it once
    if reuse_secs > 0 and not old_format and (steady_fresh(entry, now) if steady else age < reuse_secs):
        return "reuse"                       # (reuse_secs 0 = ↻ Refresh: always get it live)
    price = entry.get(metric)
    if steady:
        price = price or 0  # no sales lately: as good as worthless - and the history only changes daily,
    elif price is None:     # so few sales isn't a reason to check again on every search
        return "fetch"      # (live: nobody selling/buying last time; check again)
    elif is_thin(entry, metric):  # too few orders to trust a low price - check again
        return "fetch"
    # "Well below your minimum" scales with the minimum: a fixed 10 plat gap alone means nothing is ever
    # skipped at a 10p minimum (below 0p), so the cutoff is also at least half / a third of the minimum.
    if age < 7 * DAY and price < max(threshold - week_margin, threshold / 2):
        return "skip"
    if age < 30 * DAY and price < max(threshold - month_margin, threshold / 3):
        return "skip"
    return "fetch"


_LIMITER = RateLimiter()   # one for the whole app: a search and Trade watch pricing at once share the limit


def _fetch_many(items, request, handle, save, progress=None, stop=None):
    """
    request(item) for every item, a few in flight at once but never more than one starting every DELAY
    seconds (warframe.market's limit, shared by every fetch running). handle(item, reply) runs on this thread
    for each reply; save() runs every 50 replies and at the end - also when stopped, so nothing already fetched
    is lost. An item whose request fails is skipped (its saved price stays), not the whole batch.
    """
    progress = progress or (lambda d, t: None)
    limiter = _LIMITER
    stopped = lambda: stop is not None and stop.is_set()

    def one(item):
        if stopped():
            return item, None
        limiter.wait()
        if stopped():
            return item, None
        try:
            return item, request(item)
        except Exception as e:  # noqa: BLE001 - a 403 / junk reply for one item mustn't stop the rest
            logger.warning("request for %s failed: %s", item.get("slug", item) if isinstance(item, dict) else item, e)
            return item, None

    done = 0
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        pending = {pool.submit(one, it) for it in items}
        while pending:
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for f in finished:
                item, reply = f.result()
                if reply:
                    try:
                        handle(item, reply)
                    except Exception as e:  # noqa: BLE001 - a reply in a shape we don't know: skip that item
                        logger.warning("odd reply for %s: %s", item.get("slug", item) if isinstance(item, dict)
                                       else item, e)
                done += 1
                progress(done, len(items))
                if done % 50 == 0:
                    save()  # checkpoint
            if stopped():
                for f in pending:
                    f.cancel()
                raise Stopped
        if stopped():  # every request finished in the same instant the user pressed Stop
            raise Stopped
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        save()


def fetch_prices(items, platform, cache, progress=None, stop=None, by="avg"):
    """
    Fetch prices for `items` into `cache` (dict slug -> entry) and save it: the steady price from the price
    history when by == 'steady', otherwise live orders. Each kind keeps its own time, and fetching one never
    removes the other.
    """
    if by == "steady":
        def handle(item, reply):
            payload = reply.get("payload")
            if payload is not None:
                cache[item["slug"]] = {**cache.get(item["slug"], {}), "ts_steady": time.time(),
                                       **summarize_stats(payload)}
        request = lambda it: get_v1(f"/items/{it['slug']}/statistics", platform)
    else:
        def handle(item, top):
            if top.get("data"):
                cache[item["slug"]] = {**cache.get(item["slug"], {}), "ts": time.time(), **summarize(top)}
        request = lambda it: get(f"/orders/item/{it['slug']}/top", platform)
    _fetch_many(items, request, handle, lambda: save_cache(platform, cache), progress, stop)


def get_v1(path, platform):
    """warframe.market's older API (price history, riven auctions) - the newer one doesn't have them yet."""
    return http_json(f"https://api.warframe.market/v1{path}", {"Platform": platform, "Language": "en"})


# ---------- popularity: how many people sell an item ----------
# Used to put common relics first in trade chat lists (more sellers = more likely to get replies).

POPULARITY_FILE = os.path.join(HERE, "reliquary_popularity.json")
POPULARITY_MAX_AGE = DAY  # seller counts change slowly; re-check once a day


def load_popularity(platform):
    return _read_json(POPULARITY_FILE, {}).get(platform, {})


def count_sellers(reply):
    """{'sellers': visible sell orders, 'online': of those, sellers online or in game} from /orders/item/{slug}."""
    data = (reply or {}).get("data") or []
    if isinstance(data, dict):  # {"sell": [...], "buy": [...]} shape
        data = [{**o, "type": "sell"} for o in data.get("sell") or []]
    sells = [o for o in data if o.get("type", "sell") == "sell" and o.get("visible", True)]
    online = sum((o.get("user") or {}).get("status") in ("ingame", "online") for o in sells)
    return {"sellers": len(sells), "online": online}


def popularity_stale(entry, now=None):
    return not entry or (now or time.time()) - entry.get("ts", 0) > POPULARITY_MAX_AGE


def fetch_popularity(slugs, platform, progress=None, stop=None):
    """Count sellers for each slug (one request each, rate limited) and save them. Returns the saved dict."""
    pop = load_popularity(platform)

    def handle(slug, reply):
        pop[slug] = {"ts": time.time(), **count_sellers(reply)}

    def save():
        _update_json(POPULARITY_FILE, lambda d: d.__setitem__(platform, dict(pop)))
    _fetch_many(list(slugs), lambda slug: get(f"/orders/item/{slug}", platform), handle, save, progress, stop)
    return pop


# ---------- set caps ----------
PRICE_KEYS = ("sell", "avg", "buy", "steady")
def scan(threshold, by="sell", platform="pc", include_sets=False, full=False,
         week_margin=10, month_margin=20, reuse_min=30,
         catalogue=None, relic_index=None, progress=None, log=print, stop=None, only_names=None, below=None,
         preview=None):
    """
    Run a search. Returns a list of row dicts sorted by the chosen price, highest first.
    progress(done, total) is called during live checks; stop is a threading.Event (or None).
    only_names: optional set of norm() part names - check only those (used for owned relics).
    below: optional list - gets the parts under the threshold, at their last known price (for search boxes).
    preview(rows, below): called with saved prices before live checks start, and now and then during them.
    """
    progress = progress or (lambda d, t: None)
    if catalogue is None:
        catalogue = fetch_catalogue(platform)
    parts = [i for i in catalogue if is_prime_part(i, include_sets)]
    if only_names is not None:
        parts = [i for i in parts if norm(name_of(i)) in only_names]
    if relic_index:
        missing = unmatched_parts(catalogue, relic_index)
        if missing:
            logger.info("%d prime parts matched no relic (name mismatch or not from relics): %s",
                        len(missing), ", ".join(missing))

    cache = load_cache(platform)
    now = time.time()
    reuse_secs = 0 if full else reuse_min * 60
    plan = {i["slug"]: ("fetch" if full else decide(cache.get(i["slug"]), by, threshold,
                                                    week_margin, month_margin, reuse_secs, now))
            for i in parts}
    to_fetch = [i for i in parts if plan[i["slug"]] == "fetch"]
    msg = (f"{len(parts)} prime items: {len(to_fetch)} to check live, "
           f"{sum(v == 'skip' for v in plan.values())} skipped (cheap last time), "
           f"{sum(v == 'reuse' for v in plan.values())} reused  (~{len(to_fetch) * DELAY / 60:.1f} min)")
    logger.info("scan threshold=%s by=%s platform=%s: %s", threshold, by, platform, msg)
    log(msg)
    key = {"sell": "sell", "buy": "buy", "avg": "avg3_sell", "steady": "steady"}[by]

    def collect():
        """Rows from the prices known now: (worth >= threshold, under it). Parts still waiting for a live
        check use their saved price, so this also gives the instant 'saved prices' preview."""
        rows, low = [], []
        for item in parts:
            s = item["slug"]
            e = cache.get(s)
            price = (e or {}).get(by)
            if price is None:
                continue
            shown = plan[s] != "skip" and price >= threshold
            if not shown and below is None:
                continue
            relics = (relic_index or {}).get(norm(name_of(item)), [])
            vaulted = part_vaulted(relics, item)
            (rows if shown else low).append({
                "name": name_of(item),
                "slug": s,
                "sell": e.get("sell"),
                "avg3_sell": e.get("avg"),
                "steady": e.get("steady"),
                "thin_steady": is_thin(e, "steady"),
                "n_steady": e.get("n_steady"),
                "trend": e.get("trend"),
                "buy": e.get("buy"),
                "n_sell": e.get("n_sell"),
                "n_buy": e.get("n_buy"),
                "thin_sell": is_thin(e, "sell"),
                "thin_buy": is_thin(e, "buy"),
                "ducats": item.get("ducats"),
                "vaulted": vaulted,
                "outlook": outlook(e, vaulted),
                "age_min": round((time.time() - entry_ts(e, by)) / 60) if entry_ts(e, by) else None,
                "relics": relics,
                "farmable": sum(1 for r in relics if r["vaulted"] is False),
                "url": f"https://warframe.market/items/{s}",
            })
        rows.sort(key=lambda r: r[key] or 0, reverse=True)
        return rows, low

    if preview and to_fetch:                     # show saved prices now; the live ones replace them
        preview(*collect())
        tick = progress

        def progress(done, total):
            tick(done, total)
            if done % 40 == 0 and done < total:
                preview(*collect())
    t0 = time.monotonic()
    fetch_prices(to_fetch, platform, cache, progress, stop, by=by)
    if to_fetch:
        logger.info("checked %d prices in %.1fs", len(to_fetch), time.monotonic() - t0)
    rows, low = collect()
    if below is not None:
        below.extend(low)
    return rows


# ---------- owned relics ----------

INVENTORY_FILE = os.path.join(HERE, "reliquary_my_relics.txt")
RELIC_RE = re.compile(r"\b(lith|meso|neo|axi|requiem)[\s_-]*([a-z]{1,2}\d{1,2})(?![a-z0-9])", re.I)
QTY_RE = re.compile(r"(?<![a-z0-9])x?\s*(\d{1,5})\s*x?(?![a-z0-9])", re.I)


def parse_relic_list(text):
    """
    Pull relics + quantities out of pretty much any pasted text, e.g.
        Axi A1 x3          3x Lith G1        Meso B3 Radiant, 2
        neo_n5_relic 4     Axi A1 Relic (Intact) 10
    Several relics on one line are fine. No number = 1. Duplicates are added up.
    Returns {'Axi A1': qty, ...}.
    """
    owned = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0]  # '#' starts a comment
        ms = list(RELIC_RE.finditer(line))
        for k, m in enumerate(ms):
            name = f"{m.group(1).capitalize()} {m.group(2).upper()}"
            seg_end = ms[k + 1].start() if k + 1 < len(ms) else len(line)
            after = line[m.end():seg_end]
            before = line[(ms[k - 1].end() if k else 0):m.start()] if len(ms) == 1 else ""
            q = QTY_RE.search(after) or QTY_RE.search(before)
            owned[name] = owned.get(name, 0) + (int(q.group(1)) if q else 1)
    return owned


def load_inventory_text():
    try:
        with open(INVENTORY_FILE, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def save_inventory_text(text):
    with open(INVENTORY_FILE, "w", encoding="utf-8") as f:
        f.write(text)


# ---------- relic history ----------
# Every time the relic list is updated, it's compared with the previous one and the differences are
# saved as one entry: bought 30 Axi A1 -> +30, cracked one in a run -> -1, refined one -> Intact -1,
# Radiant +1 (refinements are only known for AlecaFrame imports; typed lists only have totals).

HISTORY_FILE = os.path.join(HERE, "reliquary_relic_history.json")
HISTORY_MAX = 1000  # entries kept; oldest dropped first


def load_history():
    return _read_json(HISTORY_FILE, {"snapshot": None, "entries": []})


def clear_history():
    """Forget all entries but keep the current list as the starting point for the next change."""
    with _file_lock:
        h = load_history()
        h["entries"] = []
        _write_json(HISTORY_FILE, h)


def _detail_map(detail):
    """[(relic, refinement, qty), ...] -> {relic: {refinement: qty}} without zero counts."""
    out = {}
    for relic, ref, qty in detail or []:
        if qty and not relic.startswith("Requiem"):
            out.setdefault(relic, {})
            out[relic][ref] = out[relic].get(ref, 0) + qty
    return out


def diff_relics(old_totals, new_totals, old_detail=None, new_detail=None):
    """
    {relic: {"net": +/-n, "refs": {refinement: +/-n}}} for every relic that changed.
    Refinement changes are included only when both lists came with refinements (AlecaFrame);
    a refined relic then shows net 0 with e.g. {"Intact": -1, "Radiant": +1}.
    """
    changes = {}
    with_refs = old_detail is not None and new_detail is not None
    for relic in set(old_totals) | set(new_totals):
        net = new_totals.get(relic, 0) - old_totals.get(relic, 0)
        refs = {}
        if with_refs:
            o, n = old_detail.get(relic, {}), new_detail.get(relic, {})
            refs = {r: n.get(r, 0) - o.get(r, 0) for r in set(o) | set(n) if n.get(r, 0) != o.get(r, 0)}
        if net or refs:
            changes[relic] = {"net": net, "refs": refs}
    return changes


def record_relic_update(totals, detail=None, source="Edited list", now=None):
    """
    Compare the new relic list with the last one seen and save the differences as a history entry.
    totals: {relic: qty}. detail: AlecaFrame's [(relic, refinement, qty)] if available.
    Returns the new entry, or None if nothing changed. The very first call records a
    'Started tracking' entry so the history has a starting point.
    """
    totals = {r: q for r, q in totals.items() if q and not r.startswith("Requiem")}
    dmap = _detail_map(detail) if detail is not None else None
    now = time.time() if now is None else now
    with _file_lock:
        h = load_history()
        snap = h.get("snapshot")
        if snap is not None and h.get("trade_pending"):
            _settle_trades(h, diff_relics(snap["totals"], totals, snap.get("detail"), dmap), snap["ts"], now)
        if snap is None:
            entry = {"ts": now, "source": source, "start": True, "changes": {},
                     "total_after": sum(totals.values())}
        else:
            changes = diff_relics(snap["totals"], totals, snap.get("detail"), dmap)
            if not changes:
                # Nothing to add to History, but still save this list: it may carry refinements the saved one
                # lacked (e.g. first AlecaFrame import after a typed list), and "updated ... ago" should move.
                # A list without refinements keeps the saved ones, since the totals match.
                h["snapshot"] = {"ts": now, "totals": totals, "source": source,
                                 "detail": dmap if dmap is not None else snap.get("detail")}
                _write_json(HISTORY_FILE, h)
                return None
            entry = {"ts": now, "source": source, "changes": changes, "total_after": sum(totals.values())}
        h["snapshot"] = {"ts": now, "totals": totals, "detail": dmap, "source": source}
        h["entries"] = (h.get("entries", []) + [entry])[-HISTORY_MAX:]
        _write_json(HISTORY_FILE, h)
    logger.info("relic history: %s, %d relics changed", source, len(entry["changes"]))
    return entry


def _settle_trades(h, changes, prev_ts, now):
    """
    A new relic list arrived: drop the pending trades it now includes. AlecaFrame updates the list at loading
    screens, so once the list changes, every trade from before the previous list is in it; a trade since then
    is in it if its relic changed that way.
    """
    keep = []
    for p in h.get("trade_pending") or []:
        ts, relic, _ref, n = p
        if now - ts > TRADE_CARRY_SECONDS or (changes and ts <= prev_ts):
            continue
        net = (changes.get(relic) or {}).get("net", 0)
        if net and (net > 0) == (n > 0):
            take = min(abs(n), abs(net)) * (1 if n > 0 else -1)
            changes[relic] = {**changes[relic], "net": net - take}
            n -= take
        if n:
            keep.append([ts, relic, _ref, n])
    h["trade_pending"] = keep


def add_trades_to_inventory(trades, relic_of, now=None):
    """
    Relic trades AlecaFrame's relic list hasn't caught up with yet (it updates at loading screens; trades come
    in right away): counted in current_inventory() until a relic list shows them.
    trades: parse_trades() output. relic_of(game path) -> (relic, refinement) or None.
    Only trades after the last relic list count. Returns True if anything new was added.
    """
    now = time.time() if now is None else now
    with _file_lock:
        h = load_history()
        snap = h.get("snapshot")
        if not snap:
            return False
        seen = h.get("trades_seen") or snap["ts"]
        pending = h.get("trade_pending") or []
        added = False
        for t in trades or []:
            if t["ts"] <= seen or now - t["ts"] > TRADE_CARRY_SECONDS:
                continue
            for side, sign in (("got", 1), ("gave", -1)):
                for path, cnt in t[side]:
                    r = relic_of(path)
                    if r and not r[0].startswith("Requiem"):
                        pending.append([t["ts"], r[0], r[1], sign * cnt])
                        added = True
        newest = max([t["ts"] for t in trades or []] + [seen])
        if added or newest != h.get("trades_seen"):
            h["trade_pending"], h["trades_seen"] = pending, newest
            _write_json(HISTORY_FILE, h)
    return added


def web_address(text):
    """'warframe.market/profile/x' -> 'https://warframe.market/profile/x'; None if it isn't a web address."""
    text = (text or "").strip()
    if not text or " " in text:
        return None
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    host = urllib.parse.urlsplit(text).hostname or ""
    return text if "." in host or host == "localhost" else None


def is_web_address(path):
    """A My tools entry that's a website rather than a program."""
    return bool(re.match(r"^https?://", path or "", re.I))


def site_name(url):
    """'https://www.warframe.market/x' -> 'warframe.market' (a default name for My tools)."""
    host = urllib.parse.urlsplit(url).hostname or url
    return host[4:] if host.startswith("www.") else host


def current_inventory():
    """
    The relics you own right now: (totals {relic: qty}, refinements {relic: {refinement: qty}},
    when it was last updated (epoch) or None, where it came from). Taken from the last list History saw.
    A relic list typed in an older version (before the inventory panel) is picked up once, on first use.
    """
    snap = load_history().get("snapshot")
    if snap is None:
        owned = parse_relic_list(load_inventory_text())
        if owned:
            record_relic_update(owned, None, "Relic list")
            snap = load_history().get("snapshot")
    if not snap:
        return {}, {}, None, None
    pending = load_history().get("trade_pending") or []
    if not pending:
        return snap["totals"], snap.get("detail") or {}, snap["ts"], snap.get("source")
    totals = dict(snap["totals"])
    detail = {r: dict(refs) for r, refs in (snap.get("detail") or {}).items()}
    for _ts, relic, ref, n in pending:                 # trades AlecaFrame's list doesn't show yet
        totals[relic] = max(0, totals.get(relic, 0) + n)
        if snap.get("detail") is not None:
            refs = detail.setdefault(relic, {})
            refs[ref] = max(0, refs.get(ref, 0) + n)
            detail[relic] = {k: v for k, v in refs.items() if v}
    totals = {r: q for r, q in totals.items() if q}
    detail = {r: refs for r, refs in detail.items() if refs}
    trades = len({p[0] for p in pending})
    return totals, detail, snap["ts"], f"{snap.get('source') or 'your list'} + {trades} trade{'s' * (trades > 1)}"


def refinement_text(refs):
    """{'Intact': 35, 'Radiant': 1} -> '35 Intact, 1 Radiant' (most common first)."""
    order = {r: i for i, r in enumerate(["Intact", "Exceptional", "Flawless", "Radiant"])}
    return ", ".join(f"{q} {r}" for r, q in sorted(refs.items(), key=lambda kv: order.get(kv[0], 9)) if q)


TRADE_CARRY_SECONDS = 86400  # a trade can show up in a later relic update (AlecaFrame updates at loading screens)


def explain_history(entries, trades, relic_of):
    """
    Why each relic changed: {(entry index, relic): "Traded +6, Reward +6"} for History.
    Changes matching AlecaFrame trades are 'Traded'; other gains are 'Reward' (mission rewards, relic packs...),
    other losses 'Cracked'; a swap between refinements adds 'Refined'.
    entries: history entries, oldest first. trades: parse_trades() output.
    relic_of(game path) -> relic name ('Neo Z3') or None for anything that isn't a relic.
    A trade that the relic list hasn't caught up with yet is carried to the next update (up to a day).
    """
    traded = []  # (ts, relic, count): + received, - given
    for t in trades or []:
        for side, sign in (("got", 1), ("gave", -1)):
            for path, cnt in t[side]:
                name = relic_of(path)
                if name:
                    traded.append((t["ts"], name, sign * cnt))
    traded.sort()
    notes, pending, k, prev = {}, [], 0, None
    for i, e in enumerate(entries):
        while k < len(traded) and traded[k][0] <= e["ts"]:
            if prev is not None and traded[k][0] > prev - TRADE_CARRY_SECONDS:
                pending.append(list(traded[k]))
            k += 1
        prev = e["ts"]
        if e.get("start"):
            pending = []  # nothing before tracking started can be matched
            continue
        pending = [p for p in pending if p[0] > e["ts"] - TRADE_CARRY_SECONDS]
        for relic, c in e["changes"].items():
            net, matched = c["net"], 0
            for p in pending:
                left = net - matched
                if p[1] == relic and p[2] and left and (p[2] > 0) == (left > 0):
                    take = min(abs(p[2]), abs(left)) * (1 if left > 0 else -1)
                    matched += take
                    p[2] -= take
            rest = net - matched
            parts = []
            if matched:
                parts.append(f"Traded {matched:+d}")
            if rest > 0:
                parts.append(f"Reward {rest:+d}")
            elif rest < 0:
                parts.append(f"Cracked {rest:+d}")
            refs = c.get("refs") or {}
            if any(d > 0 for d in refs.values()) and any(d < 0 for d in refs.values()):
                parts.append("Refined")
            notes[(i, relic)] = ", ".join(parts)
        pending = [p for p in pending if p[2]]
    return notes


def entry_summary(entry):
    """(gained, lost) relic counts in one history entry."""
    nets = [c["net"] for c in entry["changes"].values()]
    return sum(n for n in nets if n > 0), -sum(n for n in nets if n < 0)


# ---------- AlecaFrame relic inventory API ----------
# Docs: https://docs.alecaframe.com/api  - needs a *public token* with 'relic' access
# (AlecaFrame > Stats > Create Public Link > tick "relics" > Generate token).
# The docs give the binary format but not the URL, so we find the endpoint in their
# Swagger spec once and remember it in reliquary_settings.json (or set it by hand).

SETTINGS_FILE = os.path.join(HERE, "reliquary_settings.json")
ALECA_SWAGGER_URLS = [
    "https://stats.alecaframe.com/api/swagger/v1/swagger.json",
    "https://stats.alecaframe.com/swagger/v1/swagger.json",
    "https://stats.alecaframe.com/api/swagger/swagger.json",
]
ALECA_BASE = "https://stats.alecaframe.com/api"
# confirmed working Dec 2026 - returns a JSON string holding base64 of the binary format below
ALECA_DEFAULT_ENDPOINT = "https://stats.alecaframe.com/api/stats/public/getRelicInventory?publicToken={token}"
TIERS = ["Lith", "Meso", "Neo", "Axi", "Requiem"]
REFINEMENTS = ["Intact", "Exceptional", "Flawless", "Radiant", "Exceptional", "Flawless", "Radiant"]


def load_settings():
    return _read_json(SETTINGS_FILE, {})


def save_settings(**kw):
    _update_json(SETTINGS_FILE, lambda s: s.update(kw))


def http_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def discover_aleca_endpoints(log=print):
    """
    Find the relic-inventory path in AlecaFrame's Swagger spec.
    Returns candidate URL templates (with {token}); the caller keeps the first one that works.
    """
    host = "https://stats.alecaframe.com"
    for url in ALECA_SWAGGER_URLS:
        try:
            spec = json.loads(http_bytes(url))
        except Exception:  # noqa: BLE001
            continue
        servers = [s.get("url", "") for s in (spec.get("servers") or [])]
        bases = []
        for s in servers:
            bases.append(s.rstrip("/") if s.startswith("http") else host + s.rstrip("/"))
        bases += [host, ALECA_BASE]  # paths may or may not already include /api
        candidates = []
        for path, ops in (spec.get("paths") or {}).items():
            if "relic" not in path.lower() or "get" not in ops:
                continue
            params = ops["get"].get("parameters") or []
            tok = next((p["name"] for p in params if "token" in p.get("name", "").lower()), None)
            if tok:
                candidates.append((path, tok, params))
        if not candidates:
            continue
        out = []
        for path, tok, params in sorted(candidates, key=lambda c: ("public" not in c[0].lower(), len(c[0]))):
            where = next((p.get("in") for p in params if p["name"] == tok), "query")
            p = path.replace("{" + tok + "}", "{token}") if where == "path" else \
                path + ("&" if "?" in path else "?") + f"{tok}={{token}}"
            for b in bases:
                t = b + p
                if t not in out:
                    out.append(t)
        log(f"AlecaFrame spec: {len(candidates)} relic endpoint(s) found")
        return out
    return []


def _parse_aleca_binary(b):
    """Parse the raw binary layout. Returns (records, note) or None if it doesn't look like relic data."""
    import struct
    if len(b) < 13:
        return None
    n = struct.unpack_from("<I", b, 0)[0]
    avail = (len(b) - 4) // 9
    # AlecaFrame's count can be slightly larger than the data actually sent,
    # so read every complete record and sanity-check each one.
    out, bad = [], 0
    for i in range(min(n, avail)):
        tier, ref, name, qty = struct.unpack_from("<BB3sI", b, 4 + 9 * i)
        name = name.strip(b"\x00 ").decode("ascii", "replace").upper()  # names are space-padded: " A5"
        if tier >= len(TIERS) or ref >= len(REFINEMENTS) or not re.fullmatch(r"[A-Z0-9]{1,3}", name):
            bad += 1
            continue
        out.append((f"{TIERS[tier]} {name}", REFINEMENTS[ref], qty))
    if not out or bad > max(2, len(out) // 20):  # mostly garbage -> wrong format
        return None
    note = (f"{len(out)} relic entries read" + (f" (header said {n})" if n != len(out) else "") +
            (f", {bad} unreadable skipped" if bad else ""))
    return out, note


def decode_aleca_relics(raw):
    """
    Binary format (little endian):  uint32 count, then per relic 9 bytes:
      uint8 tier (0 Lith,1 Meso,2 Neo,3 Axi,4 Requiem), uint8 refinement,
      char[3] name (" A5", "B21" - space padded), uint32 quantity
    AlecaFrame actually sends it as a JSON string of base64; raw bytes and bare base64 work too.
    Returns (list of (relic name, refinement, qty), note about what was read).
    """
    import base64
    got = _parse_aleca_binary(raw)
    if got is not None:
        return got
    text = raw.strip()
    if text[:1] in (b'"', b"{"):  # JSON-wrapped
        try:
            j = json.loads(text)
            text = (j if isinstance(j, str) else next(v for v in j.values() if isinstance(v, str))).encode()
        except (ValueError, StopIteration, AttributeError):
            pass
    try:
        text = text.strip()
        got = _parse_aleca_binary(base64.b64decode(text + b"=" * (-len(text) % 4), validate=False))
    except ValueError:  # binascii.Error is a ValueError
        got = None
    if got is None:
        raise ValueError(f"Unrecognised response from AlecaFrame ({len(raw)} bytes): {raw[:80]!r}")
    return got


def fetch_aleca_relics(token, log=print):
    """Returns ({'Axi A1': total qty}, [(relic, refinement, qty), ...]) for prime relics (no Requiem)."""
    help_msg = ("Open https://stats.alecaframe.com/api/swagger/index.html, find the relic inventory GET, "
                "and put its full URL in reliquary_settings.json as \"aleca_endpoint\", "
                "with {token} where the token goes.")
    saved = load_settings().get("aleca_endpoint") or ALECA_DEFAULT_ENDPOINT
    tok = urllib.parse.quote(token.strip(), safe="")
    errors = []

    def attempt(tmpl):
        where = tmpl.split("?")[0]
        try:
            return decode_aleca_relics(http_bytes(tmpl.replace("{token}", tok)))
        except urllib.error.HTTPError as e:
            logger.warning("AlecaFrame HTTP %s from %s", e.code, where)
            if e.code in (401, 403):
                raise RuntimeError("AlecaFrame rejected the token - make sure it's a PUBLIC token "
                                   "with 'relics' ticked (not your userHash).")
            errors.append(f"HTTP {e.code} from {where}")
        except (ValueError, urllib.error.URLError, TimeoutError, ConnectionError) as e:
            logger.warning("AlecaFrame request to %s failed: %s", where, e)
            errors.append(f"{e} from {where}")
        return None

    got = attempt(saved)
    if got is None:  # endpoint moved? look it up in their API spec
        for tmpl in discover_aleca_endpoints(log):
            if tmpl == saved:
                continue
            time.sleep(1.1)  # AlecaFrame allows ~1 request/second
            got = attempt(tmpl)
            if got is not None:
                save_settings(aleca_endpoint=tmpl)
                break
    if got is None:
        raise RuntimeError("AlecaFrame relic request failed:\n  " + "\n  ".join(errors) + "\n" + help_msg)
    detail, note = got
    logger.info("AlecaFrame: %s", note)
    log(f"AlecaFrame: {note}")
    detail = [d for d in detail if not d[0].startswith("Requiem")]
    totals = {}
    for relic, _ref, qty in detail:
        totals[relic] = totals.get(relic, 0) + qty
    log(f"AlecaFrame: {len(totals)} different relics, {sum(totals.values())} total")
    return totals, detail


def owned_to_text(totals, detail=None):
    """Turn owned relics into the editable list format (with refinement breakdown as a comment)."""
    by_ref = {}
    for relic, ref, qty in detail or []:
        if qty:
            by_ref.setdefault(relic, {}).setdefault(ref, 0)
            by_ref[relic][ref] += qty
    lines = [f"# Imported from AlecaFrame {time.strftime('%Y-%m-%d %H:%M')}"]
    tier_order = {t: i for i, t in enumerate(TIERS)}

    def key(r):
        t, _, n = r.partition(" ")
        m = re.match(r"([A-Z]*)(\d*)", n)
        return tier_order.get(t, 9), m.group(1), int(m.group(2) or 0)

    for relic in sorted(totals, key=key):
        if not totals[relic]:
            continue
        refs = by_ref.get(relic, {})
        note = "" if set(refs) <= {"Intact"} else "   # " + ", ".join(f"{q} {r}" for r, q in refs.items())
        lines.append(f"{relic} x{totals[relic]}{note}")
    return "\n".join(lines) + "\n"


# ---------- sharing relic lists with friends (My Relics > Share / Compare) ----------

SHARE_HEADER = "# Reliquary relics"
_SHARE_REF = re.compile(r"(\d+)\s+(Intact|Exceptional|Flawless|Radiant)", re.I)


def _relic_sort_key(r):
    t, _, n = r.partition(" ")
    m = re.match(r"([A-Z]*)(\d*)", n)
    return {t: i for i, t in enumerate(TIERS)}.get(t, 9), m.group(1), int(m.group(2) or 0)


def share_relics_text(totals, detail=None, who=""):
    """The relic list to send a friend: 'Axi A1 x5   # 3 Intact, 2 Radiant' per relic (any relic list
    reader can open it; Reliquary's Compare also reads the refinements)."""
    lines = [f"{SHARE_HEADER}{' - ' + who if who else ''} {time.strftime('%Y-%m-%d %H:%M')}",
             "# Open it in Reliquary: My Relics > Compare with a friend..."]
    for relic in sorted((r for r, q in totals.items() if q), key=_relic_sort_key):
        refs = (detail or {}).get(relic) or {}
        note = ", ".join(f"{refs[r]} {r}" for r in RUN_REFINEMENTS if refs.get(r))
        lines.append(f"{relic} x{totals[relic]}" + (f"   # {note}" if note else ""))
    return "\n".join(lines) + "\n"


def parse_shared_relics(text):
    """A friend's relic list (share_relics_text, or any list of relics) -> (who, totals, refinements)."""
    who = ""
    m = re.match(re.escape(SHARE_HEADER) + r"\s*-\s*(.+?)\s+\d{4}-\d\d-\d\d", text.lstrip("\ufeff"))
    if m:
        who = m.group(1).strip()
    totals, detail = parse_relic_list(text), {}
    for line in text.splitlines():
        body, _, note = line.partition("#")
        relics = [f"{a.capitalize()} {b.upper()}" for a, b in RELIC_RE.findall(body)]
        refs = {r.capitalize(): int(q) for q, r in _SHARE_REF.findall(note)}
        if len(relics) == 1 and refs:
            detail[relics[0]] = refs
    return who, totals, detail


def compare_relics(mine, mine_refs, theirs, their_refs, report):
    """One row per relic either of you has: what each of you owns (by refinement) plus the relic's value
    (rows from relic_report). Relics you both have first, then by average per crack."""
    info = {r["relic"]: r for r in report}
    rows = []
    for relic in set(mine) | set(theirs):
        me, them, r = mine.get(relic, 0), theirs.get(relic, 0), info.get(relic, {})
        if not me and not them:
            continue
        rows.append({"relic": relic, "me": me, "them": them, "both": bool(me and them),
                     "me_refs": (mine_refs or {}).get(relic) or {}, "them_refs": (their_refs or {}).get(relic) or {},
                     "best": r.get("best"), "price": r.get("price"), "rarity": r.get("rarity", ""),
                     "ev": r.get("ev_intact"), "ev_rad": r.get("ev_radiant"), "vaulted": r.get("vaulted")})
    rows.sort(key=lambda x: (x["both"], x["ev"] or 0), reverse=True)
    return rows


# ---------- hosting in Vaulted Relic Community (VRC) - its RelicBot reads hosts typed in #recruitment ----------

VRC_METHODS = ["Bot's default", "1b1", "2b2", "3b3", "4b4"]
VRC_REFINEMENTS = ["Bot's default", "Intact", "Exceptional", "Flawless", "Radiant"]
_VRC_REF_WORD = {"Intact": "intact", "Exceptional": "exc", "Flawless": "flaw", "Radiant": "rad"}


def vrc_host_lines(relics, method="", refinement="", squad=1, steel_path=False, railjack=False):
    """
    RelicBot host messages, one line per relic (one message with several lines hosts them all):
    'Axi E1 2b2 rad 2/4 SP'. Left out = the bot's own choice: no method / refinement = its default for
    that relic, squad 1 = just you. SP = Steel Path fissure, RJ = Railjack.
    """
    tail = [method if method in VRC_METHODS[1:] else "", _VRC_REF_WORD.get(refinement, ""),
            f"{squad}/4" if 1 < squad < 4 else "", "SP" if steel_path else "", "RJ" if railjack else ""]
    return [" ".join([r] + [t for t in tail if t]) for r in relics]


VRC_ERAS = ["Lith", "Meso", "Neo", "Axi"]


def vrc_traces_line(era, squad=1, steel_path=False, railjack=False):
    """A traces farm for one era: 'Traces Axi', 'Traces Lith 2/4 SP'."""
    tail = [f"{squad}/4" if 1 < squad < 4 else "", "SP" if steel_path else "", "RJ" if railjack else ""]
    return " ".join([f"Traces {era}"] + [t for t in tail if t])


def vrc_host_message(lines):
    """The message to paste in VRC: '@relicbot' before the first host, one host per line after it."""
    return ("@relicbot " + "\n".join(lines)) if lines else ""


# ---------- AlecaFrame stats history (Stats tab) ----------
# GET /api/stats/public?token=<public token> returns AlecaFrame's own recorded history:
#   {"generalDataPoints": [{"ts": "2026-12-01T18:13:05.1362345Z", "plat": 4200, "credits": ..., "endo": ...,
#     "ducats": ..., "aya": ..., "vitus": 1000 | None, "relicOpened": 74, "trades": 25, ...}, ...],
#    "trades": [...], "lastUpdate": "...", ...}
# Points are roughly one per day, recorded while AlecaFrame runs. Balances are what you had at that moment;
# relicOpened / trades are counts for that point (25 trades in the last point vs 454 trades in the list).

ALECA_STATS_URL = "https://stats.alecaframe.com/api/stats/public?token={token}"
STATS_FILE = os.path.join(HERE, "reliquary_stats.json")
STAT_FIELDS = [  # (key in AlecaFrame's data, label, "balance" = amount you have / "count" = per data point)
    ("plat", "Platinum", "balance"),
    ("ducats", "Ducats", "balance"),
    ("endo", "Endo", "balance"),
    ("credits", "Credits", "balance"),
    ("aya", "Aya", "balance"),
    ("vitus", "Vitus Essence", "balance"),
    ("relicOpened", "Relics opened", "count"),
    ("trades", "Trades", "count"),
]


def parse_ts(s):
    """'2026-12-01T18:13:05.1362345Z' (7-digit fraction, which Python can't parse as-is) -> epoch seconds."""
    from datetime import datetime, timezone
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", s.strip())
    if not m:
        raise ValueError(f"bad timestamp {s!r}")
    base, frac, tz = m.groups()
    dt = datetime.fromisoformat(base).replace(tzinfo=timezone.utc)
    if tz and tz != "Z":
        dt = datetime.fromisoformat(base + tz)
    return dt.timestamp() + (float("0." + frac) if frac else 0.0)


PLAT_PATH = "/AF_Special/Platinum"


# ---------- trade chat lists ----------
# Lists of relics / sets / parts to paste into trade chat ("WTB [Axi A1 Relic] [Neo Z3 Relic] ...").

CHAT_KINDS = ["Relics with a part worth", "Prime sets", "Prime parts", "My rivens for sale", "My items for sale",
              "Custom messages"]
RIVEN_KIND, LISTINGS_KIND, CUSTOM_KIND = "My rivens for sale", "My items for sale", "Custom messages"


def custom_messages(text):
    """Your own messages: one per line, blank lines skipped, sent exactly as typed."""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]
CHAT_TYPES = ["Any type", "Warframes", "Weapons", "Companions & other"]
CHAT_VAULTED = ["Vaulted or not", "Vaulted only", "Not vaulted only"]
CHAT_MAX_LEN = 180  # characters per trade chat message, as the game counts them (see chat_length)
LINK_EXTRA = 6      # the game counts every [link] as 6 characters longer than it looks
_LINK_RE = re.compile(r"\[[^\[\]]+\]")


def chat_length(text, link_extra=LINK_EXTRA):
    """Length as Warframe counts it: the characters, plus LINK_EXTRA for every [link].
    (Found by testing: 162 characters with 6 links was '18 over' the 180 limit.)"""
    return len(text) + link_extra * len(_LINK_RE.findall(text))
WEAPON_TAGS = {"weapon", "primary", "secondary", "melee", "archwing", "arch_gun", "arch_melee"}


def item_type(item):
    """'Warframes' / 'Weapons' / 'Companions & other' from warframe.market tags."""
    tags = set(item.get("tags") or [])
    if "warframe" in tags:
        return "Warframes"
    if tags & WEAPON_TAGS:
        return "Weapons"
    return "Companions & other"


def _is_set(item):
    tags = set(item.get("tags") or [])
    return "prime" in tags and (bool(item.get("setRoot")) or "set" in tags or item.get("slug", "").endswith("_set"))


def set_parts(catalogue):
    """{set slug: [its part items]}, matched by name: 'Ash Prime Set' -> every 'Ash Prime ...' part."""
    parts = [i for i in catalogue if is_prime_part(i, False)]
    out = {}
    for st in (i for i in catalogue if _is_set(i)):
        base = name_of(st)[:-len(" Set")] if name_of(st).endswith(" Set") else name_of(st)
        out[st["slug"]] = [p for p in parts if name_of(p).startswith(base + " ")]
    return out


# Warframe / Archwing component blueprints are linked in game without "Blueprint": warframe.market's
# "Vauban Prime Systems Blueprint" is [Vauban Prime Systems] in chat. A main blueprint can't be linked
# at all ("Octavia Prime Blueprint is not a valid linkable item"): it's written [Octavia Prime] BP.
LINK_DROP_BLUEPRINT = ("Neuroptics", "Chassis", "Systems", "Harness", "Wings")


def game_link(name):
    """warframe.market's name -> what to write in Warframe's chat: '[Vauban Prime Systems]',
    '[Octavia Prime] BP', '[Kronen Prime Blade]'."""
    head, _, last = name.rpartition(" ")
    if last == "Blueprint" and head.rpartition(" ")[2] in LINK_DROP_BLUEPRINT:
        return f"[{head}]"
    if last == "Blueprint" and head.endswith(" Prime"):
        return f"[{head}] BP"
    return f"[{name}]"


def chat_link(item_or_name, kind):
    """In-game style link text: [Axi A1 Relic], [Ash Prime] (for a set), [Ash Prime Systems] (a component
    blueprint), [Octavia Prime] BP (a main blueprint)."""
    name = item_or_name if isinstance(item_or_name, str) else name_of(item_or_name)
    if kind == "Prime sets" and name.endswith(" Set"):
        return f"[{name[:-len(' Set')]}]"
    return game_link(name)


def chat_candidates(kind, catalogue, relic_index, contents, ptype="Any type", vaulted="Vaulted or not"):
    """
    Everything the list could contain before prices are applied, as (item, parts to price):
    for relics, the relic name and the matching prime part items inside it; for sets and parts, the item itself.
    Vaulted: relics by their own flag, parts by their relics, sets when all their parts are vaulted.
    """
    want_v = {"Vaulted only": True, "Not vaulted only": False}.get(vaulted)
    by_norm = {norm(name_of(i)): i for i in catalogue if is_prime_part(i, False)}
    pv = lambda it: part_vaulted(relic_index.get(norm(name_of(it)), []), it)
    type_ok = lambda it: ptype == "Any type" or item_type(it) == ptype
    out = []
    if kind == "Prime parts":
        for it in by_norm.values():
            if type_ok(it) and (want_v is None or pv(it) is want_v):
                out.append({"name": name_of(it), "link": chat_link(it, kind), "item": it, "slug": it["slug"],
                            "parts": [it], "vaulted": pv(it), "type": item_type(it)})
    elif kind == "Prime sets":
        sp = set_parts(catalogue)
        for st in (i for i in catalogue if _is_set(i)):
            states = [pv(p) for p in sp.get(st["slug"], [])]
            known = [v for v in states if v is not None]
            v = all(known) if known else None
            if type_ok(st) and (want_v is None or v is want_v):
                out.append({"name": name_of(st), "link": chat_link(st, kind), "item": st, "slug": st["slug"],
                            "parts": [st], "vaulted": v, "type": item_type(st)})
    else:
        vmap = relic_vaulted_map(catalogue)
        relic_slug = {name_of(i): i["slug"] for i in catalogue if "relic" in (i.get("tags") or [])}
        for relic, states in contents.items():
            if relic.startswith("Requiem"):
                continue
            v = vmap.get(relic.lower())
            if want_v is not None and v is not want_v:
                continue
            intact = states.get("Intact") or next(iter(states.values()), {})
            parts = [by_norm[norm(n)] for n in intact if norm(n) in by_norm and type_ok(by_norm[norm(n)])]
            if parts:
                out.append({"name": f"{relic} Relic", "link": chat_link(f"{relic} Relic", kind), "item": None,
                            "slug": relic_slug.get(f"{relic} Relic"), "parts": parts, "vaulted": v, "type": ""})
    return out


CHAT_ORDERS = ["Most sellers first", "Highest price first", "Name (A-Z)"]


def natural_key(name):
    """'Axi A2' before 'Axi A10': numbers inside a name sort by value, the rest ignoring case."""
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def chat_rows(candidates, cache, by, min_price, popularity=None, order=CHAT_ORDERS[1]):
    """
    Apply saved prices: each row gets 'price' (the item's price, or for relics the best matching part's)
    and 'best' (that part's name, relics only). Rows below min_price are dropped; with min_price 0 unpriced
    rows stay (e.g. 'every vaulted Warframe set'). Each row also gets 'sellers' / 'online' from `popularity`
    (None if not checked yet). Sorted by price, highest first - or with order 'Most sellers first', by
    how many people sell the item (common first, rare last, not checked yet at the end), then price.
    """
    popularity = popularity or {}
    rows = []
    for c in candidates:
        priced = [(e.get(by), p) for p in c["parts"] for e in [cache.get(p["slug"])] if e and e.get(by) is not None]
        price, best = max(priced, key=lambda x: x[0]) if priced else (None, None)
        if min_price > 0 and (price is None or price < min_price):
            continue
        thin = bool(best) and is_thin(cache[best["slug"]], by)
        pop = popularity.get(c.get("slug")) or {}
        rows.append({**c, "price": price, "thin": thin, "sellers": pop.get("sellers"), "online": pop.get("online"),
                     "best": name_of(best) if best is not None and c["item"] is None else ""})
    by_price = lambda r: -(r["price"] if r["price"] is not None else -1)
    if order == CHAT_ORDERS[0]:
        rows.sort(key=lambda r: (-(r["sellers"] if r["sellers"] is not None else -1), by_price(r), r["name"]))
    elif order == CHAT_ORDERS[2]:
        rows.sort(key=lambda r: natural_key(r["name"]))
    else:
        rows.sort(key=lambda r: (by_price(r), r["name"]))
    return rows


def chat_separator(between):
    """What goes between items: your 'Between' text with a space each side ('|' -> ' | '), or just a space."""
    between = (between or "").strip()
    return f" {between} " if between else " "


def chat_messages(links, start="WTB", end="", max_len=CHAT_MAX_LEN, sep=" ", max_links=0, fill=False):
    """
    Pack links into as few messages as fit: 'WTB [a] [b] ... <end>', each at most max_len characters as the
    game counts them (chat_length: links cost extra) and, if max_links is set, at most that many links.
    sep goes between links (' | ' for rivens with prices).
    fill: when the list takes several messages, top up the last one with links from the start of the list
    (ones it doesn't have yet), so every post is full - 6 rivens at 5 a message: 1-5, then 6 + 1-4.
    """
    head = (start.strip() + " ") if start.strip() else ""
    tail = (" " + end.strip()) if end.strip() else ""
    text = lambda group: head + sep.join(group) + tail
    fits = lambda group: chat_length(text(group)) <= max_len and not (max_links and len(group) > max_links)
    groups, cur = [], []
    for link in links:
        if cur and not fits(cur + [link]):
            groups.append(cur)
            cur = [link]
        else:
            cur.append(link)
    if cur:
        groups.append(cur)
    if fill and len(groups) > 1:
        last = groups[-1]
        for link in links:
            if link not in last and fits(last + [link]):
                last.append(link)
    return [text(g) for g in groups]


# ---------- auto-post to trade chat (AutoHotkey) ----------
# Reliquary saves the Trade Chat messages to CHAT_FILE; an AutoHotkey v2 script (written next to the app by
# write_autopost_script) types them into Warframe's chat one at a time, cycling through the list.

CHAT_FILE = os.path.join(HERE, "reliquary_chat_messages.txt")
AUTOPOST_FILE = os.path.join(HERE, "reliquary_autopost.ahk")
AUTOPOST_OWNER_FILE = os.path.join(HERE, "reliquary_autopost_owner.txt")
AUTOPOST_LAST_FILE = os.path.join(HERE, "reliquary_autopost_last.txt")
AUTOPOST_VERSION = 8


def save_chat_messages(msgs):
    """One message per line, for the auto-post script (it re-reads the file before every message)."""
    with _file_lock:
        tmp = CHAT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("\n".join(m.replace("\n", " ") for m in msgs) + ("\n" if msgs else ""))
        os.replace(tmp, CHAT_FILE)


AUTOPOST_AHK = r"""#Requires AutoHotkey v2.0
#SingleInstance Force
; Reliquary auto-post (script version __VERSION__) - types Reliquary's Trade Chat messages into Warframe's chat,
; one at a time, going through the whole list and then starting again from message 1.
;
;   __L_NEXT__   send the next message now (one key press = one message, no wait - in trade chat, press it at
;        most once per 2 minutes: the game drops messages sent sooner, and that one gets skipped)
;   __L_AUTO__   automatic posting on / off: one message every INTERVAL_SEC seconds, when you haven't touched the
;        keyboard or mouse for 2 seconds. Stops by itself after MAX_MINUTES. With BACKGROUND on, Warframe
;        doesn't have to be in front: for each message it's brought forward, the message is sent, and the
;        window you were in comes back (so AlecaFrame's "new message" alerts still reach you - it only
;        sends them while Warframe isn't the active window). Warframe's rules forbid automation that plays
;        for you - automatic posting is at your own risk.
;   __L_LAST__   show the last message sent (when someone answers it)
;   __L_RESTART__   start again from message 1
;   __L_QUIT__   quit this script
; (Change these keys in Reliquary: Settings > Auto-post keys.)
;
; Started from Reliquary, it closes by itself when Reliquary closes. Started by double-clicking, it runs
; until __L_QUIT__.
; Before starting: open chat in Warframe and select the Trade tab, then close chat. Messages go to the tab
; that's selected. Test with __L_NEXT__ once and check the message arrived in Trade before posting automatically.

; ---------- settings (edit and save, then double-click this file again) ----------
INTERVAL_SEC := 125              ; trade chat allows one message every 120 seconds
MAX_MINUTES  := 30               ; automatic posting switches itself off after this many minutes
OPEN_CHAT    := "t"              ; your Warframe key for opening chat
OPEN_DELAY   := 700              ; ms to wait after opening chat before pasting (raise it if nothing gets pasted)
PASTE        := true             ; true = paste the message; false = type it out (slower - use if pasting fails)
GAME         := "ahk_exe Warframe.x64.exe"
BACKGROUND   := true             ; automatic: true = post even while another window is in front (see above);
                                 ;      false = only while Warframe is the active window
; ---------------------------------------------------------------------------------

MSG_FILE := A_ScriptDir "\reliquary_chat_messages.txt"
LAST_FILE := A_ScriptDir "\reliquary_autopost_last.txt"   ; the last message sent, for Reliquary to show
idx := 0, lastSig := "", lastSent := 0, lastMsg := "", lastTotal := 0, auto := false, autoUntil := 0
CoordMode "ToolTip", "Screen"
SetKeyDelay 15, 25                ; games miss keys that are pressed for 0 ms: hold each one briefly
InstallKeybdHook
InstallMouseHook
Tip("Reliquary auto-post ready.  __L_NEXT__ = send next   __L_LAST__ = last sent   __L_AUTO__ = auto on/off   __L_RESTART__ = restart list   __L_QUIT__ = quit")

; started by Reliquary (it leaves its process id here): quit when Reliquary closes or the file goes away
OWNER_FILE := A_ScriptDir "\reliquary_autopost_owner.txt"
if FileExist(OWNER_FILE) {
    try ownerPid := Trim(FileRead(OWNER_FILE))
    catch
        ownerPid := ""
    if (IsInteger(ownerPid) && ProcessExist(Integer(ownerPid)))
        SetTimer CheckReliquary, 3000
    else
        try FileDelete OWNER_FILE       ; left over from a Reliquary that crashed: run on our own
}

__K_LAST__:: ShowLast()
__K_NEXT__:: SendNext()
__K_AUTO__:: ToggleAuto()
__K_RESTART__:: Restart()
__K_QUIT__:: ExitApp()

LoadMessages() {
    msgs := []
    if FileExist(MSG_FILE) {
        for line in StrSplit(FileRead(MSG_FILE, "UTF-8"), "`n", "`r") {
            line := Trim(line)
            if (line != "")
                msgs.Push(line)
        }
    }
    return msgs
}

SendNext() {
    global idx, lastSig, lastSent, lastMsg, lastTotal
    msgs := LoadMessages()
    if (msgs.Length = 0) {
        Tip("No messages yet - make a list in Reliquary's Trade Chat tab first.")
        return false
    }
    sig := ""
    for m in msgs
        sig .= m "`n"
    if (sig != lastSig) {                 ; the list changed in Reliquary: start from message 1
        lastSig := sig
        idx := 0
    }
    if !WinActive(GAME) {
        Tip("Warframe isn't the active window - nothing sent.")
        return false
    }
    idx := Mod(idx, msgs.Length) + 1
    msg := msgs[idx]
    saved := ClipboardAll()
    A_Clipboard := ""
    A_Clipboard := msg
    if !ClipWait(1) {
        A_Clipboard := saved
        Tip("Couldn't use the clipboard - nothing sent.")
        idx -= 1
        return false
    }
    Send OPEN_CHAT
    Sleep OPEN_DELAY
    SendInput "{End}{BS 200}"          ; clear anything left in the chat box, so only this message is sent
    Sleep 100
    if PASTE {
        SendEvent "{Ctrl down}"        ; hold Ctrl, then press V - an instant Ctrl+V is often missed by games
        Sleep 60
        SendEvent "v"
        Sleep 60
        SendEvent "{Ctrl up}"
    } else {
        SendEvent "{Text}" msg
    }
    Sleep 400
    Send "{Enter}"
    Sleep 300
    A_Clipboard := saved
    lastSent := A_TickCount
    lastMsg := msg, lastTotal := msgs.Length
    try {                                ; for Reliquary: number, of how many, when, the message
        f := FileOpen(LAST_FILE, "w", "UTF-8")
        f.Write(idx "`n" msgs.Length "`n" A_Now "`n" msg "`n")
        f.Close()
    }
    Tip("Sent " idx " of " msgs.Length ":  " msg)
    return true
}

ToggleAuto() {
    global auto, autoUntil
    auto := !auto
    if auto {
        autoUntil := A_TickCount + MAX_MINUTES * 60000
        SetTimer AutoTick, 1000
        Tip("Auto-post ON - one message every " INTERVAL_SEC " s for up to " MAX_MINUTES " min.  __L_AUTO__ = stop")
    } else {
        SetTimer AutoTick, 0
        ToolTip(, , , 2)
        Tip("Auto-post OFF")
    }
}

AutoTick() {
    global auto
    if (A_TickCount > autoUntil) {
        auto := false
        SetTimer AutoTick, 0
        ToolTip(, , , 2)
        Tip("Auto-post stopped after " MAX_MINUTES " minutes.  __L_AUTO__ to start again.")
        return
    }
    wait := lastSent ? INTERVAL_SEC * 1000 - (A_TickCount - lastSent) : 0
    if (wait > 0) {
        ToolTip("Auto-post ON - next message in " Ceil(wait / 1000) " s   (__L_AUTO__ = stop)", 20, 60, 2)
        return
    }
    if !WinExist(GAME) {
        ToolTip("Auto-post paused - Warframe isn't running   (__L_AUTO__ = stop)", 20, 60, 2)
        return
    }
    if (!BACKGROUND && !WinActive(GAME)) {
        ToolTip("Auto-post paused - click into Warframe to continue   (__L_AUTO__ = stop)", 20, 60, 2)
        return
    }
    if (A_TimeIdlePhysical < 2000) {      ; you're typing or moving the mouse: don't paste into that
        ToolTip("Auto-post waiting for you to stop typing...   (__L_AUTO__ = stop)", 20, 60, 2)
        return
    }
    back := WinActive(GAME) ? 0 : WinExist("A")   ; the window you're in (0 = Warframe already)
    if back {
        WinActivate GAME
        if !WinWaitActive(GAME, , 3) {
            ToolTip("Auto-post couldn't bring Warframe forward - trying again   (__L_AUTO__ = stop)", 20, 60, 2)
            return
        }
        Sleep 500                        ; give the game a moment to take keyboard input
    }
    SendNext()
    if (back && WinExist(back))
        WinActivate back                 ; back to where you were - Warframe in the background again
}

CheckReliquary() {
    try pid := Trim(FileRead(OWNER_FILE))
    catch
        ExitApp                         ; Reliquary removed the file when it closed
    if !(IsInteger(pid) && ProcessExist(Integer(pid)))
        ExitApp                         ; Reliquary isn't running any more (closed or crashed)
}

ShowLast() {
    if (lastMsg = "") {
        Tip("Nothing sent yet.")
        return
    }
    ago := Round((A_TickCount - lastSent) / 60000)
    ToolTip("Last sent (" idx " of " lastTotal ", " (ago < 1 ? "just now" : ago " min ago") "):`n" lastMsg, 20, 20, 1)
    SetTimer(() => ToolTip(, , , 1), -12000)
}

Restart() {
    global idx
    idx := 0
    Tip("Back to message 1.")
}

Tip(text) {
    ToolTip(text, 20, 20, 1)
    SetTimer(() => ToolTip(, , , 1), -6000)
}
""".replace("__VERSION__", str(AUTOPOST_VERSION))


def read_autopost_last():
    """The last message the auto-post script sent: {"n", "total", "when" (epoch seconds), "msg"}, or None."""
    try:
        with open(AUTOPOST_LAST_FILE, encoding="utf-8-sig") as f:
            n, total, when, msg = f.read().splitlines()[:4]
        return {"n": int(n), "total": int(total), "msg": msg,
                "when": time.mktime(time.strptime(when, "%Y%m%d%H%M%S"))}   # the PC's local time
    except (OSError, ValueError):
        return None


def set_autopost_owner(pid):
    """Tell the auto-post script which process to follow: it quits when that process ends."""
    with open(AUTOPOST_OWNER_FILE, "w", encoding="utf-8") as f:
        f.write(str(pid))


def clear_autopost_owner():
    """Reliquary is closing: the auto-post script sees the file gone and quits too."""
    try:
        os.remove(AUTOPOST_OWNER_FILE)
    except OSError:
        pass


AUTOPOST_KEYS = {"last": "F7", "next": "F9", "auto": "F10", "restart": "F11", "quit": "F12"}   # defaults
_KEY_MODS = {"^": "Ctrl", "!": "Alt", "+": "Shift", "#": "Win"}
_KEY_NAMES = ("Insert|Delete|Home|End|PgUp|PgDn|Up|Down|Left|Right|Pause|ScrollLock|CapsLock|NumLock|AppsKey|"
              "PrintScreen|Space|Tab|Backspace|Enter|Escape|Esc|MButton|XButton1|XButton2|"
              r"Numpad\w+|Browser_\w+|Media_\w+|Volume_\w+|Launch_\w+")
_KEY_RE = re.compile(r"^(?P<mods>[\^!+#]*)(?P<key>F(?:[1-9]|1\d|2[0-4])|" + _KEY_NAMES + r"|[a-z0-9`\-=\[\];',./\\])$",
                     re.I)


def autopost_keys(saved=None):
    """The auto-post keys: the defaults with any saved ones on top."""
    return {**AUTOPOST_KEYS, **{k: v.strip() for k, v in (saved or {}).items() if k in AUTOPOST_KEYS and v.strip()}}


def key_label(key):
    """AutoHotkey key name -> how to show it: '^F9' -> 'Ctrl+F9', '!q' -> 'Alt+Q', 'F9' -> 'F9'."""
    m = _KEY_RE.match(key.strip())
    if not m:
        return key
    k = m.group("key")
    return "+".join([_KEY_MODS[c] for c in m.group("mods")] + [k.upper() if len(k) == 1 else k])


def check_autopost_keys(keys):
    """None if the keys are usable, else what's wrong (for the Settings window)."""
    seen = {}
    for action, key in keys.items():
        m = _KEY_RE.match(key.strip())
        if not m:
            return (f"'{key}' isn't a key AutoHotkey knows. Use names like F9, ^F9 (Ctrl+F9), !F9 (Alt+F9), "
                    "+F9 (Shift+F9), ^q (Ctrl+Q) or Numpad1.")
        if len(m.group("key")) == 1 and not m.group("mods").replace("+", ""):
            return (f"'{key}' on its own would stop you typing it anywhere - add Ctrl or Alt, "
                    f"e.g. ^{m.group('key')} (Ctrl+{m.group('key').upper()}).")
        norm_key = key.strip().lower()
        if norm_key in seen:
            return f"{key_label(key)} is used twice - each action needs its own key."
        seen[norm_key] = action
    return None


def write_autopost_script(keys=None):
    """Write the AutoHotkey script next to the app (kept up to date with this version), with the user's keys
    (Settings > Auto-post keys; defaults F7, F9, F10, F11, F12). Returns its path."""
    keys = autopost_keys(keys)
    text = AUTOPOST_AHK
    for action, key in keys.items():
        tag = action.upper()
        text = text.replace(f"__K_{tag}__", key.strip()).replace(f"__L_{tag}__", key_label(key))
    with open(AUTOPOST_FILE, "w", encoding="utf-8-sig", newline="\r\n") as f:  # BOM: AutoHotkey reads it as UTF-8
        f.write(text)
    return AUTOPOST_FILE


# ---------- Trade watch: read relic names off the screen (Windows' built-in OCR) ----------
# A PowerShell helper (Windows' own text recognition, nothing to install) stays running while Trade watch is on:
# it gets "x y w h scale" per line on stdin, grabs that part of the screen, and answers one JSON line with the
# text it read. It's passed with -EncodedCommand, so no script file and no execution policy to trip over.

OCR_PS1 = r"""$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -Namespace Rq -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v); [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();'
try { [void][Rq.Dpi]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch { [void][Rq.Dpi]::SetProcessDPIAware() }
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System; using System.Drawing; using System.Drawing.Imaging; using System.Runtime.InteropServices;
public static class RqPrep {
    // One pass's picture: enlarged sx times across and sy down (stretching across helps a narrow font), then p = as is, g = gray, i = gray stretched to full
    // contrast (1% cut each end) and inverted - dark text on white, which reads some fonts better.
    public static Bitmap Make(Bitmap src, int sx, int sy, char mode) {
        var big = new Bitmap(src.Width * sx, src.Height * sy, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(big)) {
            g.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBicubic;
            g.DrawImage(src, 0, 0, big.Width, big.Height);
        }
        if (mode == 'p') return big;
        var r = new Rectangle(0, 0, big.Width, big.Height);
        var d = big.LockBits(r, ImageLockMode.ReadWrite, PixelFormat.Format32bppArgb);
        var px = new byte[d.Stride * big.Height];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        var hist = new int[256]; int n = big.Width * big.Height;
        for (int i = 0; i < px.Length; i += 4) {
            int v = (px[i] * 11 + px[i + 1] * 59 + px[i + 2] * 30) / 100;
            px[i] = px[i + 1] = px[i + 2] = (byte)v; hist[v]++;
        }
        if (mode == 'i') {
            int lo = 0, hi = 255, c = 0;
            while (lo < 255 && (c += hist[lo]) < n / 100) lo++;
            c = 0;
            while (hi > 0 && (c += hist[hi]) < n / 100) hi--;
            if (hi <= lo) hi = lo + 1;
            for (int i = 0; i < px.Length; i += 4) {
                int v = (px[i] - lo) * 255 / (hi - lo);
                v = 255 - Math.Max(0, Math.Min(255, v));
                px[i] = px[i + 1] = px[i + 2] = (byte)v;
            }
        }
        Marshal.Copy(px, 0, d.Scan0, px.Length);
        big.UnlockBits(d);
        return big;
    }
}
'@
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) { [Console]::Out.WriteLine('{"error":"no OCR language installed"}'); exit 1 }
[Console]::Out.WriteLine('{"ready":true}'); [Console]::Out.Flush()
while ($true) {
    $cmd = [Console]::In.ReadLine()
    if ($cmd -eq $null -or $cmd -eq 'quit') { break }
    try {
        $parts = $cmd.Split(' ')
        $x, $y, $w, $h = $parts[0..3] | ForEach-Object { [int]$_ }
        $shot = New-Object System.Drawing.Bitmap $w, $h
        $g = [System.Drawing.Graphics]::FromImage($shot)
        $g.CopyFromScreen($x, $y, 0, 0, $shot.Size)
        $g.Dispose()
        $lines = @()
        $n = 0
        foreach ($pass in $parts[4].Split(',')) {
            $size = $pass.Substring(0, $pass.Length - 1).Split('x')
            $sx = [int]$size[0]; $sy = if ($size.Count -gt 1) { [int]$size[1] } else { $sx }
            $big = [RqPrep]::Make($shot, $sx, $sy, $pass[-1])
            $ms = New-Object System.IO.MemoryStream
            $big.Save($ms, [System.Drawing.Imaging.ImageFormat]::Bmp); $big.Dispose()
            $ms.Position = 0
            $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
            $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
            $lines += @($res.Lines | ForEach-Object {
                @{ text = $_.Text; pass = $n; words = @($_.Words | ForEach-Object {
                    $r = $_.BoundingRect
                    ,@($_.Text, ($r.X / $sx), ($r.Y / $sy), ($r.Width / $sx), ($r.Height / $sy)) }) } })
            $bmp.Dispose(); $ms.Dispose()
            $n++
        }
        $shot.Dispose()
        [Console]::Out.WriteLine((@{ lines = $lines } | ConvertTo-Json -Compress -Depth 6))
    } catch {
        [Console]::Out.WriteLine((@{ error = $_.Exception.Message } | ConvertTo-Json -Compress))
    }
    [Console]::Out.Flush()
}
"""
# Each read looks at the grab several ways and combines them: Windows' reader drops short codes like 'K7' in
# Warframe's trade window font in one treatment and not another. <scale><p plain | g gray | i contrast+invert>.
# Picked on a real trade window: these four between them read all 6 slots; 2x alone read none of the codes.
OCR_PASSES = "1p,1i,1g,3p"


class OcrError(RuntimeError):
    pass


class ScreenReader:
    """Reads the text in a part of the screen. One helper process, started on first use; close() ends it for
    good: a read after that raises OcrError instead of starting a new helper nobody would close."""

    def __init__(self):
        self.proc = None
        self.closed = False
        self.lock = threading.Lock()

    def _start(self):
        import base64
        import subprocess
        enc = base64.b64encode(OCR_PS1.encode("utf-16-le")).decode()
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.proc = proc
        if self.closed:                         # Stop pressed while it was starting: close() missed this one
            self._end(proc)
            raise OcrError("stopped")
        try:
            first = self._reply(proc)
        except OcrError:
            self._end(proc)
            self.proc = None
            raise
        if not first.get("ready"):
            self._end(proc)                     # (not close(): the next look may try again)
            self.proc = None
            raise OcrError(first.get("error") or "Windows text recognition didn't start")

    @staticmethod
    def _end(proc):
        try:
            proc.kill()
        except (OSError, AttributeError):
            pass

    @staticmethod
    def _reply(proc):
        line = proc.stdout.readline()
        if not line:
            raise OcrError("Windows text recognition stopped")
        try:
            return json.loads(line)
        except ValueError:
            raise OcrError(f"unexpected reply: {line[:80]}") from None

    def read(self, x, y, w, h, passes=OCR_PASSES):
        """
        The text in that rectangle (screen pixels), top to bottom: [{"text": line, "words": [(word, x, y, w, h)]}],
        each word's box in screen pixels (so a label can go right under it).
        """
        with self.lock:
            if self.closed:
                raise OcrError("stopped")
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            proc = self.proc                    # close() may clear self.proc while this waits for the reply
            if proc is None:
                raise OcrError("stopped")
            try:
                proc.stdin.write(f"{int(x)} {int(y)} {max(1, int(w))} {max(1, int(h))} {passes}\n")
                proc.stdin.flush()
            except (OSError, ValueError) as e:
                self.proc = None
                raise OcrError(f"Windows text recognition stopped: {e}") from None
            reply = self._reply(proc)
        if reply.get("error"):
            raise OcrError(reply["error"])
        return [_ocr_line(line, x, y) for line in _as_list(reply.get("lines"))]

    def close(self):
        self.closed = True
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin.write("quit\n")
                p.stdin.flush()
                p.wait(timeout=2)
            except (OSError, ValueError, Exception):  # noqa: BLE001 - it's going away either way
                p.kill()


def _as_list(v):
    """PowerShell's JSON turns a one-item list into the item itself (and an empty one into null)."""
    return [] if v is None else v if isinstance(v, list) else [v]


def _ocr_line(line, x0, y0):
    """One line from the OCR helper (word boxes relative to the grab, already unscaled) in screen pixels."""
    if isinstance(line, str):
        return {"text": line, "words": [], "pass": 0}
    words = []
    for w in _as_list(line.get("words")):
        if isinstance(w, list) and len(w) == 5:
            t, bx, by, bw, bh = w
            words.append((str(t), x0 + bx, y0 + by, bw, bh))
    return {"text": str(line.get("text") or " ".join(w[0] for w in words)), "words": words,
            "pass": int(line.get("pass") or 0)}


_OCR_TIERS = ["LITH", "MESO", "NEO", "AXI"]   # plus any other era in the relic list (Vanguard...)
_OCR_REFS = ["INTACT", "EXCEPTIONAL", "FLAWLESS", "RADIANT"]
_AS_LETTER = str.maketrans("0158267", "OISBZGT")
_AS_DIGIT = str.maketrans("OQDILJSBZGT", "00011158267")


def _close(word, choices, cutoff):
    import difflib
    m = difflib.get_close_matches(word, choices, n=1, cutoff=cutoff)
    return m[0] if m else None


def _ocr_codes(token):
    """Relic codes an OCR'd token could be: '05' -> O5, 'AI' -> A1, 'N25RELIC' -> N25, 'l1' -> I1 then L1
    (1 or 2 letters). Case matters only for 'l', which OCR mostly writes for a capital I."""
    token = re.sub(r"[^A-Za-z0-9]", "", re.sub(r"(?i)RELIC.*$", "", token))
    # lowercase g/q in a code are a 9 read badly ('Gg' is G9); l is mostly a capital I, sometimes an L
    token = re.sub(r"(?<=.)[gq]", "9", token)
    spellings = [token.replace("l", "I").upper(), token.upper()] if "l" in token else [token.upper()]
    out = []
    for tok in spellings:
        # the whole token first (A10, not A1 + a stray 0), then the longest
        for letters, digits in sorted(((a, b) for a in (1, 2) for b in (1, 2) if a + b <= len(tok)),
                                      key=lambda ab: (ab[0] + ab[1] != len(tok), -(ab[0] + ab[1]))):
            head, tail = tok[:letters], tok[letters:letters + digits]
            code = head.translate(_AS_LETTER) + tail.translate(_AS_DIGIT)
            if re.fullmatch(r"[A-Z]{1,2}\d{1,2}", code) and code not in out:
                out.append(code)
    return out


def _ocr_tokens(lines):
    """[(token, box or None)]: the words of OCR'd lines (strings, or ScreenReader lines with word boxes), split
    the way the parser wants ('[RADIANT]' -> RADIANT), each piece keeping its word's box."""
    out = []
    for line in lines:
        if isinstance(line, str):
            out += [(t, None) for t in re.findall(r"[A-Za-z0-9]+", line)]
            continue
        words = line.get("words") or [(w, None) for w in (line.get("text") or "").split()]
        for w in words:
            box = tuple(w[1:5]) if len(w) == 5 else None
            out += [(t, box) for t in re.findall(r"[A-Za-z0-9]+", str(w[0]))]
    return out


def _union(a, b):
    if not a:
        return b
    if not b:
        return a
    x, y = min(a[0], b[0]), min(a[1], b[1])
    return (x, y, max(a[0] + a[2], b[0] + b[2]) - x, max(a[1] + a[3], b[1] + b[3]) - y)


def _read_pass(lines, known_up, tiers, proper):
    """
    One OCR pass: [{"relic", "ref", "box", "tier"}] in reading order, every relic named (duplicates kept - two
    slots can hold the same relic). A tier word followed by 'Relic' with the code lost ('Neo Relic') is a slot
    too, with relic None, so a card can still go there and another pass or an earlier read can fill it in.
    """
    toks = _ocr_tokens(lines)
    orig = [t for t, _ in toks]                                   # as read ('l' vs 'I' matters for codes)
    words = [t.upper() for t in orig]
    is_relic = lambda w: len(w) >= 4 and _close(w, ["RELIC"], 0.7)
    found = []
    i = 0
    while i < len(words):
        w, hit = words[i], None
        tier = _close(w, tiers, 0.6) if 2 <= len(w) <= 9 else None
        glued = re.match(f"({'|'.join(tiers)})(.+)", w)            # "AXIA1" / "AXIA1RELIC": no space read
        tries = []
        if tier and i + 1 < len(words):
            tries.append((tier, orig[i + 1], 2))
        if glued:
            tries.append((glued.group(1), orig[i][len(glued.group(1)):], 1))
        for t, tok, used in tries:
            # the code split in two by OCR ("C1 5", "C 15"): only codes that need the second piece, so
            # "Axi A1 x3" stays A1. Tried first: "C1 5" is C15, not C1.
            nxt = orig[i + used] if i + used < len(words) else ""
            joined = []
            if 1 <= len(nxt) <= 2 and not _close(nxt.upper(), ["RELIC"], 0.6):
                joined = [c for c in _ocr_codes(tok + nxt) if c not in _ocr_codes(tok)]
            for code, n in [(c, used + 1) for c in joined] + [(c, used) for c in _ocr_codes(tok)]:
                name = known_up.get(f"{t} {code}")
                if name:
                    hit = (name, n, t)
                    break
            if hit:
                break
        if not hit and tier and i + 1 < len(words) and is_relic(words[i + 1]):
            hit = (None, 1, tier)                                 # "Neo Relic": the code wasn't read
        if not hit:
            i += 1
            continue
        relic, used, t = hit
        box = None
        for _, b in toks[i:i + used]:
            box = _union(box, b)
        i += used
        name_box = _union(box, toks[i][1]) if i < len(words) and is_relic(words[i]) else box
        ref = None
        for w2, b in toks[i:i + 3]:                               # "RELIC [RADIANT]" right after it
            w2 = w2.upper()
            r = _close(w2, _OCR_REFS, 0.75) if len(w2) >= 5 else None
            if r:
                ref = r.capitalize()
                break
            if _close(w2, tiers, 0.6):
                break
        found.append({"relic": relic, "ref": ref, "box": box, "name_box": name_box,
                      "tier": proper.get(t, t.capitalize())})
    return found


def _same_slot(a, b):
    """Two reads of one name on screen: their boxes start at about the same spot."""
    if not a or not b:
        return False
    h = max(a[3], b[3], 1)
    return abs(a[1] - b[1]) < h * 0.8 and abs(a[0] - b[0]) < h * 2


def trade_relics_on_screen(lines, known, limit=6):
    """
    Relics named in OCR'd text, in reading order: [{"relic" (None if only 'Neo … Relic' was made out), "tier",
    "ref" (refinement or None), "box" (x, y, w, h of its name on screen, or None)}], at most `limit`.
    lines: strings, or ScreenReader lines (with word boxes and the pass they came from). Passes are combined
    slot by slot: the relic most passes agree on wins. Without boxes, each relic + refinement once.
    known: every relic name ('Axi A1', ...) - only those count, which weeds out OCR noise. Forgiving about
    what OCR gets wrong: 'AXl A1', 'Meso 05', 'NEO N25 RELIC [RADIANT]', 'AXIA1RELIC', 'Neo Sl 8'.
    """
    known_up = {k.upper(): k for k in known}
    proper = {k.split()[0].upper(): k.split()[0] for k in known if " " in k}
    tiers = sorted(set(_OCR_TIERS) | set(proper), key=len, reverse=True)
    passes = {}
    for line in lines:
        passes.setdefault(0 if isinstance(line, str) else line.get("pass", 0), []).append(line)
    slots = []                                    # [{"box", "tier", "votes": Counter, "ref"}]
    for n in sorted(passes):
        for f in _read_pass(passes[n], known_up, tiers, proper):
            slot = next((s for s in slots if f["box"] and _same_slot(s["box"], f["box"])), None)
            if slot is None or not f["box"]:
                slot = {"box": f["box"], "name_box": f["name_box"], "tier": f["tier"], "votes": {}, "ref": None}
                slots.append(slot)
            if f["name_box"] and slot["name_box"] and f["name_box"][2] > slot["name_box"][2]:
                slot["name_box"] = f["name_box"]                  # the read that saw the whole name
            if f["relic"]:
                slot["votes"][f["relic"]] = slot["votes"].get(f["relic"], 0) + 1
                slot["box"] = f["box"] if slot["box"] is None else slot["box"]
            slot["ref"] = slot["ref"] or f["ref"]
    out = []
    for s in slots:
        relic = max(s["votes"], key=s["votes"].get) if s["votes"] else None
        out.append({"relic": relic, "ref": s["ref"], "box": s["box"], "name_box": s["name_box"] or s["box"],
                    "tier": s["tier"]})
    if not any(s["box"] for s in slots):           # plain text: each relic + refinement once, unread ones dropped
        seen, uniq = set(), []
        for f in out:
            if f["relic"] and (f["relic"], f["ref"]) not in seen:
                seen.add((f["relic"], f["ref"]))
                uniq.append(f)
        out = uniq
    else:
        out.sort(key=lambda f: (round(f["box"][1] / max(f["box"][3], 1) / 1.5), f["box"][0]) if f["box"] else (0, 0))
    return out[:limit]


SLOT_PASSES = "4x3i,5x3i,3x2p,4x3p"   # one name, stretched: reads codes the whole-area passes lose ('K7')
SLOT_FORGET = 3                         # reads in a row a remembered slot can be missing before it's dropped
SLOT_TRIES = 3                          # close reads of a slot that never gets read, before slowing down...
SLOT_EVERY = 5                          # ...to one every 5 looks (each close read is 4 more OCR passes)


def read_trade(reader, area, known, memory, limit=6):
    """
    One look at the trade: (lines read, [{"relic", "tier", "ref", "box", "name_box"}]).
    A slot whose code wasn't made out ('Neo … Relic') gets what was read there before (memory: a list this
    keeps between calls - so a card doesn't flicker when one read misses), or else a closer, stretched read of
    just that name. relic stays None if neither works.
    """
    lines = reader.read(*area)
    found = trade_relics_on_screen(lines, known, limit)
    seen = set()
    for f in found:
        if not f["box"]:
            continue
        m = next((m for m in memory if m["tier"] == f["tier"] and _same_slot(m["box"], f["box"])), None)
        if f["relic"] is None and m and m["relic"]:
            f["relic"], f["ref"] = m["relic"], f["ref"] or m["ref"]
        looks = (m or {}).get("unread", 0)          # looks in a row this slot's code hasn't been made out
        if f["relic"] is None and (looks < SLOT_TRIES or looks % SLOT_EVERY == 0):
            bx, by, bw, bh = f["box"]
            try:
                got = trade_relics_on_screen(reader.read(bx - bh, by - bh * 0.6, bw + bh * 8, bh * 2.2,
                                                         passes=SLOT_PASSES), known)
            except OcrError:
                got = []
            got = [g for g in got if g["relic"] and g["tier"] == f["tier"]]
            if got:
                f["relic"], f["ref"] = got[0]["relic"], f["ref"] or got[0]["ref"]
        if m is None:
            m = {"tier": f["tier"]}
            memory.append(m)
        m.update(box=f["box"], miss=0, relic=f["relic"] or m.get("relic"), ref=f["ref"] or m.get("ref"),
                 unread=looks + 1 if f["relic"] is None and not m.get("relic") else 0)
        seen.add(id(m))
    for m in list(memory):
        if id(m) not in seen:
            m["miss"] = m.get("miss", 0) + 1
            if m["miss"] >= SLOT_FORGET:
                memory.remove(m)
    return lines, found


def trade_relics_from_text(lines, known, limit=6):
    """trade_relics_on_screen without the boxes: [(relic, refinement or None)], each once, read ones only."""
    out = []
    for f in trade_relics_on_screen(lines, known, limit=99):
        if f["relic"] and (f["relic"], f["ref"]) not in out:
            out.append((f["relic"], f["ref"]))
    return out[:limit]


# ---------- AlecaFrame's saved inventory (lastData.dat) ----------
# AlecaFrame keeps the inventory it last got from the game in %LOCALAPPDATA%\AlecaFrame\lastData.dat, AES
# encrypted. AlecaFrame's developers said (2026-12-14) the file is the player's own account data, free to use.
# Reliquary only reads it when the user turns this on (Settings), and decrypts it with Windows' own crypto.
# Same key as github.com/Sainan/alecaframe-inventory-parser. It's only as fresh as AlecaFrame's last sync.

ALECA_DAT_FILE = os.path.join(os.environ.get("LOCALAPPDATA", ""), "AlecaFrame", "lastData.dat")
_ALECA_DAT_KEY = b"LEO-ALEC\tEO-ALEC"
_ALECA_DAT_IV = b"12FGB36-LE3-q=9\x00"
MY_PARTS_FILE = os.path.join(HERE, "reliquary_my_parts.json")      # prime parts you have, from lastData.dat
DE_RELICS_FILE = os.path.join(HERE, "reliquary_de_relics.json")    # relic names by game path (DE's export)
DE_EXPORT_INDEX = "https://origin.warframe.com/PublicExport/index_en.txt.lzma"
DE_EXPORT_FILE = "http://content.warframe.com/PublicExport/Manifest/{name}"
REFINE_BY_TIER = {"Bronze": "Intact", "Silver": "Exceptional", "Gold": "Flawless", "Platinum": "Radiant"}


def aes_cbc_decrypt(data, key, iv):
    """AES-CBC with PKCS7 padding, by Windows' own crypto (bcrypt.dll) - Python has no AES built in.
    Raises OSError where that isn't there (not Windows) or the data doesn't decrypt."""
    import ctypes
    import ctypes.wintypes as wt
    try:
        bc = ctypes.WinDLL("bcrypt")
    except (AttributeError, OSError) as e:
        raise OSError(f"needs Windows ({e})") from None
    alg, hkey = wt.HANDLE(), wt.HANDLE()

    def ok(status, what):
        if status != 0:
            raise OSError(f"{what} failed (0x{status & 0xFFFFFFFF:08x})")
    ok(bc.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0), "open AES")
    try:
        mode = "ChainingModeCBC\0".encode("utf-16-le")
        ok(bc.BCryptSetProperty(alg, "ChainingMode", mode, len(mode), 0), "set CBC")
        ok(bc.BCryptGenerateSymmetricKey(alg, ctypes.byref(hkey), None, 0, ctypes.create_string_buffer(key, len(key)),
                                         len(key), 0), "key")
        try:
            out, n = ctypes.create_string_buffer(len(data)), wt.ULONG()
            ok(bc.BCryptDecrypt(hkey, ctypes.create_string_buffer(data, len(data)), len(data), None,
                                ctypes.create_string_buffer(iv, len(iv)), len(iv), out, len(data), ctypes.byref(n),
                                1), "decrypt")                                    # 1 = BCRYPT_BLOCK_PADDING
            return out.raw[:n.value]
        finally:
            bc.BCryptDestroyKey(hkey)
    finally:
        bc.BCryptCloseAlgorithmProvider(alg, 0)


def read_aleca_dat(path=None):
    """The inventory in AlecaFrame's lastData.dat (DE's inventory JSON as a dict). Raises OSError / ValueError."""
    with open(path or ALECA_DAT_FILE, "rb") as f:
        raw = f.read()
    data = json.loads(aes_cbc_decrypt(raw, _ALECA_DAT_KEY, _ALECA_DAT_IV).decode("utf-8-sig"))
    if isinstance(data, dict) and isinstance(data.get("InventoryJson"), str):     # some versions wrap it
        data = json.loads(data["InventoryJson"])
    if not isinstance(data, dict) or not isinstance(data.get("MiscItems"), list):
        raise ValueError("lastData.dat doesn't hold an inventory")
    return data


def _lzma_alone(b):
    """DE's .lzma files: the old 'alone' format, which Python's lzma refuses as corrupt - decoded raw instead."""
    import lzma
    props, size = b[:5], int.from_bytes(b[5:13], "little")
    d = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[{
        "id": lzma.FILTER_LZMA1, "dict_size": int.from_bytes(props[1:5], "little"),
        "lc": props[0] % 9, "lp": (props[0] // 9) % 5, "pb": props[0] // 45}])
    return d.decompress(b[13:], max_length=-1 if size == 2 ** 64 - 1 else size)   # all ones: size not stored


def de_relic_names(max_age=DAY):
    """{game path (with refinement): 'Axi K14'} from DE's Public Export - names relics warframe.market doesn't
    list yet (a new prime's). Saved for a day; a stale copy (or {}) if it can't be had. Never raises."""
    saved = _read_json(DE_RELICS_FILE, {})
    if saved.get("names") and time.time() - saved.get("ts", 0) < max_age:
        return saved["names"]
    try:
        index = _lzma_alone(http_bytes(DE_EXPORT_INDEX)).decode("utf-8")
        name = next(l.strip() for l in index.splitlines() if l.startswith("ExportRelicArcane_en.json"))
        data = json.loads(http_bytes(DE_EXPORT_FILE.format(name=name), timeout=60).decode("utf-8", "replace"),
                          strict=False)
        names = {r["uniqueName"]: re.sub(r"\s+Relic$", "", r["name"]).strip()
                 for r in data.get("ExportRelicArcane") or []
                 if "/Projections/" in r.get("uniqueName", "") and r.get("name")}
        if names:
            _write_json(DE_RELICS_FILE, {"ts": time.time(), "names": names})
            return names
    except Exception as e:  # noqa: BLE001 - warframe.market's list still names almost every relic
        logger.info("DE relic names unavailable: %s", e)
    return saved.get("names") or {}


def aleca_dat_relics(inv, catalogue, de_names=None):
    """Relics in a lastData.dat inventory -> ({'Axi A1': total}, [(relic, refinement, qty)]) like
    fetch_aleca_relics; Requiem left out. Names from warframe.market's catalogue (gameRef), else DE's export.
    Also returns the game paths neither knew."""
    by_ref = {i.get("gameRef"): name_of(i) for i in catalogue if "relic" in (i.get("tags") or []) and i.get("gameRef")}
    totals, detail, unknown = {}, [], []
    for m in inv.get("MiscItems") or []:
        path, qty = m.get("ItemType") or "", int(m.get("ItemCount") or 0)
        if "/Projections/" not in path or qty <= 0:
            continue
        hit = re.match(r"(.*?)(Bronze|Silver|Gold|Platinum)$", path)
        base, ref = (hit.group(1), REFINE_BY_TIER[hit.group(2)]) if hit else (path, "Intact")
        name = by_ref.get(base) or (de_names or {}).get(path)
        if not name:
            unknown.append(path)
            continue
        relic = re.sub(r"\s+Relic$", "", name).strip()
        if relic.startswith("Requiem"):
            continue
        detail.append((relic, ref, qty))
        totals[relic] = totals.get(relic, 0) + qty
    return totals, detail, unknown


def aleca_dat_parts(inv, catalogue):
    """{prime part name: how many you have} from a lastData.dat inventory (parts and blueprints, not sets)."""
    by_ref = {i.get("gameRef"): i for i in catalogue if i.get("gameRef")}
    out = {}
    for coll in ("MiscItems", "Recipes"):
        for m in inv.get(coll) or []:
            item = by_ref.get(m.get("ItemType"))
            qty = int(m.get("ItemCount") or 0)
            if item and qty > 0 and is_prime_part(item, False):
                out[name_of(item)] = out.get(name_of(item), 0) + qty
    return out


def import_aleca_dat(catalogue, path=None, last_mtime=None):
    """
    Read lastData.dat if it changed since last_mtime: saves the prime parts you have (MY_PARTS_FILE) and returns
    {"mtime", "totals", "detail", "parts", "plat", "unknown"} for the relic list - or None if unchanged.
    Raises OSError / ValueError if it can't be read.
    """
    path = path or ALECA_DAT_FILE
    mtime = os.path.getmtime(path)
    if last_mtime and mtime <= last_mtime:
        return None
    inv = read_aleca_dat(path)
    totals, detail, unknown = aleca_dat_relics(inv, catalogue)
    if unknown:                                   # a relic warframe.market doesn't list yet: ask DE's export
        totals, detail, unknown = aleca_dat_relics(inv, catalogue, de_relic_names())
    if unknown:
        logger.info("lastData.dat: %d relic paths not known, e.g. %s", len(unknown), unknown[0])
    parts = aleca_dat_parts(inv, catalogue)
    plat = inv.get("PremiumCredits")
    _write_json(MY_PARTS_FILE, {"ts": mtime, "parts": parts, "plat": plat})
    return {"mtime": mtime, "totals": totals, "detail": detail, "parts": parts, "plat": plat, "unknown": unknown}


def my_parts():
    """{prime part name: how many you have}, from the last lastData.dat read ({} if never)."""
    return _read_json(MY_PARTS_FILE, {}).get("parts") or {}


# ---------- your rivens for sale (warframe.market auctions) ----------
# The v2 API has no auctions yet, so this uses the older v1 one: a user's auctions are public by username.

API_V1 = "https://api.warframe.market/v1"
RIVEN_MAX_LINKS = 5  # trade chat refuses messages with more than 5 riven links (found in game)
RIVENS_FILE = os.path.join(HERE, "reliquary_my_rivens.json")


def riven_name(weapon, suffix):
    """('Sobek', 'cronican') -> 'Sobek Cronican', as warframe.market shows it (and as it links in chat)."""
    suffix = (suffix or "").strip()
    return f"{weapon} {suffix[:1].upper()}{suffix[1:]}".strip()


RIVEN_ORDERS = ["Highest price first", "Lowest price first", "Name (A-Z)", "Weapon type"]


def sort_rivens(rivens, order=RIVEN_ORDERS[0]):
    """Rivens in the chosen order; ties go by name. Weapon type groups Melee, Pistol, Rifle... then by name."""
    name = lambda r: r["name"].lower()
    price = lambda r: r["price"] if r.get("price") is not None else 0
    keys = {RIVEN_ORDERS[0]: lambda r: (-price(r), name(r)),
            RIVEN_ORDERS[1]: lambda r: (price(r), name(r)),
            RIVEN_ORDERS[2]: name,
            RIVEN_ORDERS[3]: lambda r: ((r.get("type") or "~").lower(), name(r))}  # unknown type last
    return sorted(rivens, key=keys.get(order, keys[RIVEN_ORDERS[0]]))


def parse_rivens(reply, weapon_names):
    """
    Open riven auctions from /v1/profile/{user}/auctions -> [{'name', 'link', 'price', 'weapon', 'type'}],
    most expensive first. Price = buyout, or the starting price for auctions without one.
    weapon_names: slug -> {'name': 'Kuva Bramma', 'type': 'Shotgun'} (or just the name).
    """
    out = []
    for a in ((reply or {}).get("payload") or {}).get("auctions") or []:
        it = a.get("item") or {}
        if it.get("type") != "riven" or a.get("closed") or not a.get("visible", True):
            continue
        slug = it.get("weapon_url_name") or ""
        info = weapon_names.get(slug) or {}
        info = info if isinstance(info, dict) else {"name": info}
        weapon = info.get("name") or slug.replace("_", " ").title()
        name = riven_name(weapon, it.get("name"))
        price = a.get("buyout_price") if a.get("buyout_price") is not None else a.get("starting_price")
        out.append({"name": name, "link": f"[{name}]", "price": price, "weapon": weapon,
                    "type": info.get("type") or ""})
    return sort_rivens(out)


def riven_link(row):
    """'[Sobek Cronican] 500p' - the price goes with the link in riven messages."""
    return row["link"] + (f" {row['price']}p" if row.get("price") else "")


def fetch_my_rivens(user, platform):
    """Your open riven auctions on warframe.market (public, by username), saved to RIVENS_FILE."""
    user = user.strip()
    reply = http_json(f"{API_V1}/profile/{urllib.parse.quote(user)}/auctions",
                      {"Platform": platform, "Language": "en"})
    if reply is None:
        raise RuntimeError(f"Couldn't read rivens for '{user}' from warframe.market - check the name in "
                           "⚙ Settings (it's your warframe.market name, e.g. as in your profile link)")
    weapons = get("/riven/weapons", platform) or {}
    # riven weapons: slug -> display name and riven type ('rifle', 'melee', 'kitgun'...)
    names = {w["slug"]: {"name": name_of(w), "type": (w.get("rivenType") or "").replace("_", " ").title()}
             for w in weapons.get("data") or [] if w.get("slug")}
    rivens = parse_rivens(reply, names)
    _write_json(RIVENS_FILE, {"user": user, "platform": platform, "ts": time.time(), "rivens": rivens})
    logger.info("rivens for %s: %d open auctions", user, len(rivens))
    return rivens


# ---------- your other listings (warframe.market sell orders) ----------

LISTINGS_FILE = os.path.join(HERE, "reliquary_my_listings.json")
LISTING_SHOW = ["Everything", "Sets only", "Prime parts only", "Mods & arcanes"]
LISTING_TYPES = ["Any type", "Warframes", "Weapons", "Companions & other"]
LISTING_ORDERS = ["Highest price first", "Lowest price first", "Name (A-Z)", "Type"]
_TYPE_ORDER = {t: i for i, t in enumerate(LISTING_TYPES[1:] + ["Mods & arcanes"])}


def wfm_user_slug(user, platform):
    """
    Your warframe.market account's slug (e.g. 'tenno-1234' for 'tenno.'), which the orders API needs and
    which can't be worked out from the name. Tries the name itself, then the owner of your riven auctions.
    A profile link works too. Remembered in the settings, so this is looked up once.
    """
    text = user.strip().rstrip("/")
    if "/profile/" in text:
        text = text.split("/profile/")[-1]
    known = load_settings().get("wfm_slugs") or {}
    if text in known:
        return known[text]
    reply = get(f"/user/{urllib.parse.quote(text)}", platform)
    slug = ((reply or {}).get("data") or {}).get("slug")
    if not slug:
        auc = get_v1(f"/profile/{urllib.parse.quote(text)}/auctions", platform)
        auctions = ((auc or {}).get("payload") or {}).get("auctions") or []
        owner = auctions[0].get("owner") if auctions else None
        owner_id = owner if isinstance(owner, str) else (owner or {}).get("id")
        if owner_id:
            slug = ((get(f"/userId/{owner_id}", platform) or {}).get("data") or {}).get("slug")
    if not slug:
        raise RuntimeError(f"Couldn't find '{text}' on warframe.market - in ⚙ Settings, paste your warframe.market "
                           "profile link instead of the name")
    save_settings(wfm_slugs={**known, text: slug})
    return slug


def listing_kind(item):
    tags = set(item.get("tags") or [])
    if tags & {"mod", "arcane_enhancement"}:
        return "mod"
    if item.get("setRoot") or "set" in tags or item.get("slug", "").endswith("_set"):
        return "set"
    return "part" if "prime" in tags else "other"


def parse_listings(reply, catalogue):
    """Your visible sell orders (/v2/orders/user/{slug}) -> rows with name, link, price, quantity, rank, kind, type."""
    by_id = {i["id"]: i for i in catalogue if i.get("id")}
    rows = []
    for o in (reply or {}).get("data") or []:
        it = by_id.get(o.get("itemId"))
        if not it or o.get("type") != "sell" or not o.get("visible", True):
            continue
        name, kind, rank = name_of(it), listing_kind(it), o.get("rank")
        if kind == "set" and name.endswith(" Set"):
            link = f"[{name[:-len(' Set')]}]"             # sets aren't items in game: link the frame / weapon
        else:
            link = game_link(name) + (f" R{rank}" if rank else "")
        rows.append({"name": name, "link": link, "price": o.get("platinum"), "qty": o.get("quantity") or 1,
                     "rank": rank, "kind": kind, "slug": it.get("slug"),
                     "type": "Mods & arcanes" if kind == "mod" else item_type(it)})
    return sort_listings(rows)


def filter_listings(rows, show="Everything", ptype="Any type"):
    want = {"Sets only": "set", "Prime parts only": "part", "Mods & arcanes": "mod"}.get(show)
    return [r for r in rows if (want is None or r["kind"] == want)
            and (ptype == "Any type" or r["type"] == ptype or show == "Mods & arcanes")]


def sort_listings(rows, order=LISTING_ORDERS[0]):
    name = lambda r: r["name"].lower()
    price = lambda r: r["price"] or 0
    keys = {LISTING_ORDERS[0]: lambda r: (-price(r), name(r)), LISTING_ORDERS[1]: lambda r: (price(r), name(r)),
            LISTING_ORDERS[2]: name, LISTING_ORDERS[3]: lambda r: (_TYPE_ORDER.get(r["type"], 9), name(r))}
    return sorted(rows, key=keys.get(order, keys[LISTING_ORDERS[0]]))


def listing_link(row, with_price=True):
    """'[Volt Prime] 75p' (a set), '[Galvanized Hell] R10 65p'."""
    return row["link"] + (f" {row['price']}p" if with_price and row.get("price") else "")


def fetch_my_listings(user, platform, catalogue):
    """Your visible warframe.market sell orders (public), saved to LISTINGS_FILE."""
    slug = wfm_user_slug(user, platform)
    reply = get(f"/orders/user/{slug}", platform)
    if reply is None:
        raise RuntimeError(f"Couldn't read the listings of '{user}' from warframe.market")
    rows = parse_listings(reply, catalogue)
    _write_json(LISTINGS_FILE, {"user": user.strip(), "slug": slug, "platform": platform, "ts": time.time(),
                                "items": rows})
    logger.info("listings for %s (%s): %d sell orders", user, slug, len(rows))
    return rows


def load_my_listings():
    return _read_json(LISTINGS_FILE, {})


def load_my_rivens():
    return _read_json(RIVENS_FILE, {})


# Relics in game paths carry their refinement as a suffix: .../T3VoidProjectionWukongPrimeCBronze
REFINE_SUFFIX = {"Bronze": "Intact", "Silver": "Exceptional", "Gold": "Flawless", "Platinum": "Radiant"}
_REFINE_RE = re.compile(r"(Bronze|Silver|Gold|Platinum)$")


def split_refinement(path):
    """Relic game path -> (path without the refinement suffix, refinement or None). Other paths unchanged."""
    if "/Projections/" in (path or ""):
        m = _REFINE_RE.search(path)
        if m:
            return path[:m.start()], REFINE_SUFFIX[m.group(1)]
    return path, None


def item_label(path, names=None):
    """
    Trade item -> readable name. `names` maps game paths to warframe.market names (from its catalogue's
    gameRef; relics match whatever their refinement suffix); otherwise the last path segment is split up:
    .../PanderoPrimeReceiver -> Pandero Prime Receiver.
    """
    if path == PLAT_PATH:
        return "Platinum"
    if names:
        base, state = split_refinement(path)
        name = names.get(path) or names.get(base)
        if name:
            return name + (f" ({state})" if state and state != "Intact" else "")
    last = path.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", last) or path


def parse_trades(raw_trades):
    """
    AlecaFrame trades -> [{"ts", "user", "plat_in", "plat_out", "gave": [(path, count)], "got": [(path, count)]}].
    tx = what you gave, rx = what you received; platinum appears as /AF_Special/Platinum with its amount.
    user = who the trade was with (None in stats saved before Reliquary kept it - filled in on the next sync).
    """
    out = []
    for t in raw_trades or []:
        try:
            ts = parse_ts(t["ts"])
        except (KeyError, ValueError, TypeError):
            continue
        gave = [(i.get("name", "?"), i.get("cnt") or 1) for i in t.get("tx") or []]
        got = [(i.get("name", "?"), i.get("cnt") or 1) for i in t.get("rx") or []]
        user = t.get("user")
        out.append({"ts": ts, "user": user.strip() if isinstance(user, str) and user.strip() else None,
                    "plat_in": sum(c for n, c in got if n == PLAT_PATH),
                    "plat_out": sum(c for n, c in gave if n == PLAT_PATH), "gave": gave, "got": got})
    out.sort(key=lambda t: t["ts"])
    return out


TRADE_GROUP_GAP = 30 * 60  # trades with the same person no more than 30 min apart count as one deal


def group_trades(trades, gap=TRADE_GROUP_GAP):
    """
    Trades (oldest first) -> groups (lists of trades, oldest first, groups in order of their first trade):
    several trades with the same person, each within `gap` seconds of the one before, are one group -
    e.g. 12 relics bought from someone in two trades of 6. Trades with no known person stay on their own.
    """
    groups, open_by_user = [], {}
    for t in sorted(trades, key=lambda t: t["ts"]):
        g = open_by_user.get(t.get("user")) if t.get("user") else None
        if g is not None and t["ts"] - g[-1]["ts"] <= gap:
            g.append(t)
            continue
        g = [t]
        groups.append(g)
        if t.get("user"):
            open_by_user[t["user"]] = g
    return groups


def merge_trades(group):
    """One trade with everything from several: plat added up, items added up per kind (first-seen order)."""
    def add(key):
        total = {}
        for t in group:
            for path, cnt in t[key]:
                total[path] = total.get(path, 0) + cnt
        return list(total.items())
    return {"ts": group[-1]["ts"], "ts_first": group[0]["ts"], "user": group[0].get("user"),
            "plat_in": sum(t["plat_in"] for t in group), "plat_out": sum(t["plat_out"] for t in group),
            "gave": add("gave"), "got": add("got"), "count": len(group)}


def trade_summary(trades, since=None):
    """{"count", "earned", "spent", "net"} plat over the trades since `since`."""
    ts = [t for t in trades if since is None or t["ts"] >= since]
    earned, spent = sum(t["plat_in"] for t in ts), sum(t["plat_out"] for t in ts)
    return {"count": len(ts), "earned": earned, "spent": spent, "net": earned - spent}


def value_trade(trade, value_of):
    """
    How good was a trade, at today's prices? value_of(game path) -> plat per item, or None if unknown.
    Platinum counts at face value. Returns {"gave", "got", "deal" (got - gave), "unknown": [paths]};
    deal is None when anything in the trade couldn't be valued (better blank than wrong).
    """
    unknown = []

    def side(items):
        total = 0.0
        for path, cnt in items:
            v = 1.0 if path == PLAT_PATH else value_of(path)
            if v is None:
                unknown.append(path)
            else:
                total += v * cnt
        return total

    gave, got = side(trade["gave"]), side(trade["got"])
    return {"gave": gave, "got": got, "deal": None if unknown else got - gave, "unknown": unknown}


# Relic buys are rated mainly by the best part's price vs what you paid per relic (plus a third from the
# average per crack - deal_value). Tuned from
# "6 relics for 18p (3p each): best part 15p or less = bad, 25p+ = good, 35p+ = great" and scaled
# to the price actually paid, so a 25p best part is good at 3p each but not at 6p.
DEAL_LEVELS = ["Bad", "OK", "Good", "Great"]
DEAL_REF_PAID = 3                       # plat per relic the steps below are written for
DEAL_BEST_STEPS = (14, 24, 33)          # best part at that price: <=14 Bad, OK, 24+ Good, 33+ Great
#                                         (in Steady prices; you set 15/25/35 in Typical sell prices,
#                                          which run ~6% higher for 12-45p parts)
DEAL_BEST_WEIGHT = 2 / 3                # the best part counts 2/3, how good the rest of the relic is 1/3
# What a relic's average per crack (Radiant, or Intact if higher) normally is for its best part's price:
# 3.76 + 0.136 x best part. Fitted on 726 relics' Steady prices (Dec 2026) - so a typical relic scores
# exactly its best part and Pay up to doesn't creep up overall.
DEAL_NORMAL_AVG = (3.76, 0.136)


def deal_value(best, avg_intact=None, avg_radiant=None):
    """
    A relic's worth for rating a buy, in 'best part' plat. Mostly its best part; a third depends on
    how its average per crack compares with a typical relic with that best part. Two good parts, or a
    good common that drops often even Intact -> above average -> worth more. One good part and junk ->
    a bit less. A typical relic -> exactly its best part. Just the best part if the average isn't known.
    """
    if best is None:
        return None
    avg = max((x for x in (avg_radiant, avg_intact) if x is not None), default=None)
    if avg is None:
        return best
    normal = max(DEAL_NORMAL_AVG[0] + DEAL_NORMAL_AVG[1] * best, 0.5)
    return best * (DEAL_BEST_WEIGHT + (1 - DEAL_BEST_WEIGHT) * avg / normal)


def rate_relic_buy(paid_each, best, avg_intact=None, avg_radiant=None):
    """
    'Bad' / 'OK' / 'Good' / 'Great' for relics bought at `paid_each` plat per relic, or None if unknown.
    deal_value (mostly the best part, a third the average per crack) scaled by what you paid; one level
    lower if the average per crack (Radiant, or Intact if higher) is below what you paid, since you'd
    lose plat on average.
    """
    if paid_each is None or best is None:
        return None
    if paid_each <= 0:
        return DEAL_LEVELS[-1]
    bad, good, great = (x * paid_each for x in DEAL_BEST_STEPS)  # thresholds at this price
    scaled = deal_value(best, avg_intact, avg_radiant) * DEAL_REF_PAID
    level = 0 if scaled <= bad else 3 if scaled >= great else 2 if scaled >= good else 1
    avg = max((x for x in (avg_radiant, avg_intact) if x is not None), default=None)
    if avg is not None and avg < paid_each:
        level -= 1
    return DEAL_LEVELS[max(0, level)]


def weighted_best(relics):
    """[(best part price, how many of that relic)] -> best part averaged by count, for rating a trade
    with several kinds of relic: 1 Neo N20 + 5 Meso P7 counts the N20's part once, not six times."""
    n = sum(c for _p, c in relics)
    if not n or any(p is None for p, _c in relics):
        return None
    return sum(p * c for p, c in relics) / n


def max_pay(best, avg_intact=None, avg_radiant=None, level="Good"):
    """Most plat per relic you could pay and still have a `level` ('Good' or 'Great') deal; None if unknown."""
    if best is None:
        return None
    step = DEAL_BEST_STEPS[DEAL_LEVELS.index(level) - 1]
    pay = deal_value(best, avg_intact, avg_radiant) * DEAL_REF_PAID / step
    avg = max((x for x in (avg_radiant, avg_intact) if x is not None), default=None)
    return pay if avg is None else min(pay, avg)


def pay_text(per_relic, lot=6):
    """3.2 -> '3p (19p for 6)': whole plat, since trades are in whole plat."""
    if per_relic is None:
        return "?"
    if per_relic < 1:
        return f"<1p ({int(per_relic * lot)}p for {lot})" if per_relic * lot >= 1 else "<1p"
    return f"{int(per_relic)}p ({int(per_relic * lot)}p for {lot})"


def parse_stats(data):
    """
    AlecaFrame's /stats/public reply ->
      {"points": [{"ts": epoch, <field>: value|None, ...}], "trades": [...], "last_update": epoch|None}
    """
    points = []
    for p in (data or {}).get("generalDataPoints") or []:
        try:
            ts = parse_ts(p["ts"])
        except (KeyError, ValueError, TypeError):
            continue
        points.append({"ts": ts, **{k: p.get(k) for k, _l, _t in STAT_FIELDS}})
    points.sort(key=lambda p: p["ts"])
    last = (data or {}).get("lastUpdate")
    try:
        last = parse_ts(last) if last else None
    except ValueError:
        last = None
    return {"points": points, "trades": parse_trades((data or {}).get("trades")), "last_update": last}


OWN_POINTS_MAX = 5000  # Reliquary's own snapshots kept (15-min syncs: ~7 weeks of continuous play)


def fetch_aleca_stats(token):
    """
    Download AlecaFrame's stats history and save it (reliquary_stats.json). Returns the parsed stats.
    AlecaFrame keeps about one point a day, so every sync also saves a snapshot of the latest values with
    the time AlecaFrame last updated them ("own_points") - more syncs, more detail within a day.
    """
    url = ALECA_STATS_URL.replace("{token}", urllib.parse.quote(token.strip(), safe=""))
    try:
        raw = http_bytes(url)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("AlecaFrame didn't accept the token for stats - make a new public link in "
                               "AlecaFrame (Stats > Create Public Link) with the stats boxes ticked.")
        raise RuntimeError(f"AlecaFrame stats request failed: HTTP {e.code}")
    stats = parse_stats(json.loads(raw))
    stats["fetched"] = time.time()
    with _file_lock:
        own = load_stats().get("own_points") or []
        if stats["points"]:
            latest = stats["points"][-1]
            snap = {**latest, "ts": stats["last_update"] or latest["ts"]}
            fields = [k for k, _l, _t in STAT_FIELDS]
            prev = own[-1] if own else None
            if not prev or (snap["ts"] > prev["ts"] and any(snap.get(f) != prev.get(f) for f in fields)):
                own.append(snap)   # only when something changed since the last snapshot
        stats["own_points"] = own[-OWN_POINTS_MAX:]
        _write_json(STATS_FILE, stats)
    logger.info("AlecaFrame stats: %d data points, %d own snapshots, %d trades",
                len(stats["points"]), len(stats["own_points"]), len(stats["trades"]))
    return stats


def load_stats():
    return _read_json(STATS_FILE, {"points": [], "trades": [], "own_points": [], "last_update": None,
                                   "fetched": None})


def merged_points(stats):
    """AlecaFrame's daily points plus Reliquary's own snapshots, in time order (near-duplicates dropped)."""
    af = stats.get("points") or []
    af_ts = [p["ts"] for p in af]
    extra = [p for p in stats.get("own_points") or [] if all(abs(p["ts"] - t) > 120 for t in af_ts)]
    return sorted(af + extra, key=lambda p: p["ts"])


def stat_series(points, key, since=None):
    """[(ts, value)] for one field, skipping points where AlecaFrame had no value (e.g. early Vitus)."""
    return [(p["ts"], p[key]) for p in points
            if p.get(key) is not None and (since is None or p["ts"] >= since)]


def stat_summary(series, kind):
    """
    balance: {"now", "start", "gained" (all increases added up), "used" (all decreases), "net"}
    count:   {"total", "per_point" (average), "points"}
    """
    if not series:
        return None
    vals = [v for _t, v in series]
    if kind == "count":
        return {"total": sum(vals), "per_point": sum(vals) / len(vals), "points": len(vals)}
    deltas = [b - a for a, b in zip(vals, vals[1:])]
    return {"now": vals[-1], "start": vals[0], "gained": sum(d for d in deltas if d > 0),
            "used": -sum(d for d in deltas if d < 0), "net": vals[-1] - vals[0]}


def owned_part_names(owned, contents):
    """norm() names of every part inside the relics you own (what we need prices for)."""
    names = set()
    for relic in owned:
        for state in (contents.get(relic) or {}).values():
            names.update(norm(n) for n in state)
    return names


def expected_value(chances, price_of):
    """
    Average plat per crack: sum of (drop chance x price) over the relic's rewards.
    chances: {item name: chance %}; price_of(name) -> price or None (untradable/unknown count as 0).
    """
    return round(sum(c / 100 * (price_of(n) or 0) for n, c in chances.items()), 1)


def relic_report(owned, contents, catalogue, platform, by, threshold, cache=None):
    """
    One row per owned relic, with its most valuable part (by the chosen price) and the
    average plat per crack (expected value) at Intact and Radiant.
    Uses the price cache, so run scan(..., only_names=owned_part_names(...)) first.
    Parts the scan skipped are known to be well under the threshold, so they can't
    make a relic qualify - their (older) saved price is still used.
    cache: an in-memory price cache to use instead of reading the file (for live updates).
    """
    cache = load_cache(platform) if cache is None else cache
    vmap = relic_vaulted_map(catalogue)
    slug_by_norm = {norm(name_of(i)): i["slug"] for i in catalogue if is_prime_part(i, False)}
    ducats_by_slug = {i["slug"]: i.get("ducats") for i in catalogue}
    now = time.time()
    # parts Varzia sells right now (in a Resurgence relic) and in no relic that still drops
    in_varzia, farmable = set(), set()
    for relic, states in contents.items():
        v = vmap.get(relic.lower())
        if v in (RESURGENCE, False):
            names = {norm(n) for st in states.values() for n in st}
            (in_varzia if v == RESURGENCE else farmable).update(names)
    in_varzia -= farmable

    def entry(name):
        slug = slug_by_norm.get(norm(name))
        return slug, (cache.get(slug) if slug else None)

    def price_of(name):
        e = entry(name)[1]
        return e.get(by) if e else None

    rows = []
    for relic, qty in owned.items():
        states = contents.get(relic)
        if not states:
            rows.append({"relic": relic, "qty": qty, "known": False, "best": None, "price": None,
                         "rarity": "", "vaulted": vmap.get(relic.lower()), "qualifies": False, "parts": [],
                         "outlook": ("", "", ""),
                         "ev_intact": None, "ev_radiant": None, "thin": False, "ev_thin": False})
            continue
        intact = states.get("Intact") or next(iter(states.values()))
        radiant = states.get("Radiant") or {}
        parts = []
        for item_name, chance in intact.items():
            slug, e = entry(item_name)
            parts.append({
                "name": item_name,
                "rarity": rarity_from_intact(chance),
                "price": e.get(by) if e else None,
                "thin": bool(e) and is_thin(e, by),
                "age_min": round((now - entry_ts(e, by)) / 60) if entry_ts(e, by) else None,
                "tradable": slug is not None,  # Forma etc. aren't on the market
                "slug": slug,
                "ducats": ducats_by_slug.get(slug),
                "intact": chance,
                "radiant": radiant.get(item_name),
                "outlook": outlook(e, RESURGENCE if norm(item_name) in in_varzia else None),
            })
        parts.sort(key=lambda p: (p["price"] is not None, p["price"] or 0), reverse=True)
        best = parts[0] if parts and parts[0]["price"] is not None else None
        rows.append({
            "relic": relic, "qty": qty, "known": True,
            "best": best["name"] if best else None,
            "price": best["price"] if best else None,
            "rarity": best["rarity"] if best else "",
            "thin": bool(best and best["thin"]),
            # the average uses every part's price, so flag it if any of them was thin or unknown
            "ev_thin": any(p["tradable"] and (p["thin"] or p["price"] is None) for p in parts),
            "age_min": best["age_min"] if best else None,
            "outlook": best["outlook"] if best else ("", "", ""),
            "vaulted": vmap.get(relic.lower()),
            "qualifies": bool(best and best["price"] >= threshold),
            "parts": parts,
            "ev_intact": expected_value(intact, price_of),
            "ev_radiant": expected_value(radiant, price_of) if radiant else None,
            "ev_by": {ref: expected_value(st, price_of) for ref, st in states.items() if st},  # each refinement
        })
    rows.sort(key=lambda r: (r["price"] is not None, r["price"] or 0), reverse=True)
    return rows


TIER_ORDER = {"Lith": 0, "Meso": 1, "Neo": 2, "Axi": 3, "Requiem": 4}

# ---------- relic runs (host messages from recruiting chat) ----------
RUN_REFINEMENTS = ["Intact", "Exceptional", "Flawless", "Radiant"]
TRACES = {"Intact": 0, "Exceptional": 25, "Flawless": 50, "Radiant": 100}   # void traces to refine from Intact
_REF_WORDS = {"intact": "Intact", "int": "Intact", "exceptional": "Exceptional", "exc": "Exceptional",
              "flawless": "Flawless", "flaw": "Flawless", "fla": "Flawless", "radiant": "Radiant", "rad": "Radiant",
              "rads": "Radiant", "radshare": "Radiant"}
_RUN_RELIC = re.compile(r"\b(lith|meso|neo|axi|requiem)\s+([a-z]\d{1,2})\b", re.I)


_RUN_METHOD = re.compile(r"\b(\d)\s*b\s*(\d)\s*([rfei](?:\s*/\s*[rfei])*)?\b", re.I)   # 4b4, 4b4r (r = Radiant), 2b2f/r (either)
_METHOD_REF = {"r": "Radiant", "f": "Flawless", "e": "Exceptional", "i": "Intact"}
_NOT_PRIMES = set(_REF_WORDS) | {"host", "hosts", "hosting", "cycle", "cycles", "cyc", "runs", "run", "relic",
                                 "relics", "prime", "lf", "lfm", "need", "any", "all", "with", "for", "and", "the"}


# Recruiting chat in game: '[Name:] H [Axi A10 Relic] rad 3/4' (H = hosting) or 'LF [Axi C11 Relic] int'
# (looking for a squad). A leading '*', '-' or '•' from a list is fine.
_RECRUIT = re.compile(r"^[\s*•-]*(?:([^\s:\[\]]+)\s*:\s*)?(H|LF|LFG|LFM)\b\s*:?\s*", re.I)


_RUN_TRACES = re.compile(r"@?\btraces?\s+(lith|meso|neo|axi|requiem)\b", re.I)   # a traces farm, any relic


def is_run_line(line):
    """A host's message (a relic, a method like 4b4, 'Traces Lith' or 'hosts') - not a list of Primes."""
    return bool(_RUN_RELIC.search(line) or _RUN_METHOD.search(line) or _RUN_TRACES.search(line)
                or re.search(r"\bhosts?\b", line, re.I))


def _run_info(text):
    """Method, refinement, cycles and slots named in part of a host message (None when missing)."""
    rest = _RUN_RELIC.sub(" ", text)
    method = _RUN_METHOD.search(rest)
    refs = [_METHOD_REF[c] for c in re.findall(r"[rfei]", (method.group(3) or "").lower())] if method else []
    words = re.findall(r"[a-z]+", _RUN_METHOD.sub(" ", rest), re.I)
    refs = sorted(set(refs or [_REF_WORDS[w.lower()] for w in words if w.lower() in _REF_WORDS]),
                  key=RUN_REFINEMENTS.index)               # 'Flawless or Radiant' -> both
    cycles = re.search(r"(\d+\s*\+?)\s*(?:cycles?|cyc|runs?)\b", rest, re.I)
    slots = re.search(r"\b([0-4])\s*/\s*4\b", rest)
    return {"refinement": refs[0] if refs else None, "refinements": refs or None, "method": f"{method.group(1)}b{method.group(2)}" if method else None,
            "cycles": cycles.group(1).replace(" ", "") if cycles else None,
            "cycles_n": int(re.sub(r"\D", "", cycles.group(1))) if cycles else None,
            "slots": f"{slots.group(1)}/4" if slots else None}


def parse_runs(text, primes=None):
    """
    Host messages, one per line -> runs:
      ':Gem:-Mira hosts: Axi B10 4b4 Radiant (20+ Cycles) 3/4'
      -> {"host": "Mira", "relic": "Axi B10", "refinement": "Radiant", "method": "4b4",
          "cycles": "20+", "cycles_n": 20, "slots": "3/4", "full": False, "prime": None, "line": ...}
    A message can name several relics ('Neo H5, Axi B10 4b4r') - one run each - and, given `primes`
    (prime_names), Primes too ('Hydroid'): a run with "prime": "Hydroid" and no relic, for expand_prime_runs.
    4b4r / 4b4f... = method + refinement. ' / ' splits a line into parts with their own method
    ('Lith S17 4b4r / Neo S19 2b2f'); a Prime next to a relic ('Nidus Lith S17') is a label, not a run.
    A traces farm ('Traces Lith 4b4 Intact', '@Traces Lith') is a run with "traces": "Lith" and no relic:
    any relic of that era will do.
    In-game recruiting chat works too: 'Name: H [Axi A10 Relic] rad 3/4' (H = hosting) or 'LF [Axi C11 Relic]
    int' (looking for squad, shown as 'Name (LF)'); no squad size means just them: 1/4.
    Missing bits are None (refinement too: then any refinement counts).
    """
    runs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or not is_run_line(line):
            continue
        host = re.match(r"^(.*?)\s*\bhosts?\b\s*:?", line, re.I)
        recruit = None if host else _RECRUIT.match(line)       # in-game: 'Name: H [Axi A10 Relic] rad 3/4'
        body = line[(host or recruit).end():] if (host or recruit) else line
        if recruit:
            name = (recruit.group(1) or "").strip()
            host = f"{name} (LF)".strip() if recruit.group(2).upper().startswith("LF") else name
        else:
            host = re.sub(r":[^:\s]+:", "", host.group(1)).strip(" -:|>*") if host else ""   # :Gem: emoji
        line_info = _run_info(body)                           # the whole line: the default for each part
        if recruit and line_info["slots"] is None:
            line_info["slots"] = "1/4"                        # no squad size given: just them (LF too)
        for part in re.split(r"\s+/\s+(?![0-4]\b)|\s*\|\s*", body):   # 'Lith S17 4b4r / Neo S19 2b2f'
            info = {k: v if v is not None else line_info[k] for k, v in _run_info(part).items()}
            base = {"line": line, "host": host, **info, "full": info["slots"] == "4/4", "traces": None}
            traces = _RUN_TRACES.search(part)                 # 'Mira hosts: @Traces Lith 4b4 Intact 1/4'
            if traces:
                runs.append({**base, "relic": None, "prime": None, "traces": traces.group(1).capitalize()})
                continue
            relics, named = [], []
            for chunk in part.split(","):                     # 'Nidus/Saryn Lith S17': labels, not runs
                found = [f"{m.group(1).capitalize()} {m.group(2).upper()}" for m in _RUN_RELIC.finditer(chunk)]
                relics += found
                if primes and not found:
                    words = re.findall(r"[a-z]+", _RUN_METHOD.sub(" ", chunk), re.I)
                    named += match_primes(" , ".join(w for w in words
                                                     if w.lower() not in _NOT_PRIMES and len(w) >= 3), primes)[0]
            runs += [{**base, "relic": r, "prime": None} for r in dict.fromkeys(relics)]
            runs += [{**base, "relic": None, "prime": p} for p in dict.fromkeys(named)]
    return runs


def expand_prime_runs(runs, contents):
    """A run for a Prime ('Hydroid') -> one run per relic that drops its parts ("prime" kept, to show)."""
    out = []
    for run in runs:
        if run["relic"] or not run.get("prime"):
            out.append(run)
            continue
        head = f"{run['prime']} Prime "
        for relic in sorted((r for r, st in contents.items()
                             if any(p.startswith(head) for p in (st.get("Intact") or {}))), key=relic_sort_key):
            out.append({**run, "relic": relic})
    return out


def prime_names(contents):
    """Every Prime in the drop tables by its base name: 'Vauban', 'Boar', 'Nekros'..."""
    return sorted({p.split(" Prime ")[0] for st in contents.values() for p in (st.get("Intact") or {})
                   if " Prime " in p})


def match_primes(text, names):
    """
    'Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis' -> (["Vauban", "Limbo", ...], unknown).
    Each word or short form matches a Prime's name exactly, or the start of exactly one name ('Nek' -> Nekros).
    """
    found, unknown = [], []
    by_lower = {n.lower(): n for n in names}
    for tok in re.split(r"\s*(?:,|&|/|\+|;|\band\b|\n)\s*", text, flags=re.I):
        tok = re.sub(r"\b(?:prime|primes|relics?|parts?)\b", "", tok, flags=re.I).strip(" .:-*").lower()
        if not tok:
            continue
        hit = by_lower.get(tok)
        if not hit:
            starts = [n for n in names if n.lower().startswith(tok)]
            hit = starts[0] if len(starts) == 1 else None
        if hit and hit not in found:
            found.append(hit)
        elif not hit:
            unknown.append(tok)
    return found, unknown


def relics_for_primes(primes, contents, ducats, owned=None, vaulted=None, min_ducats=0):
    """
    Relics that drop parts of these Primes worth at least min_ducats (65 / 100 for ducat runs):
    [{"relic", "own", "parts": [(part, ducats, intact chance)], "ducats": best of them, "vaulted"}],
    the ones you own first, then most ducats, then by name.
    """
    owned, vaulted = owned or {}, vaulted or {}
    heads = tuple(f"{p} Prime " for p in primes)
    rows = []
    for relic, states in contents.items():
        intact = states.get("Intact") or {}
        parts = [(part, ducats.get(part), ch) for part, ch in intact.items()
                 if part.startswith(heads) and (ducats.get(part) or 0) >= min_ducats]
        if parts:
            parts.sort(key=lambda x: -(x[1] or 0))
            rows.append({"relic": relic, "own": owned.get(relic, 0), "parts": parts,
                         "ducats": parts[0][1], "vaulted": vaulted.get(relic.lower())})
    rows.sort(key=lambda r: (-bool(r["own"]), -(r["ducats"] or 0), relic_sort_key(r["relic"])))
    return rows


def run_missions(run):
    """Missions a run takes: a cycle ends when everyone has used their relic, so 4b4 = 1 mission per cycle,
    2b2 = 2, 1b1 = 4. -> '40', '20+' style text, 'N per cycle' if the cycles aren't given, '' if unknown."""
    m = re.match(r"(\d)b\d", run.get("method") or "")
    if not m or not 1 <= int(m.group(1)) <= 4:
        return ""
    per = 4 // int(m.group(1))
    if not run.get("cycles_n"):
        return f"{per} per cycle"
    return f"{run['cycles_n'] * per}" + ("+" if "+" in (run.get("cycles") or "") else "")


def relics_with_part(part, contents, exclude=None, owned=None, vaulted=None):
    """
    Other relics that drop `part`: [{"relic", "own", "intact", "radiant", "vaulted"}], the ones you own
    first (most first), then ones still dropping, then the rest - by name.
    """
    owned, vaulted = owned or {}, vaulted or {}
    out = []
    for relic, states in contents.items():
        intact = states.get("Intact") or {}
        if relic == exclude or part not in intact:
            continue
        out.append({"relic": relic, "own": owned.get(relic, 0), "intact": intact[part],
                    "radiant": (states.get("Radiant") or {}).get(part), "vaulted": vaulted.get(relic.lower())})
    out.sort(key=lambda r: (-r["own"], r["vaulted"] is not False, relic_sort_key(r["relic"])))
    return out


def plan_run(run, have):
    """
    What you can bring to a run. have = {refinement: count} of that relic (My Relics).
    -> {"status": ready|refine|short|higher|none, "text": "...", "at": count at the run's refinement,
        "refine": how many to refine, "traces": void traces that takes}
    You need one relic per cycle: not enough for every cycle (even refining) = short, you wouldn't run it. A refinement can only go up, so lower
    ones can be refined to the run's (cheapest first: the highest of them); higher ones don't count.
    """
    ref, need = run["refinement"], run["cycles_n"] or 1
    ok = run.get("refinements") or ([ref] if ref else [])   # 2b2f/r: Flawless or Radiant both count
    if ref is None:                                   # no refinement in the message: anything you have
        at = sum(have.values())
        out = {"at": at, "refine": 0, "traces": 0}
        return {**out, "status": "ready" if at >= need else "short" if at else "none",
                "text": (f"Ready - {at} relics" if at >= need else
                         f"Not enough - {at} relics for {run['cycles']} cycles" if at else "Don't own")}
    i = RUN_REFINEMENTS.index(ref)                    # the lowest it takes: lower ones refine to it
    at = sum(have.get(r, 0) for r in ok)
    lower = [(r, have.get(r, 0)) for r in reversed(RUN_REFINEMENTS[:i]) if have.get(r, 0)]
    higher = sum(have.get(r, 0) for r in RUN_REFINEMENTS[RUN_REFINEMENTS.index(ok[-1]) + 1:])
    label = "/".join(ok)
    refine, traces, short = 0, 0, max(0, need - at)
    for r, n in lower:                                # Flawless -> Radiant is cheaper than Intact -> Radiant
        k = min(n, short - refine)
        refine += k
        traces += k * (TRACES[ref] - TRACES[r])
    out = {"at": at, "refine": refine, "traces": traces}
    cyc = run["cycles"] or str(need)
    if at >= need:
        return {**out, "status": "ready", "text": f"Ready - {at} {label}"}
    if at + refine < need and (at or refine):         # can't do every cycle: you wouldn't run it
        return {**out, "status": "short", "text": f"Not enough - {at + refine} relics for {cyc} cycles"
                + (f" ({at} {label} + {refine} to refine)" if refine and at else "")}
    if refine:
        lead = f"{at} {label} + " if at else ""
        return {**out, "status": "refine", "text": f"{lead}refine {refine} to {ref}: {traces} traces"}
    if higher:
        return {**out, "status": "higher", "text": f"Only higher refinement ({higher}) - can't refine down"}
    return {**out, "status": "none", "text": "Don't own"}


def relic_sort_key(name):
    tier, _, code = name.partition(" ")
    m = re.match(r"([A-Za-z]*)(\d*)", code)
    return TIER_ORDER.get(tier, 9), m.group(1).upper(), int(m.group(2) or 0)


def relic_item_matches(query, contents):
    """
    {relic: [part names]} for relics containing a part whose name has every word of the query,
    e.g. "chroma" -> every relic with a Chroma Prime part, "chroma systems" -> just the Systems ones.
    A tier word narrows it: "axi chroma" -> only Axi relics. Relic codes are ignored here.
    """
    words = [w.lower() for w in re.findall(r"[a-z0-9&']+", query, re.I)]
    tiers = {w.capitalize() for w in words if w.capitalize() in TIER_ORDER}
    words = [w for w in words if w.capitalize() not in TIER_ORDER and w not in ("relic", "relics")]
    if not words or all(len(w) < 3 for w in words):  # "c" alone would match half the game
        return {}
    out = {}
    for relic, states in contents.items():
        if tiers and relic.partition(" ")[0] not in tiers:
            continue
        names = (states.get("Intact") or next(iter(states.values()), {})).keys()
        hits = [n for n in names if all(w in n.lower() for w in words)]
        if hits:
            out[relic] = sorted(hits)
    return out


def find_relics(query, contents):
    """
    Relics matching a search, in Lith -> Axi order.
      "c6"            -> every tier's C6 (Lith C6, Meso C6, ...)
      "axi c6"        -> just Axi C6
      "c6, a1  neo v9" -> several at once (commas or spaces)
      "c1"            -> exact code first; if no relic is called C1, codes starting with it (C10, C11...)
      "chroma"        -> no relic code in the search, so: every relic with a Chroma Prime part
      "axi chroma"    -> the same, Axi relics only
    """
    known = list(contents)
    found = []

    def add(names):
        for n in names:
            if n not in found:
                found.append(n)

    q = query.strip()
    for m in RELIC_RE.finditer(q):  # full names like "Axi C6"
        add([n for n in known if n.lower() == f"{m.group(1)} {m.group(2)}".lower()])
    q = RELIC_RE.sub(" ", q)
    for word in re.findall(r"[a-z0-9]+", q, re.I):
        if not re.fullmatch(r"[a-z]{1,2}\d{1,2}", word, re.I):  # skip "relic", "x3", stray letters...
            continue
        tok = word.upper()
        exact = [n for n in known if n.partition(" ")[2].upper() == tok]
        add(exact or [n for n in known if n.partition(" ")[2].upper().startswith(tok)])
    if not found:  # no relic codes: search part / frame / weapon names instead
        add(relic_item_matches(query, contents))
    return sorted(found, key=relic_sort_key)


def lookup_relics(names, contents, catalogue, platform, by, reuse_min, owned=None,
                  on_update=None, stop=None):
    """
    Relic Lookup: report on `names` right away from saved prices, then refresh any price older than
    `reuse_min` minutes live, calling on_update(rows, done, total) after each one arrives.
    Every part is refreshed if stale - cheap ones too, since they make up most of the average per crack.
    Returns the final rows. Raises Stopped if `stop` is set (rows shown so far stay valid).
    """
    owned = {n: (owned or {}).get(n, 0) for n in names}
    on_update = on_update or (lambda rows, done, total: None)
    wanted = owned_part_names(owned, contents)
    parts = [i for i in catalogue if is_prime_part(i, False) and norm(name_of(i)) in wanted]
    cache = load_cache(platform)
    now = time.time()
    stale = [i for i in parts if decide(cache.get(i["slug"]), by, 0, float("inf"), float("inf"),
                                        reuse_min * 60, now) == "fetch"]
    report = lambda: relic_report(owned, contents, catalogue, platform, by, 0, cache=cache)
    rows = report()
    on_update(rows, 0, len(stale))                      # instant: whatever we already know
    logger.info("lookup %s: %d of %d parts need a live price", ", ".join(names), len(stale), len(parts))

    def progress(done, total):
        nonlocal rows
        rows = report()
        on_update(rows, done, total)

    if stale:
        fetch_prices(stale, platform, cache, progress=progress, stop=stop, by=by)
    return rows


def unmatched_parts(catalogue, relic_index):
    """Prime parts on warframe.market that no relic in the drop tables seems to contain (name mismatches)."""
    return sorted(name_of(i) for i in catalogue
                  if is_prime_part(i, False) and norm(name_of(i)) not in relic_index)


def relic_str(relics, farmable_only=False):
    out = []
    for r in relics:
        if farmable_only and r["vaulted"] is not False:
            continue
        tag = " (R)" if r["vaulted"] == RESURGENCE else (" (V)" if r["vaulted"] else "")
        out.append(f"{r['relic']} {r['rarity'][0]}{tag}")
    return ", ".join(out)


def write_csv(path, rows, farmable_only=False, owned=None):
    """Prime Parts as CSV. owned: {relic: how many you have} for the relics_owned column."""
    fields = ["name", "price", "trend_pct", "outlook", "sold_per_week", "relics_owned", "ducats", "vaulted", "relics",
              "age_min", "url"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "price": r.get("steady"), "trend_pct": r.get("trend"),
                        "outlook": (r.get("outlook") or ("",))[0], "sold_per_week": r.get("n_steady"),
                        "relics_owned": sum((owned or {}).get(x["relic"], 0) for x in r["relics"]),
                        "vaulted": VAULTED_CSV[r["vaulted"]],
                        "relics": relic_str(r["relics"], farmable_only)})


# ---------- updates ----------

def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def check_for_update(timeout=8):
    """
    If GITHUB_REPO is set, ask GitHub for the latest release. Never raises.
    Returns, when it's newer than this build: {"version", "url" (release page), "notes" (its text),
    "exe_url" / "exe_size" (Reliquary.exe attached to it, or None)} - else None.
    """
    if not GITHUB_REPO:
        return None
    try:
        data = http_json(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                         {"Accept": "application/vnd.github+json"}, retries=1, timeout=timeout) or {}
        tag = data.get("tag_name", "")
        if tag and _vtuple(tag) > _vtuple(__version__):
            exe = next((a for a in data.get("assets") or [] if a.get("name", "").lower() == "reliquary.exe"), {})
            return {"version": tag.lstrip("v"),
                    "url": data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest",
                    "notes": (data.get("body") or "").strip(),
                    "exe_url": exe.get("browser_download_url"), "exe_size": exe.get("size")}
    except Exception as e:  # noqa: BLE001 - an update check must never break the app
        logger.info("Update check failed: %s", e)
    return None


def can_self_update():
    """True when running as Reliquary.exe (built with PyInstaller) - it can download and swap itself."""
    return bool(getattr(sys, "frozen", False)) and sys.executable.lower().endswith(".exe")


def download_update(info, folder=None, progress=None, stop=None):
    """
    Download the new Reliquary.exe next to this one as Reliquary.new.exe and return its path.
    progress(done_bytes, total_bytes). Checks the size GitHub gave and that it's a Windows program.
    """
    folder = folder or os.path.dirname(sys.executable)
    final, part = os.path.join(folder, "Reliquary.new.exe"), os.path.join(folder, "Reliquary.new.exe.part")
    req = urllib.request.Request(info["exe_url"], headers={"User-Agent": UA})
    done, total = 0, info.get("exe_size") or 0
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:   # follows GitHub's redirect
        total = total or int(r.headers.get("Content-Length") or 0)
        while True:
            if stop is not None and stop.is_set():
                raise Stopped()
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    with open(part, "rb") as f:
        head = f.read(2)
    if (total and done != total) or head != b"MZ":
        os.remove(part)
        raise ValueError(f"the download looks incomplete ({done:,} of {total:,} bytes) - try again")
    os.replace(part, final)
    return final


def fresh_process_env():
    """
    The environment to start the new Reliquary.exe with. A PyInstaller one-file exe unpacks itself to a temp
    folder (_MEI...) and points variables at it; a program it starts inherits them, so the new version would
    load from *this* version's temp folder - which is deleted as this one closes ("Failed to load Python DLL").
    So: tell PyInstaller to start fresh, and drop its variables.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("_PYI", "_MEIPASS")) and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def install_update(new_exe, exe=None, launch=True):
    """
    Swap in the downloaded exe: Windows won't overwrite a running program but lets it be renamed, so
    Reliquary.exe -> Reliquary.old.exe (deleted next start), Reliquary.new.exe -> Reliquary.exe, then
    start it. Settings and data live in other files, so nothing else changes. Returns the exe path.
    """
    exe = exe or sys.executable
    old = os.path.splitext(exe)[0] + ".old.exe"
    if os.path.exists(old):
        os.remove(old)
    os.rename(exe, old)
    try:
        os.rename(new_exe, exe)
    except OSError:
        os.rename(old, exe)                              # put the working one back
        raise
    if launch:
        import subprocess
        subprocess.Popen([exe], cwd=os.path.dirname(exe), close_fds=True, env=fresh_process_env())
    logger.info("updated to %s", exe)
    return exe


def cleanup_old_update(exe=None):
    """At startup: delete what the last update left behind (the old exe, an unfinished download)."""
    exe = exe or sys.executable
    base = os.path.splitext(exe)[0]
    for leftover in (base + ".old.exe", os.path.join(os.path.dirname(exe), "Reliquary.new.exe.part")):
        try:
            os.remove(leftover)
        except OSError:
            pass


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("threshold", type=int, help="minimum platinum")
    ap.add_argument("--by", choices=["steady", "sell", "buy", "avg"], default="steady")
    ap.add_argument("--week-margin", type=float, default=10)
    ap.add_argument("--month-margin", type=float, default=20)
    ap.add_argument("--reuse", type=float, default=30, help="minutes; 0 = off")
    ap.add_argument("--full", action="store_true", help="ignore the cache and check every part")
    ap.add_argument("--sets", action="store_true", help="include full sets")
    ap.add_argument("--relics", action="store_true", help="list the relics each part drops from")
    ap.add_argument("--farmable", action="store_true", help="with --relics: only unvaulted relics")
    ap.add_argument("--platform", default="pc")
    ap.add_argument("--csv", metavar="FILE")
    ap.add_argument("--mine", nargs="?", const="", metavar="FILE",
                    help="owned-relics mode: which of your relics has a part >= threshold. "
                         "FILE = text list of relics (default: the list saved by the GUI)")
    ap.add_argument("--all", action="store_true", help="with --mine: also show relics below the threshold")
    ap.add_argument("--alecaframe", nargs="?", const="", metavar="TOKEN",
                    help="with --mine: pull your relics from AlecaFrame (token is remembered after first use)")
    args = ap.parse_args()
    if args.alecaframe is not None and args.mine is None:
        args.mine = ""

    moved = migrate_old_files()
    setup_logging()
    if moved:
        logger.info("Renamed old files: %s", ", ".join(moved))
    log = lambda m: print(m, file=sys.stderr)
    catalogue = fetch_catalogue(args.platform)
    relic_data = load_relic_data(log=log)
    index = build_relic_index(relic_data, catalogue)

    def progress(d, t):
        if d % 50 == 0 or d == t:
            log(f"  {d}/{t}")

    if args.mine is not None:
        return run_mine(args, catalogue, relic_contents(relic_data), progress, log)

    rows = scan(args.threshold, args.by, args.platform, args.sets, args.full,
                args.week_margin, args.month_margin, args.reuse,
                catalogue=catalogue, relic_index=index, progress=progress, log=log)

    print(f"\n{len(rows)} items with {args.by} price >= {args.threshold}p ({args.platform})")
    print(THIN_NOTE + "\n")
    print(f"{'Name':<42}{'Sell':>6}{'Avg3':>7}{'Buy':>6}{'Duc':>6}  {'Vault':<6}{'Farm':>5}{'Age':>7}")
    print("-" * 87)
    fmt = lambda v, thin=False: "-" if v is None else f"{v}{'*' if thin else ''}"
    for r in rows:
        age = "live" if r["age_min"] < 1 else f"{r['age_min']}m"
        print(f"{r['name']:<42}{fmt(r['sell'], r['thin_sell']):>6}{fmt(r['avg3_sell'], r['thin_sell']):>7}"
              f"{fmt(r['buy'], r['thin_buy']):>6}"
              f"{fmt(r['ducats']):>6}  {VAULTED_TEXT[r['vaulted']]:<6}{r['farmable']:>5}{age:>7}")
        if args.relics:
            s = relic_str(r["relics"], args.farmable)
            if not s:
                s = "(all relics vaulted)" if r["relics"] else "(no relics found)"
            print(f"    {s}")

    if args.csv:
        write_csv(args.csv, rows, args.farmable)
        log(f"\nWrote {args.csv}")


def run_mine(args, catalogue, contents, progress, log):
    if args.alecaframe is not None:
        token = args.alecaframe or load_settings().get("aleca_token", "")
        if not token:
            sys.exit("No AlecaFrame token - pass one: --alecaframe YOUR_PUBLIC_TOKEN")
        save_settings(aleca_token=token)
        totals, detail = fetch_aleca_relics(token, log)
        text = owned_to_text(totals, detail)
        save_inventory_text(text)  # GUI and plain --mine will see the fresh list too
        record_relic_update(totals, detail, "AlecaFrame")
    elif args.mine:
        with open(args.mine, encoding="utf-8") as f:
            text = f.read()
    else:
        text = load_inventory_text()
    owned = parse_relic_list(text)
    if not owned:
        sys.exit("No relics found in the list (expected names like 'Axi A1 x3').")
    if args.alecaframe is None:
        record_relic_update(owned, None, "Relic list")
    log(f"{len(owned)} different relics, {sum(owned.values())} total")

    scan(args.threshold, args.by, args.platform, False, args.full, args.week_margin, args.month_margin,
         args.reuse, catalogue=catalogue, progress=progress, log=log,
         only_names=owned_part_names(owned, contents))
    rows = relic_report(owned, contents, catalogue, args.platform, args.by, args.threshold)
    hits = [r for r in rows if r["qualifies"]]

    print(f"\n{len(hits)} of your {len(owned)} relics have a part with {args.by} price >= {args.threshold}p")
    print(THIN_NOTE + "\n")
    print(f"{'Relic':<12}{'Qty':>5}  {'Best part':<40}{'Price':>6}  {'Rarity':<9}{'Avg/crack':>10}"
          f"{'(Rad)':>7}  {'Relic'}")
    print("-" * 104)
    for r in (rows if args.all else hits):
        if not r["known"]:
            print(f"{r['relic']:<12}{r['qty']:>5}  (not in the drop tables - check the name)")
            continue
        v = {True: "vaulted", False: "farmable", None: "?", RESURGENCE: "resurgence"}[r["vaulted"]]
        price = "-" if r["price"] is None else f"{r['price']}{'*' if r['thin'] else ''}"
        star = "*" if r["ev_thin"] else ""
        ev = lambda x: "-" if x is None else f"{x:g}{star}"
        print(f"{r['relic']:<12}{r['qty']:>5}  {(r['best'] or '-'):<40}{price:>6}  {r['rarity']:<9}"
              f"{ev(r['ev_intact']):>10}{ev(r['ev_radiant']):>7}  {v}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["relic", "qty", "best_part", "price", "rarity", "avg_per_crack_intact",
                        "avg_per_crack_radiant", "relic_vaulted", "qualifies"])
            for r in rows:
                w.writerow([r["relic"], r["qty"], r["best"] or "", r["price"] if r["price"] is not None else "",
                            r["rarity"], "" if r["ev_intact"] is None else r["ev_intact"],
                            "" if r["ev_radiant"] is None else r["ev_radiant"],
                            VAULTED_CSV[r["vaulted"]], "yes" if r["qualifies"] else ""])
        log(f"\nWrote {args.csv}")


if __name__ == "__main__":
    main()
