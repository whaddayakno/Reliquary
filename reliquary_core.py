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
  DE's official drop tables page
    https://www.warframe.com/droptables              -> which relics drop anywhere (= not vaulted)

Files (next to this script, or the exe): reliquary_*.json / .txt - settings, saved prices, drop tables,
relic history, stats, chat messages. The two that matter most here:
  reliquary_price_cache.json   prices per part; drives the skip rules below
  reliquary_drop_tables.json   relic contents; refreshed once every 24h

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
  python reliquary_core.py 40 --alecaframe           # pull relics live from AlecaFrame (saved token, or
                                                     # RELIQUARY_ALECA_TOKEN; remembered after use)
"""
import argparse
import csv
import gzip
import http.client
import itertools
import json
import logging
import logging.handlers
import math
import os
import re
import sqlite3
import ssl
import statistics
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import urllib.error
import urllib.parse
import urllib.request
import zlib

__version__ = "2.46.0"

# Where the app looks for new releases (shows "Version X available"); "" = no check.
GITHUB_REPO = "whaddayakno/Reliquary"

API = "https://api.warframe.market/v2"
RELICS_URL = "https://drops.warframestat.us/data/relics.json"
DELAY = 0.35    # minimum gap between request *starts*: ~3 req/s, warframe.market's informal rate limit
WORKERS = 3     # requests in flight at once, so network latency doesn't eat into that budget
LONG_CHECK = 120    # seconds: a price check expected to take longer is asked about first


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

def _retry_after(e, default, most=10.0):
    """Seconds a 429 / 503 asks us to wait (Retry-After), within reason; else default."""
    try:
        return min(most, max(float(e.headers.get("Retry-After")), default))   # capped: Stop has to wait it out
    except (AttributeError, TypeError, ValueError):
        return default


def _roots_only():
    """Checks certificates like Python does, against the authorities Windows trusts, but without the in-between
    certificates Windows remembers from other programs."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)                    # (this kind always checks, the name too)
    for cert, kind, trust in ssl.enum_certificates("ROOT"):
        if kind == "x509_asn" and (trust is True or ssl.Purpose.SERVER_AUTH.oid in trust):
            try:
                ctx.load_verify_locations(cadata=cert)
            except ssl.SSLError:                                     # one this OpenSSL can't read: do without
                pass
    return ctx


def open_url(req, timeout):
    """
    urllib's urlopen, and once more against Windows' trusted authorities only when the site's certificate was refused.
    Windows can remember two certificates of the same authority: the trusted one, and an old one signed by another
    authority it doesn't have. Python takes either, by chance, and with the old one it refuses the site. Seen with GitHub
    (USERTrust ECC), about every other start. A certificate that's really wrong is refused the second time too.
    """
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError) or not hasattr(ssl, "enum_certificates"):
            raise
        logger.info("certificate refused (%s), checking again with the trusted ones only: %s", e.reason.verify_message,
                    urllib.parse.urlsplit(getattr(req, "full_url", req)).hostname)
        return urllib.request.urlopen(req, timeout=timeout, context=_roots_only())


def http_json(url, headers=None, retries=5, timeout=30, on_limit=None):
    """on_limit(seconds): does the waiting itself when the site says we ask too much (429), as long as it asks for."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA, **(headers or {})})
    backoff = 2
    for _ in range(retries):
        try:
            with open_url(req, timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and on_limit:
                wait_s = _retry_after(e, 30, most=180)
                logger.warning("HTTP 429 from %s - waiting %ss", url, wait_s)
                on_limit(wait_s)
                continue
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
    except (OSError, ValueError):  # missing, locked (antivirus / OneDrive), not JSON, not UTF-8
        return default


def _write_json(path, data):
    with _file_lock:
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)  # atomic: an interrupted run can't corrupt the file
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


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
    load_relic_drops()  # ...and which relics still drop
    try:
        save_art_index(cat["data"])
    except OSError as e:
        logger.info("couldn't save the picture index: %s", e)
    return cat["data"]


# ---------- pictures (warframe.market's item art) ----------
# Every item in the catalogue names a 128px picture of itself ('thumb': the frame or weapon) and most parts
# a generic one of the part ('subIcon': chassis, neuroptics, barrel...). The GUI shows the part icon in lists
# and both on the part card. Downloaded once into IMAGE_DIR; the index (name -> paths) is saved with the
# catalogue so lists have icons before the item list loads.

ASSET_URL = "https://warframe.market/static/assets/"
IMAGE_DIR = os.path.join(HERE, "reliquary_images")
ART_INDEX = "index.json"
_art = {"index": None}


def _art_paths(item):
    en = (item.get("i18n") or {}).get("en") or {}
    return en.get("thumb") or "", en.get("subIcon") or ""


def build_art_index(catalogue):
    """{"parts": {norm(name): [thumb, part icon]}, "relics": {era: thumb}} from the item list."""
    parts, relics = {}, {}
    for it in catalogue:
        thumb, sub = _art_paths(it)
        tags = set(it.get("tags") or [])
        if "relic" in tags:
            era = name_of(it).split(" ")[0]
            if thumb and era not in relics:
                relics[era] = thumb
        elif "prime" in tags and (thumb or sub) and not tags & {"mod", "arcane_enhancement"}:
            parts[norm(name_of(it))] = [thumb, sub]
    return {"parts": parts, "relics": relics}


def save_art_index(catalogue):
    idx = build_art_index(catalogue)
    if idx == art_index():
        return
    os.makedirs(IMAGE_DIR, exist_ok=True)
    _write_json(os.path.join(IMAGE_DIR, ART_INDEX), idx)
    _art["index"] = idx


def art_index():
    if _art["index"] is None:
        _art["index"] = _read_json(os.path.join(IMAGE_DIR, ART_INDEX), {}) or {"parts": {}, "relics": {}}
    return _art["index"]


def part_art(name):
    """(thumb, part icon) asset paths for a part name, '' where there's none."""
    got = (art_index().get("parts") or {}).get(norm(name or ""))
    return (got[0], got[1]) if got else ("", "")


def relic_art(relic):
    """Asset path of an era's relic picture ('Axi C11' -> the Axi one)."""
    return (art_index().get("relics") or {}).get(str(relic or "").split(" ")[0], "")


def image_file(rel):
    """Where asset `rel` is (or would be) saved."""
    return os.path.join(IMAGE_DIR, re.sub(r"[^A-Za-z0-9._-]", "_", rel))


def fetch_image(rel):
    """Download asset `rel` into IMAGE_DIR once. Returns its path, or None if it couldn't be had."""
    path = image_file(rel)
    if os.path.exists(path):
        return path
    if not rel.endswith(".png"):
        return None
    try:
        data = http_bytes(ASSET_URL + rel, timeout=20)
    except Exception as e:  # noqa: BLE001 - offline, 404: no picture, nothing else breaks
        logger.info("no picture for %s: %s", rel, e)
        return None
    if not data.startswith(b"\x89PNG"):
        return None
    os.makedirs(IMAGE_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return path


# ---------- which relics still drop (DE's drop tables) ----------
# warframe.market's 'vaulted' flag lags: a relic it doesn't list yet has none (Meso V21 the week it came
# out), and an old one can stay unvaulted on it. DE's drop tables page lists every mission, bounty and
# enemy drop; a relic named in a reward cell there drops somewhere, one that isn't is vaulted. Requiem
# and Vanguard relics come from elsewhere, so those keep the market's flag (see relic_vaulted_map).

DROPTABLES_URL = "https://www.warframe.com/droptables"
RELIC_DROPS_FILE = os.path.join(HERE, "reliquary_relic_drops.json")
RELIC_DROPS_MIN = 20                          # fewer found than this: the page changed, don't trust it
DROP_TABLE_TIERS = ("Lith", "Meso", "Neo", "Axi")
_relic_drops = {"names": None, "tried": 0}    # names: lowercase relic names that drop, or None if unknown
_DROP_CELL_RE = re.compile(r"<td>([^<>]+?) Relic</td>")


def parse_relic_drops(html):
    """Every relic named in a reward cell ('<td>Meso V21 Relic</td>'), lowercase. The relic contents part
    of the page names relics in headers ('Meso V20 Relic (Intact)'), which don't count."""
    return {n.strip().lower() for n in _DROP_CELL_RE.findall(html or "")}


def load_relic_drops(max_age=DAY, now=None):
    """The relics that drop somewhere, from a saved copy under a day old, else DE's drop tables page (about
    5 MB). Never raises; falls back to an older copy, else None (then the market's flag is used). After a
    failed download it waits an hour before trying again."""
    now = now or time.time()
    saved = _read_json(RELIC_DROPS_FILE, {})
    names = set(saved.get("relics") or []) or None
    if names and now - saved.get("ts", 0) < max_age or now - _relic_drops["tried"] < 3600:
        _relic_drops["names"] = names
        return names
    _relic_drops["tried"] = now
    try:
        found = parse_relic_drops(http_bytes(DROPTABLES_URL, timeout=60).decode("utf-8", "replace"))
        if len(found) < RELIC_DROPS_MIN:
            raise ValueError(f"only {len(found)} relics found")
        _write_json(RELIC_DROPS_FILE, {"ts": now, "relics": sorted(found)})
        names = found
    except Exception as e:  # noqa: BLE001 - no drop tables: fall back to the market's flags
        logger.info("DE drop tables unavailable: %s", e)
    _relic_drops["names"] = names
    return names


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
    """{'axi a1': True/False/RESURGENCE}. Lith / Meso / Neo / Axi: vaulted unless DE's drop tables have it
    dropping somewhere (load_relic_drops) - relics the market doesn't list yet included. Other tiers, or
    without the drop tables: warframe.market's 'vaulted' flag. Relics Varzia sells right now are RESURGENCE."""
    out = {}
    varzia = set(_resurgence.get("refs") or ())
    drops = _relic_drops["names"]
    from_de = lambda n: drops is not None and n.split(" ")[0] in (t.lower() for t in DROP_TABLE_TIERS)
    for it in catalogue:
        if "relic" in (it.get("tags") or []):
            n = name_of(it).lower()
            n = n[:-len(" relic")] if n.endswith(" relic") else n
            if varzia and it.get("gameRef") in varzia:
                out[n] = RESURGENCE
            else:
                out[n] = n not in drops if from_de(n) else bool(it.get("vaulted"))
    for n in drops or ():
        if from_de(n):
            out.setdefault(n, False)                # drops, but not on warframe.market yet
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


VARIANT_KEYS = ("subtype", "amber_stars", "cyan_stars")      # fish sizes, Ayatan stars: separate prices


def summarize_ranked(payload, now=None, max_rank=None):
    """
    summarize_stats for anything. A mod's / arcane's daily history mixes unranked and maxed rows (one per rank a
    day), so they're priced apart: the unranked (R0) price as usual, the maxed one in "max" ({"steady",
    "n_steady", "trend"}). Fish sizes and Ayatan star counts are mixed the same way: the cheapest one is the
    price, "variants" says how many there were. Always marked "split" so it isn't fetched again for this.
    """
    days = ((payload or {}).get("statistics_closed") or {}).get("90days") or []
    keep = lambda rows: {"statistics_closed": {"90days": rows}}
    groups = {}
    for d in days:
        groups.setdefault(tuple(d.get(k) for k in VARIANT_KEYS), []).append(d)
    variants = None
    if len(groups) > 1:
        picks = [(summarize_stats(keep(rows), now), rows) for rows in groups.values()]
        priced = [pr for pr in picks if pr[0]["steady"] is not None]
        days = min(priced, key=lambda pr: pr[0]["steady"])[1] if priced else days
        variants = len(groups)
    ranks = {d.get("mod_rank") for d in days} - {None}
    if not ranks and not max_rank:
        out = summarize_stats(keep(days), now)
    else:
        top_rank = max_rank or max(ranks)
        out = summarize_stats(keep([d for d in days if not d.get("mod_rank")]), now)
        top = summarize_stats(keep([d for d in days if d.get("mod_rank") == top_rank]), now)
        out["max"] = {k: top[k] for k in ("steady", "n_steady", "trend")}
        out["max_rank"] = top_rank
    out["split"] = True
    if variants:
        out["variants"] = variants
    return out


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
# day, so a saved one is reused until then (steady_fresh). An explicit 0 (Refresh) still re-checks.
STEADY_ROLLOVER_UTC = 3.5   # hour (UTC) by which warframe.market has added yesterday to its daily history, and
                            # DAILY_URL has it too (relics.run at 02:22, then the job on GitHub, now and then late)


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
        return "reuse"                       # (reuse_secs 0 = Refresh: always get it live)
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


_LIMITER = RateLimiter()   # one for the whole app: a search and Trade Watch pricing at once share the limit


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


def fetch_prices(items, platform, cache, progress=None, stop=None, by="avg", split=False):
    """
    Fetch prices for `items` into `cache` (dict slug -> entry) and save it: the steady price from the price
    history when by == 'steady', otherwise live orders. Each kind keeps its own time, and fetching one never
    removes the other. split (Sets, Mods, Arcanes, Misc): ranks / sizes / stars priced apart (summarize_ranked) - not for
    relics and parts, whose price is every refinement's sales together, as it always was.
    """
    days = {}     # slug -> daily prices for the price history, saved in batches

    def save():
        save_cache(platform, cache)
        if len(days) >= 200:
            record_price_history(platform, days)
            days.clear()

    if by == "steady":
        def handle(item, reply):
            payload = reply.get("payload")
            if payload is not None:
                old = {k: v for k, v in cache.get(item["slug"], {}).items()
                       if k not in ("max", "max_rank", "variants", "split")}
                got = summarize_ranked(payload, max_rank=item.get("maxRank")) if split else summarize_stats(payload)
                cache[item["slug"]] = {**old, "ts_steady": time.time(), **got}
                if not split or is_prime_part(item, False):     # (split: Prime Parts > Mine checks its parts that way too)
                    days[item["slug"]] = history_points(payload)
    else:
        def handle(item, top):
            if top.get("data"):
                cache[item["slug"]] = {**cache.get(item["slug"], {}), "ts": time.time(), **summarize(top)}
        request = lambda it: get(f"/orders/item/{it['slug']}/top", platform)
    try:
        if by == "steady":
            _fetch_statistics(items, platform, handle, save, progress, stop)
        else:
            _fetch_many(items, request, handle, save, progress, stop)
    finally:
        if days:
            record_price_history(platform, days)


# ---------- price history ----------
# warframe.market's statistics only go back 90 days. Every price check saves those days and keeps them, and
# relics.run (a community archive of warframe.market's daily statistics, every item, back to Sep 2021) fills
# in the years before: tools/backfill_history.py. Kept in SQLite, one row per item per day, since years of
# every prime part and relic are too big to rewrite as JSON on every save.

PRICE_HISTORY_DB = os.path.join(HERE, "reliquary_price_history.db")
_OLD_HISTORY_JSON = os.path.join(HERE, "reliquary_price_history.json")   # 2.42 test builds kept it as JSON


def _closed_points(rows):
    """{day: (7-day avg, median, sales, lowest, highest)} from warframe.market's daily statistics rows (sales
    only, not buy / sell order rows). Items priced by rank or refinement have several rows a day: the one with
    the most sales is kept."""
    out = {}
    for d in rows or []:
        if d.get("order_type", "closed") != "closed":
            continue
        ts = _iso_ts(d.get("datetime"))
        avg = d.get("moving_avg") if d.get("moving_avg") is not None else d.get("median")
        if not ts or avg is None:
            continue
        day, vol = int(ts // DAY), d.get("volume") or 0
        if day not in out or vol > out[day][2]:
            out[day] = (round(avg, 1), d.get("median"), vol, d.get("min_price"), d.get("max_price"))
    return out


def history_points(payload):
    """Price history days from a /statistics reply (see _closed_points)."""
    return _closed_points(((payload or {}).get("statistics_closed") or {}).get("90days"))


def _history_db():
    db = sqlite3.connect(PRICE_HISTORY_DB, timeout=60)
    db.execute("CREATE TABLE IF NOT EXISTS daily (platform TEXT, slug TEXT, day INTEGER, avg REAL, median REAL, "
               "volume INTEGER, low REAL, high REAL, PRIMARY KEY (platform, slug, day)) WITHOUT ROWID")
    db.execute("CREATE TABLE IF NOT EXISTS checked (platform TEXT, slug TEXT, ts REAL, PRIMARY KEY (platform, slug)) "
               "WITHOUT ROWID")                          # when fetch_trade_prices last got an item's days
    return db


def record_price_history(platform, new):
    """Save {slug: {day: (avg, median, sales, lowest, highest)}}; a day seen again is replaced."""
    rows = [(platform, slug, day, *(tuple(v) + (None,) * 5)[:5])
            for slug, days in new.items() for day, v in (days or {}).items()]
    if not rows:
        return
    with _file_lock:
        db = _history_db()
        try:
            with db:
                db.executemany("INSERT OR REPLACE INTO daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        finally:
            db.close()
        if os.path.exists(_OLD_HISTORY_JSON):
            _import_old_history_json()


def _import_old_history_json():
    old = _read_json(_OLD_HISTORY_JSON, {})
    try:
        os.remove(_OLD_HISTORY_JSON)
    except OSError:
        return
    for platform, slugs in old.items():
        record_price_history(platform, {slug: {e["day0"] + i: (p, m, v) for i, (p, m, v)
                                               in enumerate(zip(e["p"], e["m"], e["v"])) if p is not None}
                                        for slug, e in slugs.items()})


def price_history(platform, slug):
    """[(day start epoch, 7-day avg, median, sales)] oldest first, [] if never checked."""
    if not os.path.exists(PRICE_HISTORY_DB):
        return []
    try:
        db = sqlite3.connect(PRICE_HISTORY_DB, timeout=10)
        try:
            rows = db.execute("SELECT day, avg, median, volume FROM daily WHERE platform = ? AND slug = ? "
                              "ORDER BY day", (platform, slug)).fetchall()
        finally:
            db.close()
    except sqlite3.Error as e:     # locked by a long backfill write, or not set up yet: no graph this time
        logger.info("price history for %s: %s", slug, e)
        return []
    return [(d * DAY, a, m, v) for d, a, m, v in rows]


def fetch_price_history(slug, platform):
    """One item's 90 days from warframe.market into the history, without touching the price cache."""
    reply = get_v1(f"/items/{slug}/statistics", platform)
    record_price_history(platform, {slug: history_points((reply or {}).get("payload"))})
    return price_history(platform, slug)


def history_key(item, rank=0):
    """The name an item's days are saved under: its slug for prime parts, sets and relics; for the rest one per rank
    ('galvanized_hell#10'), or 'slug#' when it has none (fish, Ayatans: the cheapest size)."""
    tags = set(item.get("tags") or [])
    if "relic" in tags or _is_set(item, False) or is_prime_part(item, False):
        return item["slug"]
    return f"{item['slug']}#{rank or 0}" if item.get("maxRank") else item["slug"] + "#"


def _history_by_key(item, payload):
    """{history_key: {day: point}} from a /statistics reply: unranked and maxed apart, like summarize_ranked."""
    if "#" not in history_key(item):
        return {item["slug"]: history_points(payload)}
    rows = ((payload or {}).get("statistics_closed") or {}).get("90days") or []
    if item.get("maxRank"):
        return {history_key(item, k): _closed_points([d for d in rows if (d.get("mod_rank") or 0) == k])
                for k in (0, item["maxRank"])}
    groups = {}
    for d in rows:
        groups.setdefault(tuple(d.get(k) for k in VARIANT_KEYS), []).append(d)
    kinds = [pts for pts in map(_closed_points, groups.values()) if pts]
    return {history_key(item): min(kinds, key=lambda pts: pts[max(pts)][0]) if kinds else {}}


class PastPrices:
    """The Steady price of an item on the day of a trade, from the saved price history. Make a new one after prices
    were checked: it remembers what it read."""

    def __init__(self, platform):
        self.platform, self._days, self._checked, self._known = platform, {}, {}, {}

    def _read(self, keys):
        """Load the days of these history keys (one connection for all of them)."""
        new = [k for k in dict.fromkeys(keys) if k not in self._days]
        if not new or not os.path.exists(PRICE_HISTORY_DB):
            return
        try:
            db = sqlite3.connect(PRICE_HISTORY_DB, timeout=10)
            try:
                for key in new:
                    self._days[key] = db.execute(
                        "SELECT day, avg, median, volume FROM daily WHERE platform = ? AND slug = ? ORDER BY day",
                        (self.platform, key)).fetchall()
                try:
                    self._checked = dict(db.execute("SELECT slug, ts FROM checked WHERE platform = ?", (self.platform,)))
                except sqlite3.Error:                    # a history from before 'checked' was added
                    pass
            finally:
                db.close()
        except sqlite3.Error as e:                       # locked by a long write: no prices this time
            logger.info("price history for trades: %s", e)

    def at(self, item, ts, rank=0):
        """(Steady price then, thin?) - what the app would have shown when the trade was made: the 7-day average up
        to the day before, or the new level after a sudden drop or jump (find_shift). (None, False): not known."""
        key, today = history_key(item, rank), int(ts // DAY)
        if (key, today) not in self._known:
            self._read([key])
            days = [d for d in self._days.get(key) or [] if today - STEADY_MAX_AGE <= d[0] < today]
            price, thin = None, False
            if days:
                shift = find_shift([{"datetime": time.strftime("%Y-%m-%d", time.gmtime(d * DAY)), "median": m,
                                     "moving_avg": a} for d, a, m, _v in days])
                price = shift["price"] if shift else round(days[-1][1], 1)
                thin = sum(v or 0 for d, _a, _m, v in days if d >= today - 7) < MIN_SALES
            self._known[key, today] = price, thin
        return self._known[key, today]

    def missing(self, item, ts, rank=0, now=None):
        """True when checking the price now could tell more about that day: its last days aren't saved, they haven't
        been asked for since, and warframe.market still has them (90 days)."""
        key, today = history_key(item, rank), int(ts // DAY)
        self._read([key])
        if (now or time.time()) - ts > 89 * DAY or any(today - 3 <= d[0] < today for d in self._days.get(key) or []):
            return False
        return self._checked.get(item["slug"], 0) < today * DAY + STEADY_ROLLOVER_UTC * 3600


def fetch_trade_prices(items, platform, progress=None, stop=None):
    """The daily prices of these items from warframe.market into the price history, for rating trades."""
    new, seen = {}, {}

    def handle(item, reply):
        new.update(_history_by_key(item, reply.get("payload")))
        seen[item["slug"]] = time.time()

    def save():
        record_price_history(platform, new)
        if seen:
            with _file_lock:
                db = _history_db()
                try:
                    with db:
                        db.executemany("INSERT OR REPLACE INTO checked VALUES (?, ?, ?)",
                                       [(platform, slug, ts) for slug, ts in seen.items()])
                finally:
                    db.close()
        new.clear()
        seen.clear()

    _fetch_statistics(items, platform, handle, save, progress, stop)


# ---------- older price history: relics.run ----------
# One file a day with every item's statistics for that day (sales, buy and sell orders), PC only, from
# 2021-09-12. ~3-4 MB each and not compressed, so: one at a time, a pause between, and each file kept
# gzipped in HISTORY_ARCHIVE_DIR (everything in it, not just what Reliquary uses) so it's never fetched twice.

RELICS_RUN_DAY = "https://relics.run/history/price_history_{day}.json"
RELICS_RUN_FIRST = "2021-09-12"
HISTORY_ARCHIVE_DIR = os.path.join(HERE, "reliquary_history_archive")


def backfill_days(today=None):
    """Every day relics.run should have, in the order to get them: one day a week across all the years first
    (the whole shape, even if stopped early), then every day of the last year, then the year before, and so
    on back. Newest first within each."""
    import datetime as dt
    last = (today or dt.datetime.now(dt.timezone.utc).date()) - dt.timedelta(days=1)
    first = dt.date.fromisoformat(RELICS_RUN_FIRST)
    days = [last - dt.timedelta(days=n) for n in range((last - first).days + 1)]
    rank = lambda d: (0 if (last - d).days % 7 == 0 else 1 + (last - d).days // 365, (last - d).days)
    return [d.isoformat() for d in sorted(days, key=rank)]


def archive_file(day):
    return os.path.join(HISTORY_ARCHIVE_DIR, f"{day}.json.gz")


def archive_day(day, timeout=180):
    """relics.run's file for `day` ('2024-06-01'): from the archive, or downloaded and archived.
    Returns (its JSON, downloaded?); (None, True) if relics.run has no file for that day."""
    path = archive_file(day)
    if os.path.exists(path):
        with gzip.open(path, "rb") as f:
            return json.loads(f.read()), False
    try:
        raw = http_bytes(RELICS_RUN_DAY.format(day=day), timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, True
        raise
    data = json.loads(raw)                       # don't keep a broken or cut-off file
    if not isinstance(data, dict):
        raise ValueError(f"relics.run {day}: not an item list")
    os.makedirs(HISTORY_ARCHIVE_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=6) as f:
        f.write(raw)
    os.replace(tmp, path)
    return data, True


def archive_slugs(catalogue):
    """relics.run's item names -> slug, for prime parts / sets and relics. Its older files name blueprint
    parts without ' Blueprint' ('Limbo Prime Chassis'); norm() matches both."""
    out = {}
    for it in catalogue:
        tags = set(it.get("tags") or [])
        if tags & {"prime", "relic"} and not tags & {"mod", "arcane_enhancement"}:
            out[norm(name_of(it))] = it["slug"]
    return out


def import_archive_day(data, slugs, platform="pc"):
    """Put one relics.run day into the price history. Returns how many items it had a price for."""
    new = {}
    for name, rows in (data or {}).items():
        slug = slugs.get(norm(name))
        if slug and isinstance(rows, list):
            pts = _closed_points(rows)
            if pts:
                new[slug] = pts
    record_price_history(platform, new)
    return len(new)


def backfill_history(catalogue, days=None, delay=2.0, progress=None, stop=None):
    """
    Fill the price history from relics.run, PC only (its other platforms aren't kept long). Days already in
    the archive are just read back. A day that fails is skipped and tried again next run.
    progress(done, total, day, note). Returns {"downloaded", "from_archive", "missing", "failed"}.
    """
    slugs = archive_slugs(catalogue)
    days = backfill_days() if days is None else days
    got = {"downloaded": 0, "from_archive": 0, "missing": 0, "failed": 0}
    last_fetch = 0.0
    for n, day in enumerate(days, 1):
        if stop is not None and stop.is_set():
            raise Stopped
        if not os.path.exists(archive_file(day)):
            time.sleep(max(0.0, last_fetch + delay - time.time()))    # be gentle: a community-run host
            last_fetch = time.time()
        try:
            data, downloaded = archive_day(day)
        except Exception as e:  # noqa: BLE001 - a timeout or a bad file: skip it, the next run retries
            logger.warning("relics.run %s: %s", day, e)
            got["failed"] += 1
            if progress:
                progress(n, len(days), day, f"failed: {e}")
            continue
        if data is None:
            got["missing"] += 1
            note = "no file"
        else:
            got["downloaded" if downloaded else "from_archive"] += 1
            note = f"{import_archive_day(data, slugs)} items" + ("" if downloaded else " (archive)")
        if progress:
            progress(n, len(days), day, note)
    return got


# ---------- today's prices from one file on GitHub ----------
# The Steady price needs an item's last 90 days, and warframe.market gives those one item at a time. DAILY_URL is one
# packed file with those days of every item (daily_pack), so they're kept in DAILY_DB and a price check reads them from
# there. The file is downloaded once a day, the first time prices are checked. Without it (other platforms, GitHub down,
# the file too old) prices are checked one by one on warframe.market, as before. The app gets it from nowhere else.
# .github/workflows/daily-prices.yml makes the file once a day, from relics.run's (every item's sales of a day in one
# file). That's this same code with DAILY_URL = "" (tools/daily_prices.py): only then relics.run is asked.
# Checked 2026-12-22: 910 of 912 items came out exactly as from warframe.market, 2 differed in the maxed price.

DAILY_DB = os.path.join(HERE, "reliquary_daily_prices.db")
DAILY_URL = f"https://github.com/{GITHUB_REPO}/releases/download/prices/daily-prices.json.gz"
DAILY_DAYS = 90          # as many as warframe.market gives
DAILY_LATE = 2           # days DAILY_URL may be behind (the job was late, or failed) before prices go one by one
DAILY_FILL = 14          # days the job downloads at most to catch up (~4 MB each)
DAILY_RETRY = 1800       # seconds before a download that failed is tried again
DAILY_WHOLE = 0.8        # a file with fewer items than this share of the day before's is cut off or broken
_DAILY_COLS = ("mod_rank", "subtype", "amber_stars", "cyan_stars", "moving_avg", "median", "avg_price", "volume",
               "min_price", "max_price")
_daily_lock = threading.Lock()                 # one download, also when two checks start at once
_daily_failed = {"ts": 0.0}
daily_say = {"to": None}                       # called with a line for the status bar while the day's file is fetched


def _daily_db():
    db = sqlite3.connect(DAILY_DB, timeout=60)
    db.execute("CREATE TABLE IF NOT EXISTS days (day INTEGER PRIMARY KEY, items INTEGER)")    # 0 items: no file that day
    db.execute("CREATE TABLE IF NOT EXISTS items (item TEXT PRIMARY KEY) WITHOUT ROWID")       # every item in the newest file
    db.execute(f"CREATE TABLE IF NOT EXISTS sales (item TEXT, day INTEGER, n INTEGER, {', '.join(_DAILY_COLS)}, "
               "PRIMARY KEY (item, day, n)) WITHOUT ROWID")
    return db


def daily_wanted(now=None):
    """The newest day (days since 1970) prices can have now: yesterday, once its figures are out."""
    return int(steady_rollover(now) // DAY) - 1


def _day_name(day):
    return time.strftime("%Y-%m-%d", time.gmtime(day * DAY))


def _daily_rows(data, day):
    """(ids of all items in a relics.run file, its sales as rows for DAILY_DB). Only what's expected is taken from it."""
    name, ids, rows = _day_name(day), set(), []
    number = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    for days in data.values():
        n = 0
        for d in days if isinstance(days, list) else []:
            item = d.get("item_id") if isinstance(d, dict) else None
            if not isinstance(item, str) or str(d.get("datetime"))[:10] != name:
                continue
            ids.add(item)
            if d.get("order_type") != "closed":                      # what people ask or offer, not a sale
                continue
            subtype = d.get("subtype")
            rows.append((item, day, n, *(number(d.get(c)) if c != "subtype" else subtype if isinstance(subtype, str)
                                         else None for c in _DAILY_COLS)))
            n += 1
    return ids, rows


def daily_pack():
    """All of DAILY_DB as one packed file, for DAILY_URL."""
    db = _daily_db()
    try:
        sales = {i: [] for i, in db.execute("SELECT item FROM items")}
        for item, *row in db.execute(f"SELECT item, day, n, {', '.join(_DAILY_COLS)} FROM sales ORDER BY item, day, n"):
            while row[-1] is None:                                   # most rows have no stars, no subtype...
                row.pop()
            sales.setdefault(item, []).append(row)
        data = {"format": 1, "days": db.execute("SELECT day, items FROM days ORDER BY day").fetchall(),
                "items": [i for i, in db.execute("SELECT item FROM items")], "sales": sales}
    finally:
        db.close()
    return gzip.compress(json.dumps(data, separators=(",", ":")).encode(), 9, mtime=0)


def _daily_unpack(db, raw):
    """Put a daily_pack file in DAILY_DB, in place of what's there. False if that's as new as the file."""
    data = json.loads(gzip.decompress(raw))
    if not isinstance(data, dict) or data.get("format") != 1:
        raise ValueError("daily prices: not a file this version knows")
    days = {int(d): int(n) for d, n in data["days"]}
    if max(d for d, n in days.items() if n) <= (db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0):
        return False
    size, number = 2 + len(_DAILY_COLS), (int, float, type(None))
    text = 2 + _DAILY_COLS.index("subtype")
    rows = []
    for item, sales in data["sales"].items():
        for r in sales:
            r = tuple(r) + (None,) * (size - len(r))
            if len(r) != size or not all(isinstance(v, number) or k == text and isinstance(v, str) for k, v in enumerate(r)):
                raise ValueError("daily prices: an odd row")
            rows.append((item, *r))
    with db:
        for table in ("days", "items", "sales"):
            db.execute(f"DELETE FROM {table}")
        db.executemany("INSERT INTO days VALUES (?, ?)", days.items())
        db.executemany("INSERT INTO items VALUES (?)", [(str(i),) for i in data["items"]])
        db.executemany(f"INSERT INTO sales VALUES (?{', ?' * size})", rows)
    return True


def _daily_download(db):
    """The packed file from DAILY_URL. False if that didn't work, or when it has nothing new (yet)."""
    try:
        return _daily_unpack(db, http_bytes(DAILY_URL, timeout=60))
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, zlib.error, http.client.HTTPException,
            sqlite3.Error) as e:
        logger.warning("daily prices from GitHub: %s", e)
        return False


def _daily_file(day):
    """relics.run's file of a day, or None if it has none. Kept only for who keeps them (backfill_history)."""
    name = _day_name(day)
    if os.path.isdir(HISTORY_ARCHIVE_DIR):
        return archive_day(name, timeout=60)[0]
    try:
        data = json.loads(http_bytes(RELICS_RUN_DAY.format(day=name), timeout=60))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if not isinstance(data, dict):
        raise ValueError(f"relics.run {name}: not an item list")
    return data


def _daily_add(db, day):
    """Put one day in DAILY_DB. False if relics.run has no file for it."""
    kept = archive_file(_day_name(day))
    new = not os.path.exists(kept)
    data = _daily_file(day)
    if data is None:
        return False
    ids, rows = _daily_rows(data, day)
    most = db.execute("SELECT MAX(items) FROM days").fetchone()[0] or 0
    if not rows or len(ids) < most * DAILY_WHOLE:
        if new and os.path.exists(kept):                             # get it again next time
            os.remove(kept)
        raise ValueError(f"relics.run {_day_name(day)}: only {len(ids)} items")
    newest = db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0
    with db:
        db.execute("DELETE FROM sales WHERE day = ?", (day,))
        db.executemany(f"INSERT INTO sales VALUES (?, ?, ?{', ?' * len(_DAILY_COLS)})", rows)
        db.execute("INSERT OR REPLACE INTO days VALUES (?, ?)", (day, len(ids)))
        if day >= newest:
            db.execute("DELETE FROM items")
            db.executemany("INSERT INTO items VALUES (?)", [(i,) for i in ids])
    return True


def daily_ready(platform, stop=None, now=None):
    """
    True when DAILY_DB has the last 90 days up to yesterday (or DAILY_LATE days before); downloads what's missing first.
    False: check prices one by one. For a working thread. Raises Stopped.
    """
    if platform != "pc":                                             # (relics.run only has PC's)
        return False
    now = now or time.time()
    return _daily_from_github(now) if DAILY_URL else _daily_from_relics_run(now, stop)


def _daily_from_github(now):
    """daily_ready for the app: the packed file, at most once a day (tried again after DAILY_RETRY if it isn't there yet)."""
    last = daily_wanted(now)
    with _daily_lock:
        try:
            db = _daily_db()
            try:
                newest = lambda: db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0
                if newest() < last and now - _daily_failed["ts"] >= DAILY_RETRY:
                    if daily_say["to"]:
                        daily_say["to"]("Getting today's prices...")
                    got = _daily_download(db)
                    logger.info("daily prices: %s, newest day %s", "file from GitHub" if got else "nothing new on GitHub",
                                _day_name(newest()))
                    if newest() < last:
                        _daily_failed["ts"] = now
                    if got and daily_say["to"]:
                        daily_say["to"]("Got today's prices.")
                return newest() >= last - DAILY_LATE
            finally:
                db.close()
        except (OSError, sqlite3.Error) as e:
            logger.warning("daily prices: %s", e)
            return False


def _daily_from_relics_run(now, stop=None):
    """daily_ready for the job that makes DAILY_URL (tools/daily_prices.py): each missing day from relics.run."""
    if DAILY_FILL <= 0:
        return False
    last = daily_wanted(now)
    wanted = range(last, last - DAILY_DAYS, -1)                      # newest first: without it the others don't help
    with _daily_lock:
        if now - _daily_failed["ts"] < DAILY_RETRY:
            return False
        try:
            db = _daily_db()
            try:
                have = lambda: {d for d, in db.execute("SELECT day FROM days")}
                missing = [d for d in wanted if d not in have()]
                if not missing:
                    return True
                load = [d for d in missing if not os.path.exists(archive_file(_day_name(d)))]
                if len(load) > DAILY_FILL:
                    logger.info("daily prices: %d days missing, too many", len(load))
                    _daily_failed["ts"] = now
                    return False
                t0 = time.monotonic()
                if daily_say["to"]:
                    daily_say["to"]("Getting today's prices...")
                for k, day in enumerate(missing):
                    if stop is not None and stop.is_set():
                        raise Stopped
                    if k and day in load:
                        time.sleep(1)                                # be gentle: a community-run host
                    if not _daily_add(db, day):
                        if day == last:
                            raise ValueError(f"relics.run has no file for {_day_name(day)} yet")
                        with db:                                     # a day it never had: don't ask again
                            db.execute("INSERT OR REPLACE INTO days VALUES (?, 0)", (day,))
                with db:
                    for table in ("sales", "days"):
                        db.execute(f"DELETE FROM {table} WHERE day < ?", (last - DAILY_DAYS + 1,))
                logger.info("daily prices: added %d days (%d downloaded) in %.1fs", len(missing), len(load),
                            time.monotonic() - t0)
                if daily_say["to"]:
                    daily_say["to"]("Got today's prices.")
                return True
            finally:
                db.close()
        except (OSError, ValueError, http.client.HTTPException, sqlite3.Error) as e:   # (URLError is an OSError)
            logger.warning("daily prices: %s", e)
            _daily_failed["ts"] = now
            return False


def daily_statistics(items, platform, stop=None):
    """{slug: what warframe.market's /statistics would say} for the items the day's file has; {} without the file."""
    ids = {it["id"]: it["slug"] for it in items if it.get("id")}
    if not ids or not daily_ready(platform, stop):
        return {}
    out = {}
    try:
        db = _daily_db()
        try:
            known = {i for i, in db.execute("SELECT item FROM items")}
            first = daily_wanted() - DAILY_DAYS + 1
            for item, slug in ids.items():
                rows = [{"datetime": f"{_day_name(r[0])}T00:00:00.000+00:00",
                         **{c: v for c, v in zip(_DAILY_COLS, r[1:]) if v is not None}}
                        for r in db.execute(f"SELECT day, {', '.join(_DAILY_COLS)} FROM sales WHERE item = ? AND day >= ? "
                                            "ORDER BY day, n", (item, first))]
                if rows or item in known:                            # (known, no sales: that's what it's worth knowing)
                    out[slug] = {"payload": {"statistics_closed": {"90days": rows}}}
        finally:
            db.close()
    except sqlite3.Error as e:
        logger.warning("daily prices: %s", e)
        return {}
    return out


def live_checks(items, platform, stop=None):
    """How many of these items warframe.market has to be asked about one by one: what a price check's time depends on."""
    items = list(items)
    if not items or not daily_ready(platform, stop):
        return len(items)
    try:
        db = _daily_db()
        try:
            known = {i for i, in db.execute("SELECT item FROM items UNION SELECT DISTINCT item FROM sales")}
        finally:
            db.close()
    except sqlite3.Error:
        return len(items)
    return sum(it.get("id") not in known for it in items)


def _fetch_statistics(items, platform, handle, save, progress=None, stop=None):
    """_fetch_many for the price history of `items`: from the day's file where it can, the rest from warframe.market."""
    items = list(items)
    progress = progress or (lambda d, t: None)
    replies = daily_statistics(items, platform, stop) if items else {}
    rest = []
    for it in items:
        if stop is not None and stop.is_set():
            save()
            raise Stopped
        if it["slug"] not in replies:
            rest.append(it)
            continue
        try:
            handle(it, replies[it["slug"]])
        except Exception as e:  # noqa: BLE001 - a row in a shape we don't know: ask warframe.market
            logger.warning("odd daily prices for %s: %s", it["slug"], e)
            rest.append(it)
    done = len(items) - len(rest)
    if done:
        save()
        progress(done, len(items))
    if rest or not items:
        _fetch_many(rest, lambda it: get_v1(f"/items/{it['slug']}/statistics", platform), handle, save,
                    lambda d, t: progress(done + d, len(items)), stop)


def get_v1(path, platform, **k):
    """warframe.market's older API (price history, riven auctions) - the newer one doesn't have them yet."""
    return http_json(f"https://api.warframe.market/v1{path}", {"Platform": platform, "Language": "en"}, **k)


# ---------- popularity: how many people sell an item, and how often it trades ----------
# Used to put common relics first in trade chat lists (more sellers = more likely to get replies), and for
# relics' Popular only: trades in the last 90 days matched the relics people actually buy best.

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


def count_trades(payload):
    """Sales in the last 90 days from warframe.market's price history (/v1/items/{slug}/statistics)."""
    days = (((payload or {}).get("payload") or payload or {}).get("statistics_closed") or {}).get("90days") or []
    return sum(d.get("volume") or 0 for d in days)


def popularity_stale(entry, now=None, trades=False):
    """Needs a re-count: never counted, over a day old, or (trades=True) no 90 day trade count yet."""
    now = now or time.time()
    return (not entry or now - entry.get("ts", 0) > POPULARITY_MAX_AGE
            or (trades and now - entry.get("ts_trades", 0) > POPULARITY_MAX_AGE))


def fetch_popularity(slugs, platform, progress=None, stop=None, trades=False, items=()):
    """Count sellers for each slug (one request each, rate limited) and save them. trades=True also gets each
    one's 90 day trade count (used for relics): from the day's file for those in `items` (from the catalogue), else a
    second request each. Returns the saved dict."""
    pop, now = load_popularity(platform), time.time()
    slugs = list(slugs)

    def handle(slug, reply):
        pop[slug] = {**pop.get(slug, {}), "ts": time.time(), **count_sellers(reply)}

    def handle_trades(slug, reply):
        pop[slug] = {**pop.get(slug, {}), "ts_trades": time.time(), "trades": count_trades(reply)}

    def save():
        _update_json(POPULARITY_FILE, lambda d: d.__setitem__(platform, dict(pop)))
    todo = [s for s in slugs if popularity_stale(pop.get(s), now)]
    jobs = [(s, "sellers") for s in todo]
    if trades:
        count = {s for s in slugs if now - pop.get(s, {}).get("ts_trades", 0) > POPULARITY_MAX_AGE}
        for slug, reply in daily_statistics([it for it in items if it["slug"] in count], platform, stop).items():
            handle_trades(slug, reply)
            count.discard(slug)
        jobs += [(s, "trades") for s in slugs if s in count]
    request = lambda j: (get(f"/orders/item/{j[0]}", platform) if j[1] == "sellers"
                         else get_v1(f"/items/{j[0]}/statistics", platform))
    _fetch_many(jobs, request, lambda j, r: (handle if j[1] == "sellers" else handle_trades)(j[0], r),
                save, progress, stop)
    return pop


# ---------- search ----------

def part_row(item, entry, relics, by="steady"):
    """A prime part as Prime Parts lists it: its saved prices (entry, None if never checked) and the relics that
    drop it."""
    e, slug, vaulted, ts = entry or {}, item["slug"], part_vaulted(relics, item), entry_ts(entry, by)
    return {
        "name": name_of(item),
        "slug": slug,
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
        "age_min": round((time.time() - ts) / 60) if ts else None,
        "relics": relics,
        "farmable": sum(1 for r in relics if r["vaulted"] is False),
        "url": f"https://warframe.market/items/{slug}",
    }


def scan(threshold, by="sell", platform="pc", include_sets=False, full=False,
         week_margin=10, month_margin=20, reuse_min=30,
         catalogue=None, relic_index=None, progress=None, log=print, stop=None, only_names=None, below=None,
         preview=None, saved=False, ask=None):
    """
    Run a search. Returns a list of row dicts sorted by the chosen price, highest first.
    progress(done, total) is called during live checks; stop is a threading.Event (or None).
    only_names: optional set of norm() part names - check only those (used for owned relics).
    below: optional list - gets the parts under the threshold, at their last known price (for search boxes).
    preview(rows, below): called with saved prices before live checks start, and now and then during them.
    saved: only the prices saved so far, straight away and without any request.
    ask(count): called before that many prices are checked one by one; raises Stopped if they shouldn't be.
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
    live = 0
    if not saved:
        if by == "steady" and any(v != "reuse" for v in plan.values()) and daily_ready(platform, stop):
            plan = {s: "fetch" if v == "skip" else v for s, v in plan.items()}     # from the day's file: nothing to save on
        to_fetch = [i for i in parts if plan[i["slug"]] == "fetch"]
        live = live_checks(to_fetch, platform, stop) if by == "steady" else len(to_fetch)
    else:
        to_fetch = []
    msg = (f"{len(parts)} prime items: {len(to_fetch)} to check, "
           f"{sum(v == 'skip' for v in plan.values())} skipped (cheap last time), "
           f"{sum(v == 'reuse' for v in plan.values())} reused  (~{live * DELAY / 60:.1f} min)")
    if not saved:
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
            (rows if shown else low).append(part_row(item, e, relics, by))
        rows.sort(key=lambda r: r[key] or 0, reverse=True)
        return rows, low

    if preview and to_fetch:                     # show saved prices now; the live ones replace them
        preview(*collect())
        tick = progress

        def progress(done, total):
            tick(done, total)
            if done % 40 == 0 and done < total:
                preview(*collect())
    if ask and live:
        ask(live)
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
        if source == DAT_SOURCE:                          # read from the game at `now`: every trade before that is in it
            h["trade_pending"] = [p for p in h.get("trade_pending") or [] if p[0] > now]
        elif snap is not None and h.get("trade_pending"):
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
        exact = snap.get("source") == DAT_SOURCE
        if exact:                                         # worked out afresh each time: just the trades after it
            before, pending = pending, []
        added = False
        for t in trades or []:
            if t["ts"] <= (snap["ts"] if exact else seen) or now - t["ts"] > TRADE_CARRY_SECONDS:
                continue
            for side, sign in (("got", 1), ("gave", -1)):
                for path, cnt in t[side]:
                    r = relic_of(path)
                    if r and not r[0].startswith("Requiem"):
                        pending.append([t["ts"], r[0], r[1], sign * cnt])
                        added = True
        if exact:
            added = pending != before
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


def tool_icon(path, size):
    """The picture of a My tools entry: its program's own icon as a PNG with see-through edges, or None. A script has
    none of its own: that's the .ico beside it, with its name or the only one there."""
    try:
        if path.lower().endswith(".lnk"):
            path, icon, nr = _shortcut(path)
            if icon:
                return _read_icon(icon, size, nr)
        ext = os.path.splitext(path)[1].lower()
        if ext in (".exe", ".dll", ".ico"):
            return _read_icon(path, size)
        folder, stem = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0].lower()
        icons = [f for f in os.listdir(folder) if f.lower().endswith(".ico")]
        own = [f for f in icons if f.lower() == stem + ".ico"] or (icons if len(icons) == 1 else [])
        return _read_icon(os.path.join(folder, own[0]), size) if own else None
    except (OSError, ValueError) as e:
        logger.info("no icon for %s: %s", path, e)
        return None


def _shortcut(path):
    """What a .lnk says: (the file it starts, the file its own icon is in, which icon there), "" for what it doesn't say."""
    with open(path, "rb") as f:
        d = f.read(65536)
    num = lambda at, n=4, signed=False: int.from_bytes(d[at:at + n], "little", signed=signed)
    flags, at, target, icon = num(20), 76, "", ""
    if flags & 1:
        at += 2 + num(at, 2)                              # (the list of folders on the way there)
    if flags & 2:
        if num(at + 8) & 1:                               # on a drive of this PC
            start = at + num(at + 16)
            target = d[start:d.index(b"\0", start)].decode("mbcs" if sys.platform == "win32" else "latin-1")
        at += num(at)
    wide = 2 if flags & 0x80 else 1
    for bit in (4, 8, 0x10, 0x20, 0x40):                  # its comment, relative path, folder, arguments, icon
        if flags & bit:
            end = at + 2 + num(at, 2) * wide
            if bit == 0x40:
                icon = os.path.expandvars(d[at + 2:end].decode("utf-16-le" if wide == 2 else "latin-1").strip("\0"))
            at = end
    return target, icon, num(56, signed=True)


def _read_icon(path, size, nr=0):
    """An icon file's or program's icon (its nr-th) as Windows draws it, as a PNG. None if it has none."""
    if sys.platform != "win32":
        return None
    import ctypes
    import struct
    from ctypes import byref, wintypes as wt
    user, gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    icon = wt.HICON()
    user.PrivateExtractIconsW.argtypes = [wt.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                          ctypes.c_void_p, wt.UINT, wt.UINT]
    user.PrivateExtractIconsW(path, nr, size, size, byref(icon), None, 1, 0)
    if not icon:
        return None
    gdi.CreateCompatibleDC.argtypes, gdi.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
    gdi.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.c_void_p, wt.HANDLE, wt.DWORD]
    gdi.CreateDIBSection.restype = wt.HBITMAP
    gdi.SelectObject.argtypes, gdi.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
    gdi.DeleteObject.argtypes, gdi.DeleteDC.argtypes = [wt.HGDIOBJ], [wt.HDC]
    user.DrawIconEx.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, wt.HICON, ctypes.c_int, ctypes.c_int, wt.UINT,
                                wt.HBRUSH, wt.UINT]
    user.DestroyIcon.argtypes = [wt.HICON]
    head = struct.pack("<IiiHHIIiiII", 40, size, -size, 1, 32, 0, 0, 0, 0, 0, 0)       # BITMAPINFOHEADER, top row first
    dc, bits, n = gdi.CreateCompatibleDC(None), ctypes.c_void_p(), size * size * 4
    bmp = gdi.CreateDIBSection(dc, head, 0, byref(bits), None, 0)
    if not bmp:
        gdi.DeleteDC(dc)
        user.DestroyIcon(icon)
        return None
    old, drawn = gdi.SelectObject(dc, bmp), []
    for back in (0, 255):                                 # on black and on white: the difference is how see-through it is
        ctypes.memset(bits, back, n)
        user.DrawIconEx(dc, 0, 0, icon, size, size, 0, None, 3)         # DI_NORMAL
        gdi.GdiFlush()
        drawn.append(ctypes.string_at(bits, n))
    gdi.SelectObject(dc, old)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(dc)
    user.DestroyIcon(icon)
    out, (black, white) = bytearray(), drawn
    for i in range(0, n, 4):
        alpha = 255 - max(0, min(255, white[i + 1] - black[i + 1]))
        out += bytes(min(255, black[i + k] * 255 // alpha) if alpha else 0 for k in (2, 1, 0)) + bytes((alpha,))
    return png(size, size, out) if any(out[3::4]) else None


def png(width, height, rgba):
    """A PNG file of these pixels (4 bytes each: red, green, blue, how solid)."""
    def part(kind, data):
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")
    rows = b"".join(b"\0" + bytes(rgba[y * width * 4:(y + 1) * width * 4]) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes((8, 6, 0, 0, 0)))
            + part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b""))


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


DAT_SOURCE = "AlecaFrame file"   # a relic list from lastData.dat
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


def http_bytes(url, timeout=30, packed=False):
    """packed: ask for it gzipped (a tenth of the size for AlecaFrame's stats)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*",
                                               **({"Accept-Encoding": "gzip"} if packed else {})})
    with open_url(req, timeout) as r:
        data = r.read()
    return gzip.decompress(data) if packed and data[:2] == b"\x1f\x8b" else data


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


# ---------- sharing relic lists with friends (Relics > More: Share / Compare) ----------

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
             "# Open it in Reliquary: Relics > More > Compare with a friend..."]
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
# relicOpened / trades are how many so far that day: they start over at the daily reset, midnight UTC (stat_counts).

ALECA_STATS_URL = "https://stats.alecaframe.com/api/stats/public?token={token}"
STATS_FILE = os.path.join(HERE, "reliquary_stats.json")
STAT_FIELDS = [  # (key in AlecaFrame's data, label, "balance" = amount you have / "count" = how many that day)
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
CHAT_VAULTED = ["Vaulted or not", "Vaulted", "Not vaulted"]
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


def _is_set(item, prime_only=True):
    tags = set(item.get("tags") or [])
    return ("prime" in tags or not prime_only) and (bool(item.get("setRoot")) or "set" in tags
                                                     or item.get("slug", "").endswith("_set"))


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
# at all ("Octavia Prime Blueprint is not a valid linkable item"): it's written [Octavia Prime] bp.
LINK_DROP_BLUEPRINT = ("Neuroptics", "Chassis", "Systems", "Harness", "Wings")


def short_name(name):
    """A part's name without a "Blueprint" that says nothing: 'Vauban Prime Systems'. Main blueprints keep it."""
    head = name.removesuffix(" Blueprint")
    return head if head.rpartition(" ")[2] in LINK_DROP_BLUEPRINT else name


def game_link(name):
    """warframe.market's name -> what to write in Warframe's chat: '[Vauban Prime Systems]',
    '[Octavia Prime] bp', '[Kronen Prime Blade]'."""
    head, _, last = name.rpartition(" ")
    if last == "Blueprint" and head.rpartition(" ")[2] in LINK_DROP_BLUEPRINT:
        return f"[{head}]"
    if last == "Blueprint" and head.endswith(" Prime"):
        return f"[{head}] bp"
    return f"[{name}]"


def chat_link(item_or_name, kind):
    """In-game style link text: [Axi A1 Relic], [Ash Prime] (for a set), [Ash Prime Systems] (a component
    blueprint), [Octavia Prime] bp (a main blueprint)."""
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
    want_v = {"Vaulted": True, "Not vaulted": False}.get(vaulted)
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


def chat_rows(candidates, cache, by, min_price, popularity=None, order=CHAT_ORDERS[1], popular_only=False,
              min_sellers=0):
    """
    Apply saved prices: each row gets 'price' (the item's price, or for relics the best matching part's)
    and 'best' (that part's name, relics only). Rows below min_price are dropped; with min_price 0 unpriced
    rows stay (e.g. 'every vaulted Warframe set'). Each row also gets 'sellers' / 'online' from `popularity`
    (None if not checked yet). Sorted by price, highest first - or with order 'Most sellers first', by
    how many people sell the item (common first, rare last, not checked yet at the end), then price.
    'trades' = sales in the last 90 days (relics; None if not checked yet).
    popular_only (relics): only the most traded and most sold relics for each part worth min_price,
    with at least min_sellers sellers (see popular_relics).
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
        hits = [(v, p["slug"]) for v, p in priced if v >= min_price] if min_price > 0 else \
            [(cache.get(p["slug"], {}).get(by), p["slug"]) for p in c["parts"]]
        rows.append({**c, "price": price, "thin": thin, "sellers": pop.get("sellers"), "online": pop.get("online"),
                     "trades": pop.get("trades"),
                     "best": name_of(best) if best is not None and c["item"] is None else "", "hits": hits})
    if popular_only:
        rows = popular_relics(rows, min_sellers)
    by_price = lambda r: -(r["price"] if r["price"] is not None else -1)
    if order == CHAT_ORDERS[0]:
        rows.sort(key=lambda r: (-(r["sellers"] if r["sellers"] is not None else -1), by_price(r), r["name"]))
    elif order == CHAT_ORDERS[2]:
        rows.sort(key=lambda r: natural_key(r["name"]))
    else:
        rows.sort(key=lambda r: (by_price(r), r["name"]))
    return rows


POPULAR_MIN_SELLERS = 8   # fewer sellers than this and a relic is hard to find (checked against relics people bought)


def popular_relics(rows, min_sellers=POPULAR_MIN_SELLERS):
    """
    Cut the junk from a relic list but keep every part with a relic worth asking for. For each part a row has
    in 'hits': of its relics with at least min_sellers sellers, keep the most traded one (90 days) and the one
    with the most sellers - often the same relic. A part whose relics all have fewer sellers is dropped.
    Ties: a relic already kept wins (fewer links), then one with more such parts, then the higher price,
    then the name. A part whose relics haven't been counted yet (Check prices) keeps them all.
    """
    by_part, worth = {}, {}
    for r in rows:
        for v, slug in r.get("hits") or []:
            by_part.setdefault(slug, []).append(r)
            worth[slug] = max(worth.get(slug, -1), v if v is not None else -1)
    keep = set()
    num = lambda v: v if v is not None else -1
    for slug in sorted(by_part, key=lambda s: (-worth[s], s)):
        relics = by_part[slug]
        if all(r["sellers"] is None for r in relics):
            keep.update(id(r) for r in relics)
            continue
        ok = [r for r in relics if num(r["sellers"]) >= min_sellers]
        if not ok:
            continue
        rest = lambda r: (id(r) not in keep, -len(r["hits"]), -num(r["price"]), natural_key(r["name"]))
        keep.add(id(min(ok, key=lambda r: (-num(r.get("trades")), -num(r["sellers"]), *rest(r)))))
        keep.add(id(min(ok, key=lambda r: (-num(r["sellers"]), -num(r.get("trades")), *rest(r)))))
    return [r for r in rows if id(r) in keep or not r.get("hits")]


def chat_separator(between):
    """What goes between items: your 'Between' text with a space each side ('|' -> ' | '), or just a space."""
    between = (between or "").strip()
    return f" {between} " if between else " "


_RELIC_ITEM_RE = re.compile(r"\[(\w+) (\w+) Relic\](?: (.+))?")


def short_relics(items):
    """'[Lith C3 Relic]', '[Meso K4 Relic]', '[Lith C4 Relic]' -> 'Lith C3,C4 Meso K4': each era once, by name. With
    prices: 'Lith C3 12p, C4 8p Meso K4 5p'."""
    eras, rest = {}, []
    for item in items:
        m = _RELIC_ITEM_RE.fullmatch(item)
        if m:
            eras.setdefault(m[1], []).append((m[2], m[3]))
        else:
            rest.append(item)
    out = []
    for era in sorted(eras, key=lambda e: TIERS.index(e) if e in TIERS else len(TIERS)):
        comma = ", " if any(p for _, p in eras[era]) else ","
        out.append(f"{era} " + comma.join(f"{n} {p}" if p else n
                                          for n, p in sorted(eras[era], key=lambda x: natural_key(x[0]))))
    return " ".join(out + rest)


def chat_messages(links, start="WTB", end="", max_len=CHAT_MAX_LEN, sep=" ", max_links=0, fill=False, join=None):
    """
    Pack links into as few messages as fit: 'WTB [a] [b] ... <end>', each at most max_len characters as the
    game counts them (chat_length: links cost extra) and, if max_links is set, at most that many links.
    sep goes between links (' | ' for rivens with prices).
    fill: when the list takes several messages, top up the last one with links from the start of the list
    (ones it doesn't have yet), so every post is full - 6 rivens at 5 a message: 1-5, then 6 + 1-4.
    join: writes a message's links another way than side by side with sep (short_relics).
    """
    head = (start.strip() + " ") if start.strip() else ""
    tail = (" " + end.strip()) if end.strip() else ""
    text = lambda group: head + (join or sep.join)(group) + tail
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


# An item in a message you can edit, and its price if it has one: '[Ash Prime] 85p', '[Primed Flow] r10 - 46p each'
_ITEM_PRICE_RE = re.compile(r"(\[[^\[\]]+\](?:\s+(?:bp|r\d+|x\d+|maxed|max)\b)*)"
                            r"(?:\s*(?:[-:=]\s*)?(\d+(?:[.,]\d+)?\s?(?:plat|pl|p)\b(?:\s?(?:each|ea)\b)?))?", re.I)


def _reword_items(text, say, links=None):
    """
    Custom messages with every item written as say(item, its price or None), the rest left as it is. A list that's
    split the way chat_messages does it is split again, so no message gets too long or stays half empty. Lines you
    split yourself stay lines, unless one gets too long. links: the most links a message of this list may have
    (5 for rivens, 0 = no limit, None = not known: at most 5 if that's how it looks).
    """
    caps = (0, RIVEN_MAX_LINKS) if links == 0 else (RIVEN_MAX_LINKS, 0)
    out, run = [], []

    def pack(items, e, sep, cap, max_len=CHAT_MAX_LEN):
        return chat_messages(items, e["head"], e["tail"], max_len, sep, cap)

    def flush():
        if not run:
            return
        sep = next((e["sep"] for e in run if e["sep"] is not None), " ")
        was, now = ([i for e in run for i in e[k]] for k in ("was", "now"))
        cap = next((c for c in caps if pack(was, run[0], sep, c) == [e["line"].strip() for e in run]), None)
        if cap is not None:
            out.extend(pack(now, run[0], sep, cap))
        else:
            for e in run:
                long = chat_length(e["new"].strip()) > CHAT_MAX_LEN >= chat_length(e["line"].strip())
                whole = pack(e["was"], e, e["sep"] or " ", 0, 10 ** 6) == [e["line"].strip()]
                out.extend(pack(e["now"], e, e["sep"] or " ", caps[0]) if long and whole else [e["new"]])
        run.clear()

    for line in (text or "").splitlines():
        found = list(_ITEM_PRICE_RE.finditer(line))
        if not found:
            flush()
            out.append(line)
            continue
        now = [say(m[1], m[2]) for m in found]
        gaps = [line[a.end():b.start()] for a, b in zip(found, found[1:])]
        head, tail = line[:found[0].start()], line[found[-1].end():]
        e = {"line": line, "was": [m[0] for m in found], "now": now, "head": head.strip(), "tail": tail.strip(),
             "sep": gaps[0] if gaps else None,
             "new": head + "".join(a + b for a, b in zip(now, gaps + [""])) + tail}
        if run and ((e["head"], e["tail"]) != (run[0]["head"], run[0]["tail"])
                    or len({x["sep"] for x in run + [e]} - {None}) > 1):
            flush()
        run.append(e)
    flush()
    return "\n".join(out)


def _next_price(hidden):
    """A function that gives the price kept for an item, or None. An item that's there twice has two, in order."""
    left = {k: list(v) for k, v in (hidden or {}).items()}
    return lambda item: left[item].pop(0) if left.get(item) else None


def hide_prices(text, hidden=None, links=None):
    """Custom messages without the prices after the items -> (text, {item: its prices}) for show_prices. hidden: the
    ones hidden before; those of items still in the text are kept."""
    kept, before = {}, _next_price(hidden)

    def say(item, price):
        old = before(item)
        kept.setdefault(item, []).append(price or old)
        return item

    text = _reword_items(text, say, links)
    return text, {k: v for k, v in kept.items() if any(v)}


def show_prices(text, hidden, links=None):
    """Custom messages with the prices hide_prices took out back in. A price that's in the text already stays."""
    before = _next_price(hidden)

    def say(item, price):
        price = price or before(item)
        return f"{item} {price}" if price else item

    return _reword_items(text, say, links)


def custom_price_state(text, hidden=None):
    """(whether an item in the text has a price, whether there's a hidden one for an item without)."""
    before, found = _next_price(hidden), [m.groups() for m in _ITEM_PRICE_RE.finditer(text or "")]
    old = [before(item) for item, _ in found]
    return any(p for _, p in found), any(o and not p for (_, p), o in zip(found, old))


# ---------- auto-post to trade chat (AutoHotkey) ----------
# Reliquary saves the Trade Chat messages to CHAT_FILE; an AutoHotkey v2 script (written next to the app by
# write_autopost_script) types them into Warframe's chat one at a time, cycling through the list.

CHAT_FILE = os.path.join(HERE, "reliquary_chat_messages.txt")
AUTOPOST_FILE = os.path.join(HERE, "reliquary_autopost.ahk")
AUTOPOST_OWNER_FILE = os.path.join(HERE, "reliquary_autopost_owner.txt")
AUTOPOST_LAST_FILE = os.path.join(HERE, "reliquary_autopost_last.txt")
WHISPER_FILE = os.path.join(HERE, "reliquary_whispers.txt")            # there = the send key whispers your list (Trade Watch)
WHISPER_SENT_FILE = os.path.join(HERE, "reliquary_whispers_sent.txt")
CHAT_BOX_FILE = os.path.join(HERE, "reliquary_chat_box.txt")     # where chat's text box is, for the auto-post script
AUTOPOST_VERSION = 13


def save_chat_messages(msgs):
    """One message per line, for the auto-post script (it re-reads the file before every message)."""
    with _file_lock:
        tmp = CHAT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("\n".join(m.replace("\n", " ") for m in msgs) + ("\n" if msgs else ""))
        os.replace(tmp, CHAT_FILE)


BUY_OLD_SECS = 180        # Trade Watch, Buyers: a message older than this counts as old
WHISPER_NOW_SECS = 30     # a whisper you clicked Send for that isn't out by then isn't sent by itself anymore

AUTOPOST_AHK = r"""#Requires AutoHotkey v2.0
#SingleInstance Force
; Reliquary auto-post (script version __VERSION__) - types Reliquary's Trade Chat messages into Warframe's chat,
; one at a time, going through the whole list and then starting again from message 1.
;
;   __L_NEXT__   send the next message now (one key press = one message, no wait - in trade chat, press it at
;        most once per 2 minutes: the game drops messages sent sooner, and that one gets skipped).
;        With "__L_NEXT__ sends my list" ticked in Reliquary's Trade Watch it whispers the next buyer on that list instead.
;        With "Send right away" ticked there, clicking Send on a buyer's line whispers them without a key: Warframe is
;        brought forward for it, then the window you clicked comes back. One click = one whisper.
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
WHISPER_FILE := A_ScriptDir "\reliquary_whispers.txt"     ; your list of buyers: number, when they posted, message (tabs between),
                                                          ; and for one whose Send you just clicked: click number|when
WHISPER_SENT := A_ScriptDir "\reliquary_whispers_sent.txt" ; the numbers sent, for Reliquary to tick off (-3 = click 3 wasn't sent)
BOX_FILE := A_ScriptDir "\reliquary_chat_box.txt"        ; where Trade Watch saw the text box of chat (BoxEmpty)
OLD_SEC := __OLD_SEC__                    ; the tips say so when a buyer's message is older than this
NOW_SEC := __NOW_SEC__                     ; a click on Send this long ago doesn't send anything anymore
whispered := Map(), givenUp := Map(), busy := false, missed := false, holdUntil := 0
idx := 0, lastSig := "", lastSent := 0, lastMsg := "", lastTotal := 0, auto := false, autoUntil := 0, backTo := 0
CoordMode "ToolTip", "Screen"
CoordMode "Mouse", "Screen"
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
if !FileExist(OWNER_FILE)
    try FileDelete WHISPER_FILE         ; those buyers are long gone
SetTimer SendClicked, 200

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
    if FileExist(WHISPER_FILE)            ; Reliquary's Trade Watch: whisper the next buyer instead
        return SendWhisper()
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
    idx := Mod(idx, msgs.Length) + 1
    msg := msgs[idx]
    if !SendChat(msg) {
        idx -= 1
        return false
    }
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

; The buyers on your list who haven't had theirs: [number, when they posted, message, (click)]
Buyers() {
    todo := []
    try {
        for line in StrSplit(FileRead(WHISPER_FILE, "UTF-8"), "`n", "`r") {
            part := StrSplit(line, "`t")
            if (part.Length >= 3 && !whispered.Has(part[1]))
                todo.Push(part)
        }
    }
    return todo
}

; One key press = one whisper, to the next buyer on your list. Never sent automatically, and never to anyone else.
SendWhisper() {
    todo := Buyers()
    if (todo.Length = 0) {
        Tip("Nobody on your list - nothing sent. Add buyers in Reliquary's Trade Watch (or right-click them there).`n"
            . "To send your Trade Chat messages, untick '__L_NEXT__ sends my list' there.")
        return
    }
    if !Whisper(todo[1])
        return
    Tip("Sent:  " todo[1][3] OldNote(todo[1][2]) "`n"
        . (todo.Length > 1 ? "Next of " todo.Length - 1 ":  " todo[2][3] OldNote(todo[2][2]) : "That was the last one on your list."))
}

; Send one buyer's whisper, once.
Whisper(buyer) {
    global lastSent, lastMsg, lastTotal
    if whispered.Has(buyer[1])
        return true
    whispered[buyer[1]] := true           ; before it goes out: a key press meanwhile can't send it again
    if !SendChat(buyer[3]) {
        whispered.Delete(buyer[1])
        return false
    }
    try FileAppend buyer[1] "`n", WHISPER_SENT, "UTF-8-RAW"
    lastSent := A_TickCount, lastMsg := buyer[3], lastTotal := 0
    return true
}

; "Send right away": the buyers whose Send you clicked just now, one after the other in the order of your clicks. After the
; last one the window you clicked in comes back.
SendClicked() {
    global backTo
    if (busy || (lastSent && A_TickCount - lastSent < 1000))
        return
    if !(FileExist(WHISPER_FILE) && (buyer := NextClicked()))
        return GoBack()                   ; (nothing to do, unless you took the last ones off while others went out)
    if (buyer[3] = lastMsg && lastSent && A_TickCount - lastSent < 10000) {     ; clicked again: they just had this one
        whispered[buyer[1]] := true
        try FileAppend buyer[1] "`n", WHISPER_SENT, "UTF-8-RAW"
        return
    }
    if !WinExist(GAME)
        return GiveUp("Warframe isn't running")
    Loop 3 {                              ; a click in Reliquary meanwhile takes the keyboard away: once more then
        if !WinActive(GAME) {
            KeyWait "LButton", "T2"       ; not in the middle of a click
            if (from := WinExist("A"))
                backTo := from
            WinActivate GAME
            if !WinWaitActive(GAME, , 3)
                break
            Sleep 500                     ; give the game a moment to take keyboard input
        }
        if !(buyer := NextClicked())      ; you took them off again
            return GoBack()
        if Whisper(buyer) {
            Tip("Sent:  " buyer[3] OldNote(buyer[2]))
            if !NextClicked()             ; more to send: Warframe stays in front until the last one
                GoBack()
            return
        }
        if missed
            break
    }
    GiveUp(missed ? "The whisper didn't get into chat's text box" : "Warframe didn't come to the front")
    GoBack()
}

; Back to the window you clicked Send in, unless you went somewhere else meanwhile.
GoBack() {
    global backTo
    back := backTo, backTo := 0
    if (back && WinActive(GAME) && WinExist(back))
        try WinActivate back
}

; The first buyer whose Send you clicked and who hasn't had theirs, or 0.
NextClicked() {
    first := 0, firstClick := 0
    for buyer in Buyers() {
        click := buyer.Length > 3 ? StrSplit(buyer[4], "|") : []
        if (click.Length != 2 || givenUp.Has(click[1]))
            continue
        try old := DateDiff(A_Now, click[2], "Seconds") > NOW_SEC
        catch
            continue
        if (!old && (!first || Integer(click[1]) < firstClick))
            first := buyer, firstClick := Integer(click[1])
    }
    return first
}

; Can't send now: don't do it later either, when nobody expects it. They stay on the list.
GiveUp(why) {
    for buyer in Buyers() {
        click := buyer.Length > 3 ? StrSplit(buyer[4], "|")[1] : ""
        if (click != "" && !givenUp.Has(click)) {
            givenUp[click] := true
            try FileAppend "-" click "`n", WHISPER_SENT, "UTF-8-RAW"
        }
    }
    Tip(why " - nothing sent. The buyer is still on your list: __L_NEXT__ in game sends it.")
}

; "   (old message: posted 5 min ago)", or nothing for a newer one.
OldNote(posted) {
    try secs := DateDiff(A_Now, posted, "Seconds")
    catch
        return ""
    if (secs <= OLD_SEC)
        return ""
    return "   (old message: posted " (secs < 3600 ? secs // 60 " min ago)" : "over an hour ago)")
}

; Another window came in front while sending: stop, or the rest goes in there.
Lost(saved) {
    global busy
    if WinActive(GAME)
        return false
    A_Clipboard := saved
    busy := false
    Tip("Warframe isn't in front anymore - nothing sent.")
    return true
}

; Is chat open with nothing typed in its text box? The box says SEND MESSAGE TO ... then, in gray. BOX_FILE has where that
; was the last time Trade Watch saw it, and a few places in its letters, each with a dark one beside it: x,y,x of the dark one.
; False when it can't tell: Trade Watch never saw the box, or chat was moved since.
BoxEmpty(&x := 0, &y := 0) {
    try {
        part := StrSplit(Trim(FileRead(BOX_FILE), " `r`n"), " ")
        x := Integer(part[1]), y := Integer(part[2]), spots := StrSplit(part[3], ";")
    } catch
        return false
    w := 1, h := 1, there := 0
    for i, spot in spots {
        spots[i] := StrSplit(spot, ",")
        w := Max(w, spots[i][1] + 1, spots[i][3] + 1), h := Max(h, spots[i][2] + 1)
    }
    screen := DllCall("GetDC", "Ptr", 0, "Ptr"), dc := DllCall("CreateCompatibleDC", "Ptr", screen, "Ptr")
    bmp := DllCall("CreateCompatibleBitmap", "Ptr", screen, "Int", w, "Int", h, "Ptr")
    old := DllCall("SelectObject", "Ptr", dc, "Ptr", bmp, "Ptr")
    DllCall("BitBlt", "Ptr", dc, "Int", 0, "Int", 0, "Int", w, "Int", h, "Ptr", screen, "Int", x, "Int", y, "UInt", 0xCC0020)
    for spot in spots
        there += Light(dc, spot[1], spot[2]) - Light(dc, spot[3], spot[2]) >= 25
    DllCall("SelectObject", "Ptr", dc, "Ptr", old), DllCall("DeleteObject", "Ptr", bmp)
    DllCall("DeleteDC", "Ptr", dc), DllCall("ReleaseDC", "Ptr", 0, "Ptr", screen)
    return there >= spots.Length * 0.75   ; (the mouse may lie over a few)
}

Light(dc, x, y) {
    c := DllCall("GetPixel", "Ptr", dc, "Int", x, "Int", y, "UInt")
    return Max(c & 255, c >> 8 & 255, c >> 16 & 255)
}

; Click in the text box, and put the mouse back where it was.
ClickBox(x, y) {
    MouseGetPos &wasX, &wasY
    SendEvent "{Click " x + 60 " " y + 5 " 0}"          ; (0: only move there)
    Sleep 60
    if (WinActive(GAME) && BoxEmpty()) {  ; still there: never click into the game itself
        SendEvent "{Click Down}"
        Sleep 50
        SendEvent "{Click Up}"
        Sleep 100
    }
    DllCall("SetCursorPos", "Int", wasX, "Int", wasY)
    Sleep 50
}

; Open chat, paste msg, press Enter. False: nothing was sent (missed: the text didn't get into the box).
SendChat(msg) {
    global busy, missed
    missed := false
    if busy                               ; still sending the last one
        return false
    if !WinActive(GAME) {
        Tip("Warframe isn't the active window - nothing sent.")
        return false
    }
    busy := true
    saved := ClipboardAll()
    A_Clipboard := ""
    A_Clipboard := msg
    if !ClipWait(1) {
        A_Clipboard := saved
        busy := false
        Tip("Couldn't use the clipboard - nothing sent.")
        return false
    }
    if !BoxEmpty() {                   ; chat is closed, or it can't tell
        Send OPEN_CHAT
        Sleep OPEN_DELAY
    }
    Loop 2 {
        if Lost(saved)
            return false
        if BoxEmpty(&x, &y)            ; chat is open: the key for it does nothing then, so select the box with a click
            ClickBox(x, y)
        if Lost(saved)
            return false
        SendInput "{End}{BS 200}"      ; clear anything left in the chat box, so only this message is sent
        Sleep 100
        if Lost(saved)
            return false
        if PASTE {
            SendEvent "{Ctrl down}"    ; hold Ctrl, then press V - an instant Ctrl+V is often missed by games
            Sleep 60
            if WinActive(GAME)
                SendEvent "v"
            Sleep 60
            SendEvent "{Ctrl up}"
        } else {
            SendEvent "{Text}" msg
        }
        Sleep 400
        if !(missed := BoxEmpty())     ; still empty: the text went nowhere, so once more
            break
    }
    if missed {
        A_Clipboard := saved
        busy := false
        Tip("The message didn't get into chat's text box - nothing sent. Click in the box and try again.")
        return false
    }
    if Lost(saved)
        return false
    Send "{Enter}"
    Sleep 300
    A_Clipboard := saved
    busy := false
    return true
}

ToggleAuto() {
    global auto, autoUntil
    if (!auto && FileExist(WHISPER_FILE)) {
        Tip("__L_NEXT__ sends your whisper list now. Untick that in Reliquary's Trade Watch to post automatically.")
        return
    }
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
    global auto, holdUntil
    if (A_TickCount > autoUntil) {
        auto := false
        SetTimer AutoTick, 0
        ToolTip(, , , 2)
        Tip("Auto-post stopped after " MAX_MINUTES " minutes.  __L_AUTO__ to start again.")
        return
    }
    if FileExist(WHISPER_FILE) {          ; a whisper can leave chat on that player's tab: don't post there
        ToolTip("Auto-post paused - __L_NEXT__ sends your whisper list   (__L_AUTO__ = stop)", 20, 60, 2)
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
    if (A_TickCount < holdUntil)          ; the last one didn't get into chat: not again right away
        return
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
    if (!SendNext() && missed)
        holdUntil := A_TickCount + 30000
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
    ToolTip("Last sent (" (lastTotal ? idx " of " lastTotal ", " : "") (ago < 1 ? "just now" : ago " min ago") "):`n"
            . lastMsg, 20, 20, 1)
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
""".replace("__VERSION__", str(AUTOPOST_VERSION)).replace("__OLD_SEC__", str(BUY_OLD_SECS)) \
    .replace("__NOW_SEC__", str(WHISPER_NOW_SECS))


def read_autopost_last():
    """The last message the auto-post script sent: {"n", "total", "when" (epoch seconds), "msg"}, or None."""
    try:
        with open(AUTOPOST_LAST_FILE, encoding="utf-8-sig") as f:
            n, total, when, msg = f.read().splitlines()[:4]
        return {"n": int(n), "total": int(total), "msg": msg,
                "when": time.mktime(time.strptime(when, "%Y%m%d%H%M%S"))}   # the PC's local time
    except (OSError, ValueError):
        return None


def save_whispers(lines):
    """[(number, '/w ...', when they posted: time.time())] for the send key, the next one first. []: nobody, the key
    does nothing. None: the key sends the Trade Chat messages again.
    With (click number, when) behind it, the script sends that one right away, without the key."""
    with _file_lock:
        if lines is None:
            for path in (WHISPER_FILE, WHISPER_SENT_FILE):
                try:
                    os.remove(path)
                except OSError:
                    pass
            return
        tmp = WHISPER_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
            stamp = lambda t: time.strftime("%Y%m%d%H%M%S", time.localtime(t))
            f.writelines(f"{n}\t{stamp(posted)}\t{' '.join(text.split())}" + "".join(f"\t{c}|{stamp(at)}" for c, at in click) + "\n"
                         for n, text, posted, *click in lines)
        os.replace(tmp, WHISPER_FILE)


def save_chat_box(box):
    """Where chat's text box is on screen, for the auto-post script: "x y spots" (RqTab.Box). It clicks there before it
    pastes, and looks there whether the text arrived."""
    with _file_lock:
        tmp = CHAT_BOX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(box)
        os.replace(tmp, CHAT_BOX_FILE)


def read_whispers_sent(failed=False):
    """The numbers (save_whispers) the auto-post script has sent. failed: the click numbers it couldn't send."""
    try:
        with open(WHISPER_SENT_FILE, encoding="utf-8") as f:
            return {abs(int(x)) for x in f.read().split() if x.lstrip("-").isdigit() and x.startswith("-") == failed}
    except OSError:
        return set()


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


# ---------- Trade Watch: read relic names off the screen (Windows' built-in OCR) ----------
# A PowerShell helper (Windows' own text recognition, nothing to install) stays running while Trade Watch is on:
# it gets "x y w h scale" per line on stdin, grabs that part of the screen, and answers one JSON line with the
# text it read. It's passed with -EncodedCommand, so no script file and no execution policy to trip over; its C# part
# goes first on stdin (_helper_parts).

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
    // contrast (1% cut each end) and inverted - dark text on white, which reads some fonts better. m = like i but
    // from the brightest channel (gray all but drops blue: blue text on navy fades), x = m not inverted.
    // s = m of a picture that went through Space (chat), n = that picture as is.
    public static Bitmap Make(Bitmap src, double sx, double sy, char mode) {
        var big = new Bitmap(Math.Max(1, (int)Math.Round(src.Width * sx)), Math.Max(1, (int)Math.Round(src.Height * sy)),
                             PixelFormat.Format32bppArgb);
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
            int v = (mode == 'm' || mode == 'x' || mode == 's') ? Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]))
                                                 : (px[i] * 11 + px[i + 1] * 59 + px[i + 2] * 30) / 100;
            px[i] = px[i + 1] = px[i + 2] = (byte)v; hist[v]++;
        }
        if (mode == 'i' || mode == 'm' || mode == 'x' || mode == 's') {
            int lo = 0, hi = 255, c = 0;
            while (lo < 255 && (c += hist[lo]) < n / 100) lo++;
            c = 0;
            while (hi > 0 && (c += hist[hi]) < n / 100) hi--;
            if (hi <= lo) hi = lo + 1;
            for (int i = 0; i < px.Length; i += 4) {
                int v = (px[i] - lo) * 255 / (hi - lo);
                v = Math.Max(0, Math.Min(255, v));
                if (mode != 'x') v = 255 - v;
                px[i] = px[i + 1] = px[i + 2] = (byte)v;
            }
        }
        Marshal.Copy(px, 0, d.Scan0, px.Length);
        big.UnlockBits(d);
        return big;
    }
    // Chat with a gap put before every [ and after every ]: the reader skips a long run of links without spaces
    // ('[Magistar]300,[Akarius]280,[Verglas][Torid]...'). A bracket is a line taller than the letters with a short
    // tick at both ends on one side. Each row of text moves on its own, so x no longer matches the screen; y does.
    // It also wipes the pictures: the platform icon after a player's name with its ':' (read as a letter or two of the
    // name, otherwise), and emoji - the platinum one ('10' and a coin was read 106) becomes a p.
    class Row { public int Y, From, At, Start, End; public string Shape; }
    class Line { public int Top, From; public System.Collections.Generic.List<int[]> Cuts = new System.Collections.Generic.List<int[]>(); }
    static readonly System.Collections.Generic.List<Row> named = new System.Collections.Generic.List<Row>();
    // For the row at y: where the name starts and ends in the picture Space gave, and Shape's letters. '' without a name.
    public static string Named(double y) {
        foreach (var at in named) if (Math.Abs(at.Y - y) < 6) return at.Start + " " + at.End + " " + at.Shape;
        return "";
    }
    public static Bitmap Space(Bitmap src) {
        named.Clear();
        int W = src.Width, H = src.Height;
        var img = new Bitmap(W, H, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(img)) g.DrawImage(src, new Rectangle(0, 0, W, H), 0, 0, W, H, GraphicsUnit.Pixel);
        var all = new Rectangle(0, 0, W, H);
        var d = img.LockBits(all, ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride;
        var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        img.UnlockBits(d);
        var v = new int[W + 8, H];                       // brightest channel, 4 empty columns each side
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) {
            int i = y * S + x * 4;
            v[x + 4, y] = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]));
        }
        var found = new System.Collections.Generic.List<int[]>();       // x, top, bottom, 1 = [ or -1 = ]
        for (int x = 3; x < W + 4; x++) for (int y = 0; y < H; y++) {
            int y0 = y;                                  // a line can fall between two columns: both together
            while (y < H && (v[x, y] >= 110 || v[x, y] + v[x + 1, y] >= 230)) y++;
            int L = y - y0;
            if (L < 10 || L > 60) continue;
            for (int s = 1; s >= -1; s -= 2) {
                if (!Ticks(v, x + (s > 0 ? 2 : -2), y0, L) && !Ticks(v, x + (s > 0 ? 3 : -1), y0, L)) continue;
                if (Ticks(v, x + (s > 0 ? -2 : 3), y0, L)) continue;                                  // an I
                bool dup = false;
                for (int k = found.Count - 1; k >= 0 && found[k][0] >= x - 2; k--)
                    if (found[k][3] == s && Math.Abs(found[k][1] - y0) < 4) dup = true;
                if (!dup) found.Add(new[] { x, y0, y, s });
                break;
            }
        }
        if (found.Count < 2) return img;
        found.Sort((a, b) => (a[2] - a[1]).CompareTo(b[2] - b[1]));
        int tall = found[found.Count * 9 / 10][2] - found[found.Count * 9 / 10][1], gap = Math.Max(4, tall / 2), most = 0;
        found.RemoveAll(b => b[2] - b[1] < tall * 0.82);  // t and 0 look the same, only shorter (every row has its [04:14])
        found.Sort((a, b) => (a[1] + a[2]).CompareTo(b[1] + b[2]));
        var rows = new System.Collections.Generic.List<System.Collections.Generic.List<int[]>>();
        foreach (var b in found) {
            var last = rows.Count > 0 ? rows[rows.Count - 1][0] : null;
            if (last == null || (b[1] + b[2]) - (last[1] + last[2]) > tall * 1.2)
                rows.Add(new System.Collections.Generic.List<int[]>());
            rows[rows.Count - 1].Add(b);
            most = Math.Max(most, rows[rows.Count - 1].Count);
        }
        var lines = new System.Collections.Generic.List<Line>();         // rows, with those that have no link
        int apart = tall * 5 / 4;
        using (var g = Graphics.FromImage(img)) foreach (var row in rows) {
            row.Sort((a, b) => a[0].CompareTo(b[0]));
            var t = row[0];                              // [04:14] at the left; its [ can be cut off, its ] missed
            if (lines.Count == 0 && t[1] >= apart) lines.Add(new Line { Top = t[1] - apart });
            int above = lines.Count > 0 ? lines[lines.Count - 1].Top : t[1], more = (int)Math.Round((t[1] - above) / (double)apart);
            for (int k = 1; k < more; k++) lines.Add(new Line { Top = above + (t[1] - above) * k / more });
            var line = new Line { Top = t[1], Cuts = row };
            lines.Add(line);
            if (t[0] > (t[3] > 0 ? 2.5 : 3.5) * tall) continue;
            int time = t[3] < 0 ? t[0] : row.Count > 1 && row[1][3] < 0 ? row[1][0] : t[0] + (int)(tall * 2.7);
            if (t[3] > 0 && Math.Abs(time - t[0] - tall * 2.7) > tall * 0.5) time = t[0] + (int)(tall * 2.7);
            var icon = Icon(px, S, W, time, t[1], t[2], tall);
            if (icon == null) continue;
            g.FillRectangle(Brushes.Black, icon[0], t[1] - 2, icon[2] - icon[0] + 1, t[2] - t[1] + 4);
            line.From = icon[2] + 1;
            named.Add(new Row { Y = (t[1] + t[2]) / 2, From = time - 1, At = icon[0], Shape = Shape(px, S, time - 1, icon[0], t[1], t[2], tall) });
        }
        lines.Add(new Line { Top = lines[lines.Count - 1].Top + apart });
        using (var g = Graphics.FromImage(img)) using (var font = new Font("Arial", tall * 0.92f, GraphicsUnit.Pixel))
            foreach (var line in lines) for (int x = line.From, at = x, y0 = line.Top, y1 = Math.Min(H, y0 + tall); x <= W; x++) {
                if (x < W && Ink(px, S, x, y0, y1, 110) > 0) continue;
                int w = x - at, n = 0, r = 0, e = 0, b = 0;
                if (w > tall * 0.65 && w < tall * 1.35) {                    // about as wide as it's tall
                    for (int k = at; k < x; k++) for (int y = y0; y < y1; y++) {
                        int i = y * S + k * 4;
                        if (Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])) < 110) continue;
                        n++; b += px[i]; e += px[i + 1]; r += px[i + 2];
                    }
                    int hue = Math.Max(r, Math.Max(e, b)) - Math.Min(r, Math.Min(e, b));
                    // solid, or a colour that's not text's (white, and light blue links)
                    if (n > w * tall * 0.5 || hue > n * 22 && !(b > e && e > r + n * 40 && b > r + n * 70)) {
                        g.FillRectangle(Brushes.Black, at - 1, y0 - 2, w + 2, tall + 4);
                        if (n > w * tall * 0.7 && Math.Abs(b - r) < n * 40)
                            g.DrawString("p", font, Brushes.White, at - tall / 4f, y0 - tall * 0.2f, StringFormat.GenericTypographic);
                    }
                }
                at = x + 1;
            }
        var wide = new Bitmap(W + most * gap, H, PixelFormat.Format32bppArgb);
        using (var g = Graphics.FromImage(wide)) {
            g.Clear(Color.Black);
            for (int r = 0, top = 0; r < lines.Count; r++) {
                int end = r + 1 < lines.Count ? (lines[r].Top + lines[r + 1].Top + tall) / 2 : H;
                var cuts = lines[r].Cuts;
                int from = 0, to = 0;
                for (int k = 0; k <= cuts.Count && end > top; k++) {
                    int cut = k == cuts.Count ? W : Math.Max(from, Math.Min(W, cuts[k][0] - 4 + (cuts[k][3] > 0 ? -1 : 3)));
                    foreach (var at in named) if (at.Y > top && at.Y < end && at.At >= from && at.At < cut) {
                        at.End = at.At + to - from; at.Start = Math.Max(from, at.From) + to - from;
                    }
                    if (cut > from)
                        g.DrawImage(img, new Rectangle(to, top, cut - from, end - top), from, top, cut - from, end - top, GraphicsUnit.Pixel);
                    to += cut - from + gap;
                    from = cut;
                }
                top = Math.Max(top, end);
            }
        }
        img.Dispose();
        return wide;
    }
    // The platform icon between a name and its ':' - the last solid block, as wide as the text is tall, before the first
    // white letter (the name is coloured, the message isn't). {left, right, right end of the ':'} or null.
    static int[] Icon(byte[] px, int S, int W, int from, int y0, int y1, int tall) {
        int wide = (int)Math.Round(tall * 0.875), white = -1;
        for (int x = from + 2; x < Math.Min(W, from + tall * 30) && white < 0; x++) {
            int n = 0;
            for (int y = y0; y < y1; y++) { int i = y * S + x * 4; if (Math.Min(px[i], Math.Min(px[i + 1], px[i + 2])) >= 150) n++; }
            if (n >= 2) white = x;
        }
        if (white < 0) return null;
        Func<int, bool> ink = x => {
            for (int y = y0; y < y1; y++) { int i = y * S + x * 4; if (Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])) >= 110) return true; }
            return false;
        };
        int right = white - 1;
        for (int k = 0; k < 2; k++) {                    // left over the ':' (when it isn't quite white) and gaps
            int at = right;
            while (at > from && right - at <= tall / 4 && ink(at)) at--;
            if (right - at <= tall / 4) right = at;
            while (right > from && white - right <= tall && !ink(right)) right--;
        }
        int left = right;
        while (left > from && right - left < wide * 1.5 && ink(left - 1)) left--;
        int w = right - left + 1;
        if (w < wide * 0.8) return null;
        if (w > wide * 1.2) left = right - wide + 1;                                      // touching the name's last letter
        int dots = right + 1, stop = right;
        while (dots < Math.Min(W - 1, right + tall / 2) && !ink(dots)) dots++;
        for (int x = dots; x < W && x <= dots + tall / 4; x++) if (!ink(x)) { stop = x; break; }
        return new[] { left - 1, right, stop };
    }
    static int Ink(byte[] px, int S, int x, int y0, int y1, int light) {
        int n = 0;
        for (int y = y0; y < y1; y++) { int i = y * S + x * 4; if (Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])) >= light) n++; }
        return n;
    }
    // What the reader mixes up in a name, by width: 1 or l (a 1 is three times as wide as an l or I), 0 or O, o (it
    // starts lower), _ or -. A letter for each, . for the rest, ~ for a space (' if not after a 1); cut apart at several levels, as letters can touch.
    static string Shape(byte[] px, int S, int from, int to, int y0, int y1, int tall) {
        var all = new System.Collections.Generic.List<string>();
        foreach (int light in new[] { 120, 110, 130, 100, 140 }) {
            var s = new System.Text.StringBuilder();
            for (int x = Math.Max(0, from), at = x, last = x; x <= to; x++) {
                if (x < to && Ink(px, S, x, y0, y1, light) > 0) continue;
                if (x > at) {
                    bool one = s.Length > 0 && s[s.Length - 1] == '1';
                    if (s.Length > 0 && at - last > tall * (one ? 0.24 : 0.27)) s.Append(one && at - last < tall * 0.45 ? '\'' : '~');
                    last = x;
                    int top = y1, low = y0, most = 61; double wide = 0;
                    for (int k = Math.Max(0, at - 1); k <= x; k++) for (int y = y0; y < y1; y++) {
                        int i = y * S + k * 4, v = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]));
                        most = Math.Max(most, v);
                        if (v >= light) { top = Math.Min(top, y); low = Math.Max(low, y); }
                    }
                    for (int k = Math.Max(0, at - 1); k <= x; k++) {
                        int v = 0;
                        for (int y = y0; y < y1; y++) { int i = y * S + k * 4; v = Math.Max(v, Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]))); }
                        wide += Math.Max(0, v - 60.0) / (most - 60);
                    }
                    wide /= tall; double start = (top - y0) / (double)tall;
                    s.Append(low - top < tall / 5 ? (start > 0.62 ? '_' : '-') : wide < 0.15 ? 'l' : wide < 0.28 ? '1'
                             : start > 0.21 && wide < 0.75 ? 'o' : wide < 0.38 ? '.' : wide < 0.485 ? '0' : wide < 0.62 ? 'O' : '.');
                }
                at = x + 1;
            }
            if (!all.Contains(s.ToString())) all.Add(s.ToString());
        }
        return string.Join(" ", all.ToArray());
    }
    // Light at the top and bottom of a column, and nothing in between.
    static bool Ticks(int[,] v, int x, int y0, int L) {
        if (x < 0 || x >= v.GetLength(0)) return false;
        bool top = false, low = false;
        for (int k = 0; k < 3; k++) { top |= v[x, y0 + k] >= 110; low |= v[x, y0 + L - 1 - k] >= 110; }
        for (int k = Math.Max(3, L / 4); k < L - Math.Max(3, L / 4); k++) if (v[x, y0 + k] >= 110) return false;
        return top && low;
    }
}
// Trade chat by the shapes of the game's own letters (CHAT_FONT, at the size chat has on a 1920x1080 screen): right to
// the letter where Windows' reader guesses, and many times faster. Rows seen the last time aren't read again.
public static class RqTab {
    // Which chat tab is open: "trade", "other", or "" (can't tell). By the gray text in the box you type in, or, with
    // something typed there, by the Trade tab's icon (CHAT_TAB): dark on white while it's open, light on dark otherwise.
    // CHAT_BOX is a picture of SEND MESSAGE TO TRADING, 11 rows high, column by column; compared letter by letter, so the
    // mouse can lie over a few.
    const int Tall = 11, First = 13;                     // letters before TRADING
    const int IconW = 22, IconH = 19;
    static int[] icon; static int[][] spots; static int[] iconAt;
    static int[] pic; static int wide; static int[][] letters, probes; static int[] at; static bool seen;
    static RqTab() {
        var d = Convert.FromBase64String("__CHAT_BOX__");
        wide = d.Length * 2 / Tall; pic = new int[wide * Tall];
        for (int i = 0; i < pic.Length; i++) pic[i] = i % 2 == 0 ? d[i / 2] >> 4 : d[i / 2] & 15;
        var found = new System.Collections.Generic.List<int[]>(); var pairs = new System.Collections.Generic.List<int[]>();
        int from = -1;
        for (int x = 0; x <= wide; x++) {
            bool ink = false;
            for (int y = 0; y < Tall && x < wide; y++) ink |= pic[x * Tall + y] > 4;
            if (ink && from < 0) from = x;
            if (!ink && from >= 0) { found.Add(new[] { from, x }); from = -1; }
        }
        letters = found.ToArray();
        for (int n = 0; n < First; n++) {                 // a bright spot of each letter and a dark one next to it
            bool done = false;
            for (int x = letters[n][0]; x < letters[n][1] && !done; x++) for (int y = 2; y < Tall - 1 && !done; y++)
                foreach (int to in new[] { 3, -3 })
                    if (!done && x + to >= 0 && pic[x * Tall + y] >= 14 && pic[(x + to) * Tall + y] == 0) {
                        pairs.Add(new[] { x, y, x + to }); done = true;
                    }
        }
        probes = pairs.ToArray();
        d = Convert.FromBase64String("__CHAT_TAB__"); icon = new int[IconW * IconH];
        for (int i = 0; i < icon.Length; i++) icon[i] = i % 2 == 0 ? d[i / 2] >> 4 : d[i / 2] & 15;
        pairs.Clear();
        for (int x = 0; x + 4 < IconW; x += 2) for (int y = 1; y < IconH; y += 3)
            if (Math.Abs(icon[x * IconH + y] - icon[(x + 4) * IconH + y]) >= 12) pairs.Add(new[] { x, y, icon[x * IconH + y] > icon[(x + 4) * IconH + y] ? 1 : -1 });
        spots = pairs.ToArray();
    }
    // The Trade tab's icon there?
    static string Icon(byte[] v, int W, int x0, int y0) {
        int up = 0, down = 0, wrong = spots.Length / 4;
        foreach (var p in spots) {
            int c = (v[(y0 + p[1]) * W + x0 + p[0]] - v[(y0 + p[1]) * W + x0 + p[0] + 4]) * p[2];
            if (c < 25) up++;
            if (c > -25) down++;
            if (up > wrong && down > wrong) return "";
        }
        double p1 = 0, q = 0, pp = 0, qq = 0, pq = 0; int n = icon.Length;
        for (int x = 0; x < IconW; x++) for (int y = 0; y < IconH; y++) {
            double g = icon[x * IconH + y], h = v[(y0 + y) * W + x0 + x];
            p1 += g; q += h; pp += g * g; qq += h * h; pq += g * h;
        }
        double there = qq - q * q / n, same = (pq - p1 * q / n) / Math.Sqrt((pp - p1 * p1 / n) * Math.Max(there, 1));
        return there < n * 100 ? "" : same > 0.85 ? "trade" : same < -0.8 ? "other" : "";
    }
    // Does that letter of the picture stand there, on whatever is behind it?
    static bool Fits(byte[] v, int W, int x0, int y0, int[] letter) {
        int a = Math.Max(0, letter[0] - 1), b = Math.Min(wide, letter[1] + 1), n = (b - a) * Tall;
        double p = 0, q = 0, pp = 0, qq = 0, pq = 0;
        for (int x = a; x < b; x++) for (int y = 0; y < Tall; y++) {
            double g = pic[x * Tall + y], h = v[(y0 + y) * W + x0 + x];
            p += g; q += h; pp += g * g; qq += h * h; pq += g * h;
        }
        double across = pp - p * p / n, there = qq - q * q / n;
        return there > n * 100 && pq - p * q / n > 0.8 * Math.Sqrt(across * there);
    }
    static string Tab(byte[] v, int W, int x0, int y0) {
        int off = 0;
        foreach (var p in probes)
            if (v[(y0 + p[1]) * W + x0 + p[0]] - v[(y0 + p[1]) * W + x0 + p[2]] < 25 && ++off > probes.Length / 3) return "";
        int same = 0, trade = 0, ink = 0;
        for (int n = 0; n < First; n++) if (Fits(v, W, x0, y0, letters[n])) same++;
        if (same < 9) return "";
        for (int n = First; n < letters.Length; n++) {
            if (Fits(v, W, x0, y0, letters[n])) trade++;
            int lo = 255, hi = 0;
            for (int x = letters[n][0]; x < letters[n][1]; x++) for (int y = 0; y < Tall; y++) {
                int c = v[(y0 + y) * W + x0 + x]; lo = Math.Min(lo, c); hi = Math.Max(hi, c);
            }
            if (hi - lo > 40) ink++;
        }
        return trade >= 4 ? "trade" : trade <= 2 && ink >= 3 ? "other" : "";
    }
    // Where the last Look saw the gray text: x, y, and the bright and dark spots in it (probes) as x,y,dark x;... or "".
    public static string Box() {
        if (!seen) return "";
        var s = new System.Text.StringBuilder();
        foreach (var p in probes) s.Append(s.Length > 0 ? ";" : "").Append(p[0]).Append(',').Append(p[1]).Append(',').Append(p[2]);
        return at[0] + " " + at[1] + " " + s;
    }
    public static string Look(Bitmap shot) {
        int W = shot.Width, H = shot.Height;
        seen = false;
        if (W < wide || H < Tall) return "";
        var d = shot.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride; var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        shot.UnlockBits(d);
        var v = new byte[W * H];
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) {
            int i = y * S + x * 4; v[y * W + x] = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]));
        }
        if (at != null && at[0] + wide <= W && at[1] + Tall <= H) {       // where it was the last time
            string tab = Tab(v, W, at[0], at[1]);
            if (tab != "") { seen = true; return tab; }
        }
        for (int y = H - Tall; y >= 0; y--) for (int x = 0; x + wide <= W; x++) {
            string tab = Tab(v, W, x, y);
            if (tab != "") { at = new[] { x, y }; seen = true; return tab; }
        }
        if (iconAt != null && iconAt[0] + IconW <= W && iconAt[1] + IconH <= H) {
            string tab = Icon(v, W, iconAt[0], iconAt[1]);
            if (tab != "") return tab;
        }
        for (int y = 0; y + IconH <= Math.Min(H, Math.Max(180, H / 3)); y++) for (int x = 0; x + IconW <= W; x++) {
            string tab = Icon(v, W, x, y);
            if (tab != "") { iconAt = new[] { x, y }; return tab; }
        }
        return "";
    }
}
public static class RqRead {
    public const int Tall = 20, Low = 16, Ph = 4;        // rows of pixels per text row, those with letters; pen positions per pixel
    class Glyph { public char Ch; public byte[] T; public int[] N; public int From, Wide, Step; }
    static Glyph[][] font;                               // [pen's quarter pixel][letter]
    static RqRead() { Load("__CHAT_FONT__"); }
    static void Load(string packed) {
        var from = new System.IO.MemoryStream(Convert.FromBase64String(packed)); var to = new System.IO.MemoryStream();
        using (var z = new System.IO.Compression.DeflateStream(from, System.IO.Compression.CompressionMode.Decompress)) z.CopyTo(to);
        Load(to.ToArray());
    }
    // one letter: char, advance in 1/64 px, first row, rows, first column (quarter px from the pen, +32), columns, then the picture
    static void Load(byte[] d) {
        var all = new System.Collections.Generic.List<Glyph>[Ph];
        for (int k = 0; k < Ph; k++) all[k] = new System.Collections.Generic.List<Glyph>();
        for (int i = 0; i < d.Length; ) {
            char ch = (char)(d[i] | d[i + 1] << 8); double adv = (d[i + 2] | d[i + 3] << 8) / 64.0;
            int r0 = d[i + 4], rows = d[i + 5], c0 = d[i + 6] - 32, cols = d[i + 7]; i += 8;
            for (int ph = 0; ph < Ph; ph++) {
                int a = (int)Math.Round(ph / (double)Ph, MidpointRounding.AwayFromZero), b = (int)Math.Round(ph / (double)Ph + adv, MidpointRounding.AwayFromZero);
                var g = new Glyph { Ch = ch, From = a, Wide = b - a, Step = (int)Math.Round((ph / (double)Ph + adv) * Ph), T = new byte[(b - a) * Tall] };
                for (int x = a; x < b; x++) {
                    int c = x * Ph - ph - c0;
                    if (c >= 0 && c < cols) for (int y = 0; y < rows; y++) g.T[(x - a) * Tall + r0 + y] = d[i + c * rows + y];
                }
                g.N = Norms(g.T);
                all[ph].Add(g);
            }
            i += rows * cols;
        }
        font = new Glyph[Ph][];
        for (int k = 0; k < Ph; k++) font[k] = all[k].ToArray();
    }
    // How much ink each column holds (a length: two columns differ at least as much as their lengths do).
    static int[] Norms(byte[] o) {
        var n = new int[o.Length / Tall];
        for (int x = 0; x < n.Length; x++) { int e = 0; for (int k = x * Tall; k < (x + 1) * Tall; k++) e += o[k] * o[k]; n[x] = (int)Math.Round(Math.Sqrt(e)); }
        return n;
    }
    // The 20 rows of pixels of the text whose [ ends at y1, as 0 (background) to 255 (letter), column by column.
    static byte[] Ink(byte[] px, int S, int W, int H, int y1) {
        var v = new byte[W * Tall];
        var peak = new int[W];
        for (int y = 0; y < Low; y++) {                   // (further down: only a picture on the row below)
            int at = y1 - 15 + y;
            if (at < 0 || at >= H) continue;
            for (int x = 0; x < W; x++) {
                int i = at * S + x * 4, m = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]));
                v[x * Tall + y] = (byte)m; if (m > peak[x] && y > 1) peak[x] = m;
            }
        }
        var hist = new int[256]; int n = 0;              // the middle brightness of the 31 columns around: what's behind the text
        for (int x = 0; x < Math.Min(15, W); x++) for (int y = 0; y < Tall; y++) { hist[v[x * Tall + y]]++; n++; }
        var o = new byte[W * Tall];
        for (int x = 0; x < W; x++) {
            if (x + 15 < W) for (int y = 0; y < Tall; y++) { hist[v[(x + 15) * Tall + y]]++; n++; }
            if (x - 16 >= 0) for (int y = 0; y < Tall; y++) { hist[v[(x - 16) * Tall + y]]--; n--; }
            int back = 0, c = 0; while (back < 255 && (c += hist[back]) * 2 < n) back++;
            int hi = 150; for (int k = Math.Max(0, x - 9); k <= Math.Min(W - 1, x + 9); k++) hi = Math.Max(hi, peak[k]);
            int lo = Math.Min(Math.Max(50, back + 12), hi - 60);
            for (int y = 0; y < Tall; y++) o[x * Tall + y] = (byte)Math.Max(0, Math.Min(255, (v[x * Tall + y] - lo) * 255 / (hi - lo)));
        }
        return o;
    }
    const int Bad = 6, One = 255 * 255;                        // a pixel that's all wrong
    // The letters that fit best, left to right: text, where each starts (quarter px), and its misfit (in 1/100 wrong pixels).
    // \u0001 stands for a picture, \u0002 for what isn't a letter it knows.
    static string Read(byte[] o, int W, out int[] pens, out int[] off) {
        int N = W * Ph + 1, end = 0;
        for (int x = 0; x < W; x++) for (int y = 0; y < Tall; y++) if (o[x * Tall + y] > 120) end = x + 2;
        end = Math.Min(W, end);
        var ink = Norms(o);
        var best = new int[N + 128]; var from = new int[N + 128]; var by = new char[N + 128];
        for (int p = 0; p < best.Length; p++) best[p] = int.MaxValue;
        var junk = new int[N + 128]; var jfrom = new int[N + 128];
        for (int p = 0; p < junk.Length; p++) junk[p] = int.MaxValue;
        for (int p = 0; p < 6 * Ph && p < N; p++) best[p] = p * One / 40;
        int beam = 7 * One, last = end * Ph;
        for (int p = 0; p < last; p++) {
            // a picture: any run of columns, at a price
            if (junk[p] < int.MaxValue) {
                int c = junk[p] + One * 28 / 100 / Ph;
                if (c < junk[p + 1]) { junk[p + 1] = c; jfrom[p + 1] = jfrom[p]; }
                if (junk[p] < best[p]) { best[p] = junk[p]; from[p] = jfrom[p]; by[p] = '\u0001'; }
            }
            if (best[p] == int.MaxValue) continue;
            int low = best[p];
            for (int q = Math.Max(0, p - 10); q <= p + 10; q++) if (best[q] < low) low = best[q];
            if (best[p] > low + beam) continue;
            if (best[p] + 3 * One < junk[p + 1]) { junk[p + 1] = best[p] + 3 * One; jfrom[p + 1] = p; }
            int x0 = p / Ph;
            foreach (var g in font[p % Ph]) {
                int a = x0 + g.From, b = a + g.Wide, c = best[p], to = x0 * Ph + g.Step, most = Math.Min(Math.Max(best[to], Math.Max(best[to + 1], best[to - 1])), c + Bad * One);
                char was = by[p];
                if (g.Ch == 'I' && was >= 'a' && was <= 'z' || g.Ch == 'l' && was >= 'A' && was <= 'Z') c += One / 10;
                int least = c;                       // skip what can't fit without looking at each pixel
                for (int x = a; x < b && least < most; x++) { int z = (x < W ? ink[x] : 0) - g.N[x - a]; least += z * z - (z < 0 ? -z : z); }
                if (least >= most) continue;
                int k = a * Tall, stop = Math.Min(b, W) * Tall, t = 0;
                while (k < stop) {
                    int e = 0;
                    for (int y = 0; y < Tall; y++) { int z = o[k++] - g.T[t++]; e += z * z; }
                    c += e;
                    if (c >= most) break;
                }
                if (k < stop || c >= most) continue;
                for (int d = -2; d <= 2; d++) {
                    int q = to + d, cc = c + (d == 0 ? 0 : d * d == 1 ? One * 15 / 100 : One * 6 / 10);
                    if (q > p && cc < best[q]) { best[q] = cc; from[q] = p; by[q] = g.Ch; }
                }
            }
        }
        int at = last; for (int p = last; p < last + 60 && p < best.Length; p++) if (best[p] < best[at]) at = p;
        for (int p = Math.Max(0, last - 3 * Ph); p < last; p++) if (best[p] < best[at] - One) at = p;
        var s = new System.Text.StringBuilder(); var pen = new System.Collections.Generic.List<int>(); var bad = new System.Collections.Generic.List<int>();
        while (at > 0 && by[at] != 0) { s.Insert(0, by[at]); pen.Insert(0, from[at]); bad.Insert(0, (int)((best[at] - best[from[at]]) * 100L / One)); at = from[at]; }
        pens = pen.ToArray(); off = bad.ToArray();
        for (int i = 0; i < s.Length; i++) if (s[i] == 'I' || s[i] == 'l') s[i] = Tip(o, W, pens[i] / Ph, s[i]);
        return s.ToString();
    }
    // I or l? The same stroke, but l starts half a pixel higher: its two top rows hold 1.2-1.5 times the ink of one row
    // further down, those of I 0.5-0.8 times. was: what it stays when that isn't clear (something lies over the letter).
    static char Tip(byte[] o, int W, int from, char was) {
        int stem = -1, most = 0;
        for (int x = from; x < Math.Min(W, from + 4); x++) { int n = 0; for (int y = 3; y < 11; y++) n += o[x * Tall + y]; if (n > most) { most = n; stem = x; } }
        if (most < 8 * 120) return was;
        int top = (o[stem * Tall] + o[stem * Tall + 1]) * 800 / most;        // in 1/100 rows
        return top > 40 && top < 95 ? 'I' : top > 105 && top < 170 ? 'l' : was;
    }
    // Where the rows are: the bottoms of the brackets (a line 15 or 16 px tall with ticks at both ends), then every 20 px.
    static int[] Rows(byte[] px, int S, int W, int H) {
        var n = new int[20]; var low = new int[H + 20]; 
        Func<int, int, int> v = (x, y) => { int i = y * S + x * 4; return x < 0 || x >= W ? 0 : Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])); };
        for (int x = 1; x < W - 4; x++) for (int y = 0; y < H; y++) {
            int y0 = y; while (y < H && (v(x, y) >= 110 || v(x, y) + v(x + 1, y) >= 230)) y++;
            int L = y - y0; if (L < 14 || L > 17) continue;
            foreach (int s in new[] { 1, -1 }) {
                bool ok = false;
                foreach (int dx in s > 0 ? new[] { 2, 3 } : new[] { -2, -1 }) {
                    bool ends = v(x + dx, y0) + v(x + dx, y0 + 1) >= 150 && v(x + dx, y - 1) + v(x + dx, y - 2) >= 150;
                    for (int k = y0 + 4; k < y - 4 && ends; k++) if (v(x + dx, k) >= 110) ends = false;
                    ok |= ends;
                }
                if (ok) { n[y % 20]++; low[y]++; break; }
            }
        }
        int best = 0; for (int k = 0; k < 20; k++) if (n[k] + n[(k + 19) % 20] / 2 > n[best] + n[(best + 19) % 20] / 2) best = k;
        if (n[best] < 2) return new int[0];
        var rows = new System.Collections.Generic.List<int>(); int first = -1, end = -1;
        for (int y = best; y < H + 20; y += 20) { int c = low[y] + (y > 0 ? low[y - 1] : 0) + (y + 1 < low.Length ? low[y + 1] : 0); if (c > 0) { if (first < 0) first = y; end = y; } }
        if (first < 0) return new int[0];
        for (int y = first - 20; y <= end + 20; y += 20) if (y - 15 >= -2 && y <= H + 2) rows.Add(y);
        return rows.ToArray();
    }
    class Row { public int Y; public byte[] Ink; public string Text, More; }
    static Row[] last = new Row[0];
    // Nothing a letter could hide in differs between two rows?
    static bool Same(byte[] a, byte[] b) {
        if (a.Length != b.Length) return false;
        int n = 0;
        for (int k = 0; k < a.Length; k++) if ((a[k] > b[k] ? a[k] - b[k] : b[k] - a[k]) > 70 && ++n > 2) return false;
        return true;
    }
    // Chat in that picture as JSON: [[y, "text", where its last letter ends], ...] top to bottom, y the middle of the row.
    // more: a row that wasn't there the last time also gets every letter it was read as, where each starts, each one's
    // misfit, and its ink (for ChatLearner).
    public static string Look(Bitmap shot, bool more) {
        int W = shot.Width, H = shot.Height;
        var d = shot.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride; var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        shot.UnlockBits(d);
        var ys = Rows(px, S, W, H); var now = new Row[ys.Length]; var before = last;
        System.Threading.Tasks.Parallel.For(0, ys.Length, new System.Threading.Tasks.ParallelOptions { MaxDegreeOfParallelism = 4 }, n => {
            var row = new Row { Y = ys[n], Ink = Ink(px, S, W, H, ys[n]) };
            foreach (var old in before) if (Same(old.Ink, row.Ink)) { row.Text = old.Text; break; }
            if (row.Text == null) row.Text = Said(px, S, W, H, row, more);
            now[n] = row;
        });
        last = now;
        var s = new System.Text.StringBuilder("[");
        foreach (var row in now) { if (s.Length > 1) s.Append(','); s.Append('[').Append(row.Y - 8).Append(',').Append(row.Text).Append(row.More).Append(']'); }
        return s.Append(']').ToString();
    }
    // Another font (packed like CHAT_FONT): the letters ChatLearner has learned.
    public static void Font(string packed) { Load(packed); last = new Row[0]; }
    // What it makes of pieces of ink (base64, ';' between), as JSON: [["text", misfit], ...]
    public static string Check(string inks) {
        var s = new System.Text.StringBuilder("[");
        foreach (var one in inks.Split(';')) {
            var o = Convert.FromBase64String(one); int[] pens, off; string text = Read(o, o.Length / Tall, out pens, out off);
            int sum = 0; foreach (int k in off) sum += k;
            if (s.Length > 1) s.Append(',');
            s.Append('['); Quote(s, text); s.Append(',').Append(sum).Append(']');
        }
        return s.Append(']').ToString();
    }
    static void Quote(System.Text.StringBuilder s, string text) {
        s.Append('"');
        foreach (char c in text) if (c == '"' || c == '\\') s.Append('\\').Append(c); else if (c < ' ' || c > '~') s.Append("\\u").Append(((int)c).ToString("x4")); else s.Append(c);
        s.Append('"');
    }
    static string Said(byte[] px, int S, int W, int H, Row row, bool more) {
        int[] pens, off; string text = Read(row.Ink, W, out pens, out off);
        if (more) {
            var m = new System.Text.StringBuilder(","); Quote(m, text);
            m.Append(",[").Append(string.Join(",", pens)).Append("],[").Append(string.Join(",", off)).Append("],\"").Append(Convert.ToBase64String(row.Ink)).Append('"');
            row.More = m.ToString();
        }
        // a dot or two far behind the last word is the game showing through
        text = System.Text.RegularExpressions.Regex.Replace(text, "(?:\\s{4,}\\S{1,2}|\\s+['\"`~_,.|=+*\\-\u0001])*\\s*$", "");
        var s = new System.Text.StringBuilder("\"");
        for (int i = 0; i < text.Length; i++) {
            char c = text[i]; int from = pens[i] / Ph, to = i + 1 < pens.Length ? pens[i + 1] / Ph : Math.Min(W, from + 9);
            if (c == '\u0001' && Platinum(px, S, H, from, to, row.Y)) c = '\u0002';
            if (c == '\u0001' && to - from > 22) s.Append("\\u0001");      // wider than a picture, or much narrower: something
            if (c == '\u0001' && to - from < 12) c = '\u0003';             // lies over the text
            if (c == '"' || c == '\\') s.Append('\\').Append(c); else if (c < ' ' || c > '~') s.Append("\\u").Append(((int)c).ToString("x4")); else s.Append(c);
        }
        int n = text.Length;
        return s.Append("\",").Append(n == 0 ? 0 : n < pens.Length ? pens[n] / Ph : Math.Min(W, pens[n - 1] / Ph + 9)).ToString();
    }
    // The platinum picture is about the only solid grey one.
    static bool Platinum(byte[] px, int S, int H, int from, int to, int y1) {
        int n = 0, r = 0, b = 0, first = to, end = from;
        for (int x = from; x < to; x++) for (int y = Math.Max(0, y1 - 15); y < Math.Min(H, y1); y++) {
            int i = y * S + x * 4;
            if (Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])) < 110) continue;
            n++; b += px[i]; r += px[i + 2]; first = Math.Min(first, x); end = Math.Max(end, x + 1);
        }
        return end - first > 11 && end - first < 22 && n > (end - first) * 15 * 0.6 && Math.Abs(b - r) < n * 40;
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
        if ($cmd.StartsWith('font ')) {
            [RqRead]::Font($cmd.Substring(5)); [Console]::Out.WriteLine('{"ok":true}'); [Console]::Out.Flush()
            continue
        }
        if ($cmd.StartsWith('check ')) {
            [Console]::Out.WriteLine('{"said":' + [RqRead]::Check($cmd.Substring(6)) + '}'); [Console]::Out.Flush()
            continue
        }
        $parts = $cmd.Split(' ')
        $x, $y, $w, $h = $parts[0..3] | ForEach-Object { [int]$_ }
        $shot = New-Object System.Drawing.Bitmap $w, $h
        $g = [System.Drawing.Graphics]::FromImage($shot)
        $g.CopyFromScreen($x, $y, 0, 0, $shot.Size)
        if ($parts[4] -eq 'b') {
            $said = [RqTab]::Look($shot); $g.Dispose(); $shot.Dispose()
            [Console]::Out.WriteLine('{"tab":"' + $said + '","box":"' + [RqTab]::Box() + '"}'); [Console]::Out.Flush()
            continue
        }
        if ($parts.Count -gt 5) {
            foreach ($box in $parts[5].Split(';')) {
                $a = [int[]]$box.Split(',')
                $g.FillRectangle([System.Drawing.Brushes]::Black, $a[0], $a[1], $a[2], $a[3])
            }
        }
        $g.Dispose()
        if ('tl'.Contains($parts[4])) {
            $said = [RqRead]::Look($shot, $parts[4] -eq 'l'); $shot.Dispose()
            [Console]::Out.WriteLine('{"chat":' + $said + '}'); [Console]::Out.Flush()
            continue
        }
        $lines = @()
        $n = 0
        $spaced = $null
        foreach ($pass in $parts[4].Split(',')) {
            $size = $pass.Substring(0, $pass.Length - 1).Split('x')
            $inv = [Globalization.CultureInfo]::InvariantCulture
            $sx = [double]::Parse($size[0], $inv); $sy = if ($size.Count -gt 1) { [double]::Parse($size[1], $inv) } else { $sx }
            # never past the biggest picture Windows' reader takes (a big area at 4x would fail outright)
            $most = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension - 1
            $chat = 'sn'.Contains([string]$pass[-1])
            if ($chat -and -not $spaced) { $spaced = [RqPrep]::Space($shot) }
            $from = if ($chat) { $spaced } else { $shot }
            if ($from.Width * $sx -gt $most) { $sx = $most / $from.Width }
            if ($shot.Height * $sy -gt $most) { $sy = $most / $shot.Height }
            $big = [RqPrep]::Make($from, $sx, $sy, $pass[-1])
            $ms = New-Object System.IO.MemoryStream
            $big.Save($ms, [System.Drawing.Imaging.ImageFormat]::Bmp); $big.Dispose()
            $ms.Position = 0
            $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
            $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
            $lines += @($res.Lines | ForEach-Object {
                $at = @($_.Words)[0].BoundingRect
                @{ text = $_.Text; pass = $n; named = $(if ($chat) { [RqPrep]::Named(($at.Y + $at.Height / 2) / $sy) } else { '' })
                   words = @($_.Words | ForEach-Object {
                    $r = $_.BoundingRect
                    ,@($_.Text, ($r.X / $sx), ($r.Y / $sy), ($r.Width / $sx), ($r.Height / $sy)) }) } })
            $bmp.Dispose(); $ms.Dispose()
            $n++
        }
        $shot.Dispose()
        if ($spaced) { $spaced.Dispose() }
        [Console]::Out.WriteLine((@{ lines = $lines } | ConvertTo-Json -Compress -Depth 6))
    } catch {
        [Console]::Out.WriteLine((@{ error = $_.Exception.Message } | ConvertTo-Json -Compress))
    }
    [Console]::Out.Flush()
}
"""
# Each read looks at the grab several ways and combines them: Windows' reader drops short codes like 'K7' in
# Warframe's trade window font in one treatment and not another. <scale across>x<down><p plain | g gray |
# i contrast+invert | m brightest channel, contrast+invert | x brightest channel, contrast | s like m and n like p, for
# trade chat: links spaced apart, pictures wiped; "named" says where in a line the buyer's name is (_name_at)>.
# Picked on a 22-relic inventory grid (2026-12-15): '1p,1i,1g,3p' got 15 right and 7 wrong (N26 read as N2...);
# these two got 21 right, none wrong. Gray all but drops blue, and the names are light blue on navy.
OCR_PASSES = "4x3x,4x3m"
# The gray text in the box you type in while trade chat is open, at 1920x1080 (RqTab): 11 rows, column by column, half a
# byte a pixel. From two screenshots, 2026-12-22. CHAT_TAB: the Trade tab's icon while it's open, 19 rows.
CHAT_TAB = (
    "7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u6oiIiIiIru7u7kARERERBO7u7uUbzMzMs07u7u513u7u2SKu7u7u7u7u7SAF7u7uzO7u7u"
    "kBvu7u5T3u7u7Tbu7u6xCu7u7uzO7u7EAC3u7u7u7u7sojne7u7Vfu7u7TO8zMzKFe7u7uMBEREREE7u7u6oiIiIiIru7u7u7u7u7u7u7u7u7u"
    "7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u4="
)
CHAT_BOX = (
    "A81wBcUA/a9wPPWPAF0ACurQAOMAP58ACpAE8vogP1PcBfwAfv8gABAAAQAAAAAAAAeqqqqqqq/Mz8zM+sAD8QAurAA/EALqwAPxAC6sAD8QAu"
    "igABAALAAAAAAABFVVVUVVr///7u/xz7UAAAAAf/UAAAAALfoAAAAACP9AAAAAA++QWIh4iO/a//////8AAAAAAAAAAAAAAJ3d7d3d2vmZmZmf"
    "rAAAAAP6wAAAAD+PAAAAB/L4AAAC+gf+mZv+AAOu7scAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAr//////6/7d3d3cY//gAAA"
    "AAXP+jAAAAAY/8UAAAAAb/AAABj/1QAFz/swAY//gQAAr/2ZmZmJ7u7u7u4AAAAAAAAAAAAAAK//////+uiI+IiPrAA/EAP6wAPxAD+sAD8QA/"
    "rAA/EAP2cAAAACkAAAAAAAAIlAA4IA799QT/R/EHwADNrQAOIAT54ADIAE9PgAXyC9CPwAr/9QAVAANRAAAAAAAAAFYQAlAAz/8wX/FfQJwAHc"
    "rQAOIAX64ADHAD9fUAbgCeCvwAz/9wBXAAaEAAAAAAAEAAAAA5/wAAKO/7QAff/OoAj/xgDKAJ/8YAygAAff/OoAAAAX7/xQAAAAKP8AAAAAAE"
    "AARmZRAAPv///5AOwgAAj3fxAAAAn60AAAAE+uAAnABPbzAKwAfgz5CvmPkAnAru7AAAAAAAAAAAAAAAB6qqqqqqr8zPzMz6wAPxAD+sAD8QA/"
    "rAA/EAP6wAPxAD+bAAEAA8AAAAAAAAAAAAAAAAAAAAAAAAAAAAAJoAAAAACsAAAAAArAAAAAAK53d3d3ev///+7/rAAAAAAKwAAAAACsAAAAAA"
    "RQAAAAAAAAMzIAAAv///9QDOUAAq9V8gAAAK2eAAAABPrQAAAAP28AAAAI4OsAAAX4A+/d3/oAAGmqgwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "mwAAAAAKwAAAAACsAAAAAAroiIiIiK/u7t3e6sAAAAAArAAAAAAKwAAAAAA0AAAAAAAAAAAAAIzMzMzMyvqq76qqrAAKwAAKwACsAACeAAvQAA"
    "X2BN9gAAr/94//0AAhABM4AAAAAAAwAAAAGO8AAAbP/GAFv/36AH/9cQygCf+1AMoAAo7/vqAAAAOf/6MAAAAEr/AAAAAABQAAAAAAB7u7u7vM"
    "r7u7u7v6wAAAAD+sAAAAA/jwAAAAby9wAAAfsI/Id5/xAFz//pAAAAAAAAAAAAAAAAaIiIiIiK7u7u7u4AAAAAAAAAAAAAADRERERESv//////"
    "LfpBAAAACP9AAAAAA++QAAAAAJ/jAAAAAE/4BGZmZm78r//////wAAAAAAAAAlVUAAAt////gA7TAACPZvEAAACvnQAAAAT50ACbAD9fIArABu"
    "DPgK6I+QCsCv/9AA=="
)
# How each letter looks in the game's chat at 1920x1080 (rows 20 px apart), for RqRead: measured on 12 screenshots with
# a typed-out copy (2026-12-22), 4 positions per pixel across. Letters nobody typed there are Roboto's, which is close.
# With it 99.8% of 18,000 letters came out right, against 97% with Windows' reader.
CHAT_FONT = (
    "zX1JzHY5dpa/vypJdaeSandGha5/cDeddKZuYmhCGBOcMAYC5DKGJIRgSJjClMssNkheIBQWSFwJIYTExhILtnjF3gt2rCwFxNpMEjsw5znH0/"
    "3+76+uyqTc+ut7fd/3vvfax2d4zmC/L9X/Uurh5YN6pf6fenj31ceVlkMprayTQ2mnjiCHMkGFzEdSNunY+KjqqFu76X5Nxvv+4iPgenvIocw5"
    "HqVxf6O+50F92atPaGutNud5WhtjdK7WetiSkzNXOI0+nNXKoHfrupTSm6/7tDqePXzly88oOawah/b9lf5FaTqjdJHmaZWp0rwcNw01E3W70h"
    "BG052XNG0LMXPT+pYqbpLCGVstdIHJMZaWL6/MUUqtLRzG+qu2kprT6qAPy3VW6kigUcTD4cGxxBIM9+GKZz6kD95b6YPz1ow+RM19cC2kIn04"
    "W6559iFLH1JtKVBX/ezDGWvLEX3w3MGtD3b04dTch3D53gflD0NPY0JJHwb50PSTZoPUfpGcpoSPzyjzTH31yxfzA6O2Q/t+aqljylyHXEIzTX"
    "9L4HscKdGTTMt86UU9ptlu1eHrubVilEntxD1qLY0YOFTM1NFixNuOeJfmuHpfqO/6wlhCsSaDaJ6HThfw267RndOFq+nJtjnjC+7QDJ4f3FU9"
    "3qa+6ZZ9aR4Nhz8tVD6rXj6LFR3Cl027nC+BzjA1ttFUJNAwJXmeilnj8Vr6EgoR4qxW+nm2YGkgp0uZu8fcF0PFDUytJKC1ZB67Tu1icjQmIZ"
    "MgMHHwxUjPP3K5tNCcLjGh01pZzJk7xrTgEs3X/Vr17589vPvi2+S98bFd8+f8Md++Upx3KLW4cQkx2NnbZ4m5c4+6ruMso+21Lf3R0RINtcgu"
    "5rtoEV7QCG2X5Bq0PdEkHvRd0ikQyHSSyJGIZXpgSIFmVV+4h6sFlALBiadIddA30SeTanYmJsM0Cfi2cLR2RvM8MC9q+qY1fXC+eOOEyQ2N2F"
    "9BCJyDjrUI6cthSuNR2xz1UTOz40mfnum8ElQQTctxESPgmzQp50kyixkisiUZncdcoWs0coduESOoROxpV5unqV8vlMQYBuWTP/Nol8ijlxkB"
    "NboopjVT6sx5Sq+7wpxzjfF+Vv0I8cLSrG59fIb5NdLOp9AMItSgq4ynB5CtqHSRj0GDORrUCNHe1nRhZgqJj6+nJ+5wjRTXRdJJE3q2VCpRkE"
    "hH8gHlBlmsJK7WV7C5aTqRnclo66Yz+ERkUpP+UpAIahuiqiYVabgNvZaJBeR6V0MLaNN9znrUpOmeMbmYiTRkZ2gyA2n10E5flCdFi6/EkOkv"
    "RmRyIbqa3BJEmBQ76Z4cWPdAKI/gWGrRJ8P6zXOb5clfDf2Tecskxr2dW07dGKlawtl6O3VbwVPltZ7zSTwSNtl1m3Y16pvVv1Pqy16+wxZUe9"
    "KrOsTobS6F1H7JROh4GX0S52hHZvRb1Bcf1Cdefu24oVY3bW3t7Q3CDLs2N+44FmNYfwIHnMMmEEMIYuj6ILR+hK5BxjlTxfiUI4BEzMlD8Ev1"
    "XXsV8OxRclc+pNcOKPLkBuPTLBmyo71rxtMIj7rRxZXDV7sNo/izbAMxxfuw67zg3Y0Oyj0+v9NJ6c+pf0R0fP7JeLvQxXjs50eM535OPb3284"
    "sM8dZPk73J15K8QDydy5I+WDQyPHqYVtg7osthgLuMS1BvOtV0HtYeJzU0T0NNgcabulogQpcUYxpKnDQhT1wtnctMyPRGzcHMUZBSLWtkpBVT"
    "ury588XOKII5cXyr+tcP6r3ngg4Ou1saBQz15tN46o00KgS/k9KnKVCvn+ozl7h9eOXs12kmXaHfeEp4Km03Pq+StynWROR4O81xn++U9vk947"
    "n3mXTQPkBSpffx3ohDHPmI537ZD2OMXYc5bod9dPptBPveeuf5S/7e+P799eqEjPkNr2loxydeiaVI7r2nf6SVvafzVOjB/Mp/yKqUUlIFs9aa"
    "u3IZrzQYUvLclSfvvz0/vuHzcD16jfdX5vFvV/9Rffzt5x9nRKzdaUg6LMH4w18EGPJBgkN6OOhCkARm8zvUv334ii83Xy80uvhFdNf+t33g3w"
    "9zjfwV5SEq5ZgmZHDvd6qHh48/M+8QHx466KwrOSNFn59X//Lh4d3n37gptrQz+eKYq663c11X17yumPiQJjJ1kbZEm67HDOkfIQM02rzC0RVi"
    "EEicS43ytqanpGO7YmjKeQ96eBuWw1xlPIX05LyCwPOS6asuhRsuu8vfk9p/F9kvqE/DHYVyY8kR++UgH4IaL/J6I3pAqryAWWHYKti1QcucaN"
    "FB8C4SKqCjku9BfSZ+JzjkTTvZpTY0/Nb7k9PRBhosfoCHs4ZBffJeB0Q09ZrNduXVLE81tzuco3nU9bTKbhJrrmKa709ImjqHw5OdJ5ODERca"
    "xUUGhY5GYP9gASXvFBZOBhxu1CGLEkI4u2/YKfnr1HcRcc0nd4ov42riZs2XoV/saNuaviebx2r6NoIX2rdzHi2N45TB4Ag8e7CX9Szz8HEem6"
    "LUZh7fpb4Ro3mpBODLWLpF0wQrr9ABNrB8Z1KiITfJ6yPUeMmoGvGHl/43UwXFkOfvhD9MSa0zhWvnaBLyHbOb82AKS1/u0+/bMZoXeabS1ORW"
    "a/naQYBLN0aqoQFmE8EIaMAva0dz5AIFBuLtgm5GU7USG/QENaGbL2kSxGfdZRrhO/FWdSVfQUSamkQSI0Oe2FRvBtZ9kPnSEhL6JNH51afub5"
    "opxcJkgDaOfUR22oNA1FbhyfC7lYZZxNMuNMCuOnwNLIcQ6JxZHBxHVpjOgSkN0dHizEMOMaYuZrpNOeSm0NnIu2E0LZOcudcxyTmGQDPUCNk3"
    "r00stnmbSOoc+Tzt8oXQzUmcQiSvsUWESuBucHTKIgJ06cjq5gDnhALhI/hsgVbZf3GI2dGfX6++k2j3/NXrvsHWtHbJXViyNGFPmE166vR/6m"
    "jqXOo1HdVyDfUVe5NcNJOvfqegpEmY9uhNW8ikcZNUiZPpozsBwXHzZJFBU191BGXICHsSR7IcB0kynA5y5S7yTxDTxN+rayj6e4lKRrNHPXHB"
    "IUFPfI3l2/ua/cCUeWG+p5ubE7BFV0DT36A+C7Xw/o1dN0NDup90IVkT7XyAmNBdj0g0JP1bK+FcaCKvSBWEKk1SBaR6a+Gpj1fL18V6t1zEKo"
    "zIEo3Rk/IV45cZl4LN0Czn5NH6ZLNt7wZmV25e6w6RFQrftyJwU9AMpGFoltBEyMu3iObRInnJF4dMaqNBWYZWiDxnxdFY8inp3qwnCQ6SxGoR"
    "Zb/FJ+j/L6pvgNS/310PPRzUYYg1PFWJh5Hrn3OCAtARZrhiyAdb5Ao2OgEhMemG+pECcUsmkSdv2mWycTVA5zrEGUuypCA8d7g4snjc4VChCy"
    "LHCNgm53MqgLKa9WkyRpElXJCYjFAL7NlcrFgiKQFbMgKJJ00n9e6o+AbRuHlXcJ9KzpszFwcaaCiaI7eEvIYHZK7csRRiYl5Pz59av1F9G5Hx"
    "xQv1pOQbu3lFy2tbaPDKv5gmjKU0CUFH5g+aN3JTmUeB5YjDWXkS8Kvyrss03sTXEoAKh3PUJHOZPWFxalpSNvCOr0wqRJDgRZA86v7gc+iiq4"
    "QBU69aptpqM4pATTOb01+82hZd08vLXyBjqkj13epzIO7LOwRf0Vh2VQxcBEMgghAyjCK0NyLiPEAyqAkJGep4jhp8rBXJVPU1xurJKhBOLMYK"
    "WCypkFAlWw+bY7K2RKCcs3qtAzOmmK9ubTRbG2A1jPioYpn0YEyzTNdobqZru0MD0zpwJ8TghAUNjBYIgmA0CI+j36ZkTaqJmJqU6kmWN9EoEj"
    "GxrjmWM2NABGtopiLDY5vIL7AJTKwj0gNsuixpY01/Di0RB/7zm9SnYMVevsmCaTf5mLS6G6GVigCiMg64qiEDYD10QcNoaBYTdAKC7IJ34es4"
    "QsEn5gVYyspQ0TyEFgDHjJ40kg4dfzF6EqS1N+3eNKs5sDxd68YdMEdeKA/Nc7QOdnORSaCrSiJcRpOdNX0L/sRZEpkKS6NIEUmixtHMjH9VPB"
    "KMNE0/hTXEEQF9mYFtQKTvjs+/R/28evsd87EB00Qn6CwKgcbTX4O8VidfP/urt0J6Lxpdmd+s/pN66yufv7sDujlrdm/2+AJ520rm7zjJhY8s"
    "dYn87a6TaHix+/iJNKQW2BwxOKN7lHVK7/IskPP4Lao+vP0VL34NuEUeeu6ub6gCu8UfSt3Vrhz5rV3LcyCIMDa+cRTPyZ7s8MWLDAd9MV4abJ"
    "ZPDdGgztE/opLKgb5tMRxIaMiEOjlCDk44qma11wxSTKY5BKPp+zBtOjqOxHrxQ635rerzz97+ss+87y4SFDIZrnKrx/+pRdJKbsN6L4735A++"
    "sZ1+5D8O6WVzkM/OrfXBb1P/4+Htdz716S3Oau2HCVDpzhU8WWBwnjptEOekP5yqA1yGLEJE4KRCJUHLI1KB+CnHUIvgFLyHz2BPJfMHL4ZdGZ"
    "YlEkFxGNvBuTtVgohm7umW2MN/BKpP8bm6G9aENXTr3nOtI7rYPegReoojELyFzn67yg8P74L7NtdXb4FlF7a46LK/Oi1P2NSyOb3LIPm6sGiQ"
    "6BCIR0zJfjhmizhTlKMmGMH5HthPV3SSlFfTpOGQsSUarzasYr+GMH4g+8W4kqyRQ4IPAyWjIM8iJBW7ZeW0bTedHgnda7jvqAEYjkbruWFG9S"
    "tg41NaQenzNE84Kb9D/eRbD++9tAPCmM34WoQV9brBFa/glhFHnHzEwO0FSD0DS55U5BVz7wnZqOv0PvRQvSvJW2OPS0h9Fu6YPoRVYg9wGWSE"
    "aWgjPsWG181sneGcx8IUoCUzibacEKJ7MdndCQx3ZAn1mTMB3Vky/ch3HIk0O7QK3U4z6Qqxgq7aSigmRmDLYoBnCRWdPkJIzAGXuNAYTuLeZH"
    "1AcsqIkU/2JBDOqhR2LTqc8lzKafD8LMVZXj61eQRp+FQiiVCkciryg0fY/qlGVYQ8yCbjjhNEyQY51OLDxeq2GOqVLshiwAYX7S+kpRs5ERHV"
    "DAfdNgMakqjrxLcNkSbpLAR/uDOHP2iSCowI0qsMvJCL1UI6ITo3xqSrJAByCJ9Mzpm6/cs99eR6Kqe/CAf51F1iTtbYIe6+XP5w58DmNpUYQh"
    "wZH6Qxci5Rz6QtGefkl0YIKwnGwMbf0ljaDGb/XvWzz9R7zz+3p5rUTHl3o7qjUq/uWaxbliCU/ewsbVdSuW2nJOWtbFkZmp+4nkGXJrdCxq01"
    "v55Rl8jD9WvbNx1xda5xBphp0s8B2bUv5DDa4Xtbums+9Dj19EWSlnEaGvsE45QQ0aH2Uzbo6+IW3ToFZrrMPDUY6Wmmz3/w4OYpdyvWa2X2AL"
    "miuo0+bSl30nhbQpNITq6P3YKf9PFmA/C0Pf0F6u1Z3Ku2W1Y31XuJTrqngcLd6toPMMZPnn6f+tFnD1/16jN6HUDWfByoQFO9hgwHG89xcPXP"
    "OHgKxC+vDFgRi+GADC4LITSUsOGkWLLT1rKxJlNFQADPbOJa9ljblzoxA1J/2JPy6MSOkxm/M03gx4To4hN17wDo7gICxMfwixLDlsrY+eQoHY"
    "MNGJ7EHhNjWvJO63Ew+xN5yKkjB4qjDZmc3loKAxB9Bo1aIcGpQNpE17TxS14owPjTqqf8/Sem2ejfqX4CKY9PS7FAj2bpM8YoVSIknD28r8DE"
    "5NgZjt/RLLJ4HfROSgW+RmjJH0fA3MYWyPsnb57z3ch4hOZ0Lxwg38kMP7sIdmZtnGdqIpRZRXHsaYxraz6dCHkyJzIVnF03E9+2a5Et7eJWMs"
    "a0nmErSTVBBnQD1Xr9EWm3zBrFRZr1wIrxwl/HwpqgDgzjRCl24w5FLg9g76PXYplefuPUP0HkEKn/nmLQW+Zhy0dsEjUrMEibtPEmNUeao0GS"
    "5GgsR3wsKv0Cm2+k85ZwWvN37MSd8WO7554WnbsZoNkhaM10JsYhAnrqNyl/g3jwASarTFxSHhKJhmxUMThSpsJfdiiKEObVjnTLyD+SzrKrsg"
    "Ev368++Ux94vmrx0pQf6COfCrnvhLuQoo1hz2ANI9OiU0/MgfN4w3nm9bkVBGB3ubxp8fANEqi8GcG46ZefOI8PvG5eerc/Co+r/dzhjvbOVu8"
    "fs4BabOyjO6YRvbRjDN//oD6Wo7n662Q4iNJ5WpWJFIrX4u6h1TIeB4slZFFk3sqgvUr1Yxf8to0m1Ikwc3DL8q6RVQm2OG38pPZ/F3qnw4rs9"
    "USLTl0F2kryapw1ZlUOl0cxQJ61sBPjWv0zpZIdi6JoJ5iZQgC1gM8jwhOr/7hHOhIal9T3SDNp4fmmaop1JUhb09m3l/LsUO+e/M4R/KPA+m9"
    "CUfeSOYdpLKSvOVwTz1W042mrwb+NJr0fdRiIvadSCeSzSBrZEtUKB0mN/QkM+TJ5EIZcICxiJ5gV52bVToAruRpOhQ5E2Rxfrf6V+Dnb9ky2X"
    "sh0IJxG4i7MXFPpdV6Zla++Mt3yGXquF9c3uBXWVNPAWXEi1olElzo7wLMGk4p88DfjTqbOghPVhU8thMfJlJGx+9R7z08vPvqq9QGxdGvcatj"
    "VTuoc5Y7pJuZ2U3KjtWRpYkdxHd0z+tLPuKhfy8H7GfKXufpf+jNY9rg6+brXCvxfLZ5xTHLj5Td6gKP+lQdyFYoYj5CU6/mVgS1ReDyapY8Ft"
    "AQPB+kbc0syq7i2KZcnxBvJhpwCyiYkeNkrfj71E89U1/9/Jv1m1HIB2OQTbBfQx8b+72GPO44Qzh5fMaMJKCSc7UDcfjedVKuS6lL6mirytkL"
    "rELbay9z24orDWl6vVXw1M1fji23sMoUSFnPQJoj+wAdOHjm0lcbvhAcsGNwkUXaSZceppS3e3GIkq/4fmnh2xG6NLKEQ8u9JEAa+nPiNhrXJK"
    "Orx2qKLQDMOSQVjlnM36tVVoxpGcx4c86PO658rA5+v9KCTDZN7uexyf4bkMl8sy22aItfVgXV0zLyUZofRfbML2VTL0E26al4iHY/qL73LSLj"
    "d25kdB+FjK1t7+YBBht7KTgC4kYsHhohph7eQxyrx8o4lNSL1zUWAI1qSHJpLj0DbeNtG+nedl4yokYIEY3Kc7r5vCHdfIQ7ccmIUNE3y4xNrd"
    "jSatJj6gp15e3GM57X497o/rG6ph91+KA+dt8ZCW87wmE9bYFAWX8zIOLWY64zOnaCIEI+0JcMHUwSQoRX6CU87YOnZWhqOraJ3ab7D6h/84xM"
    "6rfu0a3dOttjfkttAOmNJpXhV38f8zmWWloi/zFMam5z9RW0m10zsNSejlsI0be2Fvv0NWM9lxI2g1jXAq/9g7RsKSIVZklF26plV0kEkuZuFW"
    "G2FV0621q/YLYPbso8oqJCd3RZqR9DM6FmdHjAJA0TojDdph1d7foYomwW7G7pfsGH/oPqn3Mw3dwDY+Z1C4wn3tJN53lsizvgwriterpuma0o"
    "roybhOOxhUFsuIV5iFlokXiE5Eq+nKqDFr76/ItrRN8RuzEW48jrFldTfXmkPL7cKmTF2VkBsNbrU3cstXlBakSvlnrdAkBPnZanT+1TD9pCRa"
    "szs5NbyEhuaIcfJ8PuCwB73KgT3HW+zMLpw06jAps4MnVI4lsmVHaNVK6tEsmMc13XDClJryHXM4dhUbO0oq4amiFs65e3ENPd6f0h9dOw268W"
    "wrZugfbzDRGF5Vjszc3z8H1ZhX86ohA/QmggfrjQwGthhDKXYPAM86JZmd28mpLY4XpjsSUWlYQyQeQ4m7NPTks+du4tNY45IhXVtoTNKIHLdS"
    "qlM4VVAtcn6w+pn8O62M/dJ4JxeV/0RKTKueeeTSRN0zN4MFS1RokXoWS8VlktiKLTxDbUtxJo2rgda0B8iBlM0nw0NN+LLDGoa3IsOfiyMLkz"
    "8y6bu0Ts7V0kdxHbpe9N7S0GfhPAve03hbDi4PUmdDcN08dlIDMS5ycEkxlPS2Cmcv0waFKkMKmQ4idaoVYqCW8zpPZSr6Tx5YPTDJG9QhNkXl"
    "jaWaY0R1ueKGFUN42t/7D6Ma7P3yz5Zv79L1DMJHDHkZJfzsDdLlCrKb4oT5gszeH5knQtp04qz5lrVhMqsJqr1NxZiCmdUbXEknKJ10lfISki"
    "LEcuOEpzT0TMC9G9FuMKYAvZsoAV4niiQzaJRCX2mlJt7TYB9o+oHwB6+vSjlUh2eaoONlLKrswFGTOMXz1HphxHBC4OWDmWIeoXDcMy/Kw5Eh"
    "wikIIYl2RjD6AJLEdBf1pkPj2T8CPo4bKYO5BJi3wK9WS7gNW2XT64amO0rbTxOVYUDbnJh7R574HA32Xa48G+CvFREUayyzKNyl26mIyyIVsv"
    "OxdwOVmJXE7PC52zbARwAZph0AcXy+Mm7HlqHmEvo2eeP2XFpjlYd5nJ89p86bgRt39Y/SAqKT+zLbz04Ze1BvhDNieUu+oE26gjH0ebEP5q5S"
    "ato7kuqDO/spJfdiW/9K/AgEJ8ir7WPRXQOdQ/RrDs1Uz6raCNUdPf8Ga6GORXjSYpyel4lImlSzVja5jIeTNxPhc815szkLde1y368ksYWHvD"
    "Eq361INXjM3OghCI/ABLVzuWy6Cnx5DVthZ9+AtkwoeaP9XcLYeI+kfVzwDwf/a4LQm01m8RF4sl9relHaH421rnrdZFUvfb5ez3ndskl700Rq"
    "pFtstRz7FfDtd/W6QMb7qGR5dvnaFpnk7+eFo0+5rOVrYCIMeF51uJT2p7+cgeD+ghCXWvTLnXA+X7sM79vjNS0S+d3pK5jZjLYxY9EBMoxz7a"
    "ujBdKDvpECnYKHW2Vjc6hr0Dr09ZvS3lD/EWiD/v4bf7Ngp/TB1vPXzliy9ucryh/a3+wse5TUso12hfWIzvZvo3B777SSybIwNSLIbGAn2DhV"
    "wBjki+4ARSG9dfjlANAX26PmFBqUG7yjJDbc7IuEvx9TK32lguf+wXEPIqUilCuIbT4/pAWT57rzbQvRINoV+IzrkLDIyumQuF9aehkTtCEzQm"
    "lJ2dKK30CNNAEFPnTeyX0csxES7yvUgbjxRy8kTLJeak+xYO+pgDI+Ob0MgiE4KhtMXcZxg+GtlFdgBbGoESkQgReMDS+VHlVjqvaoyz9iqALC"
    "VsmgcPCELPQ6FhwgZQ2BiBBm9wHY2OKG1tpzlNBlKTVcaBfZh4xFzuRLNpUYl6oSUeRlgz7w8zGIUA7AghWDM9kU1x/HH1w7wh1uImt0IM5+lm"
    "aCgMw2Lz1cMKKFsdGc/SQndkPQG8vuyFjKeRMM2ByE3kgDuvifGI4emM8B199cJuKRzuroWkuLs/2DHpFGep5Tbj6HUEqXRaYak4o1Wo9fUzpt"
    "SNELngY/Md9KRHqsi5sxLy4g1ajiZLTAgB6tiyofsj6k8y7lzlb1h68RKoog9T6LEsB0BwzKjUyCrQx9eMwk8R1dcS9GOryNvk/U+oH2fYtK0a"
    "3/bK2Jrn0rLXymVcq7JvW2l0zmAQ1gCnpW2nVnKrRJLoNUOEboaNoHDLSizMt7GWFFGFriBTEqecYHQtvV49zoISvd7FtZIaImWdnGQmXZkrPc"
    "+5PN9NL3zrmZvhZTIhYxR2GQi/lHpYdAgrAHmt8OO+kmPLiCxS/0mekxdGbcuAxt1tmFDWl4nFQh2V9brM+qXQRhPVdb1Jnv5oni31ps3l6E1P"
    "ve/NkyRGmhqFetLEm73JWSNZ5MarW7nJeSb+msHGRtI8mE7c9H2hNRa5MR+j6SXuh9qCnrVCUz5HcxSMotmDwGh2NkQzzzquIZC6nWmU4ZfpVu"
    "u8amK2QuHNHuo/pf63Uu+9ek+tNDQmQrzskY028Xb4cjtCvR0bmJcStv2rdLpFyE5I93aUq22he52vWzFsusrtNOy7zKh43kplr9Ns68pICfyI"
    "+rmHh/eef9OjnOt52Q+ADld299MblHC87HUBi1zLtnUREkPXtkQz7cCoi/y+RRE5i/vtzzvU8/dTrLQkypsdv+04FPnrtMUw76eM08pOr6PUfD"
    "ttO63d/ZTs93V3TcPdPT0f0Vi9lv/809gO873333sUmr/uuO1+6h9N/61wmtzJR6dmO8rugl5XXXWVUlvZdn7eS73YD8m343wkDOftcPp+/Kj6"
    "Fw8PX/7iG5cLb9wsrrJYsKA9giEE5bESq5BihZ0mP7dmrw9EfFCNe0DRIwwpf+Ud+VSulG/xHXy/W7+zPGWUc/VFc/rH1H94ePfZ+6R2m/0o/1"
    "VbbDIHawmtflx9/kG99eI9zWaWrIxDYo1cC+Oqs/U0OcJLP0g/XpweRwHYn1Hf9Oztd16+v6Nx20H6iT3nDIrAiiV7YQimnTod2Jou2nqQPqbx"
    "tYPUBhCSS0WTCicoxLvXRVWwQI8MFnYhA5og9cnrvRq2FsXqMwczxq+uyPseJQf0GiIpYBSoBnpic6RFK1aRu+ZyDVzJTVxCfNKy72468BDXZ1"
    "3ipPZ02KWkwnBq3p+g8ar3zPtbIQ7v7RBvNRyu7LX2stRV0hZVgNAot+cNLBIhdph4Lk3GAivq/nn6IPtR0tPPCgUuYXXUbCdShyYNXCErVebi"
    "AtFybmgAicDbIW5iy83cGE/fTiW4PIMEEvNfp8ctWDDQ4bgVG8I4bsUVHWasw0MI3rlzFhd5lKeXmcSheaxlLQLn7Te3shN2QraNFElqg7mtL3"
    "t6Pc6tlFj/WfV/H4hVP7W233OC3Ml5ylC3HtuveaADXqTL2cBWDZb9k6PlQqMh0J9ULXk0NYrOHdu9hTrIIxDbtkG9QdT5Oj4f1/f6Sl4ur8lp"
    "AiKxJbHYn+06JXR/WOjt1AxqCTn+DCN5nVK2zktSLevjn1Qvnql3n9peZA9JmmPCau2vONxzrCsYy6S4zjMNbAZa9GL7isC760DrOGRhhOKolp"
    "MvZA6VSk2YTLowRh9rW+zUF37aFcnauW5nyL29862wtGxJVDq65j6IXEjujHvIe3HoAEbV5KGT6IaKtTLVW2yQyGaFJpntBv+Jx7Ic6VhAqLjN"
    "hthVOh72euRtiwz951R7ePtjL19u3NmZD/2RxWs+yyYZkpSWvToaGBCFTC1hm5wTew1hv5ZYbcO2nyon6LdUsNMFFF+FmmxYXa9EJRJ9RUeaRw"
    "3LDTPecb1BWgaKtSFRRtccVeWCPOCJagpkbC9s4AlUnVhEsNo9cJ+tgs/mE5S94XWeRsqmzIcqpRROVD+EbQy/gQl0/+we+FF30KLKXeRvtW5S"
    "eD8mgxyStpVQHjTvS3GrWGpb1XfYf3Y7PdrtlNylNLAHFwScvf6OK/DIkhnBLfxchIG2XkFp1O30HOsc5dSvvUgVL1rfqZHcDaHdQa8O99N7hE"
    "z9eWWevc1bqckCV2HFMArhkNjrqPkEJQLrDFaI2OLE04RjP0Cr/AW1GLBN7EH4LFjjEZ9oCcrLEP4kbZWlTAIq7+qmQveoA4xIL2Vx3Jwy35aY"
    "780l8G2ZsG4xHFI64sQSrLRN9s4NSDxdMqmoCjoLg8fTpIJtaD00ayUnhiaPN6I5U7fQ1K8yw/d61QurmZok8doKRtfau7+gvo4076v3typgvQ"
    "MFt8FWv/lVfgOofiY4az24b8JgKNUJbVVJ+WJnjc0Zd9dpA84b05SNLepmPDcm3Pnz3t6u3ytFt0omFMZPEavlmPJFoKavP5Q48FhRc9S1ekbn"
    "baWNj0OgEP8c0sTrFnD8lPo/Sr1rPgZLN+uM6IpZQYa0XT/AI4PGwlC9Cnh7H27KrB0DDh91uXp50T8Nv/oTn/rkI0/okfcZH53Xe/7PNPXa+f"
    "YMDZHYxmTISMIVO4P4IiE1tY8HkdN9TIxYbuen2mnBNVBYpzGOQ1Sss1vB84eqdX+69BWf/0X1Xx7A/7vPZDf29ze/7cnCzbbtCyZrGXLmWr1e"
    "JdDCqhJsx6wxM2tNM3Zw2TIPq1QvLYDJrsiCojPsRd5jh3G45Bi1c2TvTOh4FDsn2Dq3rGMnjvmfd1IX17rJniSCVA65McujXuXxvWAzb6bt2q"
    "h6vIHQ+i+p/878r3eXeKugcJsvvCGWuiGZtr9vtyl5Hb3I8ZfV97319juvvjAKo3qJp+xhQ87S2JC6i3cporOwRZ6U65bezR5CGQHZETEZ0YxR"
    "ADl00ngd+mcEr2etTp/olkQJt+pZKVep+OVaCk7k9P45sd5FY7tx6p/OF/fPZsf9OzqzjK0Hxh4AQ48+7l97U/+Oe//INeKj9P7F3r++L2l2Qs"
    "Cqo9CvbwkUCaR3/Sez/VfU15Cz/er9x9M+5nvphm69uh0ZCMfXrtx62n1suBu/xDg/6nhbFttUqsx/33Q1Df1vewd1lKoBgDCpHXV9TYT076+q"
    "b0dw4cWX9Ng4bo4dN8RLca0EgiYOW+BZMvbYBAUeGzbywo6SstzlkmTKLOF1HYXY1z0287TnVqfnJtAxy1YjhIe8AR7yLWLwR/eYjHhRRYoWga"
    "3gbTGa8zQ5sjHMYZbX9jPq08/efte8v0m62kRdbUEHzWVw8kfnJepaZKCJqWM+YOYjeAdeLAHkPpk/OWfZPSXhDAlhymZMexxhDyLsntjNc9s9"
    "Ord5ersHKGsXuV0KghpSQJVAv764KBCc8327mkPo6HsCq9ah0S/OAA4PdpYJMl1HpADLthcYnl7xX1PfTTTGloaGy9hGuWIaAdhjuGWj2DT2cs"
    "SKLcxN9+Hj4KYLVcJ9c07Sf0b35Su5HOQdSyGFyMnuBR+v02mn37Ya4+b5bm2RWZkfqZg88tJlgr8k6dJnOEGV5wsw7SL5hJkF7Nr55cZHK6Kl"
    "N5Oh9jjYXqq/t/+6+n7yfl99zXyjg2c3OXjCGjV0lxqelho+Fn4QRNTDGUXfq3BuLtFNdS2HcKYdZiO/5kP6x06m/htw2N95/qlblQFnGrXsWc"
    "2bPeAXbsimxaI1fjwhkWOJNCDCd+BHYgOStoJ9U3Mm10RzXL/wcgIPNMDBIuy4x9tgOlE5l5dXGhyrnjNI/PO4cB3v3YNCV2WzJlBCYlNIjSDg"
    "WSNM3Unwu12ox6Pp87rgBzlIYC/sEBR5JzAN+wsBIMz3N9UXH559/P2v31HGlohYuZTlVOjXXIfpblvbOpYkAgjM1H1ZfE5uLF2r8xcriDgSaU"
    "GhSQ/rZxCR+elsfYcRzT7idAYX24u9xhqiMHMX49crZu/d31Lf8IzY7+V0UIT7dAfHKN+TfqUBn4le3Y52JYvQrEDYUoS1zdzcZUZAZ0XVrMgy"
    "rzdmrfAs8C2zhudxnVrqv/aFTapkYTv1h/ucWxw9rAPy1yVEU6xeE80Pwvc/q36exPT5y+M1sZjR1pmlmmVCs4KqjhqfWQY1C6BktyDTq4ak3A"
    "g7fYmeQrZLamR87iVPqEDpVUbdQxzVULZvsIJr+VehTiTqjGxzhEiIi32N0zmeiS2B7K2rs/NzF/w4igiON3k3W0b7VP+NYMnz75ip/0Gusaqj"
    "l9S0GvpzM3+EykDHwdHGRUcHAn30kcX2wvgIlTQYlRQU8TDPXth1dIo4JggKavA5BovfMzszV6IdiWmKwhkULOWekySSn/J8ITgX1TBhJPDI30"
    "IJRxaKUX+k+IknBETFtOE7+FkArnzFb5fIlubSL9P7aVEVpc0B1yBaDqkEqeihJ2C4mCsuF7LSH+5X56ra/YGrl9aMKfjb5FYSvd8fe8SNjd2H"
    "UY5dCwhEOSQgj9/VK/yjVa3I/oQFQkx4KJ61OHKBvMnIA5E+CzUXYDlbqmxrMFbMXW2EtvkVpTR431f+UReTsAv4pXEvrL+iexHmbScWxRLWSp"
    "W3muuVOGRMJYET+mIVO7b1HnujjoIi83fUf8Vv3ry8B/fMzWUa2m2lRc7O2oMLRTeuAsfSz0fJomhR/O6bIM82VlZIcrmnebCiEN/QQ8vxXmPE"
    "s7ltpYc01bNYURZO5rXrlrlIx2+bjsk2Y9vvBIG363UvZtxKAh/VVZp7leaj/c009uLL62pIyF6kCQS3lwXw+Dcpb1tRo8jwvYig3YsIVH4UBQ"
    "rmA6PWtyDKbSs4xTuQbzZY27+r/if4/sVxq1k2V9+LJ/UNNeoITPCMIq4mP0ckCiPJq6nyPmL4Tcpi8Eo2md2dk1xoCG6pTvNmk5n31Ay8MqYZ"
    "1MsgdIscn8YyTv4dgtZ/MKzVwpt5tr5pufhJY+G4aaLdTV87qnthhI5jU6tHanQaqb/HyYAXX/fo81WmcJuIe5LhPk36dqrDtnDSuCNyvNI+cY"
    "o1xwR8vUegF0tqUcjKuOXoi/GTvcRlV1FOQ5FIJtyDEg0UYcUOr3C0NPy7I1R7bLF+fcVjL9cI6Ui3IpZz7/vh74mOR6mVx6d/X/28evgq8/F7"
    "HcNyJ7W+1UfcTmJrT61LRyx1j2nfTm5Rqd0H0P9AfQGZna+z98yMv22BGO6n13E/3ar2sam6hfcKw22By4KtlweN6fQ48UtAl+dfY3SEmwpwaM"
    "QO1sd1xUTMYvnHt8LYmR4bU/f1yQwr0twthPfCRp1ISSVuieej3bZrdPdTW6/76fFBauLR6Wme1Bn/UP2zZ1/+tvmMcqfkNfH/iY2Lse1M5B55"
    "ei56jPwwb9fef3cAdf2+b41n+0bI8v8pa2Twe4f8WmVHcninQXbZO3LiLRmwX1oiO3mShsQ09pSz+s/q5bO3PvbifZFQN4CjH0bp3BqOwzX8I5"
    "0nEgW8fT92c94a2PktciYXW/vLEllqZEHLVy9uOsdOFOdYhSgNts/SQHxJfkex/3YkDT3NBhdmm5gd/6wKkqkOmgorHKw0EtLwCNJib3Lkv6QI"
    "s/8qDjekJkfNPZPV/wc="
)


class OcrError(RuntimeError):
    pass


def _helper_parts():
    """OCR_PS1 as (what goes on the command line, first line for its stdin): Windows takes at most 32,767 characters
    of command line, so the C# in it is sent over stdin."""
    import base64
    head, rest = OCR_PS1.split("@'\n", 1)
    source, tail = rest.split("\n'@\n", 1)
    source = source.replace("__CHAT_FONT__", CHAT_FONT).replace("__CHAT_BOX__", CHAT_BOX).replace("__CHAT_TAB__", CHAT_TAB)
    script = head + "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadLine())))\n" + tail
    return base64.b64encode(script.encode("utf-16-le")).decode(), base64.b64encode(source.encode()).decode()


TAB_AROUND = 60       # how far above and under the picked area the tabs and the box you type in are looked for (pixels)


class ScreenReader:
    """Reads the text in a part of the screen. One helper process, started on first use; close() ends it for
    good: a read after that raises OcrError instead of starting a new helper nobody would close."""

    def __init__(self):
        self.proc = None
        self.closed = False
        self.lock = threading.Lock()
        self.skip = []                          # [(x, y, w, h)] on screen that's painted over before it's read
        self.box = None                         # where chat's text box is, as in CHAT_BOX_FILE
        self.learner = None                     # a ChatLearner: gets the new rows of chat, and gives the letters it learned

    def _start(self):
        import subprocess
        enc, source = _helper_parts()
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.proc = proc
        if self.closed:                         # Stop pressed while it was starting: close() missed this one
            self._end(proc)
            raise OcrError("stopped")
        try:
            try:
                proc.stdin.write(source + "\n")
                proc.stdin.flush()
            except OSError:
                raise OcrError("Windows text recognition didn't start") from None
            first = self._reply(proc)
        except OcrError:
            self._end(proc)
            self.proc = None
            raise
        if not first.get("ready"):
            self._end(proc)                     # (not close(): the next look may try again)
            self.proc = None
            raise OcrError(first.get("error") or "Windows text recognition didn't start")
        if self.learner and self.learner.font:
            said = self._say(proc, f"font {self.learner.font}")
            if said.get("error"):               # (it goes on with the built-in letters)
                logger.warning("chat letters: the learned ones don't load: %s", said["error"])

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
        return [_ocr_line(line, x, y) for line in _as_list(self._ask(x, y, w, h, passes).get("lines"))]

    def read_chat(self, x, y, w, h):
        """Trade chat by the shapes of the game's letters (RqRead): [(middle of the row, text, where it ends)], top to
        bottom. Nothing where chat has another size. In the text the character 1 is a picture, 2 the platinum one."""
        rows = self._ask(x, y, w, h, "l" if self.learner else "t").get("chat") or []
        if self.learner:
            try:
                self.learner.saw(rows)
            except Exception:  # noqa: BLE001 - reading goes on without
                logger.exception("chat letters: couldn't look at the new rows")
        return [(y + r[0], r[1], x + r[2]) for r in rows]

    def use_font(self, packed):
        """Read chat with these letters from now on (packed like CHAT_FONT)."""
        self._tell(f"font {packed}")

    def check(self, inks):
        """What RqRead makes of pieces of ink (base64 of its bytes): [(text, misfit)]."""
        return [tuple(x) for x in self._tell("check " + ";".join(inks))["said"]]

    def _say(self, proc, line):
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as e:
            self.proc = None
            raise OcrError(f"Windows text recognition stopped: {e}") from None
        return self._reply(proc)

    def read_tab(self, x, y, w, h):
        """Which chat tab is open: "trade", "other", or "" when it can't tell (chat is closed or has another size). By the
        box you type in, or, with something typed there, by the Trade tab's icon. The area needn't have either in it:
        it looks a bit further up and down. Where the box is goes to the auto-post script (CHAT_BOX_FILE)."""
        said = self._ask(x, y - TAB_AROUND, w, h + 2 * TAB_AROUND, "b")
        if said.get("box"):
            bx, by, spots = said["box"].split(" ")
            box = f"{int(x) + int(bx)} {int(y) - TAB_AROUND + int(by)} {spots}"
            if box != self.box:
                try:
                    save_chat_box(box)
                    self.box = box
                except OSError as e:            # (the next look tries again)
                    logger.warning("chat's text box not saved for the auto-poster: %s", e)
        return said.get("tab") or ""

    def _ask(self, x, y, w, h, passes):
        x, y, w, h = int(x), int(y), max(1, int(w)), max(1, int(h))
        skip = ";".join(f"{a - x},{b - y},{c},{d}" for a, b, c, d in self.skip if overlap((a, b, c, d), (x, y, w, h)))
        return self._tell(f"{x} {y} {w} {h} {passes} {skip}".rstrip())

    def _tell(self, line):
        with self.lock:
            if self.closed:
                raise OcrError("stopped")
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            proc = self.proc                    # close() may clear self.proc while this waits for the reply
            if proc is None:
                raise OcrError("stopped")
            reply = self._say(proc, line)
        if reply.get("error"):
            raise OcrError(reply["error"])
        return reply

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


def overlap(a, b):
    """Do two (x, y, w, h) boxes overlap?"""
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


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
            "pass": int(line.get("pass") or 0), "named": _name_at(line.get("named"), x0)}


def _name_at(said, x0):
    """RqPrep.Named's '52 143 .l1.0 .110' -> (52 and 143 on screen, ['.l1.0', '.110']), or None."""
    start, end, *shapes = [*str(said or "").split(), "", ""]
    return (x0 + int(start), x0 + int(end), [x for x in shapes if x]) if start.isdigit() and end.isdigit() else None


_OCR_TIERS = ["LITH", "MESO", "NEO", "AXI"]   # plus any other era in the relic list (Vanguard...)
_OCR_REFS = ["INTACT", "EXCEPTIONAL", "FLAWLESS", "RADIANT"]
_AS_LETTER = str.maketrans("0158267", "OISBZGT")
_AS_DIGIT = str.maketrans("OQDILJSBZGT", "00011158267")
_AS_DIGIT_ALT = str.maketrans("OQDILJSBZGT", "00011158261")   # a thin 1 read as T ('Neo DI T' is D11)


# Two letters that can come out the same: Windows' reader never reads Warframe's I as I (a capital I read as I - chat's
# font - is an I), nor its O as O, always 0; an L is often read as 1 too, and a G now and then as 0 (Axi G5 was 'Axi 05'
# in up to 4 of 10 looks, 2026-12-19). The first of the two is what it is when the other is never read cleanly.
_ALIKE = {"IL": "1l|", "OG": "0Oo"}


def _alike(name, raw, known_up, strict=False):
    """A relic named from a code whose letter was read as '1' ('Neo 12') or '0' ('Axi 05'): it could be the I or the L
    one, the O or the G one. Both names when both are relics, else None (a clean 'L' or 'G', or no sibling: no doubt).
    strict: chat, where a G is always read as G."""
    tier, code = name.split(" ", 1)
    two = next((p for p in _ALIKE if code[0] in p and raw[:1] and raw[0] in _ALIKE[p]), None)
    if not two or strict and two == "OG":
        return None
    pair = [known_up.get(f"{tier} {c}{code[1:]}".upper()) for c in two]
    return pair if all(pair) else None


def _close(word, choices, cutoff):
    import difflib
    m = difflib.get_close_matches(word, choices, n=1, cutoff=cutoff)
    return m[0] if m else None


def _ocr_codes(token, strict=False):
    """Relic codes an OCR'd token could be: '05' -> O5 then G5 (not in chat: strict), 'AI' -> A1, 'N25RELIC' -> N25,
    'l1' -> I1 then L1 (1 or 2 letters). Case matters only for 'l', which OCR mostly writes for a capital I."""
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
            for table in (_AS_DIGIT, _AS_DIGIT_ALT):           # T as 7 first, then as 1
                code = head.translate(_AS_LETTER) + tail.translate(table)
                if re.fullmatch(r"[A-Z]{1,2}\d{1,2}", code) and code not in out:
                    out.append(code)
    return out if strict or token[:1] not in ("0", "O", "o") else out + [f"G{c[1:]}" for c in out if c[0] == "O"]


def _ocr_tokens(lines, strict=False):
    """[(token, box or None)]: the words of OCR'd lines (strings, or ScreenReader lines with word boxes), split
    the way the parser wants ('[RADIANT]' -> RADIANT), each piece keeping its word's box. An H can be read as '1-1':
    'Axi 1-16 Relic' is H6, not I1 (strict, chat: people do write 1-16)."""
    out = []
    split = lambda t: re.findall(r"[A-Za-z0-9]+", t if strict else re.sub(r"(?<!\w)[1lI]-{1,2}[1lI](?=\d{1,2}(?!\w))", "H", t))
    lines = _in_screen_order(lines)
    for line in lines:
        if isinstance(line, str):
            out += [(t, None) for t in split(line)]
            continue
        words = line.get("words") or [(w, None) for w in (line.get("text") or "").split()]
        for w in words:
            box = tuple(w[1:5]) if len(w) == 5 else None
            out += [(t, box) for t in split(str(w[0]))]
    return out


def _in_screen_order(lines):
    """OCR'd lines row by row, left to right. Windows' reader sometimes hands a grid back as 'Axi', 'Lith',
    'B13 Relic', 'N27 Relic' (each era word a line of its own, out of place); by position, 'Axi' meets 'B13'."""
    def top(line):
        w = (line.get("words") or [None])[0] if isinstance(line, dict) else None
        return (w[2], w[4], w[1]) if w and len(w) == 5 else None
    tops = [top(x) for x in lines]
    if not lines or None in tops:
        return lines                                 # plain text: as given
    order = sorted(range(len(lines)), key=lambda n: tops[n][0] + tops[n][1] / 2)
    rows, row = [], []
    for n in order:
        yc, h = tops[n][0] + tops[n][1] / 2, tops[n][1]
        if row and yc - (tops[row[0]][0] + tops[row[0]][1] / 2) > max(h, tops[row[0]][1]) * 0.6:
            rows.append(row)
            row = []
        row.append(n)
    rows.append(row)
    return [lines[n] for r in rows for n in sorted(r, key=lambda n: tops[n][2])]


def _union(a, b):
    if not a:
        return b
    if not b:
        return a
    x, y = min(a[0], b[0]), min(a[1], b[1])
    return (x, y, max(a[0] + a[2], b[0] + b[2]) - x, max(a[1] + a[3], b[1] + b[3]) - y)


def _read_pass(lines, known_up, tiers, proper, strict=False):
    """
    One OCR pass: [{"relic", "ref", "box", "tier"}] in reading order, every relic named (duplicates kept - two
    slots can hold the same relic). A tier word followed by 'Relic' with the code lost ('Neo Relic') is a slot
    too, with relic None, so a card can still go there and another pass or an earlier read can fill it in.
    strict (chat, where people write prose): an era word that's only close ('one' ~ Neo, 'Mesa') counts only
    with 'Relic' right after the code - 'the expensive one f...' isn't Neo F2.
    """
    toks = _ocr_tokens(lines, strict)
    orig = [t for t, _ in toks]                                   # as read ('l' vs 'I' matters for codes)
    words = [t.upper() for t in orig]
    is_relic = lambda w: len(w) >= 4 and _close(w, ["RELIC"], 0.7)
    codes = lambda token: _ocr_codes(token, strict)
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
            # "Axi A1 x3" stays A1. Tried first: "C1 5" is C15, not C1. ("axi g1 s3" is two codes, not G15)
            nxt = orig[i + used] if i + used < len(words) else ""
            nxt2 = orig[i + used + 1] if i + used + 1 < len(words) else ""
            joined, joined3 = [], []
            if (len(nxt) == 1 or len(nxt) == 2 and len(tok) == 1) and not _close(nxt.upper(), ["RELIC"], 0.6):
                joined = [c for c in codes(tok + nxt) if c not in codes(tok)]
                if len(tok) <= 2 and len(nxt) == 1 and len(nxt2) == 1 and nxt2.isdigit():   # "B 1 4": B14
                    joined3 = [c for c in codes(tok + nxt + nxt2) if c not in codes(tok + nxt)]
            for code, n in [(c, used + 2) for c in joined3] + [(c, used + 1) for c in joined] + \
                    [(c, used) for c in codes(tok)]:
                name = known_up.get(f"{t} {code}")
                if name:
                    hit = (name, n, t, _alike(name, re.sub(r"[^A-Za-z0-9|]", "", tok), known_up, strict))
                    if strict and tok[:1] in "158267":      # chat: '23' is Z3 only if the S wasn't just lost
                        hit = (None, n, t, None)
                    break
            if hit:
                break
        if not hit and tier and i + 1 < len(words) and is_relic(words[i + 1]):
            hit = (None, 1, tier, None)                           # "Neo Relic": the code wasn't read
        elif not hit and tier:                                    # "Meso 4 Relic", "Meso xn 9 Relic": code misread
            k = next((k for k in (1, 2) if i + k + 1 < len(words) and is_relic(words[i + k + 1])
                      and all(len(x) <= 3 for x in words[i + 1:i + k + 1])), None)
            if k:
                hit = (None, k + 1, tier, None)
        if not hit:
            i += 1
            continue
        relic, used, t, alts = hit
        if strict and w not in tiers and not glued and \
                not (i + used < len(words) and is_relic(words[i + used])):
            i += 1
            continue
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
                      "tier": proper.get(t, t.capitalize()), "maybe": alts, "raw": " ".join(orig[i - used:i])})
    return found


def _same_slot(a, b):
    """Two reads of one name on screen: their boxes start at about the same spot."""
    if not a or not b:
        return False
    h = max(a[3], b[3], 1)
    return abs(a[1] - b[1]) < h * 0.8 and abs(a[0] - b[0]) < h * 2


def trade_relics_on_screen(lines, known, limit=6, strict=False):
    """
    Relics named in OCR'd text, in reading order: [{"relic" (None if only 'Neo … Relic' was made out), "tier",
    "ref" (refinement or None), "box" (x, y, w, h of its name on screen, or None)}], at most `limit` (None: all).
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
        for f in _read_pass(passes[n], known_up, tiers, proper, strict):
            slot = next((s for s in slots if f["box"] and _same_slot(s["box"], f["box"])), None)
            if slot is None or not f["box"]:
                slot = {"box": f["box"], "name_box": f["name_box"], "tier": f["tier"], "votes": {}, "ref": None,
                        "maybe": None, "raw": f["raw"]}
                slots.append(slot)
            if f["name_box"] and slot["name_box"] and f["name_box"][2] > slot["name_box"][2]:
                slot["name_box"] = f["name_box"]                  # the read that saw the whole name
            if f["maybe"]:                                        # 'Neo 12': I2 or L2, 'Axi 05': O5 or G5 - a guess, not a vote
                slot["maybe"] = slot["maybe"] or f["maybe"]
                slot["box"] = f["box"] if slot["box"] is None else slot["box"]
            elif f["relic"]:
                slot["votes"][f["relic"]] = slot["votes"].get(f["relic"], 0) + 1
                slot["box"] = f["box"] if slot["box"] is None else slot["box"]
            slot["ref"] = slot["ref"] or f["ref"]
    out = []
    boxed = any(s["box"] for s in slots)
    for s in slots:
        # a code cut short ('N2' of N26: the last digit lost) loses to the whole one read by another pass
        votes = {r: v for r, v in s["votes"].items()
                 if not any(o != r and o.startswith(r) and o[len(r):].isdigit() for o in s["votes"])}
        relic = max(votes, key=votes.get) if votes else None
        maybe = None if relic else s["maybe"]     # one clean read ('L2') settles it, whatever the guesses say
        if maybe and not boxed:
            relic = maybe[0]                        # plain text, nothing to look at again: the I or O one
        out.append({"relic": relic, "ref": s["ref"], "box": s["box"], "name_box": s["name_box"] or s["box"],
                    "tier": s["tier"], "maybe": maybe, "raw": s["raw"]})
    if not boxed:                                   # plain text: each relic + refinement once, unread ones dropped
        seen, uniq = set(), []
        for f in out:
            if f["relic"] and (f["relic"], f["ref"]) not in seen:
                seen.add((f["relic"], f["ref"]))
                uniq.append(f)
        out = uniq
    else:
        out.sort(key=lambda f: (round(f["box"][1] / max(f["box"][3], 1) / 1.5), f["box"][0]) if f["box"] else (0, 0))
    return out[:limit] if limit else out


SLOT_PASSES = "6x4x,8x6x,4x3x"   # one name, bigger: reads codes the whole-area passes lose ('Meso 4' = B14)
TEXT_H = 17   # how tall the names were (px) where OCR_PASSES and SLOT_PASSES were picked. On a bigger screen the
              # same enlargement overshoots: at 1920 wide 4x3 got 17 of 22, scaled to the text 20 (2560: 18 -> 22)
SLOT_FORGET = 3                         # reads in a row a remembered slot can be missing before it's dropped
SLOT_TRIES = 3                          # close reads of a slot that never gets read, before slowing down...
SLOT_EVERY = 5                          # ...to one every 5 looks (each close read is 3 more OCR passes)
CLOSE_PER_LOOK = 3                      # close reads in one look at most (an inventory grid has 20+ names)
IL_SETTLE = 3     # looks in a row a slot reads only '12' (I or L) before it's taken as I: an L reads cleanly
                  # in about 1 pass in 3, so 3 looks of 4 passes + close reads without one is an I. The same for '05', O or G
O_AGAIN = 10      # looks in a row a slot that was a G reads only '05' before it's an O: the other player swapped it (a G never
                  # was read as 0 for more than 5 s)


def _scaled(passes, k):
    """Passes enlarged k times more: '4x3x' at k=0.5 -> '2x1.5x'."""
    out = []
    for p in passes.split(","):
        sx, _, sy = p[:-1].partition("x")
        num = lambda v: f"{max(0.5, min(float(v) * k, 12)):.2f}".rstrip("0").rstrip(".")
        out.append(f"{num(sx)}x{num(sy or sx)}{p[-1]}")
    return ",".join(out)


def _text_height(lines):
    """How tall the names are on screen (px): the middle height of the 'Relic' words read. None if none."""
    hs = sorted(w[4] for x in lines if not isinstance(x, str) and not x.get("pass")
                for w in x.get("words") or [] if len(w) == 5 and w[4] and _close(str(w[0]).upper()[:5], ["RELIC"], 0.7))
    return hs[len(hs) // 2] if hs else None


def _longer(relic, known_set):
    """Neo D1 when Neo D10-D19 exist too: the last digit may have been lost ('D11' read as 'D1')."""
    return any(f"{relic}{d}" in known_set for d in "0123456789")


def _extends(long, short):
    return bool(long and short and long != short and long.startswith(short) and long[len(short):].isdigit())


def _close_read(reader, f, known, strict=False):
    """A closer read of one name, enlarged for its size: what it says, if it's a relic of that era."""
    bx, by, bw, bh = f["box"]
    try:
        got = trade_relics_on_screen(reader.read(bx - bh, by - bh * 0.6, bw + bh * 8, bh * 2.2,
                                                 passes=_scaled(SLOT_PASSES, TEXT_H / max(bh, 1))), known, None, strict)
    except OcrError:
        return None
    got = [g for g in got if g["relic"] and g["tier"] == f["tier"] and (not f["maybe"] or g["relic"] in f["maybe"])]
    if f["relic"]:                                  # checking a short code: only a longer one changes it
        got = [g for g in got if _extends(g["relic"], f["relic"])]
    return got[0] if got else None


TAB_KEEP = 30         # seconds another tab counts as open while nothing says which one is
_TAB_RE = re.compile(r".{0,4}SEND\s?MESSAGE\s?TO\s+(\S.*)")


def _other_tab(reader, area):
    """
    Is chat on another tab than Trade? The box you type in says "SEND MESSAGE TO TRADING", or else the Trade tab's icon
    tells. When neither does (you're typing and the tabs are out of view), the last tab seen counts, another tab only
    for TAB_KEEP seconds; never seen one: it reads whatever is there.
    Kept in reader.tab for the window.
    """
    seen = reader.read_tab(*area) if hasattr(reader, "read_tab") else ""
    if seen:
        reader.box_seen = True
    elif not getattr(reader, "box_seen", False):
        return False                                      # chat of another size: _other_tab_in
    return _tab_is(reader, seen)


def _other_tab_in(reader, lines):
    """_other_tab from what Windows' reader made out, for chat of another size than RqTab knows."""
    if getattr(reader, "box_seen", False):
        return False
    said = [m[1] for m in (_TAB_RE.match(x if isinstance(x, str) else x.get("text", "")) for x in lines) if m]
    trade = any(_close(re.sub(r"[^A-Z]", "", t.upper()), ["TRADING"], 0.7) for t in said)
    return _tab_is(reader, "trade" if trade else "other" if said else "")


def _tab_is(reader, seen):
    if seen:
        reader.tab, reader.tab_at = seen, time.monotonic()
    elif getattr(reader, "tab", "") == "other" and time.monotonic() - reader.tab_at > TAB_KEEP:
        reader.tab = ""
    return getattr(reader, "tab", "") == "other"


def read_trade(reader, area, known, memory, limit=6, chat=False):
    """
    One look at the trade: (lines read, [{"relic", "tier", "ref", "box", "name_box"}]).
    A slot whose code wasn't made out ('Neo … Relic') gets what was read there before (memory: a list this
    keeps between calls - so a card doesn't flicker when one read misses), or else a closer, stretched read of
    just that name. relic stays None if neither works.
    chat=True: a chat window - nothing read on another tab than Trade (_other_tab), no cap, nothing filled in from where it was before (chat scrolls: that spot is
    another message now), and names not made out are dropped. Close reads still happen (they see the screen as it
    is now); what they made of a name is kept by its text and place, so a still grid isn't read again and again.
    The enlargement follows the size of the names (reader.text_h, measured each look).
    """
    if chat and _other_tab(reader, area):
        return [], []
    h = getattr(reader, "text_h", None)
    lines = reader.read(*area, passes=_scaled(OCR_PASSES, TEXT_H / h) if h else OCR_PASSES)
    reader.text_h = _text_height(lines) or h
    if chat:
        if _other_tab_in(reader, lines):
            return [], []
        return lines, _read_chat(reader, lines, known, memory)
    found = trade_relics_on_screen(lines, known, limit)
    seen, close_left, known_set = set(), CLOSE_PER_LOOK, set(known)
    for f in found:
        if not f["box"]:
            continue
        m = next((m for m in memory if m["tier"] == f["tier"] and _same_slot(m["box"], f["box"])), None)
        if m and _extends(m.get("relic"), f["relic"]):
            f["relic"] = m["relic"]                  # read whole here before ('D11'): the short read lost a digit
        if f["relic"] and close_left and _longer(f["relic"], known_set) and (m or {}).get("checked") != f["relic"]:
            close_left -= 1                          # 'D1' with D10-D19 around: one closer look to be sure
            got = _close_read(reader, f, known)
            checked = f["relic"]
            if got:
                f["relic"], f["ref"] = got["relic"], f["ref"] or got["ref"]
            if m is None:
                m = {"tier": f["tier"], "box": f["box"]}
                memory.append(m)
            m["checked"] = checked
        zero = bool(f["maybe"]) and f["maybe"][0].split()[1][0] == "O"      # 'Axi 05': O5 or G5
        zeros = (m or {}).get("zeros", 0) + 1 if zero else 0
        if f["relic"] is None and m and m["relic"] and (not f["maybe"] or m["relic"] in f["maybe"]):
            f["relic"], f["ref"] = f["maybe"][0] if zeros > O_AGAIN else m["relic"], f["ref"] or m["ref"]    # read cleanly here before
            f["maybe"] = None
        looks = (m or {}).get("unread", 0)          # looks in a row this slot's code hasn't been made out
        due = f["relic"] is None and (looks < SLOT_TRIES or looks % SLOT_EVERY == 0)
        # its close read waits for a look with room: not counted (a G is read as G often enough without one)
        waiting = due and not close_left and not zero
        if due and close_left:
            close_left -= 1
            got = _close_read(reader, f, known)
            if got:
                f["relic"], f["ref"], f["maybe"] = got["relic"], f["ref"] or got["ref"], None
        if f["relic"] is None and f["maybe"] and looks + 1 >= IL_SETTLE and not waiting:
            f["relic"], f["maybe"] = f["maybe"][0], None     # never a clean L or G: it's the I or O one (a clean one still wins)
        if m is None:
            m = {"tier": f["tier"]}
            memory.append(m)
        m.update(box=f["box"], miss=0, zeros=zeros, relic=f["relic"] or m.get("relic"), ref=f["ref"] or m.get("ref"),
                 unread=(looks if waiting else looks + 1) if f["relic"] is None and not m.get("relic") else 0)
        seen.add(id(m))
    for m in list(memory):
        if id(m) not in seen:
            m["miss"] = m.get("miss", 0) + 1
            if m["miss"] >= SLOT_FORGET:
                memory.remove(m)
    return lines, found


def _read_chat(reader, lines, known, memory):
    """read_trade for chat: clean reads only (a guess added there stays; chat's font reads I as I)."""
    state = next((m for m in memory if "chat_look" in m), None)
    if state is None:
        state = {"chat_look": 0, "tried": {}}
        memory.append(state)
    state["chat_look"] += 1
    out, close_left, known_set = [], CLOSE_PER_LOOK, set(known)
    for f in trade_relics_on_screen(lines, known, None, strict=True):
        if not f["box"] or (f["relic"] and not _longer(f["relic"], known_set)):
            out += [f] if f["relic"] else []
            continue
        h = max(f["box"][3], 1)
        key = (f["tier"], f.get("raw"), round(f["box"][0] / h), round(f["box"][1] / h))
        if f["relic"]:                                  # 'D1' with D10-D19 around: one closer look, kept
            if key not in state["tried"] and close_left:
                close_left -= 1
                got = _close_read(reader, f, known, strict=True)
                state["tried"][key] = (got["relic"] if got else f["relic"], state["chat_look"])
            out.append({**f, "relic": state["tried"].get(key, (f["relic"],))[0]})
            continue
        relic, when = state["tried"].get(key, (None, None))
        if relic is None and close_left and (when is None or state["chat_look"] - when >= SLOT_EVERY):
            close_left -= 1
            got = _close_read(reader, f, known, strict=True)
            relic = got["relic"] if got else None
            state["tried"][key] = (relic, state["chat_look"])
            if got:
                f["ref"] = f["ref"] or got["ref"]
        if relic:
            out.append({**f, "relic": relic, "maybe": None})
    if len(state["tried"]) > 500:                       # chat scrolled a long way: forget the oldest
        state["tried"] = dict(list(state["tried"].items())[-250:])
    return out


def trade_relics_from_text(lines, known, limit=6, strict=False):
    """trade_relics_on_screen without the boxes: [(relic, refinement or None)], each once, read ones only."""
    out = []
    for f in trade_relics_on_screen(lines, known, None, strict):
        if f["relic"] and (f["relic"], f["ref"]) not in out:
            out.append((f["relic"], f["ref"]))
    return out[:limit] if limit else out


# ---------- Trade Watch, Buyers: WTB messages in trade chat for things you have ----------
# The chat box is read like Trade Watch reads relics, put back together into messages ('[22:51] Name: WTB ...'),
# and every item named after a WTB is looked up in what you own: your items (lastData.dat), your relics, and your
# rivens for sale on warframe.market. How people really write was checked on 150 messages (2026-12-22).

_FOLD = str.maketrans({"l": "i", "1": "i", "|": "i", "0": "o", "5": "s"})   # what the reader mixes up
_TIME_RE = re.compile(r"([01]\s?\d|2\s?[0-3]|\d)\s?[:.;,]\s?([0-5]\s?\d)(?!\d\d)|\[([01]\d|2[0-3])\s?([0-5]\s?\d)\]")
_W = r"(?:w\s?|vv|v['s]?/)"                              # the reader's W: 'W TB', 'VVTB', "V'/TB"
_BUY = rf"{_W}t[b8](?:uy)?|buying|want(?:ing)?\s+to\s+buy"
_SIDE_RE = re.compile(rf"(?<![a-z])(?:(?P<buy>{_BUY})|{_W}[ti]?t[s5t](?:ell)?|selling|trading)(?![a-z])", re.I)
# a time that wasn't made out: '[04 6] ', '[04:1 41 ', '04-181 ', "5) " - still the start of a message
_BAD_TIME_RE = re.compile(r"\W{0,3}(?=[^A-Za-z]{0,3}[\dOolIi])(?:[\dOolIih]{1,4}(?=[\s:.\-)\]}])[\s:.\-)\]}]{1,3}){1,4}"
                          r"|(?=.{0,8}\d)[^\])]{1,9}[\])]\s*")
_NAME_RE = re.compile(r"\s*([_.\-]{0,3}[A-Za-z0-9|][^:;•\[]{1,34}?)\s*[:;•]\s*(.*)$")         # names can have spaces
_NAME_ONLY_RE = re.compile(rf"\s*([_.\-]{{0,3}}[A-Za-z0-9|][^:;•\[]{{1,34}}?)\s((?:{_BUY})(?![a-z]).*)$", re.I)   # its colon not read
_NO_TIME_RE = re.compile(rf"\W*([A-Za-z0-9|][^:;•\[]{{1,34}}?)\s*[:;•]\s*((?:{_BUY})(?![a-z]).*)$", re.I)
_LINK = r"\[[^\[\]]*\]"
# names side by side share what follows: '[A][B] 310', '[A]/[B]riven mod200p', '[A] & [B] Riven mod 250'
_SHARED_RE = re.compile(rf"\]?(?:\s*(?:[/&,+|\\]|and\b)?\s*(?:{_LINK}|[/|\\]\s*\w+))+", re.I)
_RANK = r"r(?:ank)?\s?(\d{1,2}|[Oo])(?:\s?/\s?\d+)?(?![\w])|(max(?:ed)?(?:\s+rank)?|full(?:y)?\s+ranked)\b|(singles?|unranked)\b"
_RANK_BEFORE_RE = re.compile(rf"(?:{_RANK})\s*\[?$", re.I)
_RANK_AFTER_RE = re.compile(rf"[\s\](]*(?:{_RANK}|((?:10\s?/\s?10|8\s?/\s?8|5\s?/\s?5|3\s?/\s?3)(?![\d/])))\)?", re.I)     # '(10/10)'
_PRICE_RE = re.compile(r"(?:\b(?:for|at|max|only|each|offer(?:ing)?|paying|full|set|blueprint|bp|unrolled|trash|mods?|"
                       r"r[i1l]v(?:en)?s?|x\s?\d+|\d+x|[2-9](?=\s\d\d))(?=[\W\d])|[\s=:~\-(@\]])*"      # '3 40p': 40, not 340
                       r"(1\s\d\d(?!\d)|\d[\dOo]{0,4})\s?(p(?:l(?:at)?s?|latinum)?\b)?(?:each\b|ea\b)?(?![\dA-Za-z/:]|,\d{3})", re.I)
# not a price for several but for one: '6x 5p each', 'x6: 5p/ea' ('6:12p per stack' is for the six)
_NOT_EACH = (r"(?!\s?(?:p(?:l(?:at)?s?|latinum)?)?\s?/?\s?(?:for\s+)?(?:each|ea|per|a\s?piece)(?![a-z])"
             r"(?!\s+(?:full\s+)?(?:sets?|stacks?|trades?|6)(?!\w)))")
_PLAT = r"p(?:l(?:at)?s?|latinum)?(?![a-z])"
_DEAL_RE = re.compile(r"(?:(?:x\s?6\s*(?:for|=|:)|\b6\s*x?\s*(?:for\b|[:=]))\s*(\d{1,3})(?![\d/])|"           # '6:12', 'x6 for 10'
                      rf"(?:\bx\s?6\s+|\b6\s?x\s*|\b6\s+(?=\d\d))(\d{{1,3}})(?=\s?{_PLAT})){_NOT_EACH}", re.I)   # '6x40p', 'x6 40p', '6 40p'
# right after a name, a price for several: 'Full 6x:30p', '6 for 30plat', '6/20', '7 copies r0 for 20p', 'x3 5p total'. Six is a
# full trade, so '6x40p', 'x6 40p' and '6 40p' are for all six; 'x2 10p' and '2 40p' can be for each (price_unclear). The reader
# only puts a gap in a price after a 1 ('1 50p' is 150p)
_SEVERAL_RES = [re.compile(r"[\s\])]*(?:(?:relics?|veiled|rivens?|mods?|full|trade)(?![a-z])[\s:]*)*" + amount +
                           rf"\s*(\d[\dOo]{{0,3}})(?![\dOo/:]){_NOT_EACH}" + after, re.I) for amount, after in (
    (r"(?:[x*\u00d7]\s?)?([2-9]|[1-9]\d)\s?(?:x|copies|pcs|pieces)?(?:\s*r\d+)?\s*for\b", ""),
    (r"(?:[x*\u00d7]\s?)?([2-9]|1\d)\s?(?:x|copies|pcs|pieces)?\s*[:=]", ""),
    (r"(6)\s?/(?=\s?(?:[7-9]|\d\d))", ""),
    (r"(6)\s+(?=\d\d)", ""),
    (r"(?:[x*\u00d7]\s?(?=6(?!\d))|(?=6\s?[x*\u00d7]))(6)\s?[x*\u00d7]?", rf"(?:(?<=\d[\dOo])|(?=\s?{_PLAT}))"),
    (r"(?:[x*\u00d7]\s?(?=\d)|(?=\d+\s?(?:[x*\u00d7]|copies|pcs|pieces)))([2-9]|[1-9]\d)(?!\d)\s?(?:[x*\u00d7]|copies|pcs|pieces)?(?:\s*r\d+)?",
     rf"\s?(?:{_PLAT})?\s*(?:in\s+)?(?:for\s+)?(?:total|all|both|(?:al)?together|everything)(?![a-z])"))]
_EACH_RE = re.compile(r"(?<![\w.])(?:(\d{1,4})\s?p(?:l(?:at)?s?|latinum)?|(\d{2,4}))\s?/?\s?(?:for\s+)?(?:each|ea|a\s?piece)(?![a-z])", re.I)
_COUNT_RE = re.compile(r"(?<!\w)(?:x\s?\d+|\d+\s?x|r(?:ank)?\s?\d+)(?!\w)", re.I)       # numbers that aren't a price
_TOTAL_RE = re.compile(r"((?:\[[^\[\]]+\][\s,&+/]*(?:and\s+)?){2,9})(?:for\s*)?(\d{1,4})\s?p\w*\s*"
                       r"(?:in\s+)?(?:total|(?:for\s+)?(?:all|both|everything)\b|(?:al)?together)", re.I)
_SHORT = {"bp": "blueprint", "bps": "blueprint", "neuro": "neuroptics", "neuros": "neuroptics", "sys": "systems",
          "syst": "systems", "chas": "chassis", "p": "prime", "system": "systems", "neuroptic": "neuroptics",
          "nuro": "neuroptics", "nuros": "neuroptics", "neur": "neuroptics", "neurop": "neuroptics", "nuero": "neuroptics",
          "nueros": "neuroptics", "neruo": "neuroptics", "neruos": "neuroptics", "recvr": "receiver", "recv": "receiver", "rec": "receiver"}
# 'riven', 'rivs', 'AnyRivenOf' - and what's only said of rivens
_RIVEN_WORD = re.compile(r"(?<![a-z])(?:any)?r[il1(]v(?:e-?n)?s?(?:of\w?)?(?![a-z])|(?<![a-z])(?:unroll|g?roll|spliced)", re.I)
_NOT_VEILED = re.compile(r"(?<![a-z])(?:unveil|(?:un)?roll|spliced|trash|stats?|r1?[80])", re.I)
_VARIANTS = {"coda", "kuva", "tenet", "prisma", "mara", "rakta", "sancti", "secura", "synoid", "teios", "vaykor", "dex"}   # (folded)
_RELIC_WORD = re.compile(r"(?<![a-z])relics?(?![a-z])|(?<![a-z])any\s+(?:lith|meso|neo|axi)(?![a-z])", re.I)
RIVEN_TYPES = ("rifle", "shotgun", "pistol", "melee", "kitgun", "zaw", "archgun")
# picked on 14 chat screenshots (374 messages, 2026-12-22): 99% of what people wanted and 93% of the names right
CHAT_PASSES = "4x3n,4x3p,5x4s"
NAME_WORDS = 8        # longest item name, in words
CHAT_BLIND = 60       # looks without any chat after which Windows' reader gets a try (the game's resolution changed?)


def _fold(word):
    return re.sub(r"[^a-z0-9]", "", word.lower().translate(_FOLD))


def _chat_rows(lines):
    """One pass's lines as [(middle, height, text, head)], one per row on screen (Windows' reader can split a row
    in pieces). head: (time, who, message) of a row whose name's place is known (_name_at; the icon and ':' after it
    were wiped), else None. Plain strings count as rows one under the other."""
    if any(isinstance(x, str) or not x.get("words") for x in lines):
        return [(n * 20, 16, x if isinstance(x, str) else x.get("text", ""), None) for n, x in enumerate(lines)]
    rows = []
    for x in _in_screen_order(lines):
        _, _, y, _, h = x["words"][0]
        mid = y + h / 2
        if rows and abs(mid - rows[-1][0]) <= max(h, rows[-1][1]) * 0.6:
            rows[-1][2].append(x)
        else:
            rows.append([mid, h, [x]])
    out = []
    for mid, h, pieces in rows:
        at = next((x["named"] for x in pieces if x.get("named")), None)
        head = None
        if at:
            start, end, shapes = at
            parts = ["", "", ""]
            for word, x, _, w, _ in (w for piece in pieces for w in piece["words"]):
                parts[(x + w / 2 >= start) + (x + w / 2 >= end)] += word + " "
            t = _TIME_RE.search(parts[0][:12])
            head = _clock(t) if t else "", _shaped_name(parts[1], shapes), parts[2].strip()
        out.append((mid, h, " ".join(x["text"] for x in pieces), head))
    return out


def _clock(t):
    """'04:14' of a _TIME_RE match."""
    return f"{int((t[1] or t[3]).replace(' ', '')):02d}:{(t[2] or t[4]).replace(' ', '')}"


def _chat_name(raw):
    """
    A buyer's name as Windows' reader gives it, without the platform icon that follows every name: it comes out as a
    letter or two stuck to it - 'Falcon650', 'marbleO', 'MasonTiG', 'kai.leegä' - or as a word of its own.
    """
    name = _name_letters(raw)
    whole = re.sub(r"\s+(?=\d)", "", name)               # 'Yoko 1575' is one name; 'OlaPeoia Mi' isn't
    name = re.sub(r"(?:\s+[^\s]{1,3})+$", "", whole)
    if name == whole or not name:                         # no word of its own: it's stuck to the name
        junk = re.search(r"[^A-Za-z0-9_.\-]*[äåöÄÅ]?[^A-Za-z0-9_\-]*$", whole)[0]
        name = whole[:len(whole) - len(junk)] if junk else whole
        if len(name) > 3 and not re.search(r"[@&<©®™%€]", junk):
            name = re.sub(r"[0OoeGgKCar]$", "", name)
    name = re.sub(r"[^\w\-]+$", "", name)
    return re.sub(r"(?<=\d)[lI]|[lI](?=\d)", "1", name)


def _name_letters(raw):
    """An l or I before a gap ('Strl de') is a 1, a dash as wide as an underscore is one."""
    name = raw.strip().replace("]", "1").replace("|", "I").replace("—", "_")
    return re.sub(r"(?<=\w)[lI]\s+(?=[a-z\d])", "1", name)


# what RqPrep.Shape gives for a letter of a name (0 or . for the others): checked on 374 names
# (1, l and I, and 0, O and o can be each other: that's what the shape settles)
_LETTER_SHAPE = {c: x for x, cs in (("l1", "1lIi|!j"), ("1", "frt"), ("o", "acegmnpqsuvwxyz"), ("0Oo", "0Oo"), ("O", "ACGNQV"),
                                    ("0O", "XYZ"), ("-_", "-_~"), ("_", ".")) for c in cs}


def _shaped_name(raw, shapes):
    """
    A buyer's name read without the icon. The letters' shapes (RqPrep.Shape) tell 1 from l and 0 from O, where a
    space is, and that a letter too many was read ('LSomebody' for the ] before the name).
    """
    name = re.sub(r"[^\w\-.]+$", "", re.sub(r"\s+(?=[\d_\-])", "", _name_letters(raw)))
    name = re.sub(r"-[-2]-$", "-_-", name)
    fits = []
    for shape in shapes:
        plain = re.sub("[~']", "", shape)
        for text in (name, *([name[:-1].strip()] if name[-1:] in "1lIijtrZ" else []), *([name[1:].strip()] if name[:1] in "1lIjtJLC" else [])):
            letters = text.replace(" ", "")
            if len(letters) == len(plain):
                wrong = sum(x not in _LETTER_SHAPE.get(c, "0.") for c, x in zip(letters, plain))
                if wrong <= (len(plain) / 3 if text == name else 0):
                    fits.append((wrong, text != name, text, shape))
    if not fits:                                          # its letters touch too much to tell them apart
        return re.sub(r"(?<=\d)[lI]|[lI](?=\d)", "1", name)
    _, _, name, shape = min(fits, key=lambda x: x[:2])
    seen, out = iter(shape), ""
    for c in name.replace(" ", ""):
        x = next(seen)
        if x in "~'":
            out, x = out + (" " if x == "~" or out[-1] in "rtf" else ""), next(seen)
        out += _as_shaped(c, x)
    return out


def _as_shaped(c, shape):
    """The letter of a name, by its shape on screen where the reader mixes it up."""
    if c in "1lI|i!" and shape == "1":
        return "1"
    if c in "1|!" and shape == "l":
        return "l"
    if c in "0Oo" and shape in "0Oo":
        return shape
    return shape if c in "-_~" and shape in "-_" else c


def _header(text):
    """(who, message) of a row whose time is cut off, or None."""
    m = _NAME_RE.match(text)
    if not m or _SIDE_RE.search(m[1]):                    # no colon after the name, only one further on
        m = _NAME_ONLY_RE.match(text)
    return (_chat_name(m[1]), m[2]) if m else None


def _row_start(row):
    """(time 'HH:MM' or '', who, message) if a message starts in this row; who is '' if only its time was made
    out. None: the message above goes on here."""
    t = _TIME_RE.search(row[:12])
    if t:
        got = _header(re.sub(r"^\s?[\])}|1IlJj]?(?=[\s\w])", "", row[t.end():], count=1))
        return (_clock(t), *(got or ("", row[t.end():])))
    bad = _BAD_TIME_RE.match(row)                        # still a message of its own, not the last one's next row
    got = _header(row[bad.end():]) if bad else None
    if got:
        return ("", *got)
    m = _NO_TIME_RE.match(row)                           # timestamps turned off in the game
    return ("", _chat_name(m[1]), m[2]) if m else None


def _join_rows(rows):
    """The rows of one message as one text. A narrow chat breaks '...mod60p.wtb[Aya]' after 'wt' and
    '[Nidus][Vauban][Khora]' before a ]."""
    text = ""
    for row in map(str.strip, rows):
        split = re.search(r"(?<![A-Za-z])(?:w|wt)$", text, re.I)
        split = split and re.match(r"t?[bs8](?![A-Za-z])", row, re.I) and len(split[0]) + len(re.match(r"\w+", row)[0]) == 3
        text += ("" if not text or split or row[:1] == "]" or text[-1] == "[" else " ") + row
    return text


def chat_buy_messages(passes):
    """
    Every message on screen: [(time 'HH:MM' or '', who, [its text as each pass read it])], top to bottom.
    passes: _chat_rows of each pass. They're lined up by where the rows are: a row is a message's first if any pass
    saw a name there, and the name most passes agree on wins (the ones read without the icon, if any).
    """
    starts = []                                           # [middle, [(time, who, read without the icon?)]]
    for rows in passes:
        for mid, h, row, head in rows:
            got = head or _row_start(row)
            if got:
                at = next((x for x in starts if abs(x[0] - mid) <= h * 0.6), None)
                if at is None:
                    at = [mid, []]
                    starts.append(at)
                at[1].append((*got[:2], bool(head)))
    starts.sort(key=lambda x: x[0])
    most = lambda vals: max(vals, key=vals.count) if vals else ""
    out = []
    for n, (top, reads) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else float("inf")
        texts = []
        for rows in passes:
            mine = [(head or _row_start(row) or ("", "", row))[2] for mid, h, row, head in rows
                    if top - h * 0.6 <= mid < end - h * 0.6 and not row.strip().lower().startswith("type /")]
            if mine:
                texts.append(_join_rows(mine))
        who = most([w for _, w, clean in reads if w and clean]) or most([w for _, w, _ in reads if w])
        if who:
            out.append((most([t for t, _, _ in reads if t]), who, texts))
    return out


# a row that starts a message, as RqRead gives it: '[13:08] some.name\x01 : WTB ...' (\x01: the platform icon)
# (no colon: a picture right at the start of the message ran into it)
# (before the time: whatever lies over the left edge, like the mouse)
_ROW_RE = re.compile(r"(?:.{0,4}?|.{0,24}?\[)(\d\d):(\d\d)\]\s*(?:([\w.\- ]{2,40}?)(?:\x01\s*:|\x01\x01?(?=\s*(?i:WT[BST]|LF|buying|selling)))\s*(.*))?")
# the mouse, a menu or a tip lies over the start of a row: what's left of a name still ends in its picture and a colon
_COVERED_ROW = re.compile(r"[^\[]*\w\s*[\x01\x03]+\s*:\s|.{0,24}?\[\d?\d:\d|[^\[]{0,24}?:\s?\d\d\]")
_SYSTEM_ROW = re.compile(r"\W*(?:No online player|You are now|You have been|.{2,40} (?:is now|has) (?:online|offline|joined|left))", re.I)


def messages_in_chat(rows, best=None):
    """Every message on screen from ScreenReader.read_chat's rows: [(time, who, text)], top to bottom.
    best: a dict kept between looks, so a message something lies over now is given as it was read before."""
    out, last = [], None                                  # last: where the row above ended, when more can follow
    right = max((end for _, text, end in rows if re.search(r"\w{3}", text)), default=0)
    for mid, text, end in rows:
        text = text.lstrip()                              # (the area can start well left of the chat)
        m = _ROW_RE.match(text)
        if m:
            last = None
            if m[3]:                                      # (half a name is no use: the next look gets all of it)
                out.append([f"{m[1]}:{m[2]}", m[3].strip(), [m[4]]])
                last = (mid, end)
        elif last and text.strip(" \x01\x03") and not _SYSTEM_ROW.match(text) and not _COVERED_ROW.match(text) \
                and 0 < mid - last[0] < 30:
            word = len(re.match(r"\W*\w*\W?", text)[0])
            cut = re.match(r"[^\[]*\]", text) and re.search(r"\[[^\]]*$", out[-1][2][-1])       # '... [Hammer' / 'Shot] PMO'
            if cut or last[1] + word * 8 + 12 >= right:   # its first word didn't fit on the row above
                out[-1][2].append(text)
                last = (mid, end)
            else:
                last = None
        else:
            last = None
    out = [(when, who, _join_rows(texts)) for when, who, texts in out]
    return [(when, who, _chat_text(text if best is None else _best_reading(best, when, who, text))) for when, who, text in out]


def _best_reading(best, when, who, text):
    """The most complete way that message was ever read. Trade chat takes one message in 2 minutes, so the same name and
    time is the same message; one that isn't like it at all is taken as it is."""
    import difflib
    whole = lambda t: len(re.findall(r"[^\W_]", t)) - 4 * len(re.findall(r"(?<=[^\W_])[\x01\x03]|[\x01\x03](?=[^\W_])", t))
    old = best.pop((when, who), None)                     # (back in as the newest)
    if old and old != text and whole(old) >= whole(text) and (
            _chat_text(old).startswith(_chat_text(text)) or difflib.SequenceMatcher(None, old, text, autojunk=False).ratio() > 0.6):
        text = old
    best[(when, who)] = text
    while len(best) > 200:
        del best[next(iter(best))]
    return text


def _chat_text(text):
    """A message as people would type it: the platinum picture as p, other pictures left out."""
    text = re.sub(r"\d+[\x01\x03]+(?=\s?(?:p\b|\x02))|\x03+\d+(?=\s?(?:p\b|\x02))", "? ", text)     # part of a price is covered
    text = re.sub(r"(?<=\d)\s*\x02", "p", text).replace("\x02", " p ").replace("\x01", " ").replace("\x03", " ").replace("\xd7", "x").replace("''", '"')
    return re.sub(r"\s+", " ", text).strip()


_ERA_BEFORE = re.compile(r"(?<![A-Za-z])(?:lith|meso|neo|axi)[\s_-]*(?:[A-Za-z]\d{1,2}[\s,/&+]+)*$", re.I)      # 'lith i1 l1' too


def _fix_numbers(text):
    """Numbers as Windows' reader gives them: 'rl O' r10, 'ro' r0, '1 Op' 10p, '1 oop' 100p, 'IO' 10, '1 65' 165.
    Not a relic's: the I2 of [Meso I2 Relic] stays ('neo l5p' is a price)."""
    digits = lambda t: re.sub(r"\s", "", t).translate(str.maketrans("lIiOo", "11100"))
    relic = lambda m: _ERA_BEFORE.search(m.string[:m.start()]) and not re.match(r"\s?[pe](?![a-z\d])", m.string[m.end():], re.I)
    text = re.sub(r"(?<![A-Za-z])([rR])\s?([l1I])\s?([O0o])(?![A-Za-z0-9])", r"\g<1>10", text)
    text = re.sub(r"(?<![A-Za-z])([rR])[Oo](?![A-Za-z0-9])", r"\g<1>0", text)
    text = re.sub(r"(?<=\d,)[O0o]{3}(?![A-Za-z0-9])", "000", text)
    text = re.sub(r"(?<![A-Za-z0-9])(\d(?:\s?\d)?)\s?[Oo]\s?(?=p(?:\W|$))", lambda m: digits(m[1]) + "0", text)      # '11 op' 110p
    text = re.sub(r"(?<![A-Za-z])forl\s?(?=\d\s?p(?:\W|$))", "for 1", text, flags=re.I)                             # 'forl 5p'
    text = re.sub(r"(?<![A-Za-z])(mods?|r[il1]v(?:en)?s?)\s?[lI1]\s?([O0o\d]{2})(?=\s?p)",          # 'modl 50p': mod150p
                  lambda m: f"{m[1]} 1{digits(m[2])}", text, flags=re.I)
    text = re.sub(r"(?<![A-Za-z0-9])[l1I]\s?[Oo0-9]{1,2}(?=\s?(?:p|e)|\W|$)(?![Oo0-9])|(?<![A-Za-z0-9])[2-9][Oo]{1,2}(?=\s?p)",
                  lambda m: m[0] if relic(m) else digits(m[0]), text, flags=re.I)
    return text


def _fix_links(text, known):
    """
    Close the [links] whose ] was read as something else: '[Hammer Shotl 55p', '[Weeping Wounds) 4p',
    '[Torid1200p' (] as 1, then 200p). known(words): is that a name? Used to pick the right letter.
    """
    text = re.sub(r"(?<=[\])}lJj])\s4\s(?=[\[(])", " / ", text)        # '[A] / [B]'
    text = re.sub(r"((?:lith|meso|neo|axi)\s[A-Z])\s(?=\d{1,2}\srelic)", r"\1", text, flags=re.I)              # 'Axi N 14 Relic'
    text = re.sub(r"([\[(](?:lith|meso|neo|axi)\s[A-Z][\dlI])\s(?=\d\srelic)", r"\1", text, flags=re.I)        # '[Neo Nl 3 Relic': N13
    text = re.sub(r"\[((?:lith|meso|neo|axi)\s\w{2,4}\srelic)[)}lJj1I|](?![A-Za-z])", r"[\1]", text, flags=re.I)
    text = re.sub(r"\(([^()\[\]]{3,40}?)[)\]lJj1I|](?![A-Za-z])", lambda m: f"[{m[1]}]" if known(m[1]) else m[0], text)
    text = re.sub(r"\[([A-Za-z&' ]{3,40}?)(?=\s\d)", lambda m: f"[{m[1]}]" if known(m[1]) else m[0], text)      # no ] at all
    text = re.sub(r"(?<=\w)\sI\s(?=[A-Z])", " | ", text)              # 'Akaten | Lacerten'
    text = re.sub(r"(?<![A-Za-z0-9\[])[1lIt]\s?([A-Z0][A-Za-z0-9 '&]{2,38}?)[)}\]lJj1I|](?![A-Za-z0-9])",       # 'tOcucorl', '10kinaJ'
                  lambda m: f"[{m[1]}]" if known(m[1]) or re.fullmatch(r"[A-Z0][a-z]{3,}", m[1]) else m[0], text)
    out, at = [], 0
    for m in re.finditer(r"\[", text):
        if m.start() < at:
            continue
        nxt = text.find("[", m.end())
        part = text[m.end():nxt if nxt >= 0 else None]
        inside = part[:part.index("]")] if "]" in part else None
        if inside is not None and not re.search(r"[)}]", inside) and not _SIDE_RE.search(inside):
            continue                                      # closed, and nothing in it says that ] is another link's
        ends = [e.start() for e in re.finditer(r"[)}](?!\w{2}[a-z])|[)}\]lJj1Ii|](?=\W|\d|[lI1]\s?[O0o\d]|r[il1]v|[Rr]\d|$)", part[:48])
                if e.start() >= 3]
        end = next((e for e in ends if known(part[:e])), None)
        if end is None:                                   # a name not known here: where a price, link or riven follows
            end = next((e for e in ends if re.match(r"\s*(?:$|[\d/,&+]|r[il1]v)", part[e + 1:], re.I)), None)
        if end is None:
            end = next((e for e in ends if part[e] in ")}]" and "(" not in part[:e]), None)
        if end is None:
            continue
        out.append(text[at:m.end()] + part[:end] + "]")
        at = m.end() + end + 1
    return "".join(out) + text[at:]


# what warframe.market tags an augment mod with besides its warframe
_AUGMENT_TAGS = {"mod", "augment", "warframe", "archwing", "prime", "pvp", "common", "uncommon", "rare", "legendary"}


def _augment_re(frames):
    """Finds '[Hydroid Prime] mods', 'mag, nova augments', 'augment mods for [Ash]': the names are in group 1 or 2."""
    if not frames:
        return re.compile(r"(?!)")
    one = r"\[?(?<![A-Za-z])(?:" + "|".join(re.escape(f) if f != "excaliburumbra" else r"excalibur\s+umbra"
                                           for f in sorted(frames, key=len, reverse=True)) + r")(?:\s+prime)?(?![A-Za-z])\]?"
    names = rf"({one}(?:\s*(?:[/&,+|]|and(?![a-z])|or(?![a-z]))?\s*{one})*)"
    aug = r"(?:augment(?:ation|ed|s)?s?|augs?)(?:\s+mods?)?(?![A-Za-z])"
    return re.compile(rf"{names}\s*(?:'?s\s+)?(?:(?:warframe|ability|exilus|syndicate|\d(?:st|nd|rd|th))\s+)*(?:{aug}|mods?(?![A-Za-z]))"
                      rf"|(?:(?<![A-Za-z]){aug}\s*(?:for|of|:|-)?|(?<![A-Za-z])mods?\s+(?:for|of))\s*{names}", re.I)


class BuyerBook:
    """Every name buyers can ask for, and what you have of it. Made once per item list; own() again when
    your inventory changes."""

    def __init__(self, catalogue, contents):
        self.known = list(contents)
        self.items = {it["slug"]: it for it in catalogue}
        self.keys, self.words, self._fixed = {}, set(), {}
        self.have, self.relics, self.rivens, self.in_build, self._read = {}, {}, {}, {}, {}
        self.weapons = {}                                # every weapon a riven can be for: {'fulmin': 'Fulmin'}
        self.vaulted = {r for r, v in relic_vaulted_map(catalogue).items() if v}
        named = [(it, name_of(it)) for it in catalogue if "relic" not in (it.get("tags") or [])]
        for it, name in named:
            self._add(name, it)
        self.primes = {_fold(name.split()[0]) for _, name in named if name.split()[1:2] == ["Prime"]}
        for it, name in named:                           # [Ash Prime] is the set...
            if _is_set(it, False) and name.endswith(" Set"):
                self._add(name[:-len(" Set")], it)
        for it, name in named:                           # ...[Ash Prime Systems] the blueprint
            if name.endswith(" Blueprint"):
                self._add(name[:-len(" Blueprint")], it)
            for end in (" (Veiled)", " Mod (Veiled)"):   # 'Rifle Riven 20p': the veiled one
                if name.endswith(end):
                    self._add(name[:-len(end)], it)
        # 'khora neuro', 'khora set', '[Khora]': of a warframe only the Prime one trades. Not so for weapons: '[Boltor] bp'
        # can be the plain one's (but a 'cernos grip' is only ever the Prime's)
        self.prime_sets = set()
        for it, name in named:
            short, tags = name.replace(" Prime ", " ", 1), set(it.get("tags") or [])
            if "warframe" in tags and name.endswith(" Prime Set"):
                self._add(name[:-len(" Prime Set")], it)
                self.prime_sets.add(it["slug"])
            if "weapon" in tags and name.endswith(" Prime Blueprint"):
                continue
            if short != name and " " in short:
                self._add(short, it)
                self._add(short.removesuffix(" Blueprint") if short.count(" ") > 1 else short, it)
        self.augments = {}                               # {'hydroid': [its augment mods]}, by warframe.market's tags
        for it in catalogue:
            tags = set(it.get("tags") or [])
            if {"mod", "augment"} <= tags:
                for tag in tags - _AUGMENT_TAGS:
                    self.augments.setdefault(re.sub("[^a-z]", "", tag.lower()), []).append(it["slug"])
        self.augment_re = _augment_re(self.augments)
        self.part_relics, self.frame_relics, self.frames = {}, {}, {}     # which relics hold a part / a prime's parts
        for relic, states in contents.items():
            for reward in {x for st in (states or {}).values() for x in st}:
                self.part_relics.setdefault(norm(reward), set()).add(relic)
                base, prime, _ = reward.partition(" Prime ")
                if prime:
                    self.frame_relics.setdefault(_fold(base), set()).add(relic)
                    self.frames[_fold(base)] = base
        self.have, self.relics, self.rivens = {}, {}, {}

    def _add(self, name, it):
        words = [w for w in map(_fold, name.split()) if w]
        self.words.update(words)
        self.keys.setdefault("".join(words), (it["slug"], len(words)))

    def own(self, items, relics, rivens):
        """items: {slug: Inventory row}, relics: {'Axi A1': 3}, rivens: your rivens (rivens_you_have).
        Only what you could sell: built gear can't be traded, and a mod or arcane in a build is in use."""
        have = {}
        for slug, r in items.items():
            n = r.get("complete", 0) if r["tab"] == "Sets" else sum(free_copies(r).values()) if r.get("ranks") else \
                r["have"] - (r.get("equipped") or 0)
            if n > 0:
                have[slug] = (n, r)
        self.have, self.relics, self.rivens = have, {r: n for r, n in relics.items() if n}, {}
        self.in_build, self._read = {}, {}
        for r in rivens:
            if r.get("equipped") and not r.get("price"):     # (one you list you'd take out of its build)
                self.in_build.setdefault(_fold(re.sub(r"\s*\([^)]*\)$", "", r["weapon"])), []).append(r)
                continue
            self.rivens.setdefault(_fold(re.sub(r"\s*\([^)]*\)$", "", r["weapon"])), []).append(r)   # 'Vinquibus (Melee)'
            self.words.update(filter(None, map(_fold, r["weapon"].split())))
        self._fixed = {}

    def add_weapons(self, names):
        """Every weapon's name: buyers want rivens you don't have too. A variant's riven is its base weapon's."""
        for name in names:
            words = name.split()
            while len(words) > 1 and _fold(words[0]) in _VARIANTS:
                words = words[1:]
            while len(words) > 1 and _fold(words[-1]) in ("prime", "wraith", "vandal"):
                words = words[:-1]
            self.weapons.setdefault("".join(map(_fold, words)), " ".join(words))
            self.words.update(filter(None, map(_fold, words)))

    def wants(self, text):
        """buyer_wants of a message, things you don't have included. Chat is read every second: each message once."""
        if text not in self._read:
            if len(self._read) > 2000:
                self._read = {}
            self._read[text] = buyer_wants(text, self, missing=True)
        return self._read[text]

    def weapon_like(self, start):
        """The one weapon whose name starts with that, as people shorten it ('magi': Magistar), or None."""
        start = _fold(start)
        if start in self.words or start in self.weapons:
            return None
        full = [name for key, name in self.weapons.items() if key.startswith(start)]
        return full[0] if len(full) == 1 else None

    def word(self, w):
        """A read word as one that's in an item name, when it's nearly one ('Neuroptlcs')."""
        import difflib
        f = _fold(w)
        f = _fold(_SHORT[w.lower()]) if w.lower() in _SHORT else f
        if f in self.words or len(f) < 5 or w[:1].isdigit():
            return f
        if f not in self._fixed:
            if len(self._fixed) > 5000:
                self._fixed = {}
            m = difflib.get_close_matches(f, self.words, n=1, cutoff=0.82)
            self._fixed[f] = m[0] if m else f
        return self._fixed[f]

    def knows(self, name):
        """Is that exactly an item's name, or a weapon you have a riven for?"""
        joined = "".join(map(_fold, name.split()))
        return joined in self.keys or joined in self.rivens

    def at_rank(self, slug, rank):
        """How many you can sell at the rank asked for ('max': its top rank), the ones to rank up first included."""
        return sum(self.copies(slug, rank)[:2])

    def copies(self, slug, rank):
        """(how many you have at the rank asked for, how many more you can make by ranking up, the lower ones for that
        {rank: copies}). A mod takes Endo, an arcane other copies of it: 21 at R0 make one R5, and one at R4 takes 6
        more."""
        n, r = self.have[slug]
        top = r.get("max_rank")
        if rank is None or not top:
            return n, 0, {}
        rank, ranks = top if rank == "max" else min(rank, top), self.free_ranks(slug)
        ready, lower = ranks.get(rank, 0), {k: q for k, q in ranks.items() if k < rank and q}
        if r["tab"] != "Arcanes":
            return ready, sum(lower.values()), lower
        worth = lambda k: (k + 1) * (k + 2) // 2            # copies in one of that rank: 1, 3, 6, 10, 15, 21
        made, loose, of = 0, lower.get(0, 0), {0: lower.get(0, 0)}
        for k in sorted(lower, reverse=True):               # the ones that need the fewest copies first
            n = min(lower[k], loose // (worth(rank) - worth(k))) if k else loose // worth(rank)
            made, loose = made + n, loose - n * (worth(rank) - worth(k) if k else worth(rank))
            if k and n:
                of[k] = n
        return ready, made, of if made else lower

    def free_ranks(self, slug):
        """{rank: copies that aren't in a build} of a mod or arcane you have."""
        return free_copies(self.have[slug][1])

    def copies_text(self, slug, rank):
        """How many you can sell at the rank asked for, and which rank they are: '1 R0', '1 max', '6 R0 / 1 max' (no rank
        asked for: Worth says '4p / 80p max' then), '302 R0-R3'. Just the number for something without ranks."""
        n, top = self.copies(slug, rank)[0], self.have[slug][1].get("max_rank")
        if not top:
            return n
        ranks = self.free_ranks(slug) if rank is None else {top if rank == "max" else min(rank, top): n}
        low, maxed = {k: q for k, q in ranks.items() if k < top}, sum(q for k, q in ranks.items() if k >= top)
        if sum(ranks.values()) != n:                        # (which ranks isn't known)
            return n
        span = "-".join(f"R{k}" for k in sorted({min(low), max(low)})) if low else ""
        return " / ".join([f"{sum(low.values())} {span}"] * bool(low) + [f"{maxed} max"] * bool(maxed))

    def rank_left(self, slug):
        """The rank of the one you'd sell to a buyer who names none: 'max' if you have none at R0 to sell but a maxed one, a
        number if only partly ranked ones (the highest). None if you have one at R0, or it has no ranks."""
        n, r = self.have.get(slug) or (0, {})
        top = r.get("max_rank")
        ranks = list(free_copies(r)) if top and n else []
        return None if not ranks or min(ranks) == 0 else "max" if max(ranks) >= top else max(ranks)

    def only_copy(self, slug, rank):
        """Would they get your only one? For an arcane at a rank: your only one at that rank or higher, when your lower
        ones don't make another. Copies in a build are yours too."""
        r = self.have[slug][1]
        if r["have"] == 1:
            return True
        if r["tab"] != "Arcanes" or not rank or not r.get("max_rank"):
            return False
        rank = r["max_rank"] if rank == "max" else min(rank, r["max_rank"])
        return sum(q for k, q in (r.get("ranks") or {}).items() if k >= rank) == 1 and not self.copies(slug, rank)[1]

    def rank_note(self, slug, rank):
        """What it takes before you can sell one at that rank: 'none at R5 yet, rank one up first (30\u00d7 R0 make 1)',
        or '' when you have one."""
        ready, made, of = self.copies(slug, rank)
        if ready or not of:
            return ""
        top, arcane = self.have[slug][1]["max_rank"], self.have[slug][1]["tab"] == "Arcanes"
        none = f"none at R{top if rank == 'max' else min(rank, top)} yet"
        return f"{none}, rank one up first ({rank_text(of, top)}{f' make {made}' if arcane else ''})" if made else \
            f"{none}, and {rank_text(of, top)} is too few to make one"


def _price_after(text):
    """The plat offered right after a name. Names side by side share it: '[A][B] 310' is 310 for each."""
    shared = _SHARED_RE.match(text)
    for rest in (text, text[shared.end():] if shared else None):
        if rest is None:
            continue
        rank = _RANK_AFTER_RE.match(rest)
        m = _PRICE_RE.match(rest[rank.end():] if rank else rest)
        if m and (m[2] or len(m[1]) >= 2):               # '30' counts without a p, '6' could be anything
            return int(re.sub("[Oo]", "0", m[1]).replace(" ", "")) or None       # '1 50p': 150
    return None


def _price_each_later(text):
    """The plat of an 'each' further on, for a name without a price of its own: '[A] neuro, B bp/ 15p each', '[A] x15 (r0)
    10p each'. Not past another price."""
    m = _EACH_RE.search(text)
    return int(m[1] or m[2]) or None if m and not re.search(r"\d", _COUNT_RE.sub("", text[:m.start()])) else None


def _several(text):
    """{'deal': '6 for 30p', 'offer': None} when what follows a name is a price for several, else {}. Names side by side share
    it: '[A][B] x6:42p' is six of either."""
    shared = _SHARED_RE.match(text)
    for rest in (text, text[shared.end():] if shared else ""):
        rank = _RANK_AFTER_RE.match(rest)
        for part in (rest, rest[rank.end():] if rank else ""):
            m = next(filter(None, (r.match(part) for r in _SEVERAL_RES)), None)
            if m and int(re.sub("[Oo]", "0", m[2])):
                return {"deal": f"{m[1]} for {int(re.sub('[Oo]', '0', m[2]))}p", "offer": None}
    return {}


def _amount_unsure(text, start, end, offer):
    """An amount with the name at start:end that leaves open if the price is for one or for all of them: '[A] x2 10p',
    '18 [A] 50p'. Your whisper then names no price, so it never asks for one what they pay for all."""
    if offer is None or price_each(text, offer):
        return False
    rank = _RANK_AFTER_RE.match(text[end:])
    after = [text[end:]] + ([text[end + rank.end():]] if rank else [])
    return bool(re.search(r"(?:^\W*(?:x\s?)?(?:[2-9]|\d\d)\s?x?|(?<![\w-])(?:x\s?(?:[2-9]|\d\d)|(?:[2-9]|\d\d)\s?x))"
                          r"(?:\s+(?:r\s?\d+|rank\s?\d+|maxed|unranked))?\s*[\[(]?$", text[:start], re.I)
                or any(re.match(r"[\s\])]*(?:x\s?(?:[2-9]|\d\d)(?![\d-])|(?:[2-9]|\d\d)\s?(?:x(?![a-z-])|(?:copies|pcs|pieces)(?![a-z]))|[2-9]\s+\d\d)",
                                t, re.I) for t in after))


def _totals(text):
    """'[Augur Secrets] [Growing Power] 55p total': [(where the names start, end, '55p for 2')]."""
    return [(m.start(), m.end(1), f"{m[2]}p for {m[1].count('[')}") for m in _TOTAL_RE.finditer(text)]


def deal_each(deal):
    """Plat for one of '6 for 30p' or '55p for 2' (different things together), None for no deal."""
    m = re.match(r"(\d+) for (\d+)p|(\d+)p for (\d+)", deal or "")
    return None if not m else int(m[2]) / int(m[1]) if m[1] else int(m[3]) / int(m[4])


def deal_total(deal):
    """40 of '6 for 40p', None for anything else."""
    m = re.match(r"\d+ for (\d+)p", deal or "")
    return int(m[1]) if m else None


def deal_share(deal, have):
    """'6 for 40p' when you have only 4 of them: '4 for 27p', their fair share. '7p' for just one. The deal itself if you have
    enough, or it's for different things together."""
    m = re.match(r"(\d+) for (\d+)p", deal or "")
    if not m or not 0 < have < int(m[1]):
        return deal
    plat = max(1, int(int(m[2]) * have / int(m[1]) + 0.5))
    return f"{have} for {plat}p" if have > 1 else f"{plat}p"


RIVEN_OK = 0.75          # trade chat pays less for rivens than warframe.market: an offer is OK from this much of the trash price, and
                         # Good from the trash price itself (d, Dec 23). In 135 offers in chat on Dec 22 the middle one was 60% of it,
                         # 1 in 4 was 70% or more, 1 in 10 was 77%
_RIVEN_ROLL_WORDS = re.compile(r"(?<![a-z])(?:cc|cd|ms|sc|dmg|damage|crit\w*|multi\w*|heat|cold|elec\w*|tox|toxin|slash|status|"
                               r"speed|range|recoil|neg\w*|god\w*|good|great|decent|nice|rolled)(?![a-z])|(?<![a-z])w/", re.I)


def riven_any(text, weapon=""):
    """Would any riven of the weapon do, going by a buyer's message? Not when they name stats or want a good one."""
    if re.search(r"(?<![a-z])(?:any|trash|unroll)", text, re.I):
        return True
    return not _RIVEN_ROLL_WORDS.search(re.sub(re.escape(weapon), " ", text, flags=re.I) if weapon else text)


def riven_rank(offer, low, high):
    """offer_rank for a riven by its weapon's trash price. high: that price, None if yours may not be what they want. low: from
    where it's OK."""
    if offer < low:
        return "Bad"
    if high is None:
        return ""
    return "OK" if offer < high else "Great" if rate_price(offer, high) == "Great" else "Good"


def offer_rank(offer, low, high, n=1):
    """rate_price's rank for what a buyer offers, '' if it isn't clear. low, high: the least and the most one can be worth (the
    same if that's certain, None: not known). It's ranked against the most, and it's Bad if it's under even the least.
    n: how many the trade is for."""
    rank = rate_price(offer * n, high * n) if high is not None else None
    if rank and rank != "Bad":
        return rank
    return "Bad" if low is not None and rate_price(offer * n, low * n) == "Bad" else ""


def price_each(text, offer):
    """Does the message say the price is for each thing? '20p each', '100pl for each', '5p/ea'."""
    return bool(re.search(rf"(?<!\d){offer}\s?(?:p\w*)?\s?(?:/\s?)?(?:for\s+)?(?:each|ea|per|a\s?piece)(?![a-z])|"
                          rf"(?<![a-z])each\s+(?:for\s+)?{offer}(?!\d)", text, re.I))


def price_unclear(text, offer, names):
    """Could the price in a message be for more than one thing? It's named once behind several (names: how many), after
    'this and that' (also when only one of them was made out), 'for both', or with a number like 'x2'. Not with 'each'."""
    if price_each(text, offer):
        return False
    at = list(re.finditer(rf"(?<![a-z0-9]){offer}(?!\d)", text, re.I))
    for m in at:
        before = re.split(r"(?<![a-z0-9])(?:\d{2,}|\d\s?p)(?:\s?p\w*)?(?![a-z0-9])|(?<![a-z])wt[bs](?![a-z])",
                          text[:m.start()], flags=re.I)[-1]                 # (since the last price, links left out)
        before = re.sub(r"^\W*(?:and(?![a-z])|[&+])", "", re.sub(r"\[[^\[\]]*\]", "[]", before), flags=re.I)
        if re.search(r"(?<![a-z])and(?![a-z])|[&+]", before, re.I) or \
                re.match(r"\s?p?[a-z]*\W*(?:for\s+)?(?:both|all|total|everything|together)(?![a-z])", text[m.end():], re.I):
            return True
    return names > 1 and len(at) < names or bool(re.search(r"(?<![a-z])wtb\W*(?:[2-9]|\d\d)\s+(?!p(?:l|\W))[a-z\[]", text, re.I)) or \
        bool(re.search(r"(?<![\w-])(?:x\s?(?:[2-9]|\d\d)(?![\w-])|(?:[2-9]|\d\d)\s?x(?![a-z_-])|"
                       rf"(?<!r\s)(?<!rank\s)[2-9]\s+{offer}(?!\d))", text, re.I))


def _rank_wanted(text, start, end):
    """The rank asked for with the name at start:end - 'r10 [Primed Flow]', '[A][B] R5 50p' - or None."""
    shared = _SHARED_RE.match(text[end:])
    for m in (_RANK_BEFORE_RE.search(text[:start]), _RANK_AFTER_RE.match(text[end:]),
              _RANK_AFTER_RE.match(text[end + shared.end():]) if shared else None):
        if m:
            return _rank_of(m)
    return None


def _rank_of(m):
    return int(m[1].replace("O", "0").replace("o", "0")) if m[1] else 0 if m[3] else "max"


def _parts_of(set_slug, book):
    """What you have of a set's parts."""
    base = set_slug.removesuffix("set")
    return [{"kind": "item", "key": k, "name": r["name"], "slug": k, "have": n}
            for k, (n, r) in book.have.items() if k.startswith(base) and k != set_slug and r["tab"] == "Misc"]


def _wants_augments(text, book, missing=False):
    """'[Hydroid Prime] mods', 'augments for ash': (that frame's augment mods, the text without it - it isn't the frame
    they're after)."""
    out = []
    for m in book.augment_re.finditer(text):
        named = [f for f in re.split(r"[^a-z]+", re.sub(r"excalibur\s+umbra", "excaliburumbra", (m[1] or m[2]).lower()))
                 if f in book.augments]
        text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]
        mods = [slug for f in named for slug in book.augments[f]]
        if any(_fold(name_of(book.items[slug])) in _fold(text) for slug in mods):
            continue                                      # '[Tidal Impunity] hydroid augment': only that one
        offer = _price_after(text[m.end():])
        for slug in mods:
            n = book.have[slug][0] if slug in book.have else 0
            if n or missing:
                out.append({"kind": "item", "key": slug, "name": name_of(book.items[slug]), "slug": slug, "have": n,
                            "offer": offer, **_several(text[m.end():])})
    return out, text


# 'nidus pmo', 'frost and ember': still a name by itself
_AND_BEFORE = re.compile(r"(?<![A-Za-z])(?:and|or)$", re.I)
_AND_AFTER = re.compile(r"(?:pmo?|pl[sz]|please|and|or)(?![A-Za-z])", re.I)
# what isn't the frame itself: '[Titania] skin'
_LOOKS_RE = re.compile(r"[\s\]]*(?:[A-Za-z']+\s+)?(?:skins?|helm(?:et)?s?|noggles?|prex|glyphs?|deluxe|statues?|syandanas?|ephemeras?|"
                       r"signas?|sigils?|cosmetics?|bundle|art)(?![a-z])", re.I)


def _find_names(text, find):
    """[(start, end, what)]: names in text, longest first at each word. A [link] is matched whole or not at all:
    '[Arcane Esprit Helmet]' isn't an arcane. find(words, linked, alone) -> what, or None. linked: 2 if it starts with the
    link, 1 if there's one further on."""
    toks = [(m[0], m.start(), m.end()) for m in re.finditer(r"[A-Za-z0-9&'’|]+", text) if _fold(m[0])]
    links = [m.span() for m in re.finditer(r"\[[^\[\]]+\]", text)]
    out, i = [], 0
    while i < len(toks):
        hit = None
        for n in range(min(NAME_WORDS, len(toks) - i), 0, -1):
            start, end = toks[i][1], toks[i + n - 1][2]
            inside = [t for t in toks if any(a < t[1] < b and a < end and start < b for a, b in links)]
            if any(t[1] < start or t[2] > end for t in inside) or "/" in text[start:end]:
                continue                                  # would cut a link in two, or 'Sys/Bp': two parts
            before, after = text[:start].rstrip(), text[end:].lstrip()
            alone = (not before or not before[-1].isalnum() or bool(_AND_BEFORE.search(before))) and \
                (not after or not after[0].isalpha() or bool(_AND_AFTER.match(after)))
            what = find([t[0] for t in toks[i:i + n]], bool(inside) + (toks[i] in inside), alone)
            if what:
                hit = (start, end, what, n)
                break
        if hit:
            out.append(hit[:3])
            i += hit[3]
        else:
            i += 1
    return out


# what kind of thing a buyer wants, for the filter: {want's "group": its name on screen}
WANT_GROUPS = {"relics": "Relics", "parts": "Prime parts", "sets": "Sets", "mods": "Mods", "arcanes": "Arcanes",
               "rivens": "Rivens", "other": "Other"}


def want_group(want, book):
    """Which of WANT_GROUPS one of buyer_wants is."""
    key = want["key"]
    if want["kind"] == "riven" or key == "veiled rivens" or key.endswith("_riven_mod_veiled"):
        return "rivens"
    if want["kind"] == "relic" or "relics" in key:
        return "relics"
    if key == "prime sets":
        return "sets"
    item = book.items.get(key)
    tab = _tab_of(item) if item else "Misc"
    return tab.lower() if tab != "Misc" else "parts" if key == "prime junk" or "_prime_" in key else "other"


def filter_words(text):
    """'rivens, Saryn' -> ['rivens', 'saryn']"""
    return [w for w in (" ".join(x.lower().split()) for x in re.split(r"[,;]", text or "")) if w]


def want_passes(want, who, off=(), only=(), hide=()):
    """Does one of buyer_wants pass the filters? off: WANT_GROUPS not wanted. only / hide: words (filter_words) from
    the start of any word in the item's name or its group, or a buyer's whole name."""
    if want["group"] in off:
        return False
    name = f"{want['name']} | {WANT_GROUPS[want['group']]}".lower()
    has = lambda w: w == who.lower() or re.search(rf"(?<![a-z0-9]){re.escape(w)}", name)
    return (not only or any(map(has, only))) and not any(map(has, hide))


def wants_names(wants):
    """The things of wants_text one by one: ['Saryn Prime Set', 'Magistar', 'Torid riven']."""
    return [short_name(w["name"]) for w in [w for w in wants if w["have"]] or wants]


def names_that_fit(names, fits, before="", after=""):
    """'Saryn Prime Set, Magistar +2': as many names as there's room for (fits(text) says so) and how many more, the first
    one cut short if need be; '' if there's room for none. before, after: what each one gets around it."""
    for n in range(len(names), 0, -1):
        text = ("" if before else ", ").join(before + name + after for name in names[:n]) + (
            f" +{len(names) - n}" if n < len(names) else "")
        if fits(text):
            return text
    rest = f" +{len(names) - 1}" if len(names) > 1 else ""
    return next((text for n in range(len(names[0]), 4, -1) for text in (f"{before}{names[0][:n].rstrip()}…{rest}",)
                 if fits(text)), "") if names else ""


def wants_text(wants, most=4):
    """A buyer's list in one line: 'Saryn Prime Set, Magistar, Torid rivens'. Only what you have, if there is any
    (missing_text is the rest)."""
    mine = [w for w in wants if w["have"]]
    shown = mine or wants[:most]
    rivens = [w["name"].removesuffix(" riven") for w in shown if w["kind"] == "riven"]
    out = []
    for w in shown:
        if w["kind"] != "riven":
            out.append(short_name(w["name"]))
        elif rivens:                                      # all of them together, where the first one is
            out.append(", ".join(rivens) + (" rivens" if len(rivens) > 1 else " riven"))
            rivens = None
    more = 0 if mine else len(wants) - len(shown)
    return ", ".join(out) + (f"  (+{more} more)" if more else "")


def name_spot(text, name):
    """(start, end) of one of wants_names in what wants_text or names_that_fit made of them, None if it isn't in there.
    Rivens share one 'rivens' at the end, and a name can be cut short."""
    for n in (name, name.removesuffix(" riven")):
        m = re.search(rf"(?:^|(?<=, )){re.escape(n)}(?=, | \+\d| rivens?(?![a-z])|  |$)", text)
        if m:
            return m.span()
    cut, dots, _ = text.partition("…")
    return (0, len(cut) + 1) if dots and name.startswith(cut) else None


def missing_text(names, fits):
    """What goes behind wants_text for the things you don't have: ', Hammer Shot x0, Bite x0 +3'. As many names as
    there's room for (fits(text) says so), the first one cut short if need be, or else just how many."""
    return names_that_fit(names, fits, ", ", " x0") or f" +{len(names)}"


def buyer_wants(message, book, missing=False):
    """
    What a chat message wants to buy that you have: [{"kind" ('item' / 'relic' / 'riven'), "key", "name", "slug",
    "have", "offer" (plat, or None), "rank" (asked for: number, 'max' or None), "deal" ('6 for 12p'),
    "detail" (which relics), "group" (WANT_GROUPS)}]. Only what follows a WTB counts: 'WTS [A] WTB [B]' is after B.
    missing: also what you don't have ("have" 0).
    """
    message = re.sub(r"(?<![A-Za-z])(W ?T[BS])(?:(?=[A-Z][a-z]|ANY)|[J'](?=\s?[\[(]))", r"\1 ", message)      # 'WTBAnyRivenOf', 'WTSJ ['
    message = re.sub(r"\{\s*([A-Za-z][A-Za-z' ]*?)\W*\}", r"[\1]", message)           # '{Akaten}'
    message = _fix_parts(_fix_numbers(_fix_links(message, book.knows)))
    out, marks = [], list(_SIDE_RE.finditer(message))
    for n, m in enumerate(marks):
        if m["buy"]:
            out += _wants(message[m.end():marks[n + 1].start() if n + 1 < len(marks) else None], book, missing)
    if not out and marks and marks[0]["buy"] and message[:marks[0].start()].strip():      # 'boar prime wtb 70p'
        out = _wants(message[:marks[0].start()] + message[marks[0].end():marks[1].start() if marks[1:] else None], book,
                     missing)
    seen, uniq = set(), []
    for w in out:
        if w["key"] not in seen:
            seen.add(w["key"])
            uniq.append({"rank": None, "deal": "", "detail": "", "offer": None, "group": want_group(w, book), **w})
    return uniq


def _fix_parts(text):
    """Part names people split or write their own way, as the names have them: 'Xaku prime blue print', 'main bp', 'b.p.',
    'xaku prime helmet' (its Neuroptics; without prime it's a skin)."""
    text = re.sub(r"(?<![a-z])(?:blue?[\s\-]+prints?|b\s?\.\s?p(?![a-z])\.?)(?![a-z])", "blueprint", text, flags=re.I)
    text = re.sub(r"(?<![a-z])main\s+(?=(?:bps?|blueprints?)(?![a-z]))", "", text, flags=re.I)
    text = re.sub(r"(?<![a-z])(prime\]?\s+)prints?(?![a-z])", r"\1blueprint", text, flags=re.I)
    return re.sub(r"(?<![a-z])(prime\]?\s+)(?:helm(?:et)?s?|optics)(?![a-z])", r"\1neuroptics", text, flags=re.I)


def _name_finder(book, riven_msg, missing=False):
    """The find() for _find_names: item names as people write them, and your rivens' weapons (missing: every weapon)."""
    base = [""]                                           # the last prime named: '[Khora Prime Neuroptics] and bp'

    def riven(words):
        tries = [words]
        if len(words) > 1 and _fold(words[0]) in _VARIANTS:       # [Coda Bubonico] takes the Bubonico's
            tries.append(words[1:])                               # (but Coda Bassocyst has its own)
        for ws in tries:
            joined = "".join(map(book.word, ws))
            for name in (joined, joined[:-len("prime")] if riven_msg and joined.endswith("prime") else ""):
                if name in book.rivens or missing and name in book.weapons:
                    return ("riven", name)
        return None

    def item(words):
        fixed = [book.word(w) for w in words]
        hit = book.keys.get("".join(fixed))
        if not hit and fixed[1:2] == ["prime"] and len(fixed[0]) > 3 and fixed[0] not in book.words:    # 'kull prime neuro'
            full = {n for n in book.primes if n.startswith(fixed[0])}
            hit = book.keys.get("".join([*full, *fixed[1:]])) if len(full) == 1 else None
        if not hit and len(words) > 1 and len(words[-1]) > 4 and words[-1][-1] in "sS":      # 'soma prime barrels'
            hit = book.keys.get("".join(fixed)[:-1])
        if not hit and "and" in fixed[1:-1]:              # 'cobra and crane prime' is Cobra & Crane
            hit = book.keys.get("".join(w for w in fixed if w != "and"))
            if hit and "&" not in name_of(book.items[hit[0]]):
                hit = None                                # 'khora neuro and bp' is two parts
        return hit or (None, 0)

    def find(words, linked, alone):
        slug, size = item(words)
        if slug is None and not linked and base[0]:
            slug = item(base[0].split() + words)[0]
            size = 2
        exact = all(_fold(w) == book.word(w) for w in words)
        if size == 1 and not (linked or (exact and alone and len(_fold(words[0])) > 3)
                              and not (riven_msg and slug in book.prime_sets)):
            slug = None                                   # 'rage', 'flow', 'reach' are also just words
        name = name_of(book.items[slug]) if slug else ""
        tags = set(book.items[slug].get("tags") or []) if slug else set()
        if riven_msg and not tags & {"mod", "arcane_enhancement"}:     # [Laetum] is its riven here, not its blueprint
            hit = riven(words) or (("item", slug) if slug and "prime" in tags else None)
        elif slug:
            hit = ("item", slug)
        else:
            hit = riven(words) if linked else None       # [Magistar] 310: only its riven can be traded
        if hit and slug and " Prime " in name:
            base[0] = name.partition(" Prime ")[0] + " Prime"
        elif linked > 1:                                  # (not 'neuro, chassis, [Gyre Prime]': the neuro is still the last one's)
            base[0] = ""
        return hit
    return find


def _rivens_text(rivens, most=5):
    """Your rivens for the weapon a buyer asks about, each with its stats, for the line under the list."""
    if not any(r.get("pos") for r in rivens):
        return ""
    more = f"\n+ {len(rivens) - most} more in Inventory, Rivens" if len(rivens) > most else ""
    return "\n".join(riven_text(r) for r in rivens[:most]) + more


_NO_BEFORE = re.compile(r"(?<![A-Za-z])(?:no|not|except|without)[\s_]+\[?$", re.I)
_JUST_PARTS = re.compile(r"[\s\]:]*(?:(?:only|just|i|need|the|for|its)(?![a-z])[\s:]*)+$", re.I)
_SHORT_WEAPON = re.compile(r"(?<![A-Za-z\[])([A-Za-z]{4,})(?=\s+r[il1]v(?:en)?s?(?![a-z]))", re.I)


def _wants(text, book, missing=False):
    junk = re.search(r"(?<![a-z])prime\s+(?:(?P<frames>(?:war)?frames?)\s+|weapons?\s+)?(?:junk|trash|parts?)(?![a-z])|(?<![a-z])ducats?(?![a-z])", text, re.I)
    trash = re.search(r"(?<![a-z])trash(?![a-z])", text, re.I) and "[" in text      # 'WTB trash [Torid]': rivens
    riven_msg = bool(_RIVEN_WORD.search(text) or trash) and not junk
    if riven_msg:                                         # 'magi riven': the only weapon that starts like that
        text = _SHORT_WEAPON.sub(lambda m: book.weapon_like(m[1]) or m[0], text)
    relics = _wants_relics(text, book, missing)
    out, text = ([], text) if riven_msg or relics else _wants_augments(text, book, missing)
    not_veiled = _NOT_VEILED.search(text)
    totals, veiled = _totals(text), False
    first = re.match(rf"\W*(?:{_RANK})", text, re.I)      # 'WTB R5 [Arcane Fury] 20p [Arcane Aegis] 50p': both R5
    names = _find_names(text, _name_finder(book, riven_msg, missing))
    for n, (start, end, (kind, key)) in enumerate(names):
        if _NO_BEFORE.search(text[:start]):               # 'GOD rivens! NO Sobeks_NO Ocucors'
            continue
        after = names[n + 1] if n + 1 < len(names) else None
        if after and key.endswith("_prime_set") and after[2][1].startswith(key[:-len("set")]) and \
                not after[2][1].endswith("_set") and _JUST_PARTS.match(text[end:after[0]]) and \
                not re.search(r"(?<![a-z])set", text[start:end], re.I):
            continue                                      # '[Hildryn Prime] Need BP, Chassis': those, not the set
        offer, several = _price_after(text[end:]), _several(text[end:])
        if several and re.match(r"[^\d]*(?<![a-z])relics?(?![a-z])", text[end:], re.I):
            several = {}                                  # 'any part of Nekros/Vauban, relics 6:48': that's for relics
        if offer is None and not several and not junk:
            offer = _price_each_later(text[end:])
        for a, z, deal in totals:
            if a < start < z:
                offer, several = None, {"deal": deal, "offer": None}
        veiled = veiled or key.endswith("_veiled")
        if kind == "riven":
            if not riven_msg and re.match(r"[\s\]]*(?:(?:kuva\s|tenet\s)?(?:lich|sister)|bps?(?![a-z])|blueprint)", text[end:], re.I):
                continue                                  # '[Zarr] Lich': the weapon off a lich, not a riven. '[Boltor] bp'
            mine, used = book.rivens.get(key) or [], book.in_build.get(key)
            weapon = mine[0]["weapon"] if mine else used[0]["weapon"] if used else book.weapons.get(key)
            if mine or missing:
                out.append({"kind": kind, "key": f"riven {key}", "name": f"{weapon} riven", "slug": None, "have": len(mine),
                            "offer": None if several else offer,
                            "detail": _rivens_text(mine) if mine else "in a build" if used else ""})
        elif key.endswith("_set") and re.match(r"[\s\]]*parts(?![a-z])", text[end:], re.I):    # '[Okina Prime] parts'
            out += _parts_of(key, book)
            junk = None
        elif key in book.have or missing:
            it = book.items[key]
            if key in book.prime_sets and "prime" not in text[start:end].lower() and _LOOKS_RE.match(text[end:]):
                continue
            r = book.have[key][1] if key in book.have else \
                {"tab": _tab_of(it), "name": name_of(it), "max_rank": it.get("maxRank"), "prime": "prime" in (it.get("tags") or [])}
            if riven_msg and r["tab"] == "Sets":          # '[Epitaph] status riv' isn't after the weapon
                rest = text[end:]
                shared = _SHARED_RE.match(rest)
                rest = rest[shared.end():] if shared else rest
                if "_prime_" not in key or trash or re.match(r"[\s\]]*r[il1]v", rest, re.I):
                    continue
            if relics and r.get("prime", "_prime_" in key):
                continue                                  # 'relic Limbo chassis' wants the relic, not the part
            if key.endswith("_veiled") and not_veiled and not (text[:start].endswith("[") and (offer or several)):
                continue                                  # (with a price it's that one: '[Rifle Riven Mod] 15p, [Torid] trash')
            rank = _rank_wanted(text, start, end) if r.get("max_rank") else None
            if rank is None and first and r.get("max_rank"):
                rank = _rank_of(first)
            n = book.at_rank(key, rank) if key in book.have else 0
            if n or missing:
                label = "" if rank is None else f" R{r['max_rank'] if rank == 'max' else rank}"
                out.append({"kind": kind, "key": key, "name": r["name"] + label, "slug": key, "have": n,
                            "offer": offer, "rank": rank, **several,
                            "unsure": not several and _amount_unsure(text, start, end, offer)})
    if not veiled:                                        # 'veiled rivens [Rifle Riven Mod] 5p': only those named
        out += _wants_veiled(text, book)
    if junk:
        frames = junk["frames"] or re.search(r"\b(?:only\s+(?:war)?frames?|(?:no|not)\s+weapons?)\b", text, re.I)
        n = sum(q for slug, (q, r) in book.have.items() if r["tab"] == "Misc" and "_prime_" in slug
                and (not frames or slug.partition("_prime_")[0] + "_prime_neuroptics_blueprint" in book.items))
        if n:
            out.append({"kind": "any", "key": "prime junk", "name": f"Prime {'warframe ' if frames else ''}parts (any)",
                        "slug": None, "have": n})
    elif re.search(r"(?<![a-z])(?:any|random)\s+prime\s+sets?(?![a-z])", text, re.I):
        n = sum(q for slug, (q, r) in book.have.items() if r["tab"] == "Sets" and "_prime_" in slug)
        if n:
            out.append({"kind": "any", "key": "prime sets", "name": "Prime sets (any)", "slug": None, "have": n})
    return out + relics


def _wants_veiled(text, book):
    """'WTB Veiled rivens (shotgun, pistol)', 'veiled Rivens (no zaw or kitgun)': one line for the types asked for."""
    if not re.search(r"(?<![a-z])veil(?:ed)?(?![a-z])", text, re.I) or not re.search(r"r[il1]v", text, re.I):
        return []
    named = [t for t in RIVEN_TYPES if re.search(rf"(?<![a-z]){t}", text, re.I)]
    without = re.search(r"(?<![a-z])(?:no|not|except|but)\s[^)\-.]*", text, re.I)
    no = [t for t in RIVEN_TYPES if without and re.search(rf"(?<![a-z]){t}", without[0], re.I)]
    types = [t for t in (named if set(named) - set(no) else RIVEN_TYPES) if t not in no]
    mine = [(t, book.have[f"{t}_riven_mod_veiled"][0]) for t in types if f"{t}_riven_mod_veiled" in book.have]
    if not mine:
        return []
    one = f"{mine[0][0]}_riven_mod_veiled" if len(mine) == 1 else None
    return [{"kind": "item" if one else "any", "key": one or "veiled rivens", "slug": one,
             "name": book.have[one][1]["name"] if one else "Veiled rivens", "have": sum(n for _, n in mine),
             "detail": "" if one else ", ".join(f"{t} x{n}" for t, n in mine)}]


def _wants_relics(text, book, missing=False):
    """Relics by name, 'any Lith/Meso relic', and relics for a prime: 'relic Limbo chassis', '[Khora][Wukong] relics'."""
    out = []
    text = re.sub(r"(?<![\[(A-Za-z])((?:lith|meso|neo|axi)\s?)(?-i:l)(?=\d{1,2}(?!\w))", r"\1L", text, flags=re.I)    # 'meso l2', typed: no link has a small l
    for relic, _ref in trade_relics_from_text([text], book.known, None, strict=True):
        if book.relics.get(relic) or missing:
            at = re.search(re.escape(relic.split()[1]) + r"(?:\s*relics?)?\]?", text, re.I)
            if at:
                after = text[at.end():]
                offer, several = _price_after(after) or _price_each_later(after), _several(after)
            slug = relic.lower().replace(" ", "_") + "_relic"
            out.append({"kind": "relic", "key": relic, "name": f"{relic} Relic",
                        "slug": slug if slug in book.items else None, "have": book.relics.get(relic, 0),
                        **({"offer": offer, "unsure": not several and _amount_unsure(text, at.start(), at.end(), offer), **several}
                           if at else {})})
    prose = re.sub(r"\[?\b(?:Lith|Meso|Neo|Axi|Requiem)\s+\w{1,4}\s+Relic\]?", " ", text, flags=re.I)
    if not _RELIC_WORD.search(prose):
        return out
    without = re.search(r"(?<![a-z])(?:no|not|except|without)\s(.*)", prose, re.I)
    keep, drop = (prose[:without.start()], without[1]) if without else (prose, "")

    def holding(part):
        """[(what, relics holding it)] for each prime or prime part named."""
        def find(words, linked, alone):
            fixed = [book.word(w) for w in words]
            slug = book.keys.get("".join(fixed), (None,))[0]
            got = book.part_relics.get(norm(name_of(book.items[slug]))) if slug else None
            if got:
                return (name_of(book.items[slug]).removesuffix(" Blueprint"), got)
            frame = "".join(fixed)
            frame = frame[:-len("prime")] if frame.endswith("prime") and len(fixed) > 1 else frame
            exact = "".join(map(_fold, words)).removesuffix("prime") == frame or len(frame) > 5
            return (book.frames[frame], book.frame_relics[frame]) if frame in book.frames and exact else None
        return [what for _, _, what in _find_names(part, find)]

    wanted, unwanted = holding(keep), set().union(*(r for _, r in holding(drop)))
    m = _DEAL_RE.search(prose)                           # (keys stay the same however many names were made out)
    deal = f"6 for {m[1] or m[2]}p" if m else ""
    if wanted:
        names = list(dict.fromkeys(n for n, _ in wanted))
        relics = set().union(*(r for _, r in wanted)) - unwanted
        key, label = "relics with", "Relics with " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    elif re.search(r"(?<![a-z])(?:any|all|random|vaulted)(?![a-z])|(?<![a-z])(?:lith|meso|neo|axi)\s+relics(?![a-z])",
                   prose, re.I):                          # 'any relic', 'Neo relics 5p per stack'
        eras = [e for e in ("Lith", "Meso", "Neo", "Axi") if re.search(rf"(?<![a-z]){e}(?![a-z])", keep, re.I)]
        vaulted = re.search(r"(?<![a-z])vaulted(?![a-z])", prose, re.I)
        relics = {r for r in book.relics if (not eras or r.split()[0] in eras) and r not in unwanted
                  and (not vaulted or r.lower() in book.vaulted)}
        key, label = "any relics", " ".join(filter(None, ["Any", "vaulted" if vaulted else "", "/".join(eras), "relics"]))
    else:
        return out
    mine = sorted(((book.relics[r], r) for r in relics if book.relics.get(r)), key=lambda x: (-x[0], x[1]))
    if mine:
        out.append({"kind": "any", "key": key, "name": label, "slug": None, "have": sum(n for n, _ in mine),
                    "deal": deal, "detail": ", ".join(f"{r} x{n}" for n, r in mine[:10])
                    + (f" +{len(mine) - 10} more" if len(mine) > 10 else "")})
    return out


def same_buyer(a, b):
    """Two reads of one name: a letter or two may differ."""
    import difflib
    a, b = _fold(a), _fold(b)
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def _merge_wants(reads):
    """What each pass made of one message -> one list: an item any pass saw, with the offer most of them saw.
    Of a list ('Relics with ...') the read that made out the most."""
    out = {}
    for w in (w for wants in reads for w in wants):
        out.setdefault(w["key"], []).append(w)
    merged = []
    for key, same in out.items():
        more = "relics with" if key == "any relics" else f"primed_{key}"
        if more in out and len(same) < len(reads) and not any({key, more} <= {w["key"] for w in r} for r in reads):
            continue                                      # a pass lost the rest of 'any relics of [Khora]', '[Prinsed Flow]'
        if key.endswith("_prime_set") and len(same) < len(reads) and any(
                k.startswith(key[:-3]) and not any({k, key} <= {w["key"] for w in r} for r in reads) for k in out if k != key):
            continue                                      # one read '[Hydroid Prime', the others '[Hydroid Prime Systems]'
        offers = [w["offer"] for w in same if w["offer"] is not None]
        best = next((w for w in same if w["rank"] is not None), max(same, key=lambda w: (w["have"], bool(w["deal"]))))
        deal = best["deal"] or next((w["deal"] for w in same if w["deal"]), "")
        offers = [n for n in offers if n != deal_total(deal)]        # '6x40p': a pass that lost the 6 read 40p for one
        if sum(bool(w["deal"]) for w in same) >= len(offers):
            offers = []
        merged.append({**best, "deal": deal, "offer": _likely(offers), "unsure": any(w.get("unsure") for w in same)})
    return merged


def _likely(offers):
    """The offer most reads agree on. In doubt the bigger one ('1 40' was read as 40), but not over 1000 (']225' as 1225)."""
    return max(offers, key=lambda n: (offers.count(n), n < 1000, n)) if offers else None


def buyers_in_chat(lines, book):
    """OCR'd chat lines (every pass) -> [{"time", "who", "text", + what buyer_wants gives}]: each buyer and item
    once, the newest post."""
    passes = {}
    for x in lines:
        passes.setdefault(0 if isinstance(x, str) else x.get("pass", 0), []).append(x)
    return _buyers(chat_buy_messages([_chat_rows(passes[n]) for n in sorted(passes)]), book, same_buyer)


def _buyers(messages, book, same):
    """messages: [(time, who, [its text as each pass read it])]. same(a, b): is that one buyer?"""
    out = []
    for when, who, texts in messages:
        reads = [book.wants(t) for t in texts]
        for w in _merge_wants(reads):
            old = next((o for o in out if o["key"] == w["key"] and same(o["who"], who)), None)
            if old:
                out.remove(old)                           # posted twice on one screen: the lower one is newer
            text = texts[next(n for n, r in enumerate(reads) if any(x["key"] == w["key"] for x in r))]
            out.append({"time": when, "who": who, "text": text, **w})
    return out


def read_buyers(reader, area, book):
    """
    One look at trade chat: (its lines, [] when no chat was seen; buyers_in_chat, things you don't have included, or None:
    couldn't tell). By the shapes of the game's letters; Windows' reader is for chat of another size, which that can't read.
    """
    if _other_tab(reader, area):
        return [], []
    if hasattr(reader, "read_chat"):
        if not hasattr(reader, "best"):
            reader.best = {}
        messages = messages_in_chat(reader.read_chat(*area), reader.best)
        if messages:
            reader.exact, reader.blind = True, 0
            return ([f"[{when}] {who}: {text}" for when, who, text in messages],
                    _buyers([(when, who, [text]) for when, who, text in messages], book, str.__eq__))
        if getattr(reader, "exact", False):               # another chat tab, or something in front of it
            reader.blind += 1
            if reader.blind < CHAT_BLIND or reader.blind % 10:
                return [], []
    h = getattr(reader, "chat_h", None)                   # enlarged for the size of the chat's text
    lines = reader.read(*area, passes=_scaled(CHAT_PASSES, TEXT_H / h) if h else CHAT_PASSES)
    hs = sorted(w[4] for x in lines if not isinstance(x, str) and not x.get("pass")
                for w in x.get("words") or [] if len(w) == 5 and w[4] and len(str(w[0])) >= 4)
    reader.chat_h = hs[len(hs) // 2] if hs else h
    if _other_tab_in(reader, lines):
        return [], []
    found = buyers_in_chat(lines, book)
    if found:
        reader.exact = False                              # names can be a letter off from here on
    return lines, found


# ---------- Trade Watch: learning the letters of trade chat (off unless chat_learn is ticked in Settings) ----------
# Two things, both on this PC only:
# - rows with a letter that fits badly, and could as well be another, are kept in CHAT_LINES_FILE until you say what they are (Settings, Check lines).
#   They have players' names in them, so that file never leaves the PC and is git-ignored.
# - letters are learned by themselves only where something else says what they are: a [link] that can only be one item's
#   name, a time that is the PC's clock, or the WT of WTB and WTS. Never from the reader's own guess. Only that piece of the row is kept.
# The font is worked out afresh from the pieces each time, and used only when it reads pieces it didn't learn from better
# than the one in use, and breaks nothing that was right (ChatLearner.relearn).

CHAT_LINES_FILE = os.path.join(HERE, "reliquary_chat_lines.json")
CHAT_FONT_FILE = os.path.join(HERE, "reliquary_chat_font.json")
CHAT_LINES_MAX = 300                                      # rows waiting to be checked; the oldest make room
CHAT_UNSURE = 200                                         # a letter isn't sure when it's this far off (1/100 wrong pixels) and
                                                          # another fits less than this much worse (W: 210 off, but it can't be else)
LEARN_MIN, LEARN_MAX = 8, 40                              # examples of a letter before it's learned; enough of them
LEARN_PIECES = 600                                        # pieces kept; past that, one nobody needs makes room for one with a rare letter
LEARN_TRUST = 8                                           # the built-in letter counts as this many examples
LEARN_BAD = 60                                            # only letters whose usual misfit is over this: the others are fine
LEARN_NEVER = "Il"                                        # nearly the same (RqRead.Tip tells them apart): a learned I took the l of names
LEARN_EVERY, LEARN_NEW = 300, 20                          # seconds between tries at a better font, new pieces it takes
_TALL, _PH = 20, 4                                        # RqRead.Tall, RqRead.Ph
_CHAT_END = re.compile(r"(?:\s{4,}\S{1,2}|\s+['\"`~_,.|=+*\-\x01])*\s*$")          # as in RqRead.Said
CHAT_PICTURE = "\u25fb"                                   # what a picture looks like in the box where you check a row


def _unpack_font(packed):
    """CHAT_FONT's letters: {char: (advance in 1/64 px, {(quarter px from the pen, row): 0-255})}."""
    import base64
    import struct
    import zlib
    d, i, out = zlib.decompress(base64.b64decode(packed), -15), 0, {}
    while i < len(d):
        ch, adv, r0, rows, c0, cols = struct.unpack_from("<HHBBBB", d, i)
        i += 8
        out[chr(ch)] = adv, {(c0 - 32 + c, r0 + r): d[i + c * rows + r] for c in range(cols) for r in range(rows)
                             if d[i + c * rows + r]}
        i += rows * cols
    return out


def _pack_font(letters):
    import base64
    import struct
    import zlib
    out = b""
    for ch, (adv, dots) in letters.items():
        dots = dots or {(0, 0): 0}
        c0, c1, r0, r1 = (f(k[n] for k in dots) for n in (0, 1) for f in (min, max))
        out += struct.pack("<HHBBBB", ord(ch), adv, r0, r1 - r0 + 1, c0 + 32, c1 - c0 + 1)
        out += bytes(dots.get((c, r), 0) for c in range(c0, c1 + 1) for r in range(r0, r1 + 1))
    z = zlib.compressobj(9, zlib.DEFLATED, -15)
    return base64.b64encode(z.compress(out) + z.flush()).decode()


def _letter_cells(pen, adv):
    """Which columns a letter covers from that pen (quarter px): [(column, quarter px from the pen)], as RqRead lays it."""
    ph, half = pen % _PH, lambda v: int(v + 0.5)
    return [(pen // _PH + x, x * _PH - ph) for x in range(half(ph / _PH), half(ph / _PH + adv / 64))]


def _misfit(ink, pen, letter):
    """How badly a letter fits there, in 1/100 wrong pixels, like RqRead's."""
    adv, dots = letter
    n = 0
    for x, c in _letter_cells(pen, adv):
        for r in range(_TALL):
            at = x * _TALL + r
            n += ((ink[at] if 0 <= at < len(ink) else 0) - dots.get((c, r), 0)) ** 2
    return n * 100 // 255 ** 2


def _draw_letters(text, font):
    """That text in those letters, as RqRead sees a row: (its ink, where each letter starts and the last one ends)."""
    pens, ink = [0], bytearray()
    for ch in text:
        adv, dots = font[ch]
        pen = pens[-1]
        for x, c in _letter_cells(pen, adv):
            ink += bytes(max(0, (x + 1) * _TALL - len(ink)))
            for r in range(_TALL):
                ink[x * _TALL + r] = dots.get((c, r), 0)
        pens.append(pen + int(adv * _PH / 64 + 0.5))
    return bytes(ink), pens


def _pack_ink(ink):
    import base64
    import zlib
    return base64.b64encode(zlib.compress(ink, 9)).decode()


def _unpack_ink(text):
    import base64
    import zlib
    return zlib.decompress(base64.b64decode(text))


def chat_link_names(catalogue):
    """What a [link] in chat can say, for every item on warframe.market: {'Arcane Grace', 'Ash Prime', ...}."""
    out = set()
    for it in catalogue:
        name = name_of(it)
        out.add(game_link(name[:-len(" Set")] if name.endswith(" Set") else name).partition("]")[0][1:])
    return out


def _worth_asking(read, odd):
    """
    Can you tell what that row says, and is there a doubt that matters? Not when its name or message isn't all there (chat
    opening, something over the name), a picture touches the text (something bright behind it), there's a gap, or the doubt is
    only in the time or before it (the edge of the chat box looks like an l).
    """
    m = _ROW_RE.match(read.lstrip())
    text = read[read.find("["):].partition("\x01")[2]                                  # (after the name's own picture)
    return bool(m and m[3] and max(odd or [-1]) > read.find("]") and not re.search(r"[^\s\x01:]\x01|\x01[^\s\x01:]|\s{4}", text))


def _load_chat_lines():
    lines = _read_json(CHAT_LINES_FILE, {})
    lines = lines.get("lines") if isinstance(lines, dict) else None
    # (the first versions kept a lot that nobody needs to look at)
    return [x for x in lines if isinstance(x, dict) and x.get("id") and x.get("ink") and x.get("read")
            and (x.get("right") or _worth_asking(x["read"], x.get("odd")))] if isinstance(lines, list) else []


def chat_lines_to_check():
    """The rows it wasn't sure about, oldest first: [{"id", "read", "pens", "ink", "odd": which letters}]."""
    return [x for x in _load_chat_lines() if not x.get("right")]


def _change_chat_lines(fn):
    with _file_lock:
        lines = fn(_load_chat_lines())
        _write_json(CHAT_LINES_FILE, {"lines": lines})


def check_chat_line(id, text):
    """You said what a row is (text as chat_line_text gives it), or None: can't tell, throw it away."""
    right = text and text.replace(CHAT_PICTURE, "\x01").strip()
    _change_chat_lines(lambda lines: [{**x, "right": right} if x["id"] == id else x for x in lines
                                      if right or x["id"] != id])


def chat_line_picture(line, zoom=2):
    """A kept row as the reader sees it, light on dark, as a picture file Tk can show (PGM)."""
    ink = _unpack_ink(line["ink"])
    wide = len(ink) // _TALL
    rows = [bytes(ink[x * _TALL + y] for x in range(wide) for _ in range(zoom)) for y in range(_TALL)]
    return b"P5 %d %d 255\n" % (wide * zoom, _TALL * zoom) + b"".join(r * zoom for r in rows)


def chat_line_text(line):
    """A kept row's text to show and correct: pictures as a small square."""
    return line["read"].replace("\x01", CHAT_PICTURE)


def chat_line_doubts(line):
    """The words with a letter it wasn't sure about: ['Rclic]']."""
    read = line["read"]
    return list(dict.fromkeys(m[0].replace("\x01", CHAT_PICTURE) for m in re.finditer(r"\S+", read)
                              if any(m.start() <= i < m.end() for i in line.get("odd") or [])))


def forget_chat_lines():
    """Delete every kept row and everything learned."""
    with _file_lock:
        for path in (CHAT_LINES_FILE, CHAT_FONT_FILE):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def _true_letters(read, pens, right, font):
    """
    Which letter stands where in a row that says `right` but was read as `read`: [(index in read, letter)]. Only where the two
    match one for one and the next letter starts where this one ends.
    """
    import difflib
    out = []
    for op, a, b, c, d in difflib.SequenceMatcher(None, read, right, autojunk=False).get_opcodes():
        if op == "equal" or op == "replace" and b - a == d - c:
            out += [(a + k, right[c + k]) for k in range(b - a)]
    return [(i, ch) for i, ch in out if ch in font and ch != " " and i + 1 < len(pens)
            and abs(pens[i + 1] - pens[i] - font[ch][0] * _PH / 64) <= 2]


class ChatLearner:
    """Keeps the rows of chat RqRead isn't sure about, and learns its letters from pieces it can be sure of. Used by
    ScreenReader.read_chat (saw) and by Trade Watch's reading thread (work)."""

    def __init__(self, names=()):
        self.base = _unpack_font(CHAT_FONT)
        self.names = {}                                   # {length: names}
        for name in names:
            self.names.setdefault(len(name), set()).add(name)
        d = _read_json(CHAT_FONT_FILE, {})
        d = d if isinstance(d, dict) else {}
        self.pieces = [p for p in d.get("pieces") or [] if isinstance(p, dict) and p.get("ink")]
        # learned on top of another built-in font: the pieces are still good, the result isn't
        self.font = d.get("font") if d.get("base") == self._base_id() else None
        try:
            whole = not self.font or _unpack_font(self.font).keys() == self.base.keys()
        except Exception:  # noqa: BLE001 - a damaged file
            whole = False
        if not whole:                                     # it would read nothing with that
            self.font = None
        self.learned = d.get("learned") or "" if self.font else ""
        self.counts = {}                                  # examples per letter
        for p in self.pieces:
            self._count(p)
        self.new_lines, self.fresh, self.tried, self.saved, self.unsaved = [], 0, 0, 0, False
        lines = _load_chat_lines()
        self.known = {self._said(x["read"]) for x in lines}
        self.checked = sum(1 for x in lines if x.get("right"))

    @staticmethod
    def _base_id():
        import zlib
        return zlib.crc32(CHAT_FONT.encode() + b"2")      # (count up when learning changes: then it's worked out again)

    def _count(self, piece, n=1):
        for ch in set(piece["right"]):
            self.counts[ch] = self.counts.get(ch, 0) + n

    # ---------- what's on screen

    def saw(self, rows, now=None):
        """RqRead's rows with `more`: [y, text, end] and, for a new one, [..., letters, pens, misfits, ink]."""
        import base64
        if sum(bool(re.search(r"\bWT[BS]\b", r[1], re.I)) for r in rows) < 2:
            return                                        # not trade chat: that's nobody's business
        clock = time.strftime("%H:%M", time.localtime(now))
        for r in rows:
            if len(r) < 7:
                continue
            read, pens, off = r[3], r[4], r[5]
            if not _ROW_RE.match(read.lstrip()):
                continue
            ink = base64.b64decode(r[6])
            for m in re.finditer(r"\[([^\[\]]{4,45})\]", read):
                sure = self._surely(m[1])
                self._learn(read, pens, off, ink, m, sure and f"[{sure}]")
            for m in re.finditer(r"(?<![A-Za-z])[Ww][Tt](?=[BSbs](?![A-Za-z]))", read):       # WTB, WTS: nothing else it could be
                self._learn(read, pens, off, ink, m, m[0], most=LEARN_MAX // 2)
            m = re.compile(r"\[\d\d:\d\d\]").search(read)  # (not at the start: the edge of the chat box can come first)
            if m and m[0] == f"[{clock}]" and "[" not in read[:m.start()]:     # just posted: the clock says the same
                self._learn(read, pens, off, ink, m, m[0])
            self._keep(read, pens, off, ink)

    def _surely(self, text):
        """The one item that link can be: read right, or with one letter wrong. None when in doubt ('Axi N1 Relic': N7?)."""
        near = [n for n in self.names.get(len(text), ()) if sum(a != b for a, b in zip(n, text)) <= 1]
        return near[0] if len(near) == 1 and len(text) >= (6 if near[0] == text else 8) else None

    def _doubted(self, ch, ink, pen, off):
        """Could that letter as well be another one about as wide?"""
        if off <= CHAT_UNSURE or ch not in self.base:
            return False
        adv, own = self.base[ch][0], _misfit(ink, pen, self.base[ch])
        return any(_misfit(ink, pen, x) < own + CHAT_UNSURE for c, x in self.base.items()
                   if c not in (ch, " ") and abs(x[0] - adv) * _PH / 64 <= 2)

    def _learn(self, read, pens, off, ink, m, right, most=5):
        """Keep a piece of a row (most: this often) when it's surely that text and nothing lies over it."""
        a, b = m.start(), m.end()
        if not right or "\x01" in read[a:b]:              # (a picture in it: something lies over a letter)
            return
        if b >= len(pens) or all(self.counts.get(c, 0) >= LEARN_MAX for c in right) \
                or sum(p["right"] == right for p in self.pieces) >= most:
            return
        if any(off[a + k] > CHAT_UNSURE * 3 // 2 for k, c in enumerate(right) if c == read[a + k]):
            return
        x0 = pens[a] // _PH
        cut = [p - x0 * _PH for p in pens[a:b + 1]]
        ink = ink[x0 * _TALL:(pens[b] + _PH - 1) // _PH * _TALL]
        if len(_true_letters(read[a:b], cut, right, self.base)) < len(right.replace(" ", "")):
            return
        if any(c != read[a + k] and _misfit(ink, cut[k], self.base[c]) > 3 * CHAT_UNSURE for k, c in enumerate(right)):
            return
        if len(self.pieces) >= LEARN_PIECES:
            spare = next((p for p in self.pieces if all(self.counts[c] > LEARN_MAX for c in set(p["right"]))), None)
            if not spare:
                return
            self.pieces.remove(spare)
            self._count(spare, -1)
        piece = {"read": read[a:b], "right": right, "pens": cut, "ink": _pack_ink(ink)}
        self.pieces.append(piece)
        self._count(piece)
        self.fresh, self.unsaved = self.fresh + 1, True

    @staticmethod
    def _said(read):
        """Who says what, without the time: the same message posted again needs no second look."""
        return read[read.find("]") + 1:].strip()

    def _keep(self, read, pens, off, ink):
        """Keep the whole row for you to check when a letter or two in it fit badly."""
        end, start = _CHAT_END.search(read).start(), read.find("]")
        text = read[:end]
        letters = [i for i, c in enumerate(text) if c.isalnum() and i > start]
        odd = [i for i in letters if i < len(pens) and self._doubted(text[i], ink, pens[i], off[i])]
        if not _worth_asking(text, odd) or len(odd) > max(2, len(letters) // 6) or self._said(text) in self.known:
            return                                        # (many: something lies over it, nobody can tell)
        self.known.add(self._said(text))
        wide = pens[end] if end < len(pens) else len(ink) // _TALL * _PH
        self.new_lines.append({"id": f"{time.time():.3f}-{len(self.known)}", "read": text, "pens": pens[:end + 1], "odd": odd,
                               "ink": _pack_ink(ink[:(wide // _PH + 4) * _TALL])})

    # ---------- getting better at it

    def work(self, reader):
        """Now and then, between two looks: save what's new, and try for a better font."""
        now = time.monotonic()
        if now - self.saved < 20 and self.saved:
            return
        self.saved = now
        self.save()
        checked = sum(1 for x in _load_chat_lines() if x.get("right"))
        if (self.fresh >= LEARN_NEW or checked > self.checked) and (not self.tried or now - self.tried > LEARN_EVERY):
            self.tried, self.fresh, self.checked = now, 0, checked
            self.relearn(reader)

    def save(self):
        new, self.new_lines = self.new_lines, []
        if new:
            def add(lines):
                wait = [x for x in lines if not x.get("right")] + new
                return [x for x in lines if x.get("right")] + wait[-CHAT_LINES_MAX:]
            _change_chat_lines(add)
        if self.unsaved:
            self._save_font()

    def _save_font(self):
        _write_json(CHAT_FONT_FILE, {"base": self._base_id(), "font": self.font, "learned": self.learned,
                                     "pieces": self.pieces})
        self.unsaved = False

    def examples(self):
        """(to learn from, to check with): of the pieces every 4th is only for checking; rows you checked are for both."""
        lines = [x for x in _load_chat_lines() if x.get("right")]
        return [p for n, p in enumerate(self.pieces) if n % 4 != 3] + lines, self.pieces[3::4] + lines

    def make_font(self, examples):
        """The built-in letters, moved toward how they look in the examples: ({char: letter}, the ones that changed)."""
        sums, seen, off = {}, {}, {}
        for p in examples:
            ink = _unpack_ink(p["ink"])
            for i, ch in _true_letters(p["read"], p["pens"], p["right"], self.base):
                pen = p["pens"][i]
                bad = _misfit(ink, pen, self.base[ch])
                if ch in LEARN_NEVER or seen.get(ch, 0) >= LEARN_MAX or bad > 3 * CHAT_UNSURE:
                    continue
                off.setdefault(ch, []).append(bad)
                seen[ch] = seen.get(ch, 0) + 1
                got = sums.setdefault(ch, {})
                for x, c in _letter_cells(pen, self.base[ch][0]):
                    for r in range(_TALL):
                        at = x * _TALL + r
                        n, total = got.get((c, r), (0, 0))
                        got[c, r] = n + 1, total + (ink[at] if 0 <= at < len(ink) else 0)
        font, changed = dict(self.base), ""
        for ch, got in sums.items():
            if seen[ch] < LEARN_MIN or sorted(off[ch])[seen[ch] // 2] <= LEARN_BAD:
                continue
            adv, dots = self.base[ch]
            new = dict(dots)
            for k, (n, total) in got.items():
                new[k] = round((dots.get(k, 0) * LEARN_TRUST + total) / (LEARN_TRUST + n))
            font[ch] = adv, {k: v for k, v in new.items() if v}
            changed += ch
        return font, "".join(sorted(changed))

    def _drawn(self):
        """Rows made of the built-in letters, every one next to others: a learned letter mustn't be taken for another."""
        import base64
        chars = [c for c in self.base if c.isalnum() or c in "_-."]
        out = []
        for step in (1, 7, 23):
            text = "".join(chars[n * step % len(chars)] for n in range(len(chars)))
            out.append((text, base64.b64encode(_draw_letters(text, self.base)[0]).decode()))
        return out

    def relearn(self, reader):
        """Try the font the pieces give, and use it from now on if it reads better. True if it does. Letters it breaks
        something with go back to the built-in ones."""
        import base64
        learn, check = self.examples()
        letters, changed = self.make_font(learn)
        if not changed or len(check) < 10:
            return False
        # (a piece starts right at its [: 6 empty columns before it, or that can be taken for the edge)
        tests = [(p["right"], base64.b64encode(bytes(0 if p.get("id") else 6 * _TALL) + _unpack_ink(p["ink"])).decode())
                 for p in check] + self._drawn()
        before = reader.check([ink for _, ink in tests])
        for _ in range(4):
            better, back = self._try(reader, letters, changed, tests, before, len(learn))
            back = [c for c in changed if c in back]
            if better or not back:
                return better
            letters.update((c, self.base[c]) for c in back)       # those did harm: without them, then
            changed = "".join(c for c in changed if c not in back)
            if not changed:
                break
        return False

    def _try(self, reader, letters, changed, tests, before, learned_from):
        """One font: (is it better, and in use from now on; the letters that were read right before and aren't with it)."""
        import difflib
        font, harm = _pack_font(letters), set()
        reader.use_font(font)
        try:
            after = reader.check([ink for _, ink in tests])
            clean = lambda text: _CHAT_END.sub("", text).strip(" '\"`.,")     # (a sliver of the next letter reads as ')
            good = [[clean(text) == clean(want) for (text, _), (want, _) in zip(got, tests)] for got in (before, after)]
            broke = 0
            for (want, _), (text, _), was, now in zip(tests, after, *good):
                if was and not now:
                    broke += 1
                    for op, a, b, c, d in difflib.SequenceMatcher(None, clean(want), clean(text), autojunk=False).get_opcodes():
                        harm.update(clean(want)[a:b] + clean(text)[c:d] if op != "equal" else "")
            own = len(tests) - 3                          # (not the drawn rows: those can only fit the built-in letters)
            off = [sum(x[1] for x in got[:own]) for got in (before, after)]
            better = not broke and (sum(good[1]) > sum(good[0]) or off[1] < off[0] * 0.98)
        except OcrError:
            better = False
            raise
        finally:
            if not better:
                reader.use_font(self.font or CHAT_FONT)
        logger.info("chat letters: %s learned from %d pieces; right %d -> %d of %d, misfit %d -> %d, %d broken: %s",
                    changed, learned_from, sum(good[0]), sum(good[1]), len(tests), *off, broke, "used" if better else "not used")
        if better:
            self.font, self.learned = font, changed
            self._save_font()
        return better, harm


WHISPER_TEXT = "hi! wts {items}"


def round_price(price, step):
    """To the nearest 5 or 10 plat (halves up, never down to 0); step 0: as it is."""
    return price if not price or not step else max(step, int(price / step + 0.5) * step)


def _whisper_item(want, price=None, prices=True):
    """'[Primed Flow] r10 60p' (lowercase but the [links]): what you're selling, at the buyer's price or yours. want["sells"]: the rank
    of yours when they named none and it isn't R0 (BuyerBook.rank_left), '[Primed Flow] maxed 60p'."""
    name = want["name"]
    if want["kind"] == "item":
        name, _, rank = name.partition(" R") if want.get("rank") is not None else (name, "", "")
        name = game_link(name[:-len(" Set")] if name.endswith(" Set") else name) + (f" r{rank}" if rank else "")
        sells = want.get("sells")
        name += "" if sells is None else " maxed" if sells == "max" else f" r{sells}"
    elif want["kind"] == "relic":
        name = f"[{name}]"
    else:
        name = name.lower()                               # 'torid riven': not a link
    if not prices or want.get("unsure") and want.get("offer"):       # (_amount_unsure)
        return name
    if not want.get("offer") and want.get("deal"):        # '6 for 30p', but its share of '55p for 2' different things
        if "p for " not in want["deal"]:
            return f"{name} {deal_share(want['deal'], want.get('can') or 0)}"     # (as many as you have)
        price = deal_each(want["deal"])
    price = want.get("offer") or price
    return name + (f" {int(round(price))}p" if price else "")


def whisper_to(who):
    """'/w Syruplite', or "/w 'Some Player'": the game needs quotes around a name with a space in it."""
    return f"/w '{who}'" if " " in who else f"/w {who}"


def _whisper_text(who, text, what):
    text = " ".join((text or "").split()) or WHISPER_TEXT
    return f"{whisper_to(who)} " + (text if "{items}" in text else text + " {items}").replace("{items}", what)


def whisper_fits(who, wants, text="", prices=True):
    """The ones of wants [(one of buyer_wants, your price)] that whisper_line names: as many as fit in a chat message, and
    not 'Prime parts (any)' beside others."""
    named, what = [], ""
    for w, p in wants:
        if w["kind"] == "any":
            continue
        more = (what + ", " if named else "") + _whisper_item(w, p, prices)
        if named and chat_length(_whisper_text(who, text, more)) > CHAT_MAX_LEN:
            break
        named.append(w)
        what = more
    return named or [w for w, _p in wants[:1]]


def whisper_line(who, wants, price=None, text="", prices=True):
    """
    What to paste in game to answer a buyer: '/w Syruplite hi! wts [Kullervo Prime Neuroptics] 30p'.
    wants: one of buyer_wants, or a list of (one, your price) - as many as fit in a chat message.
    text: your own message, {items} is where they go (at the end without it). prices=False: only what you have.
    """
    wants = wants if isinstance(wants, list) else [(wants, price)]
    named = whisper_fits(who, wants, text, prices)
    if named[0]["kind"] == "any":                         # 'Relics with Limbo Prime Chassis': say it's about those
        name = named[0]["name"].removesuffix(" (any)")
        return f"{whisper_to(who)} hi! still buying {name.lower()}?"
    return _whisper_text(who, text, ", ".join(_whisper_item(w, p, prices) for w, p in wants if any(w is n for n in named)))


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


def inventory_time(inv, mtime):
    """When the game gave AlecaFrame this inventory (epoch). The file's own time, unless the inventory in it says it's
    older: then the file was only written again. (The game's clock and this PC's can be a bit apart: under 2 minutes
    the file's time counts, as trades go by this PC's clock too.)"""
    oid = (inv.get("LastInventorySync") or {}).get("$oid") or ""
    synced = int(oid[:8], 16) if re.fullmatch(r"[0-9a-f]{24}", oid) else mtime       # its first 8 digits are the time
    return synced if synced < mtime - 120 else mtime


def _lzma_alone(b):
    """DE's .lzma files: the old 'alone' format, which Python's lzma refuses as corrupt - decoded raw instead."""
    import lzma
    props, size = b[:5], int.from_bytes(b[5:13], "little")
    d = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[{
        "id": lzma.FILTER_LZMA1, "dict_size": int.from_bytes(props[1:5], "little"),
        "lc": props[0] % 9, "lp": (props[0] // 9) % 5, "pb": props[0] // 45}])
    return d.decompress(b[13:], max_length=-1 if size == 2 ** 64 - 1 else size)   # all ones: size not stored


def _de_index():
    return _lzma_alone(http_bytes(DE_EXPORT_INDEX)).decode("utf-8")


def _de_export(kind, index=None):
    """One of DE's Public Export files ('ExportRelicArcane', 'ExportWeapons', ...), English, as a dict."""
    index = index or _de_index()
    name = next(l.strip() for l in index.splitlines() if l.startswith(kind + "_en.json"))
    return json.loads(http_bytes(DE_EXPORT_FILE.format(name=name), timeout=60).decode("utf-8", "replace"), strict=False)


def de_relic_names(max_age=DAY):
    """{game path (with refinement): 'Axi K14'} from DE's Public Export - names relics warframe.market doesn't
    list yet (a new prime's). Saved for a day; a stale copy (or {}) if it can't be had. Never raises."""
    saved = _read_json(DE_RELICS_FILE, {})
    if saved.get("names") and time.time() - saved.get("ts", 0) < max_age:
        return saved["names"]
    try:
        data = _de_export("ExportRelicArcane")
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
    {"mtime", "synced" (inventory_time), "totals", "detail", "parts", "plat", "unknown"} for the relic list - or None if
    unchanged.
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
    synced = inventory_time(inv, mtime)
    _write_json(MY_PARTS_FILE, {"ts": synced, "parts": parts, "plat": plat})
    try:                                          # Sets, Mods, Arcanes, Rivens, Misc
        info = de_item_info()
        save_my_items(inventory_items(inv, catalogue, info), synced, inventory_rivens(inv, info))
    except Exception:  # noqa: BLE001 - the relic list still counts
        logger.exception("inventory items not saved")
    return {"mtime": mtime, "synced": synced, "totals": totals, "detail": detail, "parts": parts, "plat": plat, "unknown": unknown}


def my_parts(catalogue=None):
    """{prime part name: how many you have}, from the last lastData.dat read ({} if never). With the item list, trades
    since then are counted too."""
    saved = _read_json(MY_PARTS_FILE, {})
    parts = saved.get("parts") or {}
    for sign, path, n, _rank in traded_since(saved.get("ts")) if catalogue else ():
        item = trade_finder(catalogue)(path)[0]
        if item and is_prime_part(item, False):
            parts[name_of(item)] = max(0, parts.get(name_of(item), 0) + sign * n)
    return parts


# ---------- trades AlecaFrame's saved inventory doesn't have yet ----------
# AlecaFrame reads your inventory from the game at loading screens, but lists a trade seconds after it's done. A trade
# before the saved inventory is in it and a later one isn't (178 of 178 relics traded, checked Dec 2026). So the saved
# lists stay as they are, and the trades after them are put on top each time they're read: none can count twice.

AF_SPECIAL = "/AF_Special/"                                          # AlecaFrame's own names in trades
AF_OTHER, AF_RIVEN = AF_SPECIAL + "Other/", AF_SPECIAL + "Riven/"
_finder = (None, None)                                               # the item list the last trade_finder was for


def _with_sub_mods(by_ref):
    """warframe.market has Galvanized Elementalist and Reflex under '...SPSubMod', the game calls them '...SPMod'."""
    for ref in [r for r in by_ref if r.endswith("SPSubMod")]:
        by_ref.setdefault(ref[:-len("SubMod")] + "Mod", by_ref[ref])
    return by_ref


def trade_finder(catalogue):
    """find(path in a trade) -> (item in the list or None, a relic's refinement or None, rank or None)."""
    global _finder
    made_for, find = _finder
    if made_for is catalogue:
        return find
    by_ref = _with_sub_mods({split_refinement(i["gameRef"])[0]: i for i in catalogue if i.get("gameRef")})
    by_slug, by_name = {i["slug"]: i for i in catalogue}, {}
    for i in catalogue:
        by_name.setdefault(norm(name_of(i)), i)

    def find(path):
        base, state = split_refinement(path)
        it = by_ref.get(base) or by_slug.get(VEILED_RIVENS.get(path))
        if not it and base.endswith("Component"):         # trades say HelmetComponent, the inventory HelmetBlueprint
            it = by_ref.get(base[:-len("Component")] + "Blueprint")
        if not it and path.startswith(AF_SPECIAL) and path.count("/") == 2:    # '/AF_Special/Legendary Fusion Core'
            it = by_name.get(norm(path[len(AF_SPECIAL):]))
        if it or not path.startswith(AF_OTHER):
            return it, state, None
        # one AlecaFrame had no path for: 'Axi K14 Relic [RADIANT]', 'Shotgun Chipflip' and a dot for each rank it has
        text = path[len(AF_OTHER):]
        full, empty = text.count("\ue08f"), text.count("\ue090")
        said = re.search(r"RANK (\d+)", text)
        name = re.sub(r"[\ue000-\uf8ff]", "", text).strip()
        state = re.search(r"\[(INTACT|EXCEPTIONAL|FLAWLESS|RADIANT)\]$", name)
        it = by_name.get(norm(name)) or by_name.get(norm(re.sub(r"\s*[\[(][^\])]*[\])]$", "", name)))
        return it, state[1].capitalize() if state else None, full if full or empty else int(said[1]) if said else None

    _finder = (catalogue, find)
    return find


def trade_relic(catalogue, path):
    """Trade item path -> (relic name like 'Neo W1', refinement) if it's a relic, else None."""
    it, state, _rank = trade_finder(catalogue)(path)
    if not it or "relic" not in (it.get("tags") or []):
        return None
    return name_of(it).removesuffix(" Relic"), state or "Intact"


def traded_since(ts):
    """What changed hands after that moment, oldest first: [(-1 gave / 1 got, path, how many, rank or None)]."""
    out = []
    for t in (load_stats().get("trades") or []) if ts else []:
        if t["ts"] > ts:
            for side, sign in (("gave", -1), ("got", 1)):
                ranks = t.get(f"{side}_ranks") or [None] * len(t[side])
                out += [(sign, path, n, rank) for (path, n), rank in zip(t[side], ranks) if path != PLAT_PATH]
    return out


def add_trades_to_items(items, catalogue, traded):
    """Put trades (traded_since) on top of Inventory rows {slug: row}, their sets included."""
    find, changed = trade_finder(catalogue), set()
    for sign, path, n, rank in traded:
        it, _state, said = find(path)
        if not it or "relic" in (it.get("tags") or []) or _is_set(it, False) or sign < 0 and it["slug"] not in items:
            continue
        r = items.setdefault(it["slug"], _item_row(it))
        rank = said if rank is None else rank
        if sign < 0:
            _take_copies(r, n, rank)
        else:                                             # (no rank said: an arcane. R0, so it isn't offered as a maxed one)
            rank = rank if rank and r["max_rank"] else 0
            r["have"] += n
            r["ranks"][rank] = r["ranks"].get(rank, 0) + n
        changed.add(it["slug"])
    if not changed:
        return
    in_sets = {p["slug"] for r in items.values() for p in r.get("parts") or []}
    if changed - in_sets:                                 # the first part you have of a set
        qty, by_slug = _read_json(DE_ITEMS_FILE, {}).get("qty") or {}, {i["slug"]: i for i in catalogue}
        for slug, parts in all_set_parts(catalogue).items():
            if any(p["slug"] in changed - in_sets for p in parts):
                _fill_set(items.setdefault(slug, _item_row(by_slug[slug])), parts, items, qty)
    for r in items.values():
        if any(p["slug"] in changed for p in r.get("parts") or []):
            for p in r["parts"]:
                p["have"] = (items.get(p["slug"]) or {}).get("have", 0)
            _count_set(r)
    for slug in changed:
        if not items[slug]["have"] and not items[slug]["built"] and not items[slug].get("parts"):
            del items[slug]


def free_copies(r):
    """{rank: copies} of an Inventory row that aren't in a build. A list saved before 2.45 doesn't say which ranks are in
    builds ("in_use"), only how many: any of them could be, so then only what's surely free counts."""
    used, n = r.get("in_use") or {}, r.get("equipped") or 0
    known = sum(used.values()) == n
    left = {k: q - (used.get(k, 0) if known else n) for k, q in (r.get("ranks") or {}).items()}
    return {k: q for k, q in left.items() if q > 0}


def _take_copies(r, n, rank=None):
    """n copies of an item left in a trade. Mods and arcanes: the ones that aren't in a build, of that rank. None left of
    it: a lower one was ranked up first. AlecaFrame doesn't say an arcane's rank: one by itself is the best you have
    spare, several are the lowest."""
    n = min(n, r["have"])
    if not r["max_rank"]:
        r["have"] -= n
        r["ranks"] = {0: r["have"]} if r["have"] else {}
        return
    ranks = {k: q for k, q in r["ranks"].items() if q}
    for _ in range(n):
        free = list(free_copies({**r, "ranks": ranks})) or list(ranks)
        if not free:
            break
        lower = [k for k in free if rank is not None and k <= rank]
        k = max(lower) if lower else max(free) if n == 1 and rank is None else min(free)
        gone = 1
        if rank and k == 0 and r["tab"] == "Arcanes":     # made from R0 ones: 21 for an R5
            gone = min((rank + 1) * (rank + 2) // 2, ranks[0])
        ranks[k] -= gone
        ranks = {k: q for k, q in ranks.items() if q}
    r["ranks"], r["have"] = ranks, sum(ranks.values())
    if sum((r.get("in_use") or {}).values()) == r["equipped"]:       # (one out of a build was sold after all)
        r["in_use"] = {k: min(q, ranks[k]) for k, q in (r.get("in_use") or {}).items() if k in ranks}
        r["equipped"] = sum(r["in_use"].values())
    r["equipped"] = min(r["equipped"], r["have"])


def _without_sold(rivens, traded):
    """Your rivens without the ones traded away since ('/AF_Special/Riven/Kohm/Sati-argitio')."""
    left = list(rivens)
    for sign, path, _n, rank in traded:
        if sign > 0 or not path.startswith(AF_RIVEN):
            continue
        weapon, _, name = path[len(AF_RIVEN):].partition("/")
        weapon = _fold(weapon)
        same = [r for r in left if name and r["name"].lower().endswith(" " + name.lower())
                and (_fold(r["weapon"]) in weapon or weapon in _fold(r["weapon"]))]      # 'Kuva Bramma', 'Bramma'
        if same:
            left.remove(next((r for r in same if r.get("rank") == rank), same[0]))
    return left


# ---------- Sets, Mods, Arcanes, Rivens, Misc: everything tradable you have (from lastData.dat) ----------

ITEM_TABS = ["Mods", "Arcanes", "Sets", "Misc"]
MY_ITEMS_FILE = os.path.join(HERE, "reliquary_my_items.json")   # those lists, from lastData.dat
DE_ITEMS_FILE = os.path.join(HERE, "reliquary_de_items.json")   # max ranks + parts per set, from DE's export
BUILT = ("Suits", "LongGuns", "Pistols", "Melee", "Sentinels", "SentinelWeapons", "SpaceSuits", "SpaceGuns",
         "SpaceMelee", "KubrowPets", "MoaPets", "MechSuits", "OperatorAmps", "Hoverboards")   # built gear
_OID = re.compile(r"^[0-9a-f]{24}$")


def de_item_info(max_age=DAY):
    """{"caps": {item path: max rank, where it isn't 30}, "qty": {built path: {part path: how many it takes}},
    "weapons": {path: [name, riven disposition]}, "rivens": {riven type: {stat tag: base value}}} from DE's Public
    Export, saved for a day (stale copy, or empty, if it can't be had). Never raises."""
    saved = _read_json(DE_ITEMS_FILE, {})
    if saved.get("caps") is not None and "rivens" in saved and time.time() - saved.get("ts", 0) < max_age:
        return saved
    try:
        caps, weapons, index = {}, {}, _de_index()
        for kind in ("ExportWeapons", "ExportWarframes", "ExportSentinels"):
            for w in _de_export(kind, index).get(kind) or []:
                if w.get("maxLevelCap") and w["maxLevelCap"] != 30:
                    caps[w["uniqueName"]] = w["maxLevelCap"]
                if w.get("omegaAttenuation") and w.get("name"):
                    weapons[w["uniqueName"]] = [re.sub(r"<[^>]*>\s*", "", w["name"]).strip(), w["omegaAttenuation"]]
        qty = {}
        for r in _de_export("ExportRecipes", index).get("ExportRecipes") or []:
            need = {}
            for ing in r.get("ingredients") or []:
                need[ing.get("ItemType")] = need.get(ing.get("ItemType"), 0) + int(ing.get("ItemCount") or 1)
            many = {k: n for k, n in need.items() if n > 1 and k}
            if many and r.get("resultType"):
                qty[r["resultType"]] = many
        rivens = {}
        for u in _de_export("ExportUpgrades", index).get("ExportUpgrades") or []:
            if u.get("uniqueName") in _UNVEILED_TYPES:
                rivens[_UNVEILED_TYPES[u["uniqueName"]]] = {
                    e["tag"]: abs(e["upgradeValues"][0]["value"]) for e in u.get("upgradeEntries") or [] if e.get("upgradeValues")}
        info = {"ts": time.time(), "caps": caps, "qty": qty, "weapons": weapons, "rivens": rivens}
        _write_json(DE_ITEMS_FILE, info)
        return info
    except Exception as e:  # noqa: BLE001 - without it: everything maxes at 30, every set takes one of each part
        logger.info("DE item info unavailable: %s", e)
    if saved.get("caps") is not None:
        return saved
    empty = {"ts": time.time() - max_age + 3600, "caps": {}, "qty": {}, "weapons": {}, "rivens": {}}     # try again in an hour, not every read
    _write_json(DE_ITEMS_FILE, empty)
    return empty


def mastery_xp(path, cap=30):
    """Affinity to max an item: frames, companions, archwings, necramechs 1000 x rank^2; weapons 500 x rank^2."""
    frame = any(s in path for s in ("/Powersuits/", "/SentinelPowersuits/", "/Kubrow", "/Pets/", "/Moa"))
    return (1000 if frame else 500) * cap * cap


def all_set_parts(catalogue):
    """{set slug: [part items]} for every set, prime or not: a part ('Aeolak Barrel Blueprint') goes to the set
    whose name it starts with - the longest, so 'Glaive Prime Blade' is Glaive Prime's, not Glaive's."""
    sets = sorted(((name_of(i)[:-len(" Set")] + " ", i["slug"]) for i in catalogue if _is_set(i, False)
                   and name_of(i).endswith(" Set")), key=lambda b: -len(b[0]))
    out = {slug: [] for _, slug in sets}
    for it in catalogue:
        tags = set(it.get("tags") or [])
        if _is_set(it, False) or tags & {"mod", "relic", "arcane_enhancement"} or not tags & {"component", "blueprint"}:
            continue
        nm = name_of(it)
        hit = next((slug for base, slug in sets if nm.startswith(base)), None)
        if hit:
            out[hit].append(it)
    return out


def _tab_of(item):
    tags = set(item.get("tags") or [])
    if "mod" in tags:
        return "Mods"
    if "arcane_enhancement" in tags:
        return "Arcanes"
    if _is_set(item, False):
        return "Sets"
    return "Misc"


def _equipped_mods(inv):
    """What sits in a build, on anything you have (exalted weapons are in a list of their own): the ids of mod copies, and
    the path of an unranked mod, which has no id."""
    return {u for gear in inv.values() if isinstance(gear, list) for g in gear if isinstance(g, dict)
            for cfg in g.get("Configs") or [] if isinstance(cfg, dict)
            for u in cfg.get("Upgrades") or [] if isinstance(u, str) and u}


def _fingerprint(u):
    """What the game keeps about one mod copy (rank, a riven's stats...) as a dict."""
    try:
        fp = json.loads(u.get("UpgradeFingerprint") or "{}")
    except (ValueError, TypeError):
        fp = {}
    return fp if isinstance(fp, dict) else {}


def _item_row(it):
    """An Inventory row for something you have none of."""
    tags = set(it.get("tags") or [])
    return {"slug": it["slug"], "name": name_of(it), "tab": _tab_of(it), "have": 0, "ranks": {}, "equipped": 0,
            "in_use": {}, "built": 0, "mastered": None, "prime": "prime" in tags, "vaulted": it.get("vaulted"),
            "ducats": it.get("ducats"), "max_rank": it.get("maxRank"), "item": it}


def _fill_set(r, parts, items, qty):
    """A set's row: its parts, how many it takes of each (qty from de_item_info) and how many you have."""
    need_of = qty.get(r["item"].get("gameRef"), {})
    r["parts"] = [{"slug": p["slug"], "name": name_of(p), "need": need_of.get(p.get("gameRef"), 1),
                   "have": (items.get(p["slug"]) or {}).get("have", 0)} for p in sorted(parts, key=name_of)]
    _count_set(r)


def _count_set(r):
    r["complete"] = min((p["have"] // p["need"] for p in r["parts"]), default=0)
    r["have"] = r["complete"] + r["built"]                         # sets you could trade or have built
    r["owned"] = bool(r["built"] or any(p["have"] for p in r["parts"]))


def inventory_items(inv, catalogue, info=None):
    """
    What you have that warframe.market trades, from a lastData.dat inventory:
    {slug: {"slug", "name", "tab" (ITEM_TABS), "have", "ranks" {rank: copies}, "equipped" (mod copies in a
    build), "in_use" ({rank: those copies}), "built", "mastered" (True / False / None), "prime", "vaulted", "ducats", "max_rank", "item"}}.
    Sets are added for every set you have a part of or have built, with "parts": [{"slug", "name", "need",
    "have"}] and "complete" (full sets your parts make). Relics are left out (they have their own list).
    """
    info = info or {"caps": {}, "qty": {}}
    by_ref = _with_sub_mods({i.get("gameRef"): i for i in catalogue if i.get("gameRef")})
    by_slug = {i["slug"]: i for i in catalogue}
    out = {}

    def row(it):
        if it["slug"] not in out:
            out[it["slug"]] = _item_row(it)
        return out[it["slug"]]

    equipped = _equipped_mods(inv)
    for u in inv.get("Upgrades") or []:                 # ranked mods / arcanes: one entry per copy
        it = by_ref.get(u.get("ItemType"))
        fp = _fingerprint(u)
        if not it or "relic" in (it.get("tags") or []) or fp.get("compat"):     # compat: a riven's weapon, so unveiled
            continue
        try:
            lvl = int(fp.get("lvl") or 0)
        except (ValueError, TypeError):
            lvl = 0
        r = row(it)
        r["have"] += 1
        r["ranks"][lvl] = r["ranks"].get(lvl, 0) + 1
        if (u.get("ItemId") or {}).get("$oid") in equipped:
            r["equipped"] += 1
            r["in_use"][lvl] = r["in_use"].get(lvl, 0) + 1
    for coll in ("RawUpgrades", "MiscItems", "Recipes", "FusionTreasures"):   # unranked stacks
        for m in inv.get(coll) or []:
            it = by_ref.get(m.get("ItemType")) or by_slug.get(VEILED_RIVENS.get(m.get("ItemType")))
            n = int(m.get("ItemCount") or 0)
            if not it or n <= 0 or "relic" in (it.get("tags") or []):
                continue
            r = row(it)
            r["have"] += n
            r["ranks"][0] = r["ranks"].get(0, 0) + n
            if coll == "RawUpgrades" and m["ItemType"] in equipped:     # one copy does for all your builds
                r["equipped"] += 1
                r["in_use"][0] = r["in_use"].get(0, 0) + 1
    xp = {x.get("ItemType"): x.get("XP") or 0 for x in inv.get("XPInfo") or []}
    for coll in BUILT:                                  # built gear: counts toward its set
        for g in inv.get(coll) or []:
            it = by_ref.get(g.get("ItemType")) if isinstance(g, dict) else None
            if it:
                row(it)["built"] += 1
    for slug, parts in all_set_parts(catalogue).items():
        st = by_slug[slug]
        r = out.get(slug)
        if r is None and not any((out.get(p["slug"]) or {}).get("have") for p in parts) and st.get("gameRef") not in xp:
            continue                                               # (levelled once: mastery)
        _fill_set(r or row(st), parts, out, info.get("qty") or {})
    for r in out.values():
        ref = r["item"].get("gameRef")
        if r["tab"] == "Sets" and ref in xp:
            r["mastered"] = xp[ref] >= mastery_xp(ref, (info.get("caps") or {}).get(ref, 30))
        elif r["tab"] == "Sets":
            r["mastered"] = False
    return out


def inv_vaulted(catalogue, relic_data):
    """{slug: True / False / RESURGENCE} for prime parts and sets, worked out from their relics the way Prime
    Parts does (warframe.market's own flag only when no relic is known)."""
    index = build_relic_index(relic_data, catalogue)
    out = {}
    for it in catalogue:
        if is_prime_part(it, False):
            out[it["slug"]] = part_vaulted(index.get(norm(name_of(it)), []), it)
    for slug, parts in set_parts(catalogue).items():
        known = [out.get(p["slug"]) for p in parts if out.get(p["slug"]) is not None]
        if known:
            out[slug] = False if False in known else (RESURGENCE if RESURGENCE in known else True)
    return out


def save_my_items(items, ts, rivens=()):
    keep = ("have", "ranks", "equipped", "in_use", "built", "mastered", "complete", "parts", "owned")
    _write_json(MY_ITEMS_FILE, {"ts": ts, "rivens": list(rivens),
                                "items": {slug: {k: r[k] for k in keep if k in r} for slug, r in items.items()}})


def load_my_items(catalogue):
    """The saved Inventory list joined back to the item list -> ({slug: row as inventory_items gives}, when). Trades
    since then are counted (add_trades_to_items)."""
    saved = _read_json(MY_ITEMS_FILE, {})
    by_slug = {i["slug"]: i for i in catalogue}
    out = {}
    for slug, r in (saved.get("items") or {}).items():
        it = by_slug.get(slug)
        if not it:
            continue
        row = _item_row(it)
        row.update(r)
        for key in ("ranks", "in_use"):
            row[key] = {int(k): n for k, n in (r.get(key) or {}).items()}         # JSON keys are strings
        out[slug] = row
    traded = traded_since(saved.get("ts"))
    if traded:
        add_trades_to_items(out, catalogue, traded)
    return out, saved.get("ts")


def item_price(entry, rank=None):
    """A saved Steady price: unranked, or the maxed one (rank='max'); None if not known."""
    if not entry:
        return None
    if rank == "max":
        return (entry.get("max") or {}).get("steady")
    return entry.get("steady")


def _sellable(copies, price, weekly):
    """Plat for `copies` at `price`, counting at most what sold in the last week (the rest won't move soon)."""
    if price is None:
        return None
    return round(min(copies, weekly or 0) * price, 1)


def item_values(r, cache, listed=()):
    """
    The numbers a row shows, from saved prices: R0 / max price, worth of your copies and of the spares (both
    count at most a week's sales: 300 Serrations at 2p aren't 600p), set vs parts, plat per ducat, listed.
    """
    e = cache.get(r["slug"]) or {}
    price, top = item_price(e), item_price(e, "max")
    week, top_week = e.get("n_steady"), (e.get("max") or {}).get("n_steady")
    if r["tab"] == "Sets":
        keep = 0 if r["built"] or r["mastered"] else 1
        spare = max(0, r.get("complete", 0) - keep)
        parts_total = missing = 0.0
        unknown = False
        for p in r.get("parts") or []:
            pp = item_price(cache.get(p["slug"]))
            if pp is None:
                unknown = True
                continue
            parts_total += pp * p["need"]
            missing += pp * max(0, p["need"] - p["have"])
        v = {"price": price, "max": None, "spare": spare, "worth": _sellable(r.get("complete", 0), price, week),
             "spare_worth": _sellable(spare, price, week),
             "parts_total": None if unknown else round(parts_total, 1),
             "missing": None if unknown or not r.get("parts") else round(missing, 1)}
        if price is not None and not unknown and parts_total and any(p["have"] for p in r["parts"]):
            v["sell_as"] = "set" if price >= parts_total else "parts"
    else:
        maxed = r.get("max_rank")
        n_top = sum(n for rk, n in r["ranks"].items() if maxed and rk >= maxed)
        n_low = r["have"] - n_top
        keep = max(1, r["equipped"]) if r["tab"] in ("Mods", "Arcanes") else 1
        spare = max(0, r["have"] - keep)
        keep_top = min(keep, n_top)                     # keep the maxed ones first
        spare_top, spare_low = n_top - keep_top, n_low - (keep - keep_top)
        if r["equipped"] and r["tab"] in ("Mods", "Arcanes"):       # keep the ones in your builds, whichever those are
            free = free_copies(r)
            spare, spare_top = sum(free.values()), sum(q for rk, q in free.items() if maxed and rk >= maxed)
            spare_low = spare - spare_top
        both = lambda a, b: None if a is None and b is None else round((a or 0) + (b or 0), 1)
        v = {"price": price, "max": top, "spare": spare, "spare_top": spare_top,
             "worth": both(_sellable(n_low, price, week), _sellable(n_top, top, top_week) if n_top else None),
             "spare_worth": both(_sellable(max(0, spare_low), price, week),
                                 _sellable(spare_top, top, top_week) if spare_top else None)}
    v["ppd"] = round(price / r["ducats"], 2) if price and r.get("ducats") else None
    v["listed"] = r["slug"] in set(listed)
    v["sold"] = week
    v["variants"] = e.get("variants")
    v["best"] = max((x for x in (price, v.get("max")) if x is not None), default=None)
    return v


def _needs_split(item):
    return bool(item.get("maxRank") or item.get("subtypes") or item.get("maxAmberStars"))


def items_to_price(rows, cache, catalogue, now=None):
    """Catalogue items among `rows` (and their set parts) whose saved price is missing or a day old - or, for
    something with ranks / sizes / stars, saved before those were priced apart."""
    now = now or time.time()
    by_slug = {i["slug"]: i for i in catalogue}
    out, seen = [], set()
    for r in rows:
        for slug in [r["slug"]] + [p["slug"] for p in r.get("parts") or []]:
            it, e = by_slug.get(slug), cache.get(slug)
            if not it or slug in seen:
                continue
            if not e or entry_ts(e, "steady") is None or not steady_fresh(e, now) or (_needs_split(it) and not e.get("split")):
                seen.add(slug)
                out.append(it)
    return out


def split_by_worth(items, cache, minimum, now=None):
    """What items_to_price gave, in two: (worth `minimum` or more, or without a usable price yet; the rest), and how
    many seconds old the oldest price of the rest is."""
    now = now or time.time()
    first, rest, oldest = [], [], 0
    for it in items:
        e = cache.get(it["slug"])
        ts = entry_ts(e, "steady")
        if ts is None or (_needs_split(it) and not e.get("split")) or \
                max(item_price(e) or 0, item_price(e, "max") or 0) >= minimum:
            first.append(it)
        else:
            rest.append(it)
            oldest = max(oldest, now - ts)
    return first, rest, oldest


def rank_text(ranks, max_rank=None):
    """{0: 2, 10: 1} -> '2× R0, 1× R10' ('R10' alone for one maxed copy); '' for things without ranks."""
    if not max_rank:
        return ""
    return ", ".join(f"{n}× R{rk}" if n > 1 else f"R{rk}" for rk, n in sorted(ranks.items()))


def wts_line(r, v):
    """'[Primed Continuity] r10 46p' / '[Ash Prime] 85p' / '[Ayatan Anasa Sculpture]' - for WTS messages:
    the spare copies' rank and price."""
    link = chat_link(r["item"], "Prime sets" if r["tab"] == "Sets" else "")
    maxed = bool(v.get("spare_top")) and v.get("max") is not None              # a maxed copy you don't use
    price = v["max"] if maxed else v.get("price")
    return link + (f" r{r['max_rank']}" if maxed else "") + (f" {int(round(price))}p" if price else "")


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
                    "type": info.get("type") or "", "mr": it.get("mastery_level")})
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
                           "Settings (it's your warframe.market name, e.g. as in your profile link)")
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
        raise RuntimeError(f"Couldn't find '{text}' on warframe.market - in Settings, paste your warframe.market "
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
            link = game_link(name) + (f" r{rank}" if rank else "")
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
    """'[Volt Prime] 75p' (a set), '[Galvanized Hell] r10 65p'."""
    name, end, rest = row["link"].partition("]")
    return name + end + rest.lower() + (f" {row['price']}p" if with_price and row.get("price") else "")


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


# ---------- your unveiled rivens (from lastData.dat) ----------
# The file has each riven's weapon, rank, rerolls and stats. A stat is a tag and a roll from 0 to 2^30 - 1; the
# number the game shows is its base x 90 (at R8) x the weapon's disposition x a factor for how many stats
# there are x 0.9 to 1.1 for the roll. Checked against 100 listings each of 74 weapons on warframe.market
# (2026-12-22). Bases come from DE's export when it's there, since DE changes them (slash was 0.0133). Names go by the highest rolls first, which is how warframe.market has them.

_RIVEN_MODS = "/Lotus/Upgrades/Mods/Randomized/"
VEILED_RIVENS = {f"{_RIVEN_MODS}Raw{k}RandomMod": f"{t}_riven_mod_veiled" for k, t in (
    ("Rifle", "rifle"), ("Shotgun", "shotgun"), ("Pistol", "pistol"), ("Melee", "melee"), ("Archgun", "archgun"),
    ("ModularPistol", "kitgun"), ("ModularMelee", "zaw"))}
_UNVEILED_TYPES = {f"{_RIVEN_MODS}{k}RandomModRare": t for k, t in (
    ("LotusRifle", "Rifle"), ("LotusShotgun", "Shotgun"), ("LotusPistol", "Pistol"), ("PlayerMeleeWeapon", "Melee"),
    ("LotusArchgun", "Archgun"), ("LotusModularPistol", "Kitgun"), ("LotusModularMelee", "Zaw"))}
RIVEN_MAX_RANK = 8
_RIVEN_ROLL = 0x3FFFFFFF
_RIVEN_FACTOR = {(2, 0): (0.99, 0), (2, 1): (1.2375, -0.495), (3, 0): (0.75, 0), (3, 1): (0.9375, -0.75)}
# how far a roll is from the middle, in % of the stat (-10 to +10): F to S in even steps, as riven graders do it
_RIVEN_GRADES = ((9.5, "S"), (7.5, "A+"), (5.5, "A"), (3.5, "A-"), (1.5, "B+"), (-1.5, "B"), (-3.5, "B-"), (-5.5, "C+"),
                 (-7.5, "C"), (-9.5, "C-"))
# weapons a riven can be for that DE's export leaves out
_RIVEN_WEAPONS = {"/Lotus/Weapons/Tenno/Bayonet/TnBayonetMeleeWeapon": ("Vinquibus (Melee)", 1.2)}
_POLARITY = {"AP_ATTACK": "Madurai", "AP_DEFENSE": "Vazarin", "AP_TACTIC": "Naramon"}
# tag: (name at the front, name at the end, stat, base). base: one number, or per riven type (Kitgun counts as
# Pistol, Zaw as Melee). '%' in front of a stat: percent; 'x': a damage multiplier; else a plain number.
_RIVEN_STATS = {
    "WeaponDamageAmountMod": ("visi", "ata", "% Damage", {"Rifle": 0.018333, "Shotgun": 0.0183, "Pistol": 0.0244, "Archgun": 0.0111}),
    "WeaponMeleeDamageMod": ("visi", "ata", "% Damage", 0.0183),
    "WeaponFireIterationsMod": ("sati", "can", "% Multishot", {"Rifle": 0.01, "Shotgun": 0.0133, "Pistol": 0.0133, "Archgun": 0.0067}),
    "WeaponCritChanceMod": ("crita", "cron", "% Crit Chance", {"Rifle": 0.016666, "Shotgun": 0.01, "Pistol": 0.016666, "Melee": 0.02, "Archgun": 0.0111}),
    "WeaponCritDamageMod": ("acri", "tis", "% Crit Damage", {"Rifle": 0.013333, "Shotgun": 0.01, "Pistol": 0.01, "Melee": 0.01, "Archgun": 0.0089}),
    "WeaponStunChanceMod": ("hexa", "dex", "% Status Chance", {"Rifle": 0.01, "Shotgun": 0.01, "Pistol": 0.01, "Melee": 0.01, "Archgun": 0.0067}),
    "WeaponProcTimeMod": ("deci", "des", "% Status Duration", 0.01111),
    "WeaponStatusDamage": ("plaga", "mna", "% Status Damage", 0.01),
    "WeaponFireRateMod": ("croni", "dra", "% Fire Rate", {"Rifle": 0.00667, "Shotgun": 0.01, "Pistol": 0.0083, "Melee": 0.0061, "Archgun": 0.00667}),
    "WeaponReloadSpeedMod": ("feva", "tak", "% Reload Speed", {"Rifle": 0.005555, "Shotgun": 0.005555, "Pistol": 0.005555, "Archgun": 0.0111}),
    "WeaponClipMaxMod": ("arma", "tin", "% Magazine", {"Rifle": 0.005555, "Shotgun": 0.005555, "Pistol": 0.005555, "Archgun": 0.0067}),
    "WeaponAmmoMaxMod": ("ampi", "bin", "% Ammo Max", {"Rifle": 0.00555, "Shotgun": 0.01, "Pistol": 0.01, "Archgun": 0.0111}),
    "WeaponProjectileSpeedMod": ("conci", "nak", "% Projectile Speed", 0.01),
    "WeaponPunctureDepthMod": ("lexi", "nok", " Punch Through", 0.03),
    "WeaponRecoilReductionMod": ("zeti", "mag", "% Recoil", -0.01),
    "WeaponZoomFovMod": ("hera", "lis", "% Zoom", {"Rifle": 0.006666, "Shotgun": 0.004666, "Pistol": 0.0089, "Archgun": 0.006666}),
    "WeaponWeakpointDamage": ("eni", "vo", "% Weak Point Damage", 0.025),
    "WeaponWeakpointCriticalChance": ("exiti", "eus", "% Weak Point Crit Chance", 0.0275),
    "WeaponAmmoEfficiency": ("parci", "pia", "% Ammo Efficiency", 0.005),
    "WeaponMagazineReloadHolstered": ("parci", "pia", "% Holstered Reload/s", 0.01),
    "WeaponImpactDamageMod": ("magna", "ton", "% Impact", 0.02),
    "WeaponArmorPiercingDamageMod": ("insi", "cak", "% Puncture", 0.02),
    "WeaponSlashDamageMod": ("sci", "sus", "% Slash", 0.02),
    **{f"Weapon{tag}DamageMod": (pre, suf, f"% {stat}", {"Rifle": 0.01, "Shotgun": 0.01, "Pistol": 0.01, "Melee": 0.01, "Archgun": arch})
       for tag, pre, suf, stat, arch in (
           ("Fire", "igni", "pha", "Heat", 0.0133), ("Freeze", "geli", "do", "Cold", 0.0133),
           ("Electricity", "vexi", "tio", "Electricity", 0.0133), ("Toxin", "toxi", "tox", "Toxin", 0.0133),
           ("Gas", "cali", "fel", "Gas", 0.01), ("Corrosive", "cori", "or", "Corrosive", 0.01),
           ("Viral", "cari", "sco", "Viral", 0.01), ("Radiation", "radi", "lo", "Radiation", 0.01),
           ("Blast", "fraga", "tus", "Blast", 0.01), ("Magnetic", "magni", "bra", "Magnetic", 0.01))},
    **{f"Weapon{melee}FactionDamage{who}": (pre, suf, f"x {who}", 0.005)
       for melee in ("", "Melee") for who, pre, suf in (
           ("Corpus", "manti", "tron"), ("Grineer", "argi", "con"), ("Infested", "pura", "ada"),
           ("Orokin", "effi", "tas"), ("Techrot", "muti", "gia"), ("Scaldra", "exsi", "llo"))},
    "WeaponMeleeRangeIncMod": ("locti", "tor", " Range", 0.02158),
    "ComboDurationMod": ("tempi", "nem", "s Combo Duration", 0.09),
    "SlideAttackCritChanceMod": ("pleci", "nent", "% Slide Crit Chance", 0.013334),
    "WeaponMeleeFinisherDamageMod": ("exi", "cta", "% Finisher Damage", 0.0133),
    "WeaponMeleeComboEfficiencyMod": ("forti", "us", "% Heavy Attack Efficiency", 0.00816),
    "WeaponMeleeComboInitialBonusMod": ("para", "um", " Initial Combo", 0.27224),
    "WeaponMeleeComboPointsOnHitMod": ("", "", "% Chance to Gain Combo", 0.01165),
    "WeaponMeleeComboBonusOnHitMod": ("laci", "nus", "% Extra Combo Chance", 0.00653),
    "WeaponMeleeHeavyAttackDamageMod": ("laci", "nus", "% Heavy Attack Damage", 0.0133),
    "WeaponMeleeHeavyAttackChargeMod": ("laci", "nus", "% Heavy Wind Up Speed", 0.0133),
    "WeaponMeleeParryAngleMod": ("laci", "nus", " Parry Angle", 0.009),
    "WeaponMeleeSlamDamageMod": ("laci", "nus", "% Slam Damage", 0.0133),
}


def _riven_suffix(buffs):
    """The stat part of a riven's name: 'crita-acrican' (3 positives) / 'satitis' (2), highest roll first."""
    parts = [_RIVEN_STATS[b["Tag"]][:2] for b in sorted(buffs, key=lambda b: -b["Value"]) if b.get("Tag") in _RIVEN_STATS]
    if len(parts) != len(buffs) or not 2 <= len(parts) <= 3:
        return ""
    if len(parts) == 2:
        return parts[0][0] + parts[1][1]
    return f"{parts[0][0]}-{parts[1][0]}{parts[2][1]}"


def riven_grade(roll, negative=False):
    """'S' for the best a stat can roll, 'F' for the worst. A negative is better the smaller it is."""
    off = 20 * (roll or 0) / _RIVEN_ROLL - 10
    off = -off if negative else off
    return next((g for least, g in _RIVEN_GRADES if off >= least), "F")


def _riven_stat(stat, factor, kind, disposition, bases=None):
    """{"stat": 'Crit Chance', "text": '+151.2% Crit Chance', "grade": 'A-'} at max rank ('x1.42 Grineer' for a faction) - the text
    is just the name if the disposition isn't known."""
    known, grade = _RIVEN_STATS.get(stat.get("Tag")), riven_grade(stat.get("Value"), factor < 0)
    if not known:                                         # a stat newer than this list
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", re.sub(r"^Weapon|Mod$", "", stat.get("Tag") or "?"))
        return {"stat": name, "text": name, "grade": grade}
    label, base = known[2:]
    base = base if not isinstance(base, dict) else base.get({"Kitgun": "Pistol", "Zaw": "Melee"}.get(kind, kind))
    if base and (bases or {}).get(stat["Tag"]):
        base = math.copysign(bases[stat["Tag"]], base)
    unit, _, name = label.partition(" ")
    if name == "Fire Rate" and kind in ("Melee", "Zaw"):
        name = "Attack Speed"
    if not disposition or base is None:
        return {"stat": name, "text": name, "grade": grade}
    roll = 0.9 + 0.2 * (stat.get("Value") or 0) / _RIVEN_ROLL
    x = base * 10 * (RIVEN_MAX_RANK + 1) * disposition * factor * roll
    number = f"x{1 + x:.2f}" if unit == "x" else f"{x * 100 if unit == '%' else x:+.1f}{unit}"
    return {"stat": name, "text": f"{number} {name}", "grade": grade}


def _riven_weapon(path, weapons):
    """(name, disposition or None) of the weapon a riven is for. Some paths are a shared base (Hek: QuadShotgunBase)."""
    hit = weapons.get(path) or _RIVEN_WEAPONS.get(path) or weapons.get(re.sub(r"Base$", "", path))
    return hit or (re.sub(r"(?<=[a-z])(?=[A-Z])", " ", path.rsplit("/", 1)[-1]), None)


def inventory_rivens(inv, info=None):
    """
    Your unveiled rivens from a lastData.dat inventory: [{"id", "weapon", "name" ('Sobek Crita-acrican'), "link",
    "path" (the weapon's), "type", "rank", "rolls", "mr", "polarity", "equipped" (in a build), "pos" / "neg" (its
    stats at R8, as _riven_stat gives them)}].
    """
    weapons, equipped, out = (info or {}).get("weapons") or {}, _equipped_mods(inv), []
    for u in inv.get("Upgrades") or []:
        kind, fp = _UNVEILED_TYPES.get(u.get("ItemType")), _fingerprint(u)
        if not kind or not fp.get("compat"):
            continue
        bases = ((info or {}).get("rivens") or {}).get(kind)
        weapon, disposition = _riven_weapon(fp["compat"], weapons)
        buffs, curses = fp.get("buffs") or [], fp.get("curses") or []
        good, bad = _RIVEN_FACTOR.get((len(buffs), len(curses)), (0, 0))
        disposition = disposition if good else None       # (a mix the game doesn't make: no numbers)
        name = riven_name(weapon, _riven_suffix(buffs))
        oid = (u.get("ItemId") or {}).get("$oid")
        out.append({"id": oid, "weapon": weapon, "path": fp["compat"], "name": name, "link": f"[{name}]", "type": kind,
                    "rank": fp.get("lvl") or 0, "rolls": fp.get("rerolls") or 0, "mr": fp.get("lvlReq"),
                    "polarity": _POLARITY.get(fp.get("pol"), ""), "equipped": oid in equipped,
                    "pos": [_riven_stat(b, good, kind, disposition, bases) for b in buffs],
                    "neg": [_riven_stat(c, bad or -1, kind, disposition, bases) for c in curses]})
    return out


def rivens_you_have():
    """Your unveiled rivens with what you list them at ("price", None if you don't) and the weapon's trash price
    ("low", from fetch_riven_lows), dearest first. Without AlecaFrame's file only the ones you list are known:
    rows as parse_rivens gives them."""
    listed, lows = load_my_rivens().get("rivens") or [], load_riven_lows()
    saved = _read_json(MY_ITEMS_FILE, {})
    mine = [dict(r, price=None, low=lows.get(r["weapon"])) for r in saved.get("rivens") or []]
    if not mine:
        return listed
    mine = _without_sold(mine, traded_since(saved.get("ts")))
    by_name = {}
    for r in mine:
        by_name.setdefault(r["name"].lower(), []).append(r)
    for x in listed:                                      # two of the same name: the mastery needed tells them apart
        same = [r for r in by_name.get(x["name"].lower(), []) if not r.get("listed")]
        if same:
            r = next((r for r in same if x.get("mr") is not None and r["mr"] == x["mr"]), same[0])
            r["listed"], r["price"] = True, x["price"]
    return sort_rivens(mine)


def riven_weapons():
    """Every weapon's name, from the game's own item list (saved by the riven page's sync; none before that)."""
    return sorted({w[0] for w in (_read_json(DE_ITEMS_FILE, {}).get("weapons") or {}).values() if w and w[0]})


def riven_stats(stats):
    """'+98.1% Crit Chance (A), +128.2% Multishot (C-)'"""
    return ", ".join(f"{x['text']} ({x['grade']})" for x in stats)


def riven_shape(r):
    """'3p1n': three positives, one negative. '2p': two and no negative."""
    return f"{len(r['pos'])}p" + (f"{len(r['neg'])}n" if r["neg"] else "")


RIVEN_SHAPES = ["2p", "2p1n", "3p", "3p1n"]


# A weapon's trash price: the least anyone asks for a riven of it on warframe.market, whatever the stats.
# RIVEN_URL has every weapon's in one small file (PC), made once a day by a job on GitHub (tools/riven_prices.py) from the
# listings LLukas22/wf-riven-data collects. Only what isn't in it, or everything without it, is looked up one by one.
# Checked 2026-12-23: 8 in 10 within 5p or 20% of a lookup then. A price is that close to its own 6 hours later 3 in 4 times.

RIVEN_URL = f"https://github.com/{GITHUB_REPO}/releases/download/prices/riven-prices.json"
RIVEN_DAY_FILE = os.path.join(HERE, "reliquary_riven_daily.json")      # the last one downloaded
RIVEN_LATE = 7                                 # days old it may be (10 days old: still 7 in 10 that close) before one by one
_riven_day_failed = {"ts": 0.0}
RIVEN_LOWS_FILE = os.path.join(HERE, "reliquary_riven_prices.json")
RIVEN_LOWS_AGE = 12 * 3600
RIVEN_LOWS_DELAY = 6.0   # warframe.market's terms: 10 searches a minute for contracts (its rivens), not 3 a second
_riven_asked = {"ts": None}   # when the last search went out (time.monotonic), also in an earlier check


def load_riven_lows():
    """{weapon: {"low": plat or None, "offline": True if nobody selling at it is on, "ts", "day" if it's from the daily
    file}}, as last checked."""
    return _read_json(RIVEN_LOWS_FILE, {}).get("weapons") or {}


def riven_day_check(data):
    """(day since 1970, {slug: (low, the next seller's low, only offline sellers?)}) of a riven-prices.json. Raises ValueError."""
    if not isinstance(data, dict) or data.get("format") != 1 or not isinstance(data.get("weapons"), dict):
        raise ValueError("riven prices: not a file this version knows")
    plat = lambda v: v is None or type(v) is int and v > 0
    out = {}
    for slug, row in data["weapons"].items():
        if not isinstance(row, list) or len(row) not in (2, 3) or not plat(row[0]) or not plat(row[1]):
            raise ValueError("riven prices: an odd row")
        out[slug] = (row[0], row[1], bool(row[2:] and row[2]))
    import datetime as dt
    try:
        return dt.date.fromisoformat(data.get("day")).toordinal() - dt.date(1970, 1, 1).toordinal(), out
    except TypeError as e:
        raise ValueError("riven prices: no day") from e


def riven_day(platform, now=None):
    """The daily riven file, as riven_day_check gives it: downloaded when there can be a newer one (tried again after
    DAILY_RETRY). (None, {}) without one, or when it's over RIVEN_LATE days old."""
    if platform != "pc":                                             # (only PC's listings are in it)
        return None, {}
    now = now or time.time()
    last = int(now // DAY) - 1
    try:
        day, weapons = riven_day_check(_read_json(RIVEN_DAY_FILE, None))
    except ValueError:
        day, weapons = None, {}
    if RIVEN_URL and (day is None or day < last) and now - _riven_day_failed["ts"] >= DAILY_RETRY:
        try:
            data = json.loads(http_bytes(RIVEN_URL))
            got = riven_day_check(data)
            if day is None or got[0] > day:
                day, weapons = got
                _write_json(RIVEN_DAY_FILE, data)
        except (OSError, ValueError, http.client.HTTPException) as e:
            logger.warning("riven prices from GitHub: %s", e)
        if day is None or day < last:
            _riven_day_failed["ts"] = now
    return (day, weapons) if day is not None and day >= last - RIVEN_LATE else (None, {})


def riven_real(prices):
    """Prices, one per seller, cheapest first, without the ones that aren't meant: 1p with "PMO" (send me an offer) on a Torid that
    everyone else has at 300. That's under 5p where the next two sellers want 25p or more. (5p for one at 40 can be real.)"""
    meant = [p for p in prices if p >= 5]
    return meant if len(meant) > 1 and meant[0] >= 25 else prices


# ---------- the files tools/riven_prices.py and tools/riven_sales.py make (the app doesn't use them yet)

RIVEN_ASKS = 3                                 # how many of the cheapest make it (the job has to make the old days again)
# a stat of a riven: warframe.market's name for it (its /v2/riven/attributes, 2026-12-23)
_WFM_STATS = {
    "Damage": "base_damage_/_melee_damage", "Multishot": "multishot", "Crit Chance": "critical_chance", "Crit Damage": "critical_damage",
    "Status Chance": "status_chance", "Status Duration": "status_duration", "Status Damage": "status_damage",
    "Fire Rate": "fire_rate_/_attack_speed", "Attack Speed": "fire_rate_/_attack_speed", "Reload Speed": "reload_speed",
    "Magazine": "magazine_capacity", "Ammo Max": "ammo_maximum", "Projectile Speed": "projectile_speed", "Punch Through": "punch_through",
    "Recoil": "recoil", "Zoom": "zoom", "Weak Point Damage": "weak_point_damage", "Weak Point Crit Chance": "weak_point_critical_chance",
    "Ammo Efficiency": "ammo_efficiency", "Holstered Reload/s": "magazine_reloaded_s_when_holstered", "Impact": "impact_damage",
    "Puncture": "puncture_damage", "Slash": "slash_damage", "Heat": "heat_damage", "Cold": "cold_damage", "Electricity": "electric_damage",
    "Toxin": "toxin_damage", "Gas": "gas", "Corrosive": "corrosive", "Viral": "viral", "Radiation": "radiation", "Blast": "blast",
    "Magnetic": "magnetic", "Corpus": "damage_vs_corpus", "Grineer": "damage_vs_grineer", "Infested": "damage_vs_infested",
    "Orokin": "damage_to_orokin", "Techrot": "damage_to_techrot", "Scaldra": "damage_to_scaldra", "Range": "range",
    "Combo Duration": "combo_duration", "Slide Crit Chance": "critical_chance_on_slide_attack", "Finisher Damage": "finisher_damage",
    "Heavy Attack Efficiency": "channeling_efficiency", "Initial Combo": "channeling_damage",
    "Chance to Gain Combo": "chance_to_gain_combo_count", "Extra Combo Chance": "chance_to_gain_extra_combo_count",
    "Heavy Attack Damage": "melee_damage_on_heavy_attack", "Heavy Wind Up Speed": "heavy_attack_wind_up_speed", "Parry Angle": "parry_angle",
    "Slam Damage": "slam_attack_damage"}


def riven_trash(asks):
    """The trash price from what unrolled rivens of a weapon are offered at (one per seller, cheapest first): the middle one of
    the first RIVEN_ASKS. None without any."""
    asks = asks[:RIVEN_ASKS]
    return asks[(len(asks) - 1) // 2] if asks else None


def riven_file_check(raw):
    """(day since 1970, {slug: {"asks", "offline", "trash": [(day, plat)], "sold": [(day, plat)]}}) of a riven-history.json.gz.
    asks: the cheapest unrolled ones that day, one more than the trash price needs, as one may be yours. Raises ValueError."""
    try:
        data = json.loads(gzip.decompress(raw))
    except (OSError, EOFError, zlib.error) as e:
        raise ValueError(f"riven prices: {e}") from e
    if not isinstance(data, dict) or data.get("format") != 2 or not isinstance(data.get("weapons"), dict):
        raise ValueError("riven prices: not a file this version knows")
    plat = lambda v: type(v) is int and v > 0
    days, weeks, day = data.get("days"), data.get("weeks"), data.get("day")
    if not all(isinstance(x, list) and all(map(plat, x)) for x in (days, weeks)) or not plat(day):
        raise ValueError("riven prices: no days")
    out = {}
    for slug, row in data["weapons"].items():
        row = row if isinstance(row, dict) else {}
        asks, trash, sold = (row.get(k) for k in ("asks", "trash", "sold"))
        if not all(isinstance(x, list) for x in (asks, trash, sold)) or not all(map(plat, asks)) or \
                len(trash) != len(days) or len(sold) != len(weeks) or not all(v is None or plat(v) for v in trash + sold):
            raise ValueError("riven prices: an odd row")
        out[slug] = {"asks": asks, "offline": bool(row.get("offline")),
                     "trash": [x for x in zip(days, trash) if x[1]], "sold": [x for x in zip(weeks, sold) if x[1]]}
    return day, out


def riven_sales_check(raw):
    """(day since 1970, {slug: [(day it was gone, plat asked, rerolls, positives, negatives)], newest first}) of a
    riven-sales.json.gz. Raises ValueError."""
    try:
        data = json.loads(gzip.decompress(raw))
    except (OSError, EOFError, zlib.error) as e:
        raise ValueError(f"riven sales: {e}") from e
    if not isinstance(data, dict) or data.get("format") != 2 or not isinstance(data.get("weapons"), dict) or \
            type(data.get("day")) is not int or data["day"] < 1 or not isinstance(data.get("stats"), list) or \
            not all(isinstance(s, str) for s in data["stats"]):
        raise ValueError("riven sales: not a file this version knows")
    names, out = data["stats"], {}
    stats = lambda x: isinstance(x, list) and all(type(n) is int and 0 <= n < len(names) for n in x)
    for slug, rows in data["weapons"].items():
        if not isinstance(rows, list) or not all(
                isinstance(r, list) and len(r) == 5 and all(type(v) is int for v in r[:3]) and r[0] > 0 and r[1] > 0 and
                r[2] >= 0 and stats(r[3]) and stats(r[4]) for r in rows):
            raise ValueError("riven sales: an odd row")
        out[slug] = [(*r[:3], tuple(names[n] for n in r[3]), tuple(names[n] for n in r[4])) for r in rows]
    return data["day"], out


def riven_low(reply, me=""):
    """(lowest buyout of anyone but `me`, only offline sellers?) in a riven auction search. Someone online counts first: an old
    listing of a player who's gone isn't a price you can get. Without prices that aren't meant (riven_real).
    (None, False) if nobody sells one."""
    on, off = {}, {}
    for a in ((reply or {}).get("payload") or {}).get("auctions") or []:
        price = a.get("buyout_price")
        owner = a.get("owner") or {}
        if price and not a.get("closed") and a.get("visible", True) and \
                (owner.get("ingame_name") or "").lower() != (me.strip().lower() or None):
            side, who = off if owner.get("status") in (None, "offline") else on, owner.get("ingame_name")
            side[who] = min(price, side.get(who, price))
    return (riven_real(sorted((on or off).values()))[0], not on) if on or off else (None, False)


def fetch_riven_lows(rivens, platform, me="", progress=None, stop=None, now=None, status=None, ask=None, live=False,
                     look=True):
    """The trash price of every weapon in `rivens`: from the daily file, and what's not in it looked up on warframe.market
    (one request each). Lookups under RIVEN_LOWS_AGE old are kept if they're newer than the file and you asked for them.
    live: you ask for these, look them all up now. look=False: only the file. me: your warframe.market name, so your own listings don't count. When warframe.market says to slow down it
    waits as long as asked (status(text) says so), twice at most, then carries on where it was.
    ask(count): as in scan.
    Keeps what it has, returns how many got a price now. Raises Stopped / RuntimeError."""
    now = now or time.time()
    saved = _read_json(RIVEN_LOWS_FILE, {})
    lows = dict(saved.get("weapons") or {}) if saved.get("platform") == platform else {}
    age = lambda weapon: (lows.get(weapon) or {}).get("ts", 0)
    old = lambda weapon: live or now - age(weapon) > RIVEN_LOWS_AGE
    rivens = sorted(rivens, key=lambda r: age(r["weapon"]))                    # oldest first: Stop and later carry on
    day, daily = (None, {}) if live else riven_day(platform, now)
    # (the file goes before what one look found, unless you asked for that after the file's day was over)
    yours = lambda weapon: (lows.get(weapon) or {}).get("asked") and age(weapon) >= (day + 1) * DAY
    todo = {r["weapon"]: r.get("path") for r in rivens if (old(r["weapon"]) if day is None else
            (old(r["weapon"]) or not yours(r["weapon"])) and (lows.get(r["weapon"]) or {}).get("day") != day)}
    if not todo or not look and day is None:
        return 0
    market = (get("/riven/weapons", platform) or {}).get("data") or []
    by_ref = {w.get("gameRef"): w["slug"] for w in market if w.get("slug")}
    by_name = {name_of(w).lower(): w["slug"] for w in market if w.get("slug")}
    slug_of = lambda weapon, path=None: path and by_ref.get(path) or by_name.get(weapon.lower()) or \
        re.sub(r"[^a-z0-9]+", "_", weapon.lower()).strip("_")
    filed = 0
    if daily:
        listed = load_my_rivens().get("rivens") or [] if me.strip() else []
        own = {(slug_of(r["weapon"]), r["price"]) for r in listed if r.get("weapon")}
        for weapon, path in list(todo.items()):
            slug = slug_of(weapon, path)
            if slug not in daily:
                if not old(weapon):
                    del todo[weapon]
            else:
                low, following, offline = daily[slug]
                lows[weapon] = {"low": following if (slug, low) in own else low, "offline": offline,      # not your own
                                "ts": (day + 1) * DAY, "day": day}
                del todo[weapon]
                filed += 1
        _write_json(RIVEN_LOWS_FILE, {"platform": platform, "weapons": lows})
        logger.info("riven prices: %d weapons from the file of %s, %d to look up", filed, _day_name(day), len(todo))
    if not look:
        return filed
    if ask and todo:
        ask(len(todo))
    done = waits = 0
    short = lambda why: RuntimeError(f"{why}. {done} of {len(todo)} weapons are done and saved - press Check prices "
                                     "again in a few minutes for the rest")

    def pause(seconds):
        nonlocal waits
        waits += 1
        if waits > 2:
            raise short("warframe.market is limiting us")
        if status:
            status(f"warframe.market asked for a break: carrying on in {seconds:.0f} s ({done} of {len(todo)} weapons done)")
        rest(time.monotonic() + seconds)

    def rest(until):
        while time.monotonic() < until:
            if stop is not None and stop.is_set():
                raise Stopped()
            time.sleep(min(0.5, max(0, until - time.monotonic())))
    save = lambda: _write_json(RIVEN_LOWS_FILE, {"platform": platform, "weapons": lows})
    try:
        for weapon, path in todo.items():
            if stop is not None and stop.is_set():
                raise Stopped()
            slug = slug_of(weapon, path)
            if _riven_asked["ts"] is not None:
                rest(_riven_asked["ts"] + RIVEN_LOWS_DELAY)
            _riven_asked["ts"] = time.monotonic()
            reply = get_v1(f"/auctions/search?type=riven&sort_by=price_asc&weapon_url_name={urllib.parse.quote(slug)}", platform,
                           on_limit=pause)
            if reply is None:
                raise short("warframe.market didn't answer")
            low, offline = riven_low(reply, me)
            lows[weapon] = {"low": low, "offline": offline, "ts": now, **({"asked": True} if live else {})}
            done += 1
            if progress:
                progress(done, len(todo))
            if done % 10 == 0:
                save()                                       # it takes minutes: closing the app loses little
    finally:
        save()
    return filed + done


def riven_market_url(weapon):
    """warframe.market's rivens for a weapon, cheapest first."""
    slug = re.sub(r"[^a-z0-9]+", "_", weapon.lower().replace("&", "and")).strip("_")
    return f"https://warframe.market/auctions/search?type=riven&weapon_url_name={slug}&sort_by=price_asc"


def riven_text(r):
    """'Crita-acrican 1000p: +98.1% Crit Chance, ..., -40.2% Zoom' - one riven of a weapon already named."""
    name = r["name"][len(r["weapon"]):].strip() if r["name"].startswith(r["weapon"]) else r["name"]
    stats = riven_stats((r.get("pos") or []) + (r.get("neg") or []))
    return (name + (f" {r['price']}p" if r.get("price") else "") + (" (in use)" if r.get("equipped") else "")
            + (f": {stats}" if stats else ""))


# ---------- a picture of rivens, for selling them ----------
# riven_picture works out where everything goes and Windows draws it (PowerShell with System.Drawing, like the
# screen reader), so it's the same picture for any window size or theme.

RIVEN_PICTURE_MAX = 30
_GRADE_COLORS = {"S": "#2dd4bf", "A": "#4ade80", "B": "#facc15", "C": "#fb923c", "F": "#f87171"}
_PIC = {"back": "#12151c", "card": "#1e232e", "line": "#39414f", "text": "#f5f7fa", "dim": "#a9b3c2",
        "price": "#ffd75e", "bad": "#ff9d9d", "on_grade": "#10131a"}
_PIC_CARD, _PIC_GAP, _PIC_EDGE, _PIC_ROW = 400, 16, 24, 34


def riven_picture(rivens, title="", prices=True):
    """
    The drawing: one instruction per line, tab separated. 'size W H colour', 'box X Y W H corner colour',
    'text X Y W H size style colour words' (style: l / r / c for the side, b for bold; text shrinks to fit W).
    One card per riven, up to 3 across: weapon, price, each stat behind its grade, the negative under a line.
    """
    clean = lambda s: re.sub(r"\s+", " ", str(s)).strip()
    across = max(1, min(3, len(rivens)))
    out, width = [], 2 * _PIC_EDGE + across * _PIC_CARD + (across - 1) * _PIC_GAP
    box = lambda x, y, w, h, corner, color: out.append(f"box\t{x}\t{y}\t{w}\t{h}\t{corner}\t{color}")
    text = lambda x, y, w, h, size, style, color, s: out.append(
        f"text\t{x}\t{y}\t{w}\t{h}\t{size}\t{style}\t{color}\t{clean(s)}") if clean(s) else None
    y = _PIC_EDGE
    if clean(title):
        text(_PIC_EDGE, y, width - 2 * _PIC_EDGE, 34, 24, "lb", _PIC["text"], title)
        y += 34 + _PIC_GAP
    for i in range(0, len(rivens), across):
        row = rivens[i:i + across]
        height = max(118 + _PIC_ROW * (len(r["pos"]) + len(r["neg"])) + (9 if r["neg"] else 0) for r in row)
        for n, r in enumerate(row):
            x, top = _PIC_EDGE + n * (_PIC_CARD + _PIC_GAP), y
            left, inner = x + 18, _PIC_CARD - 36
            box(x, top, _PIC_CARD, height, 12, _PIC["card"])
            price = f"{r['price']}p" if prices and r.get("price") else ""
            text(left, top + 12, inner - (110 if price else 0), 32, 23, "lb", _PIC["text"], r["weapon"])
            text(left + inner - 105, top + 12, 105, 32, 23, "rb", _PIC["price"], price)
            text(left, top + 44, inner, 22, 15, "l", _PIC["dim"], r["name"][len(r["weapon"]):].strip() or r["type"])
            at = top + 74
            for k, s in enumerate(r["pos"] + r["neg"]):
                bad = k >= len(r["pos"])
                if k == len(r["pos"]):
                    box(left, at + 3, inner, 2, 0, _PIC["line"])
                    at += 9
                value, _, stat = s["text"].partition(" ") if s["text"] != s["stat"] else ("", "", s["stat"])
                box(left, at + 4, 42, 26, 6, _GRADE_COLORS[s["grade"][0]])
                text(left, at + 4, 42, 26, 17, "cb", _PIC["on_grade"], s["grade"].replace("-", "\u2212"))
                text(left + 50, at, 92, _PIC_ROW, 18, "rb", _PIC["bad" if bad else "text"], value)
                text(left + 152, at, inner - 152, _PIC_ROW, 18, "l", _PIC["bad" if bad else "text"], stat)
                at += _PIC_ROW
            rolls = f"{r['rolls']:,} reroll{'' if r['rolls'] == 1 else 's'}" if r["rolls"] else "Unrolled"
            foot = [rolls, f"MR {r['mr']}" if r["mr"] else "", f"Rank {r['rank']}", r["polarity"]]
            text(left, top + height - 34, inner, 22, 15, "l", _PIC["dim"], "  \u00b7  ".join(f for f in foot if f))
        y += height + _PIC_GAP
    text(_PIC_EDGE, y - 4, width - 2 * _PIC_EDGE, 20, 13, "l", _PIC["dim"],
         "Stats at rank 8. Letter = how well that stat rolled, S best to F worst.")
    return "\n".join([f"size\t{width}\t{y + 16 + _PIC_EDGE - 8}\t{_PIC['back']}"] + out)


PICTURE_CS = r'''
using System; using System.Drawing; using System.Drawing.Drawing2D; using System.Drawing.Imaging; using System.Drawing.Text;
public static class RqPicture {
    static float F(string s) { return float.Parse(s, System.Globalization.CultureInfo.InvariantCulture); }
    static Color C(string s) { return ColorTranslator.FromHtml(s); }
    static void Box(Graphics g, float x, float y, float w, float h, float r, Color c) {
        using (var b = new SolidBrush(c)) {
            if (r <= 0) { g.FillRectangle(b, x, y, w, h); return; }
            using (var p = new GraphicsPath()) {
                float d = 2 * r;
                p.AddArc(x, y, d, d, 180, 90); p.AddArc(x + w - d, y, d, d, 270, 90);
                p.AddArc(x + w - d, y + h - d, d, d, 0, 90); p.AddArc(x, y + h - d, d, d, 90, 90);
                p.CloseFigure(); g.FillPath(b, p);
            }
        }
    }
    static void Text(Graphics g, float x, float y, float w, float h, float size, string style, Color c, string s) {
        using (var f = (StringFormat)StringFormat.GenericTypographic.Clone()) {
            f.FormatFlags |= StringFormatFlags.NoWrap; f.Trimming = StringTrimming.EllipsisCharacter;
            f.LineAlignment = StringAlignment.Center;
            f.Alignment = style[0] == 'r' ? StringAlignment.Far : style[0] == 'c' ? StringAlignment.Center : StringAlignment.Near;
            FontStyle fs = style.Contains("b") ? FontStyle.Bold : FontStyle.Regular;
            for (float z = size; ; z -= 1) {
                using (var font = new Font("Segoe UI", z, fs, GraphicsUnit.Pixel)) {
                    if (z > size * 0.65f && g.MeasureString(s, font, 9999, f).Width > w) continue;
                    using (var b = new SolidBrush(c)) g.DrawString(s, font, b, new RectangleF(x, y, w, h), f);
                    return;
                }
            }
        }
    }
    public static void Draw(string spec, string path, float scale) {
        string[] lines = spec.Split('\n'); string[] a = lines[0].Split('\t');
        using (var bmp = new Bitmap((int)(F(a[1]) * scale), (int)(F(a[2]) * scale), PixelFormat.Format24bppRgb)) {
            using (var g = Graphics.FromImage(bmp)) {
                g.Clear(C(a[3])); g.SmoothingMode = SmoothingMode.AntiAlias;
                g.TextRenderingHint = TextRenderingHint.AntiAlias; g.ScaleTransform(scale, scale);
                for (int i = 1; i < lines.Length; i++) {
                    string[] p = lines[i].Split('\t');
                    if (p[0] == "box") Box(g, F(p[1]), F(p[2]), F(p[3]), F(p[4]), F(p[5]), C(p[6]));
                    if (p[0] == "text") Text(g, F(p[1]), F(p[2]), F(p[3]), F(p[4]), F(p[5]), p[6], C(p[7]), p[8]);
                }
            }
            bmp.Save(path, ImageFormat.Png);
        }
    }
}
'''


def _powershell(script, *stdin, timeout=60):
    """Run a PowerShell script hidden; stdin: texts it reads with (Next). Raises RuntimeError with what went wrong."""
    import base64
    import subprocess
    b64 = lambda b: base64.b64encode(b).decode()
    head = ("$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
            "function Next { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadLine())) }\n")
    script = f"{head}try {{\n{script}\n'ok'\n}} catch {{ 'error: ' + $_.Exception.Message }}\n"
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand",
                               b64(script.encode("utf-16-le"))],
                              input="".join(b64(s.encode("utf-8")) + "\n" for s in stdin), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"PowerShell didn't run ({e})") from None
    said = done.stdout.strip().splitlines()
    if not said or said[-1] != "ok":
        raise RuntimeError((said[-1] if said else done.stderr.strip()[:200] or "no answer").replace("error: ", "", 1))


def save_riven_picture(rivens, path, title="", prices=True, preview=None):
    """Draw those rivens (RIVEN_PICTURE_MAX at most) to a PNG at `path`, and a smaller one at `preview`.
    Raises RuntimeError."""
    _powershell("Add-Type -AssemblyName System.Drawing\n"
                "Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition (Next)\n"
                "$spec = Next\n[RqPicture]::Draw($spec, (Next), 1.5)\n"
                + ("[RqPicture]::Draw($spec, (Next), 0.6)" if preview else ""),
                PICTURE_CS, riven_picture(rivens[:RIVEN_PICTURE_MAX], title, prices), os.path.abspath(path),
                *([os.path.abspath(preview)] if preview else []))


def copy_picture(path):
    """Put a picture file on the clipboard, to paste in Discord. Raises RuntimeError."""
    _powershell("Add-Type -AssemblyName System.Drawing, System.Windows.Forms\n"
                "$i = [Drawing.Image]::FromFile((Next))\n"
                "[Windows.Forms.Clipboard]::SetDataObject($i, $true, 5, 100)\n$i.Dispose()", os.path.abspath(path))


def rivens_as_text(rivens, prices=True):
    """The same as text, for a Discord post or a forum: a line per riven, a line per stat."""
    blocks = []
    for r in rivens:
        price = f" - {r['price']}p" if prices and r.get("price") else ""
        extra = ", ".join(x for x in (f"{r['rolls']} rerolls" if r["rolls"] else "unrolled",
                                      f"MR {r['mr']}" if r["mr"] else "", f"rank {r['rank']}") if x)
        blocks.append("\n".join([f"{r['name']}{price} ({extra})"] + [f"  {s['text']} ({s['grade']})" for s in r["pos"] + r["neg"]]))
    return "\n\n".join(blocks)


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
    gave_ranks / got_ranks: the rank of each of those (None: it has none, or it's an arcane).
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
        rank = lambda i: i.get("rank") if isinstance(i.get("rank"), int) and i["rank"] >= 0 else None
        user = t.get("user")
        out.append({"gave_ranks": [rank(i) for i in t.get("tx") or []],
                    "got_ranks": [rank(i) for i in t.get("rx") or []], "ts": ts, "user": user.strip() if isinstance(user, str) and user.strip() else None,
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


# One scale for every price: your trades, and what buyers offer in Trade Watch. warframe.market's Steady price is an OK
# trade and anything under it a Bad one.
DEAL_LEVELS = ["Bad", "OK", "Good", "Great"]
DEAL_COLORS = {"Bad": "red", "OK": "fg", "Good": "green", "Great": "green"}   # palette names; Great is filled too
RATE_GOOD, RATE_GREAT = (0.10, 2), (0.25, 5)      # this share and at least this much plat better than Steady


def rate_price(price, steady, buying=False):
    """
    'Bad' / 'OK' / 'Good' / 'Great' for selling something worth `steady` at `price`, or buying it (then lower is
    better); None if either isn't known. Prices are whole plat, so 52p for something worth 52.4p isn't under it.
    Several things: the totals of all of them.
    """
    if price is None or not steady:
        return None
    if price > math.ceil(steady) if buying else price < int(steady):
        return "Bad"
    more = steady - price if buying else price - steady
    share = more / max(min(price, steady), 0.01)         # half the price is as good as double the price
    return next((level for level, (part, plat) in (("Great", RATE_GREAT), ("Good", RATE_GOOD))
                 if share >= part and more >= plat), "OK")


class TradeRater:
    """Ranks trades by the Steady price on their own day (rate_price). prices: PastPrices. qty: how many of each part a
    set takes (de_item_info)."""

    def __init__(self, catalogue, prices, qty=None):
        self.find, self.prices, self.qty = trade_finder(catalogue), prices, qty or {}
        by_slug = {i["slug"]: i for i in catalogue}
        self.sets, self.set_of = {}, {}                  # set slug -> (set, {part slug: how many}); part -> its set
        for slug, parts in all_set_parts(catalogue).items():
            need = self.qty.get(by_slug[slug].get("gameRef"), {})
            self.sets[slug] = by_slug[slug], {p["slug"]: need.get(p.get("gameRef"), 1) for p in parts}
            self.set_of.update({p["slug"]: slug for p in parts})

    def things(self, trades, side):
        """What was on one side: ([(item, how many, rank or None: not said)], [paths without a market price])."""
        things, other, parts = [], [], {}
        for t in trades:
            ranks = t.get(f"{side}_ranks") or [None] * len(t[side])
            for (path, n), rank in zip(t[side], ranks):
                if path == PLAT_PATH:
                    continue
                it, state, said = self.find(path)
                if not it or path.startswith(AF_RIVEN) or state not in (None, "Intact"):
                    other.append(path)                   # (a relic's saved price is mostly Intact ones)
                elif it["slug"] in self.set_of:
                    parts[it["slug"]] = parts.get(it["slug"], 0) + n
                    things.append([it, n, 0])
                else:
                    things.append([it, n, (said if rank is None else rank) if it.get("maxRank") else 0])
        for slug in dict.fromkeys(self.set_of[p] for p in parts):      # all the parts of a set are sold as the set
            whole, need = self.sets[slug]
            n = min(parts.get(p, 0) // k for p, k in need.items())
            if n:
                things.append([whole, n, 0])
                for p, k in need.items():
                    left = n * k
                    for x in things:
                        if x[0]["slug"] == p:
                            took = min(left, x[1])
                            x[1], left = x[1] - took, left - took
        return [x for x in things if x[1]], other

    def without_presents(self, t, side="gave"):
        """The trade without the Ayatans that came as a present: the ones next to something else. On their own they're what was
        traded."""
        ayatan = [path != PLAT_PATH and trade_kind(self.find(path)[0], path) == "Ayatans" for path, _n in t[side]]
        if not any(ayatan) or all(a or path == PLAT_PATH for a, (path, _n) in zip(ayatan, t[side])):
            return t
        kept = lambda what: what and [x for x, a in zip(what, ayatan) if not a]
        return {**t, side: kept(t[side]), f"{side}_ranks": kept(t.get(f"{side}_ranks"))}

    def items(self, trades):
        """[(item, rank)] whose prices a rating of these trades needs."""
        out = {}
        for side in ("gave", "got"):
            for it, _n, rank in self.things(trades, side)[0]:
                for r in (0, it["maxRank"]) if rank is None else (rank,):
                    out[it["slug"], r] = it, r
        return list(out.values())

    def _worth(self, things, ts, paid=None):
        """[(item, how many, rank, price each or None, thin?)]. AlecaFrame doesn't say an arcane's rank: unranked or
        maxed, whichever comes nearest to what was `paid` (None: not known, so no price). Two lines of the same arcane
        are two different ranks."""
        out = [[it, n, rank, *((None, False) if rank is None else self.prices.at(it, ts, rank))] for it, n, rank in things]
        unsaid = [x for x in out if x[2] is None]
        if not unsaid or not paid or len(unsaid) > 8 or any(x[3] is None for x in out if x[2] is not None):
            return out
        rest, best = sum(x[1] * x[3] for x in out if x[2] is not None), None
        for ranks in itertools.product((0, 1), repeat=len(unsaid)):
            ranks = [x[0]["maxRank"] * r for x, r in zip(unsaid, ranks)]
            if len({(x[0]["slug"], r) for x, r in zip(unsaid, ranks)}) < len(unsaid):
                continue
            each = [self.prices.at(x[0], ts, r) for x, r in zip(unsaid, ranks)]
            total = rest + sum(x[1] * (p or 0) for x, (p, _t) in zip(unsaid, each))
            if total and all(p for p, _t in each):
                off = abs(math.log(total / paid))
                if best is None or off < best[0]:
                    best = off, ranks, each
        if best:
            for x, r, (price, thin) in zip(unsaid, best[1], best[2]):
                x[2:] = r, price, thin
        return out

    def rate(self, trades):
        """
        One trade, or several with the same person as one deal: {"level" (None: no rank), "buying", "price" (plat, plus
        what came with it), "steady" (what it was worth that day), "thin", "things": _worth's rows, "why": "" or
        'riven', 'other' (something without a market price), 'price' (not known, checking may help), "presents": whether
        Ayatans came with a sale (without_presents), they aren't counted}.
        A sale: what you gave against the plat and anything else you got. A buy: the other way round. No plat: like a
        sale. None when there's nothing on one side.
        """
        ts, plat = trades[-1]["ts"], sum(t["plat_in"] - t["plat_out"] for t in trades)
        buying, whole = plat < 0, trades
        if not buying:
            trades = [self.without_presents(t) for t in trades]
        (main, odd), (extra, odd2) = (self.things(trades, side) for side in (("got", "gave") if buying else ("gave", "got")))
        if not main and not odd or not plat and not extra and not odd2:
            return None
        extra = self._worth(extra, ts)
        with_it = None if any(x[3] is None for x in extra) else sum(x[1] * x[3] for x in extra)
        price = None if with_it is None else abs(plat) + with_it
        main = self._worth(main, ts, price)
        steady = None if any(x[3] is None for x in main) else round(sum(x[1] * x[3] for x in main), 1)
        why = ("riven" if any(p.startswith(AF_RIVEN) for p in odd + odd2) else "other" if odd or odd2
               else "price" if price is None or steady is None else "")
        return {"level": None if why else rate_price(price, steady, buying), "buying": buying, "price": price,
                "steady": steady, "thin": any(x[4] for x in main + extra), "things": main, "extra": extra, "why": why,
                "presents": any(a is not b for a, b in zip(whole, trades))}


# Relic buys are rated mainly by the best part's price vs what you paid per relic (plus a third from the
# average per crack - deal_value). Tuned from
# "6 relics for 18p (3p each): best part 15p or less = bad, 25p+ = good, 35p+ = great" and scaled
# to the price actually paid, so a 25p best part is good at 3p each but not at 6p.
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
    # your mastery rank, for how many trades a day you have (trades_left)
    mr = next((p["mr"] for p in reversed((data or {}).get("generalDataPoints") or [])
               if isinstance(p, dict) and isinstance(p.get("mr"), int)), None)
    return {"points": points, "trades": parse_trades((data or {}).get("trades")), "last_update": last, "mr": mr}


OWN_POINTS_MAX = 5000  # Reliquary's own snapshots kept (15-min syncs: ~7 weeks of continuous play)


def fetch_aleca_stats(token):
    """
    Download AlecaFrame's stats history and save it (reliquary_stats.json). Returns the parsed stats.
    AlecaFrame keeps about one point a day, so every sync also saves a snapshot of the latest values with
    the time AlecaFrame last updated them ("own_points") - more syncs, more detail within a day.
    """
    url = ALECA_STATS_URL.replace("{token}", urllib.parse.quote(token.strip(), safe=""))
    try:
        raw = http_bytes(url, packed=True)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("AlecaFrame didn't accept the token for stats - make a new public link in "
                               "AlecaFrame (Stats > Create Public Link) with the stats boxes ticked.")
        raise RuntimeError(f"AlecaFrame stats request failed: HTTP {e.code}")
    stats = parse_stats(json.loads(raw))
    stats["fetched"] = time.time()
    with _file_lock:
        before = load_stats()
        own = before.get("own_points") or []
        if stats["points"]:
            latest = stats["points"][-1]
            snap = {**latest, "ts": stats["last_update"] or latest["ts"]}
            fields = [k for k, _l, _t in STAT_FIELDS]
            prev = own[-1] if own else None
            if not prev or (snap["ts"] > prev["ts"] and any(snap.get(f) != prev.get(f) for f in fields)):
                own.append(snap)   # only when something changed since the last snapshot
        stats["own_points"] = own[-OWN_POINTS_MAX:]
        _write_json(STATS_FILE, stats)
    if any(len(stats[k]) != len(before.get(k) or []) for k in ("points", "own_points", "trades")):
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


STAT_DAY = 86400        # AlecaFrame's counts start over at the game's daily reset, midnight UTC: a Stats day runs from reset to reset
STAT_NEAR = 2 * STAT_DAY         # what you had at the start of a period: the last value before it, if it's no older than this


def stat_counts(points, key):
    """
    [(ts, how many more)] for a count. AlecaFrame's number is how many so far that day, and it's in every snapshot of the
    day (3, 5, 8...), so only what was added since the one before it counts.
    """
    out, day, had = [], None, 0
    for ts, v in stat_series(points, key):
        if ts // STAT_DAY != day:
            day, had = ts // STAT_DAY, 0
        if v > had:
            out.append((ts, v - had))
            had = v
    return out


def stat_summary(series):
    """{"now", "start", "gained" (all increases added up), "used" (all decreases), "net"} for something you have."""
    if not series:
        return None
    vals = [v for _t, v in series]
    deltas = [b - a for a, b in zip(vals, vals[1:])]
    return {"now": vals[-1], "start": vals[0], "gained": sum(d for d in deltas if d > 0),
            "used": -sum(d for d in deltas if d < 0), "net": vals[-1] - vals[0]}


def stat_since(days, now):
    """Where a period starts: 1 = the last 24 hours, else today and the days before it. None = everything."""
    return None if not days else now - STAT_DAY if days == 1 else (now // STAT_DAY - days + 1) * STAT_DAY


def _stat_changes(points, key, kind):
    """[(ts, + or - how many)], oldest first."""
    if kind == "count":
        return stat_counts(points, key)
    s = stat_series(points, key)
    return [(b[0], b[1] - a[1]) for a, b in zip(s, s[1:]) if b[1] != a[1]]


def stat_view(points, key, kind, days=None, now=None):
    """
    One stat over a period (stat_since), for the Stats page; None without data in it:
      "series" [(ts, value)], from what you had when the period started; "changes" [(ts, + or -)]
      "bars" [(start, end, up, down)]: per hour for 24 hours, else per day, week or month, empty ones too; "step" their seconds
      "gained", "used", "net" ("gained" = the total of a count), "now", "today", "per_day"
      "best" (start of the day, how many) with the most, "before" the same as "net" for as long before the period, None when
      the history doesn't go back that far
    """
    now = time.time() if now is None else now
    since, whole = stat_since(days, now), stat_series(points, key)
    series = [x for x in whole if since is None or x[0] >= since]
    if not series:
        return None
    changes = _stat_changes(points, key, kind)
    if since is not None and kind != "count":
        first = next((x for x in reversed(whole) if x[0] < since), None)
        if first and since - first[0] <= STAT_NEAR:
            series.insert(0, (since, first[1]))
        else:                                            # not known what you had: the first change isn't this period's
            changes = [c for c in changes if c[0] > series[0][0]]
    inside = [c for c in changes if since is None or c[0] >= since]
    start = series[0][0] // STAT_DAY * STAT_DAY if since is None else since // 3600 * 3600 if days == 1 else since
    end = (now // 3600 + 1) * 3600 if days == 1 else (max(now, series[-1][0]) // STAT_DAY + 1) * STAT_DAY
    span = (end - start) / STAT_DAY
    step = 3600 if days == 1 else STAT_DAY * (1 if span <= 120 else 7 if span <= 800 else 30)
    n = max(1, math.ceil((end - start) / step))
    ups, downs, by_day = [0] * n, [0] * n, {}
    for ts, d in inside:
        i = min(n - 1, max(0, n - 1 - int((end - ts) // step)))          # the last bar is a whole one
        (ups if d > 0 else downs)[i] += abs(d)
        by_day[ts // STAT_DAY] = by_day.get(ts // STAT_DAY, 0) + d
    best = max(by_day, key=by_day.get, default=None)
    gained, used = sum(ups), sum(downs)
    before = None
    if since is not None:
        earlier = since - days * STAT_DAY
        if whole[0][0] <= earlier + STAT_DAY:
            before = sum(d for ts, d in _stat_changes(points, key, kind) if earlier <= ts < since)
    covered = max(1, (now // STAT_DAY + 1) - max(start, whole[0][0]) // STAT_DAY) if days != 1 else 1
    return {"series": series, "changes": inside, "step": step, "now": series[-1][1], "gained": gained, "used": used,
            "bars": [(end - (n - i) * step, end - (n - 1 - i) * step, ups[i], downs[i]) for i in range(n)],
            "net": gained - used, "today": by_day.get(now // STAT_DAY, 0), "per_day": (gained - used) / covered,
            "best": (best * STAT_DAY, by_day[best]) if best is not None and by_day[best] > 0 else None, "before": before}


TRADE_LIMIT_DAYS = 60    # how far back trades_left looks for your busiest day


def trades_left(stats, now=None):
    """
    {"used", "limit", "left", "resets" (ts)} for today's trades; limit and left are None when the limit isn't known.
    You get as many a day as your mastery rank, and founders 2 more (AlecaFrame doesn't say who is one). So a busier day than
    your rank allows tells the real limit. Without a rank: the most in a day, if that was reached on 3 days or more.
    """
    now = time.time() if now is None else now
    today, days = now // STAT_DAY, {}
    for ts, n in stat_counts(merged_points(stats), "trades"):
        days[ts // STAT_DAY] = days.get(ts // STAT_DAY, 0) + n
    used = days.get(today, 0)
    recent = [n for d, n in days.items() if d > today - TRADE_LIMIT_DAYS]
    most, mr = max(recent, default=0), stats.get("mr")
    limit = max(mr, most) if mr else most if most and recent.count(most) >= 3 else None
    return {"used": used, "limit": limit, "left": None if limit is None else max(0, limit - used), "resets": (today + 1) * STAT_DAY}


def trade_kind(item, path=""):
    """What kind of thing was traded, for plat_by_kind. item: from the item list, or None for one it doesn't have."""
    tags, ref = set((item or {}).get("tags") or ()), (item or {}).get("gameRef") or path
    if path.startswith(AF_RIVEN) or any("riven" in t for t in tags) or "/Randomized/" in ref:
        return "Rivens"
    if item and _is_set(item, False):
        return "Sets"
    if "relic" in tags or "/Projections/" in ref:
        return "Relics"
    if "arcane_enhancement" in tags or "/CosmeticEnhancers/" in ref:
        return "Arcanes"
    if "mod" in tags or "/Upgrades/Mods/" in ref:
        return "Mods"
    if "/FusionTreasures/" in ref:
        return "Ayatans"
    return "Prime parts" if item and is_prime_part(item, True) or "Prime" in ref and not item else "Other"


def plat_shares(t, rater, buying=False, worth=False):
    """
    [{"item" (None: not in the list), "path", "name", "kind", "n", "rank" (None: not said), "plat", "worth" (each, that day)}]:
    the things you sold (or bought) in one trade and the plat each brought in. All the parts of a set are the set. Different
    things share the plat by what they were worth that day, or by how many there are if that isn't known. worth: look that up
    for a trade of one thing too. An Ayatan next to something else is a present that came with it: it isn't in the list.
    """
    side, plat = ("got", t["plat_out"]) if buying else ("gave", t["plat_in"])
    t = rater.without_presents(t, side)
    found, odd = rater.things([t], side)
    several = len(found) + len(odd) > 1
    out = [{"item": it, "path": "", "name": name_of(it), "kind": trade_kind(it), "n": n, "rank": rank, "worth": price}
           for it, n, rank, price, _thin in (rater._worth(found, t["ts"], None if odd else plat) if several or worth else
                                             [(*x, None, False) for x in found])]
    for path in odd:
        it, name = rater.find(path)[0], path[len(AF_RIVEN):].split("/")[0] if path.startswith(AF_RIVEN) else ""
        out.append({"item": it, "path": path, "name": name_of(it) if it else name or item_label(path), "kind": trade_kind(it, path),
                    "n": sum(n for p, n in t[side] if p == path), "rank": None, "worth": None})
    out = out or [{"item": None, "path": "", "name": "", "kind": "Other", "n": 1, "rank": None, "worth": None}]
    priced = all(x["worth"] for x in out)
    shares = [x["n"] * (x["worth"] if priced else 1) for x in out]
    for x, share in zip(out, shares):
        x["plat"] = plat * share / sum(shares)
    return out


def plat_by_kind(trades, rater, buying=False):
    """
    [{"kind", "plat", "trades" (how many had it), "top": (name, plat) that brought in the most}], most plat first: what you
    sold (or bought) for plat (plat_shares).
    """
    out = {}
    for t in trades:
        if not t["plat_out" if buying else "plat_in"]:
            continue
        for x in plat_shares(t, rater, buying):
            k = out.setdefault(x["kind"], {"plat": 0, "trades": set(), "names": {}})
            k["plat"] += x["plat"]
            k["trades"].add(id(t))
            k["names"][x["name"]] = k["names"].get(x["name"], 0) + x["plat"]
    return sorted(({"kind": kind, "plat": round(k["plat"]), "trades": len(k["trades"]),
                    "top": max(((n, round(v)) for n, v in k["names"].items()), key=lambda x: x[1])}
                   for kind, k in out.items()), key=lambda k: -k["plat"])


def best_sellers(trades, rater, since=None, now=None):
    """
    What you sold for plat, a row per item (and rank), the most plat per trade first: {"key", "item", "path", "name" (a riven's
    weapon), "kind", "rank" (None: not known), "sold" (copies), "sales" (trades), "price" (plat a trade usually brings),
    "each" (for one copy), "vs" (% over warframe.market's price then, None: not known), "every" (days between sales, None
    after one), "last"}.
    """
    now = time.time() if now is None else now
    sales = [t for t in trades if t["plat_in"] and (since is None or t["ts"] >= since)]
    if not sales:
        return []
    days = max(1, (now - max(since or 0, trades[0]["ts"])) / DAY)
    rows = {}
    for t in sales:
        swapped = any(p != PLAT_PATH for p, _n in t["got"])           # not only plat: the price isn't all of it
        for x in plat_shares(t, rater, worth=True):
            if not x["name"]:
                continue
            key = f"{x['item']['slug'] if x['item'] else x['kind'] + x['name']}|{'' if x['rank'] is None else x['rank']}"
            r = rows.setdefault(key, {**{k: x[k] for k in ("item", "path", "name", "kind", "rank")}, "key": key, "sold": 0,
                                      "trades": [], "eaches": [], "got": 0, "worth": 0})
            r["sold"] += x["n"]
            r["trades"].append(x["plat"])
            r["eaches"].append(x["plat"] / x["n"])
            r["last"] = t["ts"]
            if x["worth"] and not swapped:
                r["got"], r["worth"] = r["got"] + x["plat"], r["worth"] + x["worth"] * x["n"]
    out = []
    for r in rows.values():
        got, worth, brought, eaches = (r.pop(k) for k in ("got", "worth", "trades", "eaches"))
        out.append({**r, "sales": len(brought), "price": round(statistics.median(brought)),
                    "each": round(statistics.median(eaches), 1), "every": days / len(brought) if len(brought) > 1 else None,
                    "vs": round((got / worth - 1) * 100) if worth else None})
    return sorted(out, key=lambda r: (-r["price"], -r["sales"], r["name"]))


SELL_FIRST = "List it first"
SELL_AT_ONCE = 6         # a trade holds six things


def best_sellers_you_have(rows, items, relics=None, rivens=(), listed=(), typical=0):
    """
    Adds to every best_sellers row "have" (how many you could sell now, at that rank and not in a build; None when it isn't
    known what you have) and "say", what to do with it. items: load_my_items', None when not known. relics: {name: how many}.
    rivens: rivens_you_have's. listed: slugs you have up on warframe.market. typical: what a trade of yours usually brings.
    """
    in_sets = {}                                         # part: its set, when you have all of one and it's worth more whole
    for r in rows:
        if r["kind"] == "Sets" and items:
            mine = items.get(r["item"]["slug"]) or {}
            if mine.get("complete"):
                in_sets.update({p["slug"]: r for p in mine.get("parts") or []})
    first = True
    for r in rows:
        slug = r["item"]["slug"] if r["item"] else ""
        mine, r["have"], r["rivens"] = (items or {}).get(slug) or {}, None, []
        if r["path"].startswith(AF_RIVEN):
            weapon = _fold(r["name"])
            r["rivens"] = [x for x in rivens if _fold(x["weapon"]) == weapon]
            r["have"] = len(r["rivens"]) if items is not None or r["rivens"] else None
        elif r["kind"] == "Relics":
            r["have"] = None if relics is None else relics.get(r["name"].removesuffix(" Relic"), 0)
        elif items is not None and slug:
            free = free_copies(mine) if r["item"].get("maxRank") else {}
            r["have"] = (mine.get("complete", 0) if r["kind"] == "Sets" else mine.get("have", 0) if not r["item"].get("maxRank")
                         else sum(free.values()) if r["rank"] is None else free.get(r["rank"], 0))
        have, low = r["have"], r["each"] < typical * 0.6
        if have is None:
            r["say"] = ""
        elif not have:
            short = sum(max(0, p["need"] - p["have"]) for p in mine.get("parts") or []) if r["kind"] == "Sets" else 0
            total = sum(p["need"] for p in mine.get("parts") or [])
            other = sorted(free_copies(mine)) if r["item"] and r["item"].get("maxRank") else []
            r["say"] = (f"You need {short} more part{'s' if short > 1 else ''}" if 0 < short < total
                        else f"You have {'it' if len(other) == 1 else 'some'} at r{other[-1]}" if other else "You are out of these")
        elif slug in listed or r["rivens"] and all(x.get("price") for x in r["rivens"]):
            r["say"] = "Listed already"
        elif slug in in_sets and in_sets[slug]["price"] > r["price"]:
            r["say"] = "Worth more as a set"
        elif low and r["kind"] == "Prime parts":
            r["say"] = "List with other parts"
        elif low and have > 1:
            r["say"] = f"List {min(have, SELL_AT_ONCE, max(2, math.ceil(typical / max(r['each'], 1))))} at once"
        else:
            r["say"], first = SELL_FIRST if first and r["sales"] > 1 else "List it", first and r["sales"] < 2
    return rows


def sell_line(r, price=None):
    """A best_sellers row as an item of a WTS message: '[Ash Prime] 85p', '[Primed Flow] r10 40p'. price: today's, else what
    you usually get for one. "" when it can't be said."""
    if r["path"].startswith(AF_RIVEN):
        return riven_link(r["rivens"][0]) if r.get("rivens") else ""
    if not r["item"]:                                    # not on warframe.market: no telling how it links
        return ""
    link = chat_link(r["item"], "Prime sets" if r["kind"] == "Sets" else "")
    price = int(round(price or r["each"]))
    return link + (f" r{r['rank']}" if r["rank"] else "") + (f" {price}p" if price else "")


def add_to_wts(text, line, links=0):
    """Custom messages with one more item: after the last WTS message if there's room, else as a new one. None when the item
    is in there already. links: the most links in one message (rivens: 5), 0 or None = no limit."""
    item, lines = _ITEM_PRICE_RE.match(line)[1], (text or "").rstrip().splitlines()
    wts = [i for i, x in enumerate(lines) if re.match(r"\s*WTS\b", x, re.I)]
    if any(m[1].lower() == item.lower() for i in wts for m in _ITEM_PRICE_RE.finditer(lines[i])):
        return None
    if wts and chat_length(longer := f"{lines[wts[-1]].rstrip()} {line}") <= CHAT_MAX_LEN \
            and not (links and len(_LINK_RE.findall(longer)) > links):
        lines[wts[-1]] = longer
    else:
        lines.append(f"WTS {line}")
    return "\n".join(lines)


def week_start(ts):
    """The start of the game's week ts is in: Monday's daily reset, midnight UTC."""
    day = int(ts // STAT_DAY)
    return (day - (day + 3) % 7) * STAT_DAY              # (day 0, Jan 1 1970, was a Thursday)


def stat_between(points, key, kind, start, end):
    """How a stat changed from start to end: + or -, or the total of a count. None when there's nothing known for that time."""
    s = stat_series(points, key)
    if not any(start <= ts < end for ts, _v in s) or s[0][0] >= start + STAT_DAY:
        return None
    if kind == "count":
        return sum(n for ts, n in stat_counts(points, key) if start <= ts < end)
    return sum(b[1] - a[1] for a, b in zip(s, s[1:]) if start <= b[0] < end and a[0] >= start - STAT_NEAR)


def stat_week(stats, start, now=None):
    """
    The week from `start` (week_start): {"stats": {key: (change, the week before)}, "sold" / "bought" / "count": (plat or
    trades, the week before), "days": 7 x (start, plat sold for, plat bought for), "trades"}. A week that isn't over is
    compared with the week before up to the same moment.
    """
    now = time.time() if now is None else now
    week, points, trades = 7 * STAT_DAY, merged_points(stats), stats.get("trades") or []
    end = min(start + week, max(now, start) + 1)
    inside = lambda a, b: [t for t in trades if a <= t["ts"] < b]
    here, before = inside(start, end), inside(start - week, end - week)
    known = bool(trades) and trades[0]["ts"] < start - week + STAT_DAY
    pair = lambda f: (f(here), f(before) if known else None)
    return {"stats": {k: (stat_between(points, k, kind, start, end), stat_between(points, k, kind, start - week, end - week))
                      for k, _l, kind in STAT_FIELDS},
            "sold": pair(lambda ts: sum(t["plat_in"] for t in ts)), "bought": pair(lambda ts: sum(t["plat_out"] for t in ts)),
            "count": pair(len), "trades": here,
            "days": [(d, sum(t["plat_in"] for t in here if d <= t["ts"] < d + STAT_DAY),
                      sum(t["plat_out"] for t in here if d <= t["ts"] < d + STAT_DAY))
                     for d in (start + i * STAT_DAY for i in range(7))]}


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
            host = re.sub(r"^\s*\d+[.)]\s+", "", re.sub(r":[^:\s]+:", "", host.group(1))   # :Gem: emoji, '6. '
                          ).strip(" -:|>*") if host else ""
        line_info = _run_info(body)                           # the whole line: the default for each part
        if recruit and line_info["slots"] is None:
            line_info["slots"] = "1/4"                        # no squad size given: just them (LF too)
        pieces = re.split(r"\s*\|\s*", body)
        has_relic = [bool(_RUN_RELIC.search(p) or _RUN_TRACES.search(p)) for p in pieces]
        parts = [(part, any(has_relic) and not rel)            # '... 1/4 | Vauban Chassis': a note, not a run
                 for piece, rel in zip(pieces, has_relic)
                 for part in re.split(r"\s+/\s+(?![0-4]\b)", piece)]   # 'Lith S17 4b4r / Neo S19 2b2f'
        for part, note in parts:
            info ={k: v if v is not None else line_info[k] for k, v in _run_info(part).items()}
            base = {"line": line, "host": host, **info, "full": info["slots"] == "4/4", "traces": None}
            traces = _RUN_TRACES.search(part)                 # 'Mira hosts: @Traces Lith 4b4 Intact 1/4'
            if traces:
                runs.append({**base, "relic": None, "prime": None, "traces": traces.group(1).capitalize()})
                continue
            relics, named = [], []
            for chunk in part.split(","):                     # 'Nidus/Saryn Lith S17': labels, not runs
                found = [f"{m.group(1).capitalize()} {m.group(2).upper()}" for m in _RUN_RELIC.finditer(chunk)]
                relics += found
                if primes and not found and not note:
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
    What you can bring to a run. have = {refinement: count} of that relic you have.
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


_FILTER_PRICE = re.compile(r"(?<!\S)(?:>=?\s*(\d+)\s*p?|(\d+)\s*p?\+)(?!\S)", re.I)
_FILTER_VAULT = {"vaulted": "vaulted", "unvaulted": "unvaulted", "farmable": "unvaulted",
                 "resurgence": "resurgence", "varzia": "resurgence"}


def filter_shortcuts(text):
    """
    Pull the shortcut words out of a Relics, Mine search; the rest is searched as usual.
      'lith >30 rad' -> ('lith', {'min': 30, 'ref': 'Radiant'})
    >30 / >=30 / 30+ / 30p+   best part worth 30p or more
    int / exc / flaw / rad    have at least one at that refinement
    vaulted / unvaulted (farmable) / resurgence (varzia)
    """
    found = {}
    prices = _FILTER_PRICE.findall(text)
    if prices:                                   # the last one counts
        found["min"] = int(prices[-1][0] or prices[-1][1])
    rest = []
    for word in _FILTER_PRICE.sub(" ", text).split():
        w = word.lower()
        if w in _REF_WORDS:
            found["ref"] = _REF_WORDS[w]
        elif w in _FILTER_VAULT:
            found["vaulted"] = _FILTER_VAULT[w]
        else:
            rest.append(word)
    return " ".join(rest), found


def vaulted_matches(vaulted, want):
    """A relic's 'vaulted' value against a filter word's: vaulted counts Resurgence relics too."""
    return {"vaulted": vaulted in (True, RESURGENCE), "unvaulted": vaulted is False,
            "resurgence": vaulted == RESURGENCE}[want]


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


def stale_parts(names, contents, catalogue, cache, by, reuse_min):
    """The parts in these relics, and those of them whose price is older than `reuse_min` minutes."""
    wanted, now = owned_part_names(names, contents), time.time()
    parts = [i for i in catalogue if is_prime_part(i, False) and norm(name_of(i)) in wanted]
    return parts, [i for i in parts if decide(cache.get(i["slug"]), by, 0, float("inf"), float("inf"),
                                              reuse_min * 60, now) == "fetch"]


def lookup_relics(names, contents, catalogue, platform, by, reuse_min, owned=None,
                  on_update=None, stop=None, ask=None):
    """
    Relics, All: report on `names` right away from saved prices, then refresh any price older than
    `reuse_min` minutes live, calling on_update(rows, done, total) after each one arrives.
    Every part is refreshed if stale - cheap ones too, since they make up most of the average per crack.
    Returns the final rows. Raises Stopped if `stop` is set (rows shown so far stay valid). ask(count): as in scan.
    """
    owned = {n: (owned or {}).get(n, 0) for n in names}
    on_update = on_update or (lambda rows, done, total: None)
    cache = load_cache(platform)
    parts, stale = stale_parts(owned, contents, catalogue, cache, by, reuse_min)
    report = lambda: relic_report(owned, contents, catalogue, platform, by, 0, cache=cache)
    rows = report()
    on_update(rows, 0, len(stale))                      # instant: whatever we already know
    logger.info("lookup %s: %d of %d parts need a live price", ", ".join(names), len(stale), len(parts))

    def progress(done, total):
        nonlocal rows
        rows = report()
        on_update(rows, done, total)

    if stale:
        live = live_checks(stale, platform, stop) if by == "steady" else len(stale)
        if ask and live:
            ask(live)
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
    "exe_url" / "exe_size" (Reliquary.exe attached to it, or None)} - else None, or False if GitHub couldn't be asked.
    """
    if not GITHUB_REPO:
        return None
    try:
        data = http_json(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                         {"Accept": "application/vnd.github+json"}, retries=1, timeout=timeout)
        if data is None:
            return False
        tag = data.get("tag_name", "")
        if tag and _vtuple(tag) > _vtuple(__version__):
            exe = next((a for a in data.get("assets") or [] if a.get("name", "").lower() == "reliquary.exe"), {})
            return {"version": tag.lstrip("v"),
                    "url": data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases/latest",
                    "notes": (data.get("body") or "").strip(),
                    "exe_url": exe.get("browser_download_url"), "exe_size": exe.get("size"),
                    "exe_sha256": (exe.get("digest") or "").removeprefix("sha256:").lower() or None}
    except Exception as e:  # noqa: BLE001 - an update check must never break the app
        logger.info("Update check failed: %s", e)
        return False
    return None


def can_self_update():
    """True when running as Reliquary.exe (built with PyInstaller) - it can download and swap itself."""
    return bool(getattr(sys, "frozen", False)) and sys.executable.lower().endswith(".exe")


def download_update(info, folder=None, progress=None, stop=None):
    """
    Download the new Reliquary.exe next to this one as Reliquary.new.exe and return its path.
    progress(done_bytes, total_bytes). Checks the size and SHA-256 GitHub gave and that it's a Windows program.
    """
    import hashlib
    folder = folder or os.path.dirname(sys.executable)
    final, part = os.path.join(folder, "Reliquary.new.exe"), os.path.join(folder, "Reliquary.new.exe.part")
    req = urllib.request.Request(info["exe_url"], headers={"User-Agent": UA})
    done, total, sha = 0, info.get("exe_size") or 0, hashlib.sha256()
    with open_url(req, 60) as r, open(part, "wb") as f:   # follows GitHub's redirect
        total = total or int(r.headers.get("Content-Length") or 0)
        while True:
            if stop is not None and stop.is_set():
                raise Stopped()
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    with open(part, "rb") as f:
        head = f.read(2)
    if (total and done != total) or head != b"MZ":
        os.remove(part)
        raise ValueError(f"the download looks incomplete ({done:,} of {total:,} bytes) - try again")
    want = info.get("exe_sha256")
    if want and sha.hexdigest() != want:
        os.remove(part)
        raise ValueError("the download doesn't match the release's checksum - try again")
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
        try:
            os.remove(old)
        except OSError:  # last update's old exe still running / locked: park this one beside it
            old = os.path.splitext(exe)[0] + f".old{int(time.time())}.exe"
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
    import glob
    exe = exe or sys.executable
    base = os.path.splitext(exe)[0]
    for leftover in (*glob.glob(glob.escape(base) + ".old*.exe"),
                     os.path.join(os.path.dirname(exe), "Reliquary.new.exe.part")):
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
                    help="with --mine: pull your relics from AlecaFrame. Token: TOKEN, else RELIQUARY_ALECA_TOKEN "
                         "(keeps it out of shell history), else the saved one; remembered after use")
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
        token = (args.alecaframe or os.environ.get("RELIQUARY_ALECA_TOKEN", "").strip()
                 or load_settings().get("aleca_token", ""))
        if not token:
            sys.exit("No AlecaFrame token - set RELIQUARY_ALECA_TOKEN, or paste it in the app's Settings")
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
