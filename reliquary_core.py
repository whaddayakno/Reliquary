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
import ctypes
import glob
import gzip
import http.client
import io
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
from functools import lru_cache
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

__version__ = "2.56.0"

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
# "Name: ..." and "Contact: ...": what to say to the sites the app asks, instead of the usual name. Optional, and never in the repository.
SENDS_AS_FILE = os.path.join(HERE, "reliquary_sends_as.txt")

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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An answer that points to another address is an error: what's sent along isn't meant for that one."""

    def redirect_request(self, *a, **k):
        return None


def _open_here(req, timeout, context=None):
    return urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context)).open(req, timeout=timeout)


def open_url(req, timeout, follow=True):
    """
    urllib's urlopen, and once more against Windows' trusted authorities only when the site's certificate was refused.
    Windows can remember two certificates of the same authority: the trusted one, and an old one signed by another
    authority it doesn't have. Python takes either, by chance, and with the old one it refuses the site. Seen with GitHub
    (USERTrust ECC), about every other start. A certificate that's really wrong is refused the second time too.
    follow: go along when the site sends us to another address.
    """
    ask = urllib.request.urlopen if follow else _open_here
    try:
        return ask(req, timeout=timeout)
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError) or not hasattr(ssl, "enum_certificates"):
            raise
        logger.info("certificate refused (%s), checking again with the trusted ones only: %s", e.reason.verify_message,
                    urllib.parse.urlsplit(getattr(req, "full_url", req)).hostname)
        return ask(req, timeout=timeout, context=_roots_only())


def user_agent(url):
    """What the app says it is to this address: 'reliquary/2.46.0', or the name in SENDS_AS_FILE: 'Name/2.46.0'. Only warframe.market,
    which asks for one, gets the contact too: 'Name/2.46.0 (contact)', and only over https, since anyone on the way can read plain http.
    GitHub always gets the usual name: the address already says which app it is."""
    usual, host = f"reliquary/{__version__}", urllib.parse.urlsplit(url).hostname or ""
    if host == "github.com" or host.endswith((".github.com", ".githubusercontent.com")):
        return usual
    try:
        with open(SENDS_AS_FILE, encoding="utf-8-sig", errors="replace") as f:
            said = {k.strip().lower(): v for k, _, v in (line.partition(":") for line in f)}
    except OSError:
        return usual
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", said.get("name", "").strip()).strip("-")[:40]            # only what a header can hold
    contact = re.sub(r"[^ -~]|[()\\]", "", said.get("contact", "")).strip()[:100]
    asks = url.lower().startswith("https:") and (host == "warframe.market" or host.endswith(".warframe.market"))
    return usual if not name else f"{name}/{__version__}" + (f" ({contact})" if contact and asks else "")


def http_json(url, headers=None, retries=5, timeout=30, on_limit=None):
    """on_limit(seconds): does the waiting itself when the site says we ask too much (429), as long as it asks for."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": user_agent(url), **(headers or {})})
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

def _when_free(do, wait):
    """do(), and again for up to `wait` seconds while Windows refuses because the file is in use: another thread is just replacing it, or
    antivirus or OneDrive has it open."""
    until = time.perf_counter() + wait
    while True:
        try:
            return do()
        except PermissionError:
            if time.perf_counter() >= until:
                raise
            time.sleep(0.01)


def _read_json(path, default, sure=False):
    """What's in a JSON file; default when there's none, or it's damaged. One that's in use the whole time gives default too, so whoever saves
    it again with a change reads it with sure=True: that raises OSError, instead of default being saved over everything that's in it."""
    def read():
        with open(path, encoding="utf-8") as f:
            return f.read()
    try:
        return json.loads(_when_free(read, 2 if sure else 0.5))
    except (FileNotFoundError, ValueError):  # missing; not JSON, not UTF-8
        return default
    except OSError as e:
        logger.warning("%s can't be read right now (%s)", os.path.basename(path), type(e).__name__)
        if sure:
            raise
        return default


def _write_json(path, data):
    with _file_lock:
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            _when_free(lambda: os.replace(tmp, path), 2)  # atomic: an interrupted run can't corrupt the file
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise


def _update_json(path, fn):
    """Read-modify-write a JSON file without another thread's write slipping in between. Raises OSError, and changes nothing, when it can't be read."""
    with _file_lock:
        data = _read_json(path, {}, sure=True)
        fn(data)
        _write_json(path, data)


def load_cache(platform):
    return _read_json(CACHE_FILE, {}).get(platform, {})


_prices_read = {"key": None, "got": {}}


def saved_prices(platform):
    """load_cache for what a page shows: only to look at, never to change. Kept until the file is saved again, a page asks for it several times."""
    try:
        st = os.stat(CACHE_FILE)
    except OSError:                                      # none yet
        return {}
    key = CACHE_FILE, st.st_mtime_ns, st.st_size, platform
    if _prices_read["key"] != key:
        got = load_cache(platform)
        if not got:                                      # (maybe just in use: asked again next time)
            return got
        _prices_read.update(key=key, got=got)
    return _prices_read["got"]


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
NO_PICTURE = "a81cadf3c1f6e67c92c188534ced77b2"          # in the file name of warframe.market's own "?" picture
_art = {"index": None}


def _art_paths(item):
    en = (item.get("i18n") or {}).get("en") or {}
    return en.get("thumb") or "", en.get("subIcon") or ""


def build_art_index(catalogue):
    """{"parts": {norm(name): [thumb, part icon]}, "relics": {era: thumb}} from the item list."""
    parts, relics = {}, {}
    sets = {name_of(it): _art_paths(it)[0] for it in catalogue if "set" in (it.get("tags") or ())}
    for it in catalogue:
        thumb, sub = _art_paths(it)
        if NO_PICTURE in thumb:                          # Nautilus, Sevagoth and Epitaph Prime's parts: only the set has one
            thumb = sets.get(name_of(it).partition(" Prime ")[0] + " Prime Set", "")
            thumb = "" if NO_PICTURE in thumb else thumb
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
    """Where asset `rel` is (or would be) saved. Always a PNG: Tk can't show WebP."""
    return os.path.join(IMAGE_DIR, re.sub(r"[^A-Za-z0-9._-]", "_", rel) + (".png" if rel.endswith(".webp") else ""))


class NoWebP(OSError):
    """This PC can't read WebP pictures (not Windows, or an old one without the codec)."""


def _guid(text):
    import uuid
    return (ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le)


def webp_to_png(path):
    """The WebP picture at `path` as a PNG. Raises NoWebP, or OSError for a broken picture."""
    return png(*picture_pixels(path))


def picture_pixels(path, size=None):
    """(width, height, its pixels, 4 bytes each) of a WebP, JPEG or PNG, read by Windows itself (its imaging component, WIC). size: make
    it so many pixels wide and high. Raises NoWebP where that can't be done, or OSError for a broken picture."""
    if os.name != "nt":
        raise NoWebP("only on Windows")
    from ctypes import wintypes
    ole, wic = ctypes.WinDLL("ole32"), ctypes.WinDLL("windowscodecs")
    ptr, uint = ctypes.c_void_p, wintypes.UINT
    ole.CoInitializeEx.argtypes, ole.CoInitializeEx.restype = (ptr, wintypes.DWORD), ctypes.c_long
    ole.CoCreateInstance.argtypes = (ptr, ptr, wintypes.DWORD, ptr, ptr)
    ole.CoCreateInstance.restype = wic.WICConvertBitmapSource.restype = ctypes.c_long
    wic.WICConvertBitmapSource.argtypes = (ptr, ptr, ptr)

    def check(result, what):
        if result < 0:
            code = result & 0xFFFFFFFF
            raise (NoWebP if code == 0x88982F50 else OSError)(f"{what}: 0x{code:08X}")     # 88982F50: no codec for it

    def call(obj, n, *args, types=()):                   # method n of a COM object
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ptr)))[0]
        return ctypes.WINFUNCTYPE(ctypes.c_long, ptr, *types)(table[n])(obj, *args)

    begun, made = ole.CoInitializeEx(None, 0) >= 0, []   # (below 0: this thread already has it, set up another way)
    try:
        def new(what, make):
            obj = ptr()
            check(make(ctypes.byref(obj)), what)
            made.append(obj)
            return obj
        factory = new("imaging", lambda out: ole.CoCreateInstance(_guid("cacaf262-9370-4615-a13b-9f5539da4c0a"), None, 1,
                                                                  _guid("ec5ec8a9-c395-4314-9c77-54d7a935ff70"), out))
        decoder = new("open", lambda out: call(factory, 3, path, None, 0x80000000, 0, out,       # CreateDecoderFromFilename, to read
                                               types=(ctypes.c_wchar_p, ptr, wintypes.DWORD, ctypes.c_int, ptr)))
        frame = new("frame", lambda out: call(decoder, 13, 0, out, types=(uint, ptr)))           # GetFrame
        in_rgba = lambda source: new("colors", lambda out: wic.WICConvertBitmapSource(_guid("f5c7ad2d-6a8d-43dd-a7a8-a29935261ae9"), source, out))
        rgba = in_rgba(frame)
        w, h = uint(), uint()
        check(call(rgba, 3, ctypes.byref(w), ctypes.byref(h), types=(ptr, ptr)), "size")         # GetSize
        if not 0 < w.value <= 2048 or not 0 < h.value <= 2048:
            raise OSError(f"size: {w.value}x{h.value}")
        if size:
            scaler = new("scaler", lambda out: call(factory, 11, out, types=(ptr,)))             # CreateBitmapScaler
            check(call(scaler, 8, rgba, size, size, 3 if size < w.value else 2, types=(ptr, uint, uint, ctypes.c_int)), "scale")    # (3: Fant, 2: cubic)
            rgba, w, h = in_rgba(scaler), uint(size), uint(size)      # (again: the scaler gives blue first, red last)
        pixels = (ctypes.c_ubyte * (w.value * h.value * 4))()
        check(call(rgba, 7, None, w.value * 4, len(pixels), pixels, types=(ptr, uint, uint, ptr)), "pixels")       # CopyPixels
        return w.value, h.value, bytes(pixels)
    finally:
        for obj in reversed(made):
            call(obj, 2)                                 # Release
        if begun:
            ole.CoUninitialize()


def fetch_image(rel):
    """Download asset `rel` into IMAGE_DIR once. Returns its path, or None if it couldn't be had."""
    path = image_file(rel)
    if os.path.exists(path):
        return path
    webp = rel.endswith(".webp")                         # (many mods, arcanes and newer items only have that)
    if not (rel.endswith(".png") or webp and not _art.get("no_webp")):
        return None
    try:
        data = http_bytes(ASSET_URL + rel, timeout=20)
    except Exception as e:  # noqa: BLE001 - offline, 404: no picture, nothing else breaks
        logger.info("no picture for %s: %s", rel, e)
        return None
    if not (data[:4] == b"RIFF" and data[8:12] == b"WEBP" if webp else data.startswith(b"\x89PNG")):
        return None
    tmp = path + ".tmp"
    try:
        os.makedirs(IMAGE_DIR, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        if webp:
            try:
                data = webp_to_png(tmp)
            except Exception as e:  # noqa: BLE001 - no picture, but the other ones still download
                if isinstance(e, NoWebP):                # none of them will work: don't download the rest
                    _art["no_webp"] = True
                logger.info("can't read the picture %s: %s", rel, e)
                os.remove(tmp)
                return None
            with open(tmp, "wb") as f:
                f.write(data)
        os.replace(tmp, path)
    except OSError as e:                                 # disk full, or a virus scanner has the file: the other ones still download
        logger.info("can't save the picture %s: %s", rel, e)
        return None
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
        until = _iso_ts(reply.get("expiry")) or None
        # what she sells after that, by the day each ends: [[epoch, ["limbo", "trinity"]], ...]; no names for the New Year one
        later = sorted([_iso_ts(i.get("expiry")), _pack_frames(i.get("uniqueName") or i.get("item") or "")] for i in reply.get("schedule") or []
                       if _iso_ts(i.get("expiry")) > (until or now) + DAY)
        data = {"refs": refs, "until": until, "later": later, "fetched": now}
        _write_json(RESURGENCE_FILE, data)
    except Exception as e:  # noqa: BLE001 - a missing Resurgence list must never stop a search
        logger.info("Resurgence list unavailable: %s", e)
        data = saved
    _resurgence = data if current(data) else {"refs": [], "until": None}
    return _resurgence


def short_day(ts):
    """'Jan 7'"""
    return time.strftime("%b %d", time.localtime(ts)).replace(" 0", " ")


def resurgence_until_text():
    """'Jan 7' - when Varzia's current relics leave."""
    until = _resurgence.get("until")
    return short_day(until) if until else ""


# What comes with each Warframe when Varzia sells it, warframe.market's names (PRIME_WAVES has the newer ones)
VARZIA_WITH = {
    "ash": "carrier vectis", "atlas": "dethcube tekko", "banshee": "euphona helios", "chroma": "gram rubico", "ember": "glaive sicarus",
    "equinox": "stradavar tipedo", "frost": "latron reaper", "hydroid": "ballistica nami_skyla", "limbo": "destreza pyrana", "loki": "bo wyrm",
    "mag": "boar dakra", "mesa": "akjagara redeemer", "mirage": "akbolto kogake", "nekros": "galatine tigris", "nova": "soma vasto",
    "nyx": "hikou scindo", "oberon": "silva_and_aegis sybaris", "rhino": "ankyros boltor", "saryn": "nikana spira", "trinity": "dual_kamas kavasa",
    "valkyr": "cernos venka", "vauban": "akstiletto fragor", "volt": "odonata", "wukong": "ninkondi zhuge", "zephyr": "kronen tiberon"}
# Rounds Varzia's own list doesn't name: (from, until, the Warframes). warframe.com/news/2027
VARZIA_PLAN = [("2027-01-07", "2027-02-04", "limbo trinity atlas vauban gauss grendel chroma zephyr")]


def _pack_frames(name):
    """'/Lotus/.../MPVNidusSarynPrimeDualPack' (or 'M P V Nidus Saryn Prime Dual Pack') -> ['nidus', 'saryn']; [] for 'LastChanceItemC'."""
    m = re.search(r"MPV(\w+?)Prime(?:Dual|Single)Pack", name.replace(" ", ""))
    return [w.lower() for w in re.findall(r"[A-Z][a-z]+", m[1])] if m else []


def varzia_next(now=None):
    """What Varzia sells after this: {"from", "until" (epoch), "frames": ["limbo", ...], "primes": {"limbo", "destreza", ...}}, None when that
    isn't known."""
    now = now or time.time()
    until = _resurgence.get("until") or 0
    start = until if until > now else now
    end, frames = next(((e, f) for e, f in _resurgence.get("later") or [] if e > start + DAY), (None, []))
    if not frames:
        for first, last, names in VARZIA_PLAN:
            first, last = _day_of(first) * DAY + 19 * 3600, _day_of(last) * DAY + 19 * 3600            # (2 PM in New York)
            if first > now and (until <= now or abs(first - until) < 3 * DAY):
                start, end, frames = until if until > now else first, end or last, names.split()
                break
    if not frames or not end or start <= now:            # (with nothing known about now, "next" has no start)
        return None
    waves = {names.split()[0]: names.split() for _out, _shut, names in PRIME_WAVES}
    primes = {k for f in frames for k in (waves.get(f) or [f, *VARZIA_WITH.get(f, "").split()])}
    return {"from": start, "until": end, "frames": frames, "primes": primes}


def varzia_soon(slug, vaulted, now=None):
    """varzia_next() when it's about this prime part or set, which nobody can farm until then; else None."""
    if vaulted is not True or "_prime_" not in slug:
        return None
    soon = varzia_next(now)
    return soon if soon and prime_key(slug) in soon["primes"] else None


# What that did to prices, 45 rounds since Nov 2022: from two weeks before she sells it to two weeks after that starts the set in the middle got
# 17% cheaper, the part 27%, and 87% of the sets and 84% of the parts got cheaper at all. Half a year later 2 in 3 were still under that price.
VARZIA_DROP = {True: 0.17, False: 0.27}      # is it a set: how much cheaper
# How much less such a part counts when you buy relics for it: less than that, since you can sell it before then or keep it until it's up again (d, Dec 24:
# "i dont want the upcoming varzia to tank the destreza, atlas, and limbo too much")
VARZIA_BUY = 0.1


def soon_signal(sig, soon, a_set):
    """sig (sell_signal) of something Varzia sells next: good to sell now, whatever its price did. "over": what waiting would likely cost."""
    if not sig or not soon or sig["usual"] is None:
        return sig
    return {**sig, "kind": "soon", "good": True, "top": True, "over": round((sig["usual"] + sig["over"]) * VARZIA_DROP[a_set], 1),
            "why": f"Varzia sells it from {short_day(soon['from'])}"}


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

@lru_cache(maxsize=1 << 15)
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


RARITIES = ("Rare", "Uncommon", "Common")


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


def all_vaulted(states):
    """One answer for what's made of these (a part's relics, a set's parts): False when you can still farm one of them, RESURGENCE
    when Varzia sells one right now, None when nothing is known."""
    known = [v for v in states if v is not None]
    return None if not known else False if False in known else RESURGENCE if RESURGENCE in known else True


def part_vaulted(relics, item=None):
    """
    Is a prime part vaulted? True when none of the relics containing it still drop, False when at least
    one does, None when no relic was found. warframe.market only reliably flags relics as vaulted (not
    parts), so this is worked out from the relics; its own flag is used only if no relic matched.
    """
    found = all_vaulted(r["vaulted"] for r in relics)
    if found is not None:
        return found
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


THIN_NOTE = (f"* = less than {MIN_SELLERS} sellers online (or {MIN_BUYERS} buyers), so don't trust that price too much.\n↓ = lowered to what the "
             "part is really worth: the set's price minus its other parts (sellers are asking more, but the whole set costs about that)")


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
TREND_SALES = 5         # sales in the last week it takes to say how a price moves
STEADY_FORMAT = 5    # 2: + trend; 3: + price drops / jumps (shift) and the 30-day average (outlook);
                     # 4: + new primes (released); 5: joke prices of things that hardly sell don't count.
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
    if steady and week < TREND_SALES:    # next to no sales: one joke price (124p for a 2p mod) mustn't make it
        usual = [d["median"] for d in days if d.get("median") is not None and now - _iso_ts(d.get("datetime")) <= 30 * DAY]
        if len(usual) >= 3 and steady > 2 * statistics.median(usual) + 5:
            steady = round(statistics.median(usual), 1)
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


def outlook(entry, vaulted=None, soon=None):
    """
    What a part's price is likely to do next, from its saved Steady price: (short text, explanation, kind).
    kind: 'soon', 'resurgence', 'new', 'drop', 'jump', 'falling', 'high', 'steady' or '' (not known).
    Varzia (Prime Resurgence) first: that's the one big, dated thing ahead. Then a recent shift (a new
    level), then how far it is from its 30-day average - with how often that meant something (see above).
    soon: varzia_soon.
    """
    e = entry or {}
    if soon and e.get("steady"):
        start = short_day(soon["from"])
        return (f"↓ Varzia from {start}", f"Varzia sells it from {start} to {short_day(soon['until'])}. Parts usually get about "
                                            f"{VARZIA_DROP[False]:.0%} cheaper then, so sell your spares before that.", "soon")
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


@lru_cache(maxsize=1 << 12)                              # (the days in an item's prices are the same ones for every item)
def _iso_ts(text):
    """A date as warframe.market writes it, or only a day (_day_name): without a time zone it's UTC."""
    from datetime import datetime, timezone
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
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
    if entry.get("file_day") and _daily_newest["day"] and 0 <= now - _daily_newest["ts"] < DAILY_RETRY:
        return entry["file_day"] >= _daily_newest["day"]       # from the daily file: current until there's a newer one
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
                cache[item["slug"]] = {**old, "ts_steady": time.time(), "file_day": reply.get("file_day"), **got}
                if not split or "#" not in history_key(item):    # (split: Sets, and the parts on Prime Parts > Mine)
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
                try:                                     # (first: App._warm reads on a thread, and missing() needs both)
                    self._checked = dict(db.execute("SELECT slug, ts FROM checked WHERE platform = ?", (self.platform,)))
                except sqlite3.Error:                    # a history from before 'checked' was added
                    pass
                for key in new:
                    self._days[key] = db.execute(
                        "SELECT day, avg, median, volume FROM daily WHERE platform = ? AND slug = ? ORDER BY day",
                        (self.platform, key)).fetchall()
            finally:
                db.close()
        except sqlite3.Error as e:                       # locked by a long write: no prices this time
            logger.info("price history for trades: %s", e)

    def load(self, items):
        """Read the days of all these [(item, rank)] at once, a lot quicker than one by one."""
        self._read([history_key(item, rank) for item, rank in items])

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
    others = archive_others(catalogue)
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
            n_items = import_archive_day(data, slugs)
            if round(_iso_ts(day) // DAY) % 7 == WEEK_DAY:
                n_items += import_archive_week(data, others)
            note = f"{n_items} items" + ("" if downloaded else " (archive)")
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
_daily_newest = {"day": None, "ts": 0.0}       # the newest day the daily file has, and when that was last looked at
DAILY_GETTING = "Getting today's prices..."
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


@lru_cache(maxsize=1 << 12)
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


def daily_here(platform, now=None):
    """Is the day's file on this PC, and new enough? Never downloads."""
    if platform != "pc" or not os.path.exists(DAILY_DB):
        return False
    try:
        db = _daily_db()
        try:
            newest = db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0
        finally:
            db.close()
    except sqlite3.Error:
        return False
    return newest >= daily_wanted(now) - DAILY_LATE


def daily_newest(platform, stop=None):
    """The newest day (days since 1970) the prices from the daily file have, None without one. Downloads a newer one first."""
    return _daily_newest["day"] if daily_ready(platform, stop) else None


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
                        daily_say["to"](DAILY_GETTING)
                    got = _daily_download(db)
                    logger.info("daily prices: %s, newest day %s", "file from GitHub" if got else "nothing new on GitHub",
                                _day_name(newest()))
                    if newest() < last:
                        _daily_failed["ts"] = now
                    if got and daily_say["to"]:
                        daily_say["to"]("Got today's prices.")
                ready = newest() >= last - DAILY_LATE
                _daily_newest.update(day=newest() if ready else None, ts=now)
                return ready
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
                    daily_say["to"](DAILY_GETTING)
                for k, day in enumerate(missing):
                    if stop is not None and stop.is_set():
                        raise Stopped
                    if k and day in load:
                        time.sleep(1)                                # be gentle: a community-run host
                    try:
                        there = _daily_add(db, day)
                    except ValueError as e:
                        if day == last:
                            raise
                        logger.warning("daily prices: %s", e)        # an older day that's cut off can't hold up the newest one
                        continue
                    if not there:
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


def _daily_sales(db, item, first=0):
    """An item's sales from day `first` on, as warframe.market's /statistics has them."""
    return [{"datetime": f"{_day_name(r[0])}T00:00:00.000+00:00", **{c: v for c, v in zip(_DAILY_COLS, r[1:]) if v is not None}}
            for r in db.execute(f"SELECT day, {', '.join(_DAILY_COLS)} FROM sales WHERE item = ? AND day >= ? ORDER BY day, n",
                                (item, first))]


def item_history(platform, item, rank=0):
    """[(day start epoch, 7-day avg, median, sales)] of a set, or a mod or arcane at this rank, oldest first: what's saved (a mod's
    or arcane's: one day a week), plus the 90 days of the last daily file. Only reads this PC."""
    key = history_key(item, rank)
    days = {day * DAY: list(point) for day, point in price_weeks(key).items()} if platform == "pc" else {}
    days.update({day: point for day, *point in price_history(platform, key)})
    if platform == "pc" and item.get("id") and os.path.exists(DAILY_DB):
        try:
            db = sqlite3.connect(DAILY_DB, timeout=2)
            try:
                rows = _daily_sales(db, item["id"])
            finally:
                db.close()
            got = _history_by_key(item, {"statistics_closed": {"90days": rows}}).get(key) or {}
            days.update({day * DAY: point[:3] for day, point in got.items()})
        except sqlite3.Error as e:                       # a new file is being saved, or there's none yet
            logger.info("daily prices for %s: %s", item["slug"], e)
    return [(day, *point) for day, point in sorted(days.items())]


def parts_history(platform, parts):
    """[(day start epoch, plat)]: what a set's parts went for together, on the days all of them have a price no older than
    STEADY_MAX_AGE. parts: [(item, how many it takes)]."""
    lines = [(need, {t: avg for t, avg, _med, _n in item_history(platform, item)}) for item, need in parts]
    if not lines or not all(days for _need, days in lines):
        return []
    out, last = [], [None] * len(lines)
    for t in sorted(set().union(*(days for _need, days in lines))):
        last = [(t, days[t]) if t in days else was for (_need, days), was in zip(lines, last)]
        if all(was and t - was[0] <= STEADY_MAX_AGE * DAY for was in last):
            out.append((t, round(sum(need * was[1] for (need, _days), was in zip(lines, last)), 1)))
    return out


# ---------- prices in 3 and 6 months ----------
# d, Dec 23: "is there any way we could have like a long term prediction of prices?" A prime's price follows its life: it falls after its
# release, climbs once it's vaulted, and is low while Varzia has it. LONG_TERM says how that went for the primes before it. Where fewer than
# LONG_SURE of them went the same way nothing is guessed. Made and tested by tools/check_long_term.py, from Reliquary's own history.

# (released, vaulted, its primes): warframe.market's names, from Warframe's wiki. What comes after these is noticed by track_primes.
PRIME_WAVES = [
    ("2019-12-17", "2021-12-15", "ivara aksomati baza"),
    ("2020-03-31", "2022-03-28", "titania corinth pangolin"),
    ("2020-07-14", "2022-07-16", "inaros karyst panthera"),
    ("2020-10-27", "2022-10-05", "nezha guandao zakti"),
    ("2021-02-23", "2022-12-14", "octavia pandero tenora"),
    ("2021-05-25", "2023-03-15", "gara astilla volnus"),
    ("2021-09-08", "2023-07-27", "nidus magnus strun"),
    ("2021-12-15", "2023-10-18", "harrow knell scourge"),
    ("2022-03-28", "2024-01-17", "garuda corvas nagantaka"),
    ("2022-07-16", "2024-05-01", "khora dual_keres hystrix"),
    ("2022-10-05", "2024-08-21", "revenant phantasma tatsu"),
    ("2022-12-14", "2024-11-13", "baruuk afuris cobra_and_crane"),
    ("2023-03-15", "2025-02-12", "hildryn larkspur shade"),
    ("2023-07-27", "2025-05-21", "wisp fulmin gunsen"),
    ("2023-10-18", "2025-08-26", "grendel masseter zylok"),
    ("2024-01-17", "2025-12-10", "gauss acceltra akarius"),
    ("2024-05-01", "2026-04-08", "protea okina velox"),
    ("2024-08-21", "2026-06-17", "sevagoth epitaph nautilus"),
    ("2024-11-13", "2026-09-23", "xaku quassus trumna"),
    ("2025-02-12", "2026-12-09", "lavos cedo dual_zoren"),
    ("2025-05-21", None, "yareli daikyu kompressa"),
    ("2025-08-26", None, "caliban vadarya venato"),
    ("2025-12-10", None, "gyre alternox kestrel"),
    ("2026-04-08", None, "voruna perigale sarofang"),
    ("2026-06-17", None, "styanax afentis athodai"),
    ("2026-09-23", None, "citrine corufell steflos"),
    ("2026-12-09", None, "kullervo rauta vitrica"),
]
VARZIA_LEFT = {"protea": "2026-10-29", "okina": "2026-10-29", "velox": "2026-10-29"}      # when Varzia stopped selling them the first time
PRIME_DATES_FILE = os.path.join(HERE, "reliquary_prime_dates.json")
LONG_AHEAD = (90, 180)   # days
LONG_MIN = 8             # plat: what's cheaper moves by a plat or two for no reason
LONG_SURE = 0.82         # how many of the earlier ones have to have gone the same way
LONG_NOTICE = 14         # days: Reliquary wasn't opened for longer than this, so nobody knows which day something was vaulted
DUE_FROM, DUE_TO = 540, 700      # days since release: primes were vaulted after 655 to 732
VARZIA_FIRST = 400       # days since it was vaulted: Varzia has it for the first time
VARZIA_ENDS = 21         # days before Varzia stops selling something that its price after that is guessed
# {(is it a set, stage, days ahead): [(until this day of the stage, low, middle, high)]}: the price then / the price now. 8 in 10 were from
# low to high.
LONG_TERM = {
    (True, "new", 90): [(14, 0.3, 0.4, 0.51), (30, 0.44, 0.53, 0.68), (60, 0.5, 0.64, 0.84), (90, 0.52, 0.75, 0.97),
        (150, 0.6, 0.79, 0.99), (240, 0.63, 0.79, 1.0), (330, 0.7, 0.86, 1.04)],
    (True, "new", 180): [(14, 0.22, 0.32, 0.42), (30, 0.31, 0.43, 0.57), (60, 0.37, 0.52, 0.67), (90, 0.4, 0.58, 0.73),
        (150, 0.49, 0.64, 0.84), (240, 0.52, 0.69, 0.86), (330, 0.6, 0.78, 0.97)],
    (True, "due", 90): [(620, None, None, None), (700, 1.02, 1.24, 1.61)],
    (True, "due", 180): [(620, 1.01, 1.34, 1.74), (700, 1.22, 1.5, 1.85)],
    (True, "vaulted", 90): [(15, 1.13, 1.36, 1.66), (30, 1.11, 1.33, 1.52), (45, 1.09, 1.27, 1.46), (60, 0.97, 1.21, 1.39),
        (75, 0.95, 1.18, 1.38)],
    (True, "vaulted", 180): [(15, 1.13, 1.51, 1.88), (30, 1.12, 1.45, 1.75), (45, 1.07, 1.35, 1.65), (60, 1.0, 1.31, 1.58),
        (75, 1.03, 1.24, 1.51), (90, 1.03, 1.21, 1.49), (120, 0.96, 1.15, 1.41)],
    (True, "varzia", 90): [(0, 0.98, 1.16, 1.39), (15, 1.04, 1.22, 1.44), (30, 1.04, 1.17, 1.31), (45, 1.01, 1.13, 1.3),
        (60, 0.99, 1.1, 1.24)],
    (True, "varzia", 180): [(0, 1.03, 1.21, 1.5), (15, 1.02, 1.27, 1.52), (30, 1.04, 1.27, 1.51), (45, 1.04, 1.24, 1.44),
        (60, 1.03, 1.18, 1.36), (90, 1.02, 1.16, 1.38)],
    (False, "new", 90): [(14, 0.26, 0.39, 0.57), (30, 0.39, 0.54, 0.76), (60, 0.42, 0.68, 0.94), (90, 0.48, 0.79, 1.1)],
    (False, "new", 180): [(14, 0.19, 0.32, 0.49), (30, 0.29, 0.45, 0.7), (60, 0.34, 0.58, 0.89), (90, 0.37, 0.64, 1.03),
        (150, 0.4, 0.74, 1.13)],
    (False, "due", 180): [(620, None, None, None), (700, 0.98, 1.33, 1.88)],
    (False, "vaulted", 90): [(15, 0.96, 1.25, 1.65), (30, 1.01, 1.21, 1.5), (45, 0.98, 1.17, 1.43)],
    (False, "varzia", 90): [(0, 0.9, 1.27, 1.71), (15, 0.96, 1.29, 1.7), (30, 0.96, 1.16, 1.55), (45, 1.01, 1.17, 1.44),
        (60, 1.0, 1.12, 1.26)],
    (False, "varzia", 180): [(0, 0.96, 1.37, 1.88), (15, 0.94, 1.31, 1.85), (30, 0.98, 1.25, 1.75), (45, 0.99, 1.27, 1.6),
        (60, 1.01, 1.22, 1.45), (90, 0.95, 1.17, 1.47)],
}


def prime_key(slug):
    """'dual_keres_prime_blade' -> 'dual_keres'; None for what isn't a prime."""
    return slug.partition("_prime_")[0] if "_prime_" in slug else None


def _day_of(date):
    """'2026-12-09' -> days since 1970."""
    from datetime import date as day
    return day.fromisoformat(date).toordinal() - 719163


def load_prime_dates():
    """{"released" / "vaulted" / "left" (Varzia): {prime: day}, "seen": {prime: how it was last time}, "day": when}: PRIME_WAVES with what
    track_primes noticed since."""
    saved = _read_json(PRIME_DATES_FILE, {})
    out = {"released": {}, "vaulted": {}, "left": {k: _day_of(d) for k, d in VARZIA_LEFT.items()}}
    for released, vaulted, names in PRIME_WAVES:
        for k in names.split():
            out["released"][k] = _day_of(released)
            if vaulted:
                out["vaulted"][k] = _day_of(vaulted)
    for key in ("released", "vaulted"):
        out[key] = {**(saved.get(key) or {}), **out[key]}                 # (the list above is right to the day)
    for k, d in (saved.get("left") or {}).items():
        out["left"][k] = max(d, out["left"].get(k, 0))
    return {**out, "seen": saved.get("seen") or {}, "day": saved.get("day") or 0}


def track_primes(vaulted, cache=None, now=None):
    """Notices what PRIME_WAVES can't know yet: a prime that came out, was vaulted, or that Varzia stopped selling since last time.
    vaulted: inv_vaulted's; cache: the saved prices, which know when a new prime first sold. Returns load_prime_dates()."""
    today = int((now or time.time()) // DAY)
    dates, state = load_prime_dates(), {}
    for slug, v in vaulted.items():
        if slug.endswith("_prime_set") and v is not None:
            state[prime_key(slug)] = v
    fresh, saved = today - dates["day"] <= LONG_NOTICE, _read_json(PRIME_DATES_FILE, {})
    new = {key: dict(saved.get(key) or {}) for key in ("released", "vaulted", "left")}
    until = _resurgence.get("until")
    for k, v in state.items():
        was = dates["seen"].get(k)
        if v is True and was is False and fresh and k not in dates["vaulted"]:
            new["vaulted"][k] = today
        if v != RESURGENCE and str(was).startswith(RESURGENCE):                 # "resurgence 20820": the day it was to end
            end = int(str(was).split()[-1])
            if end <= today + 1:                         # (else the list of what she sells just couldn't be read)
                new["left"][k] = end
        out = (cache or {}).get(f"{k}_prime_set") or {}
        if out.get("released") and k not in dates["released"]:
            new["released"][k] = int(out["released"] // DAY)
    seen = dict(dates["seen"])
    for k, v in state.items():
        if v == RESURGENCE:
            seen[k] = f"{RESURGENCE} {int((until or 0) // DAY)}"
        elif not (str(seen.get(k)).startswith(RESURGENCE) and int(str(seen[k]).split()[-1]) > today + 1):
            seen[k] = v
    if state and (new != {key: saved.get(key) or {} for key in new} or seen != dates["seen"] or today != dates["day"]):
        _write_json(PRIME_DATES_FILE, {**new, "seen": seen, "day": today})
        dates = load_prime_dates()
    return dates


def prime_stage(key, vaulted, dates, today):
    """Where a prime is in its life: (stage, day of it), or None when that says nothing about its price. "varzia" counts from the day Varzia
    stops selling it for the first time, under 0 before that. (Later times didn't say enough: 66 to 78% went up.)"""
    out, shut, left = (dates[k].get(key) for k in ("released", "vaulted", "left"))
    if vaulted == RESURGENCE:
        left = int((_resurgence.get("until") or 0) // DAY)
        if not 0 <= left - today <= VARZIA_ENDS:
            return None
    if vaulted and shut and left:
        return ("varzia", today - left) if left - shut < VARZIA_FIRST else None
    if vaulted:
        return ("vaulted", today - shut) if shut and today >= shut else None
    if vaulted is False and out and not shut:
        age = today - out
        return ("due", age) if DUE_FROM <= age <= DUE_TO else ("new", age) if 0 <= age < DUE_FROM else None
    return None


def _month_part(day):
    """'late March'"""
    t = time.gmtime(day * DAY)
    return f"{'early' if t.tm_mday <= 10 else 'mid' if t.tm_mday <= 20 else 'late'} {time.strftime('%B', t)}"


LONG_WHY = {
    "new": ("released {when}", "New primes keep getting cheaper for most of their first year."),
    "due": ("released {when}, probably vaulted soon", "Primes get vaulted about 22 months after they come out, and go up after that. Nobody knows the "
                                                    "exact day until Warframe says it."),
    "vaulted": ("vaulted {when}", "Prices go up for the first few months after that. If Varzia sells it before then, it'll be less."),
    "varzia": ("Varzia {stops} selling it {when}", "Prices usually come back up after she sells something for the first time."),
}


def long_term(slug, price, vaulted, dates, now=None):
    """What a prime part or set may go for in 3 and 6 months, from what earlier ones did at the same point of their life:
    {"ahead": {90: {"price", "low", "high", "when"} or None, 180: ...}, "why", "more"}; "ahead" None where it can't be told. None: not a prime."""
    key = prime_key(slug)
    if key is None or not price:
        return None
    a_set, today = slug.endswith("_set"), int((now or time.time()) // DAY)
    soon = varzia_soon(slug, vaulted, now)
    if soon:
        return {"ahead": dict.fromkeys(LONG_AHEAD), "why": f"Varzia sells it from {short_day(soon['from'])}",
                "more": f"{'Sets' if a_set else 'Parts'} usually get about {VARZIA_DROP[a_set]:.0%} cheaper then."}
    at, ahead = prime_stage(key, vaulted, dates, today), {}
    for h in LONG_AHEAD:
        cells = LONG_TERM.get((a_set, at[0], h)) if at and price >= LONG_MIN else None
        cell = next((c for c in cells or () if at[1] < c[0]), None)
        ahead[h] = cell and cell[1] and {"price": round(price * cell[2]), "low": round(price * cell[1]), "high": round(price * cell[3]),
                                         "when": _month_part(today + h)} or None
    if not any(ahead.values()):
        return {"ahead": ahead, "why": "", "more": f"Too cheap to tell. Prices under {LONG_MIN}p jump around for no reason." if price < LONG_MIN else
                "Older primes at this point didn't all go the same way, so it can't guess."}
    stage, day = at
    why, more = LONG_WHY[stage]
    when = time.strftime("%b %d", time.gmtime((today - day) * DAY)).replace(" 0", " ")
    if day > 330:
        when += time.strftime(" %Y", time.gmtime((today - day) * DAY))
    return {"ahead": ahead, "why": why.format(when=when, stops="stops" if day < 0 else "stopped"), "more": more}


def long_lines(guess):
    """What long_term says, a line for each: 'About 36p by late March (30 to 44p)'."""
    ahead = guess["ahead"]
    if not any(ahead.values()):
        return ["In 3 and 6 months: can't tell"]
    return [f"About {g['price']}p by {g['when']} ({g['low']} to {g['high']}p)" if g else f"In {round(h / 30)} months: can't tell" for h, g in ahead.items()]


def long_cell(guess, price):
    """The In 6 months column: (its text, what it's sorted by: the change in %)."""
    g = guess and guess["ahead"][LONG_AHEAD[-1]]
    if not g:
        return "can't tell" if guess else "", float("-inf")
    pct = round((g["price"] / price - 1) * 100)
    return f"{g['price']}p ({pct:+d}%)", pct


# How the projected prices turned out. d, Dec 24, on saving each one, so the app can later show how close it was: "yes"

PROJECTIONS_FILE = os.path.join(HERE, "reliquary_projections.json")
PROJECT_EVERY = 28       # days: one that says the same isn't saved again before that
PROJECT_FRESH = 3        # days: older prices say nothing about today


def load_projections():
    """[{"slug", "day" (saved on), "days" (90 or 180 ahead), "price" (then), "guess", "low", "high", "why", "real" (what it came to, None before)}],
    the oldest first. None when there is a file that can't be read right now."""
    got = _read_json(PROJECTIONS_FILE, None)
    return got["rows"] if got else None if os.path.exists(PROJECTIONS_FILE) else []


def save_projections(catalogue, relic_data, cache, now=None):
    """Saves what long_term says today for every prime part and set, and what earlier ones came to. PC only. How many of both there were.
    For a working thread, right after the prices were checked."""
    now = now or time.time()
    today, rows = int(now // DAY), load_projections()
    if rows is None:                                     # (saving now would wipe out all of them)
        return 0
    changed = 0
    for r in rows:
        if r["real"] is None and today >= r["day"] + r["days"] + 2:              # (a day's prices come in a day or two later)
            r["real"] = _price_around(r["slug"], r["day"] + r["days"])
            changed += r["real"] is not None
    vaulted = inv_vaulted(catalogue, relic_data)
    dates, last = track_primes(vaulted, cache, now), {(r["slug"], r["days"]): r for r in rows}
    for slug, v in vaulted.items():
        e = cache.get(slug) or {}
        guess = long_term(slug, e.get("steady"), v, dates, now) if now - (e.get("ts_steady") or 0) < PROJECT_FRESH * DAY else None
        for days, g in (guess or {"ahead": {}})["ahead"].items():
            old = last.get((slug, days))
            if g and not (old and today - old["day"] < PROJECT_EVERY and (old["guess"] > old["price"]) == (g["price"] > e["steady"])):
                rows.append({"slug": slug, "day": today, "days": days, "price": e["steady"], "guess": g["price"], "low": g["low"], "high": g["high"],
                             "why": guess["why"], "real": None})
                changed += 1
    if changed:
        _write_json(PROJECTIONS_FILE, {"rows": rows})
    return changed


def _price_around(slug, day):
    """The saved 7-day average of the day nearest to this one, up to 3 days before or a week after it; None without one."""
    days = {}
    for path, sql in ((PRICE_WEEKS_DB, "SELECT day, avg FROM weeks WHERE slug = ? AND day BETWEEN ? AND ?"),
                      (PRICE_HISTORY_DB, "SELECT day, avg FROM daily WHERE platform = 'pc' AND slug = ? AND day BETWEEN ? AND ?")):
        if os.path.exists(path):
            db = sqlite3.connect(path, timeout=10)
            try:
                days.update((d, p) for d, p in db.execute(sql, (slug, day - 3, day + 7)) if p)
            except sqlite3.Error as e:                   # locked by a long write: next time
                logger.info("projections: %s", e)
            finally:
                db.close()
    return days[min(days, key=lambda d: (abs(d - day), d))] if days else None


def projection_went(r):
    """How one turned out: (how far off it was in %, did the price go the way it said, did it end in the likely range); None before that."""
    if r["real"] is None:
        return None
    return round(abs(r["real"] / r["guess"] - 1) * 100), (r["real"] - r["price"]) * (r["guess"] - r["price"]) > 0, r["low"] <= round(r["real"]) <= r["high"]


def projections_say(rows):
    """All of them in a line."""
    went = [w for w in map(projection_went, rows) if w]
    if went:
        return (f"{len(went)} projected price{'s' if len(went) > 1 else ''} came due, usually about {round(statistics.median(w[0] for w in went))}% "
                f"off. {sum(w[1] for w in went)} went the way it said, {sum(w[2] for w in went)} ended up in the likely range.")
    if not rows:
        return "No projected prices saved yet. Press Check prices."
    return ("No results yet. The first ones come due on "
            f"{time.strftime('%b %d', time.gmtime(min(r['day'] + r['days'] for r in rows) * DAY)).replace(' 0', ' ')}.")


# ---------- good to sell now ----------
# d, Dec 23: "I'd also like to know what's good to sell now". A price is compared with the same item's own past (sell_signal). How well
# that did, on Reliquary's own history from Sep 2021 to Sep 2026, things worth 10p+ that sell 10+ a week: tools/check_sell_rule.py.
# Relics have a rule of their own: warframe.market's 7-day average mixes their refinements (one Radiant sold at 179p made an Intact one
# "40p"), so theirs is the middle sale of Intact ones over two weeks.

PRICE_WEEKS_DB = os.path.join(HERE, "reliquary_price_weeks.db")      # one day a week of every item but relics, for good
WEEK_DAY = 5             # which day (days since 1970, % 7): Tuesdays
SELL_MIN = 10            # plat: what it has to go for, or six relics together
SELL_SALES = 10          # sold in a week, at that rank
SELL_UP = 1.15           # this much over its usual price (the middle one of the last year)...
SELL_NEAR = 0.95         # ...and no further than this from the year's highest
SELL_LOW = 0.85          # under this share of its usual price: low now
SELL_UP_RIVEN = SELL_UP_RELIC = 1.3
SELL_RELIC_SALES = 20    # relics: sold in two weeks...
SELL_RELIC_DAYS = 3      # ...on this many days, or it's one person who bought a pile
SELL_NEW_DAYS = 56       # something that came out this recently and is getting cheaper
SELL_PEAK_DAYS = 30      # it was dearer this recently: past its top


def _weeks_db():
    db = sqlite3.connect(PRICE_WEEKS_DB, timeout=60)
    db.execute("CREATE TABLE IF NOT EXISTS weeks (slug TEXT, day INTEGER, avg REAL, median REAL, volume INTEGER, "
               "PRIMARY KEY (slug, day)) WITHOUT ROWID")             # slug: a history_key ('serration#10')
    db.execute("CREATE TABLE IF NOT EXISTS kept (day INTEGER)")       # the newest day keep_weeks has looked at
    return db


def _save_weeks(new, kept=None):
    """Save {history_key: {day: (avg, median, sales, ...)}}."""
    db = _weeks_db()
    try:
        with db:
            db.executemany("INSERT OR REPLACE INTO weeks VALUES (?, ?, ?, ?, ?)",
                           [(key, day, *point[:3]) for key, days in new.items() for day, point in days.items()])
            if kept:
                db.execute("DELETE FROM kept")
                db.execute("INSERT INTO kept VALUES (?)", (kept,))
    finally:
        db.close()


def price_weeks(key):
    """{day: (7-day avg, median, sales)}: one day a week, for good."""
    if not os.path.exists(PRICE_WEEKS_DB):
        return {}
    try:
        db = sqlite3.connect(PRICE_WEEKS_DB, timeout=10)
        try:
            return {d: (a, m, v) for d, a, m, v in db.execute("SELECT day, avg, median, volume FROM weeks WHERE slug = ?", (key,))}
        finally:
            db.close()
    except sqlite3.Error as e:
        logger.info("weekly prices for %s: %s", key, e)
        return {}


def archive_others(catalogue):
    """{norm(name): item} of what the archive has and archive_slugs leaves out: mods, arcanes, sets that aren't prime..."""
    known = set(archive_slugs(catalogue).values())
    return {norm(name_of(it)): it for it in catalogue if it["slug"] not in known}


def import_archive_week(data, items):
    """Put one relics.run day in PRICE_WEEKS_DB. items: archive_others. Returns how many."""
    new = {}
    for name, rows in (data or {}).items():
        item = items.get(norm(name))
        if item and isinstance(rows, list):
            rows = [r for r in rows if r.get("order_type", "closed") == "closed"]
            new.update({k: days for k, days in _history_by_key(item, {"statistics_closed": {"90days": rows}}).items() if days})
    _save_weeks(new)
    return len(new)


def keep_weeks(catalogue):
    """The daily file only has 90 days: keep one day a week of everything, and relics' days, so their past grows.
    Does nothing when there's no newer file. For a working thread."""
    if not os.path.exists(DAILY_DB):
        return
    db = _weeks_db()
    try:
        kept = (db.execute("SELECT day FROM kept").fetchone() or (0,))[0]
    finally:
        db.close()
    db = sqlite3.connect(DAILY_DB, timeout=10)
    try:
        newest = db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0
        if newest <= kept:
            return
        by_id, weeks, relics = {it["id"]: it for it in catalogue if it.get("id")}, {}, {}
        for item, *row in db.execute(f"SELECT item, day, {', '.join(_DAILY_COLS)} FROM sales WHERE day > ?", (kept,)):
            it = by_id.get(item)
            relic = it is not None and "relic" in (it.get("tags") or [])
            if it is None or not relic and row[0] % 7 != WEEK_DAY:
                continue
            (relics if relic else weeks).setdefault(it["slug"], (it, []))[1].append(
                {"datetime": _day_name(row[0]), **dict(zip(_DAILY_COLS, row[1:]))})
    finally:
        db.close()
    got = lambda kinds: {k: days for it, rows in kinds.values()
                         for k, days in _history_by_key(it, {"statistics_closed": {"90days": rows}}).items() if days}
    record_price_history("pc", got(relics))
    _save_weeks(got(weeks), newest)


def span_text(days):
    """'5 years' / 'a year' / '7 months' / '40 days'."""
    return f"{days // 365} years" if days >= 730 else "a year" if days >= 365 else f"{days // 30} months" if days >= 60 else f"{days} days"


def _high_text(price, usual, seen, always):
    """Where a high price stands among all the days before it: (why, is it at its top, how far it's down from its top of the last weeks, that top
    when "why" is about it).
    seen: [(days ago, price)], always: they go back to when it was first sold. In whole plat, as the graph and the card show it.
    d's Auger Strike, Dec 23: it said "highest in a year" at 27p, 12 days after it went for 34p. And Dec 25, about "down from 34p": "it's saying good to
    sell now, but price is down from 34p"."""
    plat, oldest = int(price + 0.5), max(ago for ago, _p in seen)
    since = lambda least: min((ago for ago, p in seen if int(p + 0.5) > plat and p > least), default=None)
    peak = max((p for ago, p in seen if ago <= SELL_PEAK_DAYS), default=price)
    top, down = int(peak + 0.5) <= plat, 1 - price / max(peak, price)
    last, near, was = since(0), since(price / SELL_NEAR), None
    if last is None and always:
        why = "all-time high"
    elif (last or oldest) >= 60:
        why = f"highest in {span_text(last or oldest)}"
    elif near is None and always:
        why = "near its all-time high"
    elif (near or oldest) >= 60:
        days = near or oldest
        why = f"near its {f'{days // 365}-year' if days >= 365 else f'{days // 30}-month'} high"
    elif down > 1 - SELL_NEAR:
        was = int(peak + 0.5)
        why = f"still {_one_plat(price - usual)}p over usual, was {was}p"
    else:
        why = ""
    return why, top, down, was


def _one_plat(plat):
    """At least 1p."""
    return max(1, int(plat + 0.5))


def sell_signal(past, price, first=None, step=7, up=SELL_UP, seen=None, a_set=False):
    """
    How a price compares with the item's own past. past: {how many times `step` days ago: price then}, without the last two weeks.
    first: how many days ago it was first sold, when what's saved goes back further than that (so then it's all of its past).
    seen: [(days ago, price)], every day there is up to yesterday, for what it says about them (None: past).
    {"kind": "high" (sell), "low" or "", "good", "top": at its highest of the last weeks, "over": plat over the usual price, "usual", "pct",
    "why", "peak": what it went for in the last weeks, when "why" is about that}, None if there's too little.
    """
    year = sorted(p for k, p in past.items() if k * step <= 371)
    if not price or len(year) < 8:
        return None
    usual = statistics.median(year)
    if usual <= 0:
        return None
    pct, most = round((price / usual - 1) * 100), year[-1 - len(year) // 20]         # (not one odd week)
    high = price >= up * usual and price >= SELL_NEAR * most
    kind = "high" if high else "low" if price <= SELL_LOW * usual else ""
    why, top, was = f"{abs(pct)}% {'over' if pct > 0 else 'under'} usual" if pct else "its usual price", False, None
    if high:
        text, top, down, was = _high_text(price, usual, seen or [(k * step, p) for k, p in past.items()], first)
        why = text or why
        if a_set and down > 1 - SELL_NEAR:               # a set that's past its top got cheaper no more often than any other
            high, kind = False, ""
    return {"kind": kind, "good": high, "top": top, "over": round(price - usual, 1), "usual": round(usual, 1), "pct": pct, "why": why, "peak": was}


def _middle_sale(rows):
    """The price in the middle of all sales: [(price, how many)]."""
    left = sum(n for _p, n in rows) / 2
    for p, n in sorted(rows):
        left -= n
        if left <= 0:
            return p


def _in_steps(points, last, step, middle):
    """{how many times `step` days before `last`: middle(points then)}, without the last two weeks."""
    steps = {}
    for day, *point in points:
        if last - day >= 14:
            steps.setdefault((last - day) // step, []).append(point)
    return {k: middle(rows) for k, rows in steps.items()}


def _year_line(points, price, last):
    """[(how many days ago, what it went for that week)] of the last year, oldest first, and now at the end: the small graph on Today."""
    weeks = {}
    for day, p, _n in points:
        if last - day < 53 * 7:
            weeks.setdefault((last - day) // 7, []).append(p)
    return [*((k * 7 + 3, statistics.median(weeks[k])) for k in sorted(weeks, reverse=True)), (0, price)]


def _sell_of_item(points, price, last, start, a_set=False, least=SELL_MIN):
    """sell_signal of a set, part, mod... with "line" (_year_line's). points: [(day, 7-day avg, sales)], oldest first. last: today, start: how far back it could go."""
    week = [(d, n) for d, _p, n in points if last - 7 < d <= last]
    if not price or price < least or sum(n for _d, n in week) < SELL_SALES:
        return None
    first, age = points[0][0], last - points[0][0]
    if first - start > 14 and 4 <= age <= SELL_NEW_DAYS:              # it came out not long ago
        before = [p for d, p, _n in points if (age // 2 if age < 14 else 7) <= last - d <= 14]
        if sum(last - d <= 14 for d, _p, _n in points) < min(age, 10) or not before or price > 0.95 * statistics.median(before):
            return None
        return {"kind": "new", "good": True, "top": True, "over": round(price * 0.2, 1), "usual": None, "pct": None, "why": "new and getting cheaper",
                "line": _year_line(points, price, last)}
    past = _in_steps(points, last, 7, lambda rows: statistics.median(p for p, _n in rows))
    sig = sell_signal(past, price, last - first if first - start > 60 else None, seen=[(last - d, p) for d, p, _n in points if d < last], a_set=a_set)
    return sig and {**sig, "line": _year_line(points, price, last)}


def _sell_of_relic(points, copies, last, start):
    """The same for a relic. points: [(day, that day's middle price, sales)]."""
    now = [(p, n) for d, p, n in points if last - 14 < d <= last]
    if len(now) < SELL_RELIC_DAYS or sum(n for _p, n in now) < SELL_RELIC_SALES:
        return None
    price = _middle_sale(now)
    if price < 3 or price * min(6, copies) < SELL_MIN:
        return None
    got = sell_signal(_in_steps(points, last, 14, _middle_sale), price, last - points[0][0] if points[0][0] - start > 60 else None,
                      14, SELL_UP_RELIC)
    return got and {**got, "price": price}


def sell_signals(platform, wanted, least=SELL_MIN):
    """{key: sell_signal} for [(key, item, rank, its price now, how many you can sell)], from what's saved on this PC. Nothing under `least` plat. A relic's has its own
    "price". For a working thread: over 1,000 mods take a second or two."""
    out, dbs = {}, []
    try:
        for path in (PRICE_HISTORY_DB, PRICE_WEEKS_DB, DAILY_DB):
            dbs.append(sqlite3.connect(path, timeout=10) if os.path.exists(path) and (path == PRICE_HISTORY_DB or platform == "pc") else None)
        daily, weeks, file = dbs
        rows = lambda db, sql, args=(): db.execute(sql, args).fetchall() if db else []
        one = lambda db, sql, args=(): (rows(db, sql, args) or [(None,)])[0][0]
        last = one(file, "SELECT MAX(day) FROM days WHERE items > 0") or 0
        start = one(weeks, "SELECT MIN(day) FROM weeks")                # everything sold since then is saved (keep_weeks)
        for key, item, rank, price, copies in wanted:
            slug, relic = history_key(item, rank), "relic" in (item.get("tags") or [])
            took = "median" if relic else "avg"
            days = {d: (p, n) for d, p, n in rows(weeks, f"SELECT day, {took}, volume FROM weeks WHERE slug = ?", (slug,))}
            old = rows(daily, f"SELECT day, {took}, volume FROM daily WHERE platform = ? AND slug = ?", (platform, slug))
            days.update({d: (p, n) for d, p, n in old})
            if file and item.get("id"):
                got = _daily_sales(file, item["id"])
                if relic:
                    got = [r for r in got if r.get("subtype") in (None, "intact")]
                got = _history_by_key(item, {"statistics_closed": {"90days": got}}).get(slug) or {}
                days.update({d: (point[1 if relic else 0], point[2]) for d, point in got.items()})
            points = sorted((d, p, n or 0) for d, (p, n) in days.items() if p)
            today = last or (points[-1][0] if points else 0)
            if not points or time.time() / DAY - today > 14:            # (old prices say nothing about now)
                continue
            out[key] = \
                _sell_of_relic(points, copies, today, start or points[0][0]) if relic else _sell_of_item(points, price, today, start or points[0][0], "set" in (item.get("tags") or []), least)
    except sqlite3.Error as e:                                          # locked by a long write: none this time
        logger.info("good to sell: %s", e)
    finally:
        for db in dbs:
            if db:
                db.close()
    return {k: v for k, v in out.items() if v}


def sell_wanted(rows, cache):
    """What sell_signals wants to know for Inventory rows: a price for each rank you have a spare of. Keys: (slug, rank)."""
    out = []
    for r in rows:
        v = item_values(r, cache)
        if not v["spare"]:
            continue
        top = r.get("max_rank")
        copies = {}
        for rank, n in (v.get("spares") or {0: v["spare"]}).items():
            rank = top if top and rank >= top else 0
            copies[rank] = copies.get(rank, 0) + n
        for rank, n in copies.items():
            price = v["max"] if rank else v["price"]
            if price and price >= SELL_MIN:
                out.append(((r["slug"], rank), r["item"], rank, price, n))
    return out


def best_sells(signals):
    """{slug: its signal, with "rank"} from sell_signals of sell_wanted: the rank that's best to sell."""
    out = {}
    order = lambda s: (s["good"], s["top"], s["over"])
    for (slug, rank), s in signals.items():
        if slug not in out or order(s) > order(out[slug]):
            out[slug] = {**s, "rank": rank}
    return out


def rises_to(guess, price):
    """The highest long_term has it at, {"price", "when"...}; None when that's not over what it goes for now."""
    ahead = [g for g in (guess or {"ahead": {}})["ahead"].values() if g and price and g["price"] > price]
    return max(ahead, key=lambda g: g["price"], default=None)


def hold_signal(sig, guess, set_rises=False):
    """sig (sell_signal) with what long_term says about the item: "hold" instead of "sell" when it's projected to go up, or for a part that
    can't be told, when its set is (set_rises). d, Dec 24: "if xaku is projected to go up, it's probably not the best time to sell and I should
    hold". On 5 years of prices (tools/check_long_term.py) that's right also for what's at a high: 6 months later 85% of such sets and 7 in 10
    such parts were dearer still, by 13 to 17% in the middle. "was": what it would have said, when that was good to sell."""
    if not sig or sig["usual"] is None:                                 # (new and falling)
        return sig
    up = rises_to(guess, sig["usual"] + sig["over"])
    if up is None and not (set_rises and not any((guess or {"ahead": {}})["ahead"].values())):
        return sig
    return {**sig, "kind": "hold", "good": False, "top": False, "was": sig["why"] if sig["good"] else "",
            "why": f"hold, about {up['price']}p by {up['when']}" if up else "hold, its set is projected to go up"}


# ---------- the market: Insights ----------
# d, Dec 24: "can we add an insights tab too. market conditions are a very good thing to know". All of it from prices saved on this PC.

MARKET_KINDS = {"Prime sets": lambda slug, tags: slug.endswith("_prime_set"),
                "Prime parts": lambda slug, tags: "_prime_" in slug and not slug.endswith("_set") and not tags & {"mod", "relic", "arcane_enhancement"},
                "Mods": lambda slug, tags: "mod" in tags,
                "Arcanes": lambda slug, tags: "arcane_enhancement" in tags}
MARKET_AGO = (7, 30, 90)      # days: how much cheaper or dearer than then
MARKET_WEEKS = 52             # how far back the graph goes
MARKET_LEAST = 3              # plat: under this a price moves by a plat for no reason
MARKET_FEW = 20               # fewer things than this say nothing about their kind
MARKET_YEARS = 4              # this many years have to agree before a time of the year is said to matter
# What happened in the game that moved prices: (from, no longer news, what, the primes it's about)
MARKET_NEWS = [
    ("2026-12-09", "2027-03-09", "Ash, Ember, Frost, Loki, Mag, Mesa, Nova, Nyx, Rhino and Volt can be farmed for good now, with their weapons",
     "ash ember frost loki mag mesa nova nyx rhino volt akbronco akjagara ankyros bo boar boltor bronco carrier dakra glaive hikou latron odonata reaper "
     "redeemer scindo sicarus soma vasto vectis wyrm")]


def _market_days(last):
    """The days market() needs: one a week for the graph, and a few up to each of MARKET_AGO and MARKET_NEWS (not everything sells every day)."""
    news = [last - _day_of(start) + 1 for start, *_ in MARKET_NEWS]
    return {last - 7 * k for k in range(MARKET_WEEKS + 1)} | {last - ago - k for ago in (0, *MARKET_AGO, *news) for k in range(4) if ago >= 0}


def _market_prices(catalogue, last, days):
    """{slug: {day: 7-day avg}} on these days, unranked: the day's file, and what was saved before it."""
    kept = {it["slug"]: it for it in catalogue if "relic" not in (it.get("tags") or [])}
    by_key, by_id = {history_key(it): slug for slug, it in kept.items()}, {it["id"]: slug for slug, it in kept.items() if it.get("id")}
    out, marks = {}, ",".join(str(int(d)) for d in sorted(days))
    ask = [(PRICE_WEEKS_DB, "SELECT slug, day, avg FROM weeks WHERE day > ?", (last - 7 * MARKET_WEEKS - 7,), by_key),
           (PRICE_HISTORY_DB, f"SELECT slug, day, avg FROM daily WHERE platform = 'pc' AND day IN ({marks})", (), by_key),
           (DAILY_DB, f"SELECT item, day, COALESCE(moving_avg, median) FROM sales WHERE day IN ({marks}) AND COALESCE(mod_rank, 0) = 0 ORDER BY volume",
            (), by_id)]
    for path, sql, args, names in ask:
        if not os.path.exists(path):
            continue
        db = sqlite3.connect(path, timeout=10)
        try:
            for name, day, price in db.execute(sql, args):
                if name in names and price:
                    if path == PRICE_WEEKS_DB:           # (one day a week is saved there: it stands for that week)
                        day = last - (last - day) // 7 * 7
                    out.setdefault(names[name], {})[day] = price
        except sqlite3.Error as e:                       # locked by a long write, or nothing saved yet
            logger.info("market: %s", e)
        finally:
            db.close()
    return out


def _near_price(days, day):
    """The price on that day or the last one up to 3 days before it."""
    return next((days[day - k] for k in range(4) if day - k in days), None)


def _typical(prices, then, now):
    """How much the one in the middle changed between two days, in %; None when there are too few. prices: [{day: price}]."""
    moves = [b / a for a, b in ((_near_price(days, then), _near_price(days, now)) for days in prices) if a and b and (a + b) / 2 >= MARKET_LEAST]
    return round((statistics.median(moves) - 1) * 100, 1) if len(moves) >= MARKET_FEW else None


def market(catalogue, now=None):
    """
    How prices are moving: {"day": the newest one, "kinds": {kind: {"change": {7: % or None, 30: .., 90: ..}, "line": [(day start epoch, 100 =
    now)]}}, "news": [(what, since which day, how much its sets changed, the other sets)], "season": [(year, % a month after this date)]}, None
    without prices. PC only. The line links up each week's middle change, so things that came out later don't bend it. For a working thread: a second.
    """
    now = now or time.time()
    try:
        last = 0
        for path, sql in ((DAILY_DB, "SELECT MAX(day) FROM days WHERE items > 0"), (PRICE_HISTORY_DB, "SELECT MAX(day) FROM daily WHERE platform = 'pc'")):
            if not last and os.path.exists(path):
                db = sqlite3.connect(path, timeout=10)
                try:
                    last = db.execute(sql).fetchone()[0] or 0
                finally:
                    db.close()
    except sqlite3.Error as e:
        logger.info("market: %s", e)
    if not last or now / DAY - last > 14:                # (old prices say nothing about now)
        return None
    prices = _market_prices(catalogue, last, _market_days(last))
    tags, kinds = {it["slug"]: set(it.get("tags") or []) for it in catalogue}, {}
    for kind, fits in MARKET_KINDS.items():
        mine = [days for slug, days in prices.items() if fits(slug, tags[slug])]
        line, level = [(last * DAY, 100.0)], 100.0
        for k in range(MARKET_WEEKS):
            step = _typical(mine, last - 7 * k - 7, last - 7 * k)
            if step is None:
                break
            level /= 1 + step / 100
            line.append(((last - 7 * k - 7) * DAY, round(level, 1)))
        kinds[kind] = {"change": {ago: _typical(mine, last - ago, last) for ago in MARKET_AGO}, "line": line[::-1]}
    sets = {slug: days for slug, days in prices.items() if slug.endswith("_prime_set")}
    return {"day": last, "kinds": kinds, "news": _market_news(sets, last), "season": _market_season(last)}


def _market_news(sets, last):
    out = []
    for start, end, what, primes in MARKET_NEWS:
        first, primes = _day_of(start), set(primes.split())
        if not first < last < _day_of(end):
            continue
        moved = [_typical([days for slug, days in sets.items() if (prime_key(slug) in primes) == those], first - 1, last) for those in (True, False)]
        out.append((what, first, *moved))
    return out


def _market_season(last):
    """[(year, how much the prime set in the middle changed in the 30 days after today's date)], as far back as prices are saved."""
    out = []
    if not os.path.exists(PRICE_HISTORY_DB):
        return out
    try:
        db = sqlite3.connect(PRICE_HISTORY_DB, timeout=10)
        try:
            for back in range(1, 11):
                then, days = last - round(365.25 * back), {}
                marks = ",".join(str(then + d - k) for d in (0, 30) for k in range(4))
                for slug, day, price in db.execute(f"SELECT slug, day, avg FROM daily WHERE platform = 'pc' AND day IN ({marks}) AND slug LIKE '%_prime_set'"):
                    if price:
                        days.setdefault(slug, {})[day] = price
                pct = _typical(list(days.values()), then, then + 30)
                if pct is None:
                    break
                out.append((time.gmtime(then * DAY).tm_year, pct))
        finally:
            db.close()
    except sqlite3.Error as e:
        logger.info("market: %s", e)
    return out[::-1]


def market_says(got):
    """What market() comes down to: (one line on how prices are, [what's behind it])."""
    sets, parts = (got["kinds"][k]["change"][30] for k in ("Prime sets", "Prime parts"))
    move = lambda pct: f"{abs(round(pct))}% {'less' if pct < 0 else 'more'}"
    if sets is None:
        return "Not enough saved prices yet to tell how the market is doing.", []
    lead = "Prices are down." if sets <= -3 else "Prices are up." if sets >= 3 else "Prices are about the same."
    if round(sets):
        lead += f" The typical prime set costs {move(sets)} than a month ago" + (f", the typical part {move(parts)}." if parts is not None and round(parts) else ".")
    why = []
    for what, day, moved, rest in got["news"]:
        since = f"{what} (since {time.strftime('%b %d', time.gmtime(day * DAY)).replace(' 0', ' ')})."
        if moved is not None and rest is not None:
            say = lambda pct: f"{'down' if pct < 0 else 'up'} {abs(round(pct))}%" if round(pct) else "about the same"
            since += f" Those sets are {say(moved)} since then, the rest {say(rest)}."
        why.append(since)
    years = [pct for _y, pct in got["season"]]
    if len(years) >= MARKET_YEARS and (min(years) > 0 or max(years) < 0):
        lo, hi = sorted((abs(round(min(years, key=abs))), abs(round(max(years, key=abs)))))
        why.append(f"In each of the last {len(years)} years, the typical prime set cost {'more' if years[0] > 0 else 'less'} a month after this date, "
                   f"by {f'{lo} to {hi}' if lo != hi else f'about {lo}'}%.")
    return lead, why


FLIP_SALES, FLIP_PART_SALES, FLIP_LEAST = 20, 10, 5       # a week, the set and each of its parts; and what it has to bring, in plat


def set_flips(catalogue, cache, items=None):
    """Sets that go for more than their parts bought one by one, at saved prices, the most plat first: [{"slug", "name", "price", "cost", "gain",
    "pct", "sold" (a week), "parts": [{"slug", "name", "need", "have", "price"}], "have" / "kinds": how many of its parts you have, of how many}].
    items: what you have (load_my_items)."""
    by_slug, qty, out = {it["slug"]: it for it in catalogue}, saved_part_counts(), []
    for slug, parts in all_set_parts(catalogue).items():
        row, e = {"item": by_slug[slug], "built": 0}, cache.get(slug) or {}
        price = item_price(e)
        if len(parts) < 2 or price is None or (e.get("n_steady") or 0) < FLIP_SALES:        # (Kavasa Prime's parts have other names: only one is found)
            continue
        _fill_set(row, parts, items or {}, qty)
        for q in row["parts"]:
            q["price"], q["sold"] = item_price(cache.get(q["slug"])), (cache.get(q["slug"]) or {}).get("n_steady") or 0
        if any(q["price"] is None or q["sold"] < FLIP_PART_SALES for q in row["parts"]):
            continue
        cost = sum(q["need"] * q["price"] for q in row["parts"])
        if price - cost >= FLIP_LEAST:
            out.append({"slug": slug, "name": name_of(row["item"]), "price": price, "cost": round(cost, 1), "gain": round(price - cost, 1),
                        "pct": round((price / cost - 1) * 100) if cost else 0, "sold": e["n_steady"], "parts": row["parts"],
                        "have": sum(q["have"] >= q["need"] for q in row["parts"]), "kinds": len(row["parts"])})
    return sorted(out, key=lambda f: -f["gain"])


# Ranking things up to sell them: a mod takes Endo and credits, an arcane other copies of it
RANK_ENDO = {"common": 10, "uncommon": 20, "rare": 30, "legendary": 40}         # for the first rank; every rank after it takes twice as much
RANK_CREDITS = 48.3                                      # per Endo
RANK_SALES, RANK_LEAST = 10, 10                          # maxed ones sold a week, and how much more they have to go for, in plat


def rank_endo(item, start=0):
    """How much Endo it takes to max a mod of warframe.market's list that's at rank `start`. None for anything else."""
    tags, top = set(item.get("tags") or []), item.get("maxRank")
    base = next((n for tier, n in RANK_ENDO.items() if tier in tags), None)
    return base * (2 ** top - 2 ** min(start, top)) if base and top and "mod" in tags and "arcane_enhancement" not in tags else None


def arcane_copies(rank):
    """How many unranked copies are in an arcane of this rank: 21 in an R5."""
    return (rank + 1) * (rank + 2) // 2


def rank_ups(catalogue, cache, items=None):
    """
    What sells for more once it's maxed, at saved prices: (mods, arcanes), rows of {"slug", "name", "low" (R0), "top" (maxed), "gain", "sold"
    (maxed ones a week), "max_rank", "item"}, the biggest gain first: you only get so many trades a day. A mod's gain is the difference, for "endo";
    "per" is plat per 10,000 Endo, "ranks" your spares to rank up {rank: how many}. An arcane's gain is what's left after the "copies" at R0 it
    takes, which can be a loss; "have" is how many of those you have, ranked ones counted as what they're made of. items: load_my_items'.
    """
    mods, arcanes = [], []
    for it in catalogue:
        e, top = cache.get(it["slug"]) or {}, it.get("maxRank")
        low, high, sold = item_price(e), item_price(e, "max"), (e.get("max") or {}).get("n_steady") or 0
        if not top or low is None or high is None or sold < RANK_SALES:
            continue
        mine = (items or {}).get(it["slug"])
        row = {"slug": it["slug"], "name": name_of(it), "low": low, "top": high, "sold": sold, "max_rank": top, "item": it}
        if "arcane_enhancement" in (it.get("tags") or []):
            arcanes.append({**row, "copies": arcane_copies(top), "gain": round(high - arcane_copies(top) * low, 1),
                            "have": sum(arcane_copies(rk) * n for rk, n in free_copies(mine).items() if rk < top) if mine else 0})
        elif high - low >= RANK_LEAST and rank_endo(it):
            endo = rank_endo(it)
            spares = item_values(mine, cache).get("spares") or {} if mine else {}
            mods.append({**row, "endo": endo, "gain": round(high - low, 1), "per": round((high - low) / endo * 10000, 1),
                         "ranks": {rk: n for rk, n in spares.items() if rk < top}})
    return sorted(mods, key=lambda r: (-r["gain"], r["name"])), sorted(arcanes, key=lambda r: (-r["gain"], r["name"]))


# What dissolving one unranked arcane gives (a ranked one counts as the copies in it), and which of Loid's collections it comes out of, with the
# chance of one of those per arcane you get. From the game's own files (distillPointValue) and the wiki's page on Vosfor, Dec 2026. After a new kind
# of arcane comes out: add it here, or it isn't in the list. (collection or "", chance, Vosfor, names: "Magus Husk, Vigor" is Magus Husk and Magus Vigor)
VOSFOR_COST, VOSFOR_CREDITS, VOSFOR_GETS = 200, 50_000, 3                       # what a collection costs, and how many arcanes are in it
VOSFOR = [
    ("Eidolon", .40, 14, "Arcane Consequence, Ice, Momentum, Nullifier, Tempo, Warmth"),
    ("Eidolon", .35, 21, "Arcane Acceleration, Agility, Awakening, Deflection, Eruption, Guardian, Healing, Phantasm, Resistance, Strike, Trickery, "
                         "Velocity, Victory"),
    ("Eidolon", .20, 28, "Arcane Aegis, Arachne, Avenger, Fury, Precision, Pulse, Rage, Ultimatum"),
    ("Eidolon", .05, 98, "Arcane Barrier, Energize, Grace"),
    ("Ostron", .60, 12, "Magus Husk, Vigor; Virtuos Null, Tempo"),
    ("Ostron", .30, 18, "Exodia Triumph, Valor; Magus Cadence, Cloud, Replenish; Virtuos Fury, Strike"),
    ("Ostron", .10, 24, "Exodia Brave, Force, Hunt, Might; Magus Elevate, Nourish; Virtuos Ghost, Shadow"),
    ("Solaris", .60, 12, "Magus Accelerant, Anomaly, Drive, Firewall, Overload; Virtuos Spike, Surge"),
    ("Solaris", .30, 18, "Magus Glitch, Repair; Virtuos Forge, Trojan"),
    ("Solaris", .10, 24, "Magus Destruct, Lockdown, Melt, Revert"),
    ("Solaris", .10, 36, "Pax Bolt, Charge, Seeker, Soar"),
    ("Necralisk", 1, 24, "Arcane Double Back, Steadfast; Primary Plated Round; Secondary Encumber, Kinship; Residual Boils, Malodor, Shock, Viremia; "
                         "Theorem Contagion, Demulcent, Infection"),
    ("Holdfasts", 1, 22, "Arcane Blessing, Rise; Cascadia Accuracy, Empowered, Flare, Overcharge; Conjunction Voltage; Emergence Dissipate, Renewed, "
                         "Savior; Eternal Eradicate, Logistics, Onslaught; Fractalized Reset; Molt Augmented, Efficiency, Reconstruct, Vigor; "
                         "Primary Frostbite"),
    ("Steel", 1, 20, "Arcane Blade Charger, Bodyguard, Pistoleer, Primary Charger, Tanker; Primary Deadhead, Dexterity, Merciless; Secondary Deadhead, "
                     "Dexterity, Merciless"),
    ("Duviri", .45, 18, "Arcane Intention; Magus Aggress"),
    ("Duviri", .50, 24, "Akimbo Slip Shot; Arcane Power Ramp; Primary Blight, Exhilarate, Obstruct; Secondary Outburst; Shotgun Vendetta"),
    ("Duviri", .05, 84, "Arcane Reaper; Longbow Sharpshot; Secondary Shiver"),
    ("Cavia", .45, 18, "Melee Fortification, Retaliation"),
    ("Cavia", .50, 24, "Melee Animosity, Exposure, Influence, Vortex"),
    ("Cavia", .05, 84, "Melee Crescendo, Duplicate"),
    ("Jade Shadows", 1, 24, "Arcane Battery, Ice Storm, Sculptor; Melee Afflictions, Assimilation; Primary Compression; Secondary Cryogenic, Fortifier, "
                            "Surge"),
    ("Höllvania", .95, 24, "Arcane Bellicose, Camisado, Crepuscular, Impetus, Truculence; Melee Doughty; Primary Crux; Secondary Enervate"),
    ("Höllvania", .05, 84, "Arcane Escapist, Hot Shot, Universal Fallout"),
    ("", 0, 24, "Arcane Circumvent, Concentration, Expertise, Persistence; Melee Careen; Primary Bulwark, Debilitate, Overcharge; Secondary Irradiate"),
    ("", 0, 24, "Zid-an Asheir, Haras, Osbok, Sek-eel, Uskos"),
    ("", 0, 24, "Arcane Barricade, Excision, Glacier, Investment, Rapport, Thermodynamic, Transposition; Magus Phase; Melee Scourge; Primary Darkshot; "
                "Secondary Dauntless, Targe"),
    ("", 0, 12, "Shotgun Chipflip"),
]


def _vosfor_names(text):
    """'Magus Husk, Vigor; Pax Bolt' -> ['magus husk', 'magus vigor', 'pax bolt']"""
    out = []
    for group in text.lower().split(";"):
        first, *more = (w.strip() for w in group.split(","))
        out += [first, *(f"{first.split(' ')[0]} {w}" for w in more)]
    return out


def vosfor_rows(catalogue, cache, items=None, every=False):
    """
    What to dissolve: the arcanes with the least plat per Vosfor first, at saved prices. [{"slug", "name", "vosfor" (one unranked copy), "low" (R0),
    "top" (maxed), "each" (what a copy goes for, the better way: by itself, or 21 of them as an R5), "per" (that per 100 Vosfor), "spare" (copies,
    a ranked spare counts as what's in it), "ranks" ({rank: how many}), "gets" (Vosfor for those), "worth" (plat for those)}]. Only what you have spares of, maxed ones don't
    count as spares here: those are for selling. every: without a maxed one of your own too (item_values has d's rule), all but one copy.
    """
    each = {n: vos for _c, _p, vos, names in VOSFOR for n in _vosfor_names(names)}
    out = []
    for it in catalogue:
        vos = each.get(name_of(it).lower()) if "arcane_enhancement" in (it.get("tags") or []) else None
        mine = (items or {}).get(it["slug"])
        if not vos or not mine or not mine["have"]:
            continue
        e, top = cache.get(it["slug"]) or {}, it.get("maxRank") or 5
        v = item_values(mine, cache)
        spares = v.get("spares") or {}
        if every and v.get("to_max") is not None:                               # none maxed yet
            spares = free_copies(mine)
            if spares and not mine["equipped"]:
                spares[max(spares)] -= 1
        spare = sum(arcane_copies(rk) * n for rk, n in spares.items() if rk < top)
        low, high = item_price(e), item_price(e, "max")
        if spare:
            best = max((x for x in (low, high and high / arcane_copies(top)) if x is not None), default=None)
            out.append({"slug": it["slug"], "name": name_of(it), "vosfor": vos, "low": low, "top": high, "each": best, "spare": spare,
                        "ranks": {rk: n for rk, n in spares.items() if n > 0 and rk < top}, "gets": spare * vos,
                        "per": None if best is None else round(best / vos * 100, 1), "worth": None if best is None else round(best * spare, 1)})
    return sorted(out, key=lambda r: (r["per"] is None, r["per"] or 0, r["name"]))


def vosfor_collections(catalogue, cache):
    """
    What Loid's collections get you, at saved prices of unranked ones, the most plat first: [{"name", "plat" (on average, for all 3 arcanes),
    "per" (that per 100 Vosfor), "best": [(name, price, chance to get at least one)], the ones worth the most first}]. An arcane nobody bought
    TREND_SALES of last week counts as nothing, you couldn't sell it either.
    """
    price, names = {}, {}
    for it in catalogue:
        if "arcane_enhancement" in (it.get("tags") or []):
            e, name = cache.get(it["slug"]) or {}, name_of(it).lower()
            price[name], names[name] = (item_price(e) or 0) if (e.get("n_steady") or 0) >= TREND_SALES else 0, name_of(it)
    pools = {}
    for collection, chance, _vos, text in VOSFOR:
        if collection:
            pools.setdefault(collection, {}).setdefault(chance, []).extend(n for n in _vosfor_names(text) if n in price)
    out = []
    for collection, tiers in pools.items():
        one = {n: chance / len(found) for chance, found in tiers.items() for n in found}
        plat = VOSFOR_GETS * sum(p * price[n] for n, p in one.items())
        best = sorted(((names[n], price[n], 1 - (1 - p) ** VOSFOR_GETS) for n, p in one.items()), key=lambda b: (-b[1], b[0]))
        if plat:
            out.append({"name": collection, "plat": round(plat, 1), "per": round(plat / VOSFOR_COST * 100, 1), "best": best})
    return sorted(out, key=lambda c: -c["plat"])


# Baro Ki'Teer: when he comes and what he has, from the same site as Varzia's list
BARO_FILE = os.path.join(HERE, "reliquary_baro.json")
BARO_URL = "https://api.warframestat.us/pc/voidTrader/?language=en"
BARO_MAX_AGE = 6 * 3600
BARO_RETRY = 600                            # seconds, while he's here but the site doesn't have his list yet
BARO_EVERY = 14 * DAY                       # he comes every other weekend...
BARO_STAYS = 2 * DAY                        # ...for two days


def load_baro(now=None):
    """
    {"from", "until" (epoch), "where", "stock": [{"ref", "name", "ducats", "credits"}], "fetched"}: his visit now, or the next one. The stock is
    [] until he's here. From a saved copy if it's recent enough, else the site. Never raises: without an answer it's the saved visit, or the next
    one 14 days after it (then without "where"). {} when nothing's known.
    """
    now = now or time.time()
    saved = _read_json(BARO_FILE, {})
    saved = saved if isinstance(saved, dict) and saved.get("until") else {}
    if saved and now < saved["until"]:
        here = saved["from"] <= now                      # (what he has doesn't change while he's here)
        if here and saved.get("stock") or 0 <= now - saved.get("fetched", 0) < (BARO_RETRY if here else BARO_MAX_AGE):
            return saved
    try:
        reply = http_json(BARO_URL, retries=1, timeout=15)
        if isinstance(reply, list):                      # (the site had a list here for a while, the next visit first)
            reply = next((r for r in reply if isinstance(r, dict) and _iso_ts(r.get("expiry")) > now), None)
        start, until = _iso_ts((reply or {}).get("activation")), _iso_ts((reply or {}).get("expiry"))
        if not start or until <= now:
            raise OSError("no usable reply")
        stock = [{"ref": (i.get("uniqueName") or "").replace("/StoreItems/", "/"), "name": i.get("item") or "", "ducats": i.get("ducats") or 0,
                  "credits": i.get("credits") or 0} for i in reply.get("inventory") or [] if isinstance(i, dict)]
        got = {"from": start, "until": until, "where": reply.get("location") or "", "stock": stock if start <= now else [], "fetched": now}
        _write_json(BARO_FILE, got)
        return got
    except Exception as e:  # noqa: BLE001 - without his list the rest of the page still works
        logger.info("Baro's list unavailable: %s", e)
    if not saved or now < saved["until"]:
        return saved
    turns = math.ceil((now - saved["until"]) / BARO_EVERY)
    return {"from": saved["from"] + turns * BARO_EVERY, "until": saved["until"] + turns * BARO_EVERY, "where": "", "stock": [], "fetched": 0}


def baro_rows(baro, catalogue, cache, items=None):
    """What Baro has, the most plat per 100 ducats first, what can't be traded last: [{"name", "ducats", "credits", "slug", "price" (unranked),
    "per", "sold" (a week), "have"}]."""
    by_ref = _with_sub_mods({i.get("gameRef"): i for i in catalogue if i.get("gameRef")})
    out = []
    for s in (baro or {}).get("stock") or []:
        it = by_ref.get(s["ref"])
        e = cache.get(it["slug"]) or {} if it else {}
        price = item_price(e)
        out.append({"name": name_of(it) if it else s["name"], "ducats": s["ducats"], "credits": s["credits"], "slug": it["slug"] if it else None,
                    "price": price, "per": round(price / s["ducats"] * 100, 1) if price is not None and s["ducats"] else None,
                    "sold": e.get("n_steady"), "have": ((items or {}).get(it["slug"]) or {}).get("have", 0) if it else 0})
    return sorted(out, key=lambda r: (r["slug"] is None, r["per"] is None, -(r["per"] or 0), r["name"]))


def ducat_rows(items, cache):
    """
    Your extra prime parts, the least plat per ducat first: [{"slug", "name", "spare", "price", "ducats" (each), "per" (plat per 100 ducats),
    "all" (ducats for all of them), "worth" (plat for all of them)}]. Extra: more than the full sets you have need, and at least one set's worth
    stays. A part without a price has "price" None.
    """
    items, keep = items or {}, {}
    for r in items.values():
        if r["tab"] == "Sets":
            for p in r.get("parts") or []:
                keep[p["slug"]] = p["need"] * max(1, r.get("complete") or 0)
    out = []
    for r in items.values():
        spare = r["have"] - keep.get(r["slug"], 1) if r["tab"] != "Sets" and r.get("ducats") and is_prime_part(r["item"], False) else 0
        if spare > 0:
            price = item_price(cache.get(r["slug"]))
            out.append({"slug": r["slug"], "name": r["name"], "spare": spare, "price": price, "ducats": r["ducats"], "all": spare * r["ducats"],
                        "per": None if price is None else round(price / r["ducats"] * 100, 1), "worth": _times(spare, price)})
    return sorted(out, key=lambda r: (r["per"] is None, r["per"] or 0, -r["ducats"], r["name"]))


def better_as_ducats(row, under):
    """Does that row of ducat_rows cost you less than `under` plat for 100 ducats? under None: any of them does."""
    return under is None or row["per"] is not None and row["per"] < under


def _at_least(wanted, chances):
    """The chance that `wanted` or more of these happen, each with its own chance (0 to 1): [(chance, how many times)]."""
    left = [1.0] + [0.0] * (wanted - 1)                  # left[k]: k so far, and not enough yet
    for p, n in chances:
        for _ in range(min(n, 2000)):                    # (with this many it's a sure thing anyway)
            for k in range(wanted - 1, 0, -1):
                left[k] = left[k] * (1 - p) + left[k - 1] * p
            left[0] *= 1 - p
            if sum(left) < 1e-4:
                return 1.0
    return 1 - sum(left)


def set_plans(catalogue, contents, cache, items, owned, detail=None):
    """
    Prime sets you have a part of but not all, and the relics that can finish them: [{"slug", "name", "price" (the set), "cost" (buying what's
    missing), "have" / "kinds" (how many of its parts), "mastered", "missing": [{"slug", "name", "lack" (how many), "price", "rarity", "chance"
    (to get enough of them out of all your relics, 0 to 1), "relics": [...]}], "relics" (how many of yours can help), "chance" (for everything
    that's missing)}]. A part's relics, yours first and the best chance first: {"relic", "own", "refs" {refinement: how many}, "chances"
    {refinement: %}, "vaulted"}. The best chances come first, then what the set goes for.
    owned, detail: current_inventory's.
    """
    detail, where, vaulted = detail or {}, {}, relic_vaulted_map(catalogue)
    for relic, states in contents.items():
        for name, chance in (states.get("Intact") or {}).items():
            where.setdefault(norm(name), []).append((relic, chance))
    by_slug, out = {i["slug"]: i for i in catalogue}, []
    for slug in set_parts(catalogue):
        r = items.get(slug)
        if not r or not any(p["have"] for p in r.get("parts") or []) or r["complete"]:
            continue
        missing = []
        for p in r["parts"]:
            if p["have"] >= p["need"]:
                continue
            relics, cracks = [], []
            for relic, intact in where.get(norm(name_of(by_slug[p["slug"]])), []):
                own, states = owned.get(relic, 0), contents[relic]
                chances = {ref: next((c for n, c in states.get(ref, {}).items() if norm(n) == norm(p["name"])), None) for ref in REFINEMENTS[:4]}
                refs = detail.get(relic) or ({"Intact": own} if own else {})
                relics.append({"relic": relic, "own": own, "refs": refs, "chances": chances, "intact": intact, "vaulted": vaulted.get(relic.lower())})
                cracks += [((chances.get(ref) or intact) / 100, n) for ref, n in refs.items()] if own else []
            relics.sort(key=lambda x: (not x["own"], x["vaulted"] is True, -max(c or 0 for c in x["chances"].values()), -x["own"], _relic_sort_key(x["relic"])))
            lack = p["need"] - p["have"]
            missing.append({"slug": p["slug"], "name": p["name"], "lack": lack, "price": item_price(cache.get(p["slug"])), "relics": relics,
                            "rarity": rarity_from_intact(relics[0]["intact"]) if relics else "", "chance": _at_least(lack, cracks) if cracks else 0.0})
        known = [m["price"] for m in missing]
        out.append({"slug": slug, "name": r["name"], "price": item_price(cache.get(slug)), "mastered": bool(r["mastered"]), "missing": missing,
                    "cost": None if None in known else round(sum(m["price"] * m["lack"] for m in missing), 1), "kinds": len(r["parts"]),
                    "have": len(r["parts"]) - len(missing), "relics": sum({x["relic"]: x["own"] for m in missing for x in m["relics"]}.values()),
                    "chance": math.prod(m["chance"] for m in missing)})
    return sorted(out, key=lambda s: (-round(s["chance"], 2), -(s["price"] or 0), s["name"]))


# What to crack: the fissures that are open right now, from the file the game itself goes by. (warframestat.us has them too, but it was 50 minutes behind
# on 2026-12-24, so half of them were missing.)
WORLD_URL = "https://api.warframe.com/cdn/worldState.php"       # 30 KB, new about every minute, the same fissures on every platform
WORLD_FILE = os.path.join(HERE, "reliquary_world_now.json")         # what the strip at the bottom showed of it last (reliquary_world.read)
FISSURE_NODES_FILE = os.path.join(HERE, "reliquary_fissure_nodes.json")     # {node: 'Ukko (Void)'} from DE's export
FISSURE_ERAS = ("Lith", "Meso", "Neo", "Axi")        # an Omnia one takes all of these
FISSURE_TIERS = {**{f"VoidT{n}": era for n, era in enumerate(FISSURE_ERAS, 1)}, "VoidT5": "Requiem", "VoidT6": "Omnia"}
FISSURE_KINDS = ("Normal", "Steel Path", "Railjack")
FISSURE_MISSIONS = {"MT_ARTIFACT": "Disruption", "MT_CORRUPTION": "Void Flood", "MT_EVACUATION": "Defection", "MT_EXCAVATE": "Excavation", "MT_INTEL": "Spy",
                    "MT_PURIFY": "Infested Salvage", "MT_RETRIEVAL": "Hijack", "MT_TERRITORY": "Interception", "MT_ENDLESS_CAPTURE": "Legacyte Harvest",
                    "MT_CONVOY_DEFENSE": "Convoy"}       # (the others are called what they are: MT_MOBILE_DEFENSE)
# How fast you're out with one relic cracked, the fastest first. Extermination and Capture on top is what everyone says (a good squad has its reactant
# sooner in an Extermination), the rest is an estimate: you can put them in your own order. Railjack ones count as one, whatever the mission: getting there takes the longest.
FISSURE_SPEED = ("Extermination", "Capture", "Rescue", "Sabotage", "Hijack", "Assault", "Spy", "Sabotage (long map)", "Void Cascade", "Excavation", "Disruption", "Alchemy", "Defense",
                 "Mobile Defense", "Void Flood", "Interception", "Survival", "Legacyte Harvest", "Convoy", "Infested Salvage", "Defection", "Railjack")
# The map counts too: seconds of the fastest solo run ever there (speedrun.com/wf, 2026-12-23), for places without one that of the same tileset. A fissure
# takes longer than that everywhere, it's only for which place comes first. Sabotages from LONG_MAP seconds up are a kind of their own in FISSURE_SPEED.
FISSURE_PLACES = {
    "Capture": "Lex 12, Horend 13, Mantle 13, Hepit 14, Ukko 14, Ara 15, Copernicus 15, Elion 17, Galatea 17, Venera 17, Abaddon 18, Ananke 18, "
        "Cassini 18, Hydra 18, Skyresh 18, Isos 20, Ariel 23",
    "Extermination": "E Prime 8, Mariana 10, Hellas 11, Oxomoco 12, Teshub 12, Armaros 14, Saxis 14, Neso 16, Pallas 16, Ultor 16, Dakata 17, E Gate 17, "
        "Narcissus 17, Phlegyas 18, Acheron 19, Adaro 19, M Prime 19, Roche 19, Carpo 20, Pantheon 22, Telesto 22, Nex 25, "
        "Halako Perimeter 26, Plato 31, Puck 52",
    "Rescue": "Orias 12, Monolith 16, Triton 16, Linea 19, Martialis 19, Regna 19, Caliban 20, Nuovo 20, Garus 21, Brugia 22, Anthe 24, "
        "Caloris 24, Naga 24, Numa 24, Pacific 24, Zeipel 26, Metis 32",
    "Sabotage": "Enceladus 9, Ker 11, Kokabiel 12, Sao 14, Ares 22, Adrastea 26, Cypress 26, Gradivus 26, Ishtar 26, Calypso 33, Rusalka 33, "
        "Terminus 33, Thon 33, Cervantes 91, Thebe 95, Desdemona 100, Marduk 114, Stribog 115, Formido 116",
}
LONG_MAP = 60
# The best places by the Vaulted Relic Community (VRC, their list of 2026-12-24), Steel Path or not: their top tier for Lith, Meso, Neo and Axi, and their second best
FISSURE_BEST = ("Mariana", "Pallas", "Armaros", "Saxis"), ("E Prime", "Roche", "Baal", "Isos")
FISSURE_EXTRA = {"Hepit": "Lith", "Teshub": "Lith", "Ukko": "Meso/Neo", "Oxomoco": "Meso/Neo"}      # finishing these gives a relic too, over 9 in 10 times
FAST_MAP = 15                                        # up to this many seconds an Extermination or a Capture is a fast one: it gets the running man
STORM_NODES = {                                      # Railjack's: DE's export doesn't name them. {mission: "number place, …"}
    "Skirmish": "501 Mordo Cluster (Saturn); 502 Sover Strait (Earth); 505 Ruse War Field (Veil); 509 Iota Temple (Earth); 510 Gian "
                "Point (Veil); 518 Ogal Cluster (Earth); 519 Korm's Belt (Earth); 522 Bendar Cluster (Earth); 530 Kasio's Rest "
                "(Saturn); 533 Nodo Gap (Saturn); 534 Lupal Pass (Saturn); 535 Vand Cluster (Saturn); 550 Nsu Grid (Veil); 551 "
                "Ganalen's Grave (Veil); 552 Rya (Veil); 553 Flexa (Veil); 554 H-2 Cloud (Veil); 555 R-9 Cloud (Veil)",
    "Extermination": "503 Bifrost Echo (Venus); 516 Nu-gua Mines (Neptune); 527 Seven Sirens (Pluto); 538 Calabash (Veil)",
    "Defense": "504 Arva Vector (Neptune); 514 Falling Glory (Venus); 528 Obol Crossing (Pluto); 540 Arc Silver (Veil)",
    "Volatile": "511 Beacon Shield Ring (Venus); 524 Sovereign Grasp (Neptune); 529 Profit Margin (Pluto); 539 Numina (Veil)",
    "Spy": "512 Orvin-Haarc (Venus); 525 Brom Cluster (Neptune); 536 Peregrine Axis (Pluto); 543 Sambir Cloud (Veil)",
    "Orphix": "513 Vesper Strait (Venus); 523 Mammon's Prospect (Neptune); 526 Khufu Envoy (Pluto); 541 Erato (Veil)",
    "Survival": "515 Luckless Expanse (Venus); 521 Enkidu Ice Drifts (Neptune); 531 Fenton's Field (Pluto); 542 Lu-yan (Veil)",
}
_fissure_nodes = {"tried": 0}
_fissure_places = {}                                 # {"Capture": {"Lex": 11, ...}}
_world = {"data": None, "at": 0}                     # the last one, and when it was fetched


def _storm_node(node):
    """'CrewBattleNode555' -> ('Skirmish', 'R-9 Cloud (Veil)')."""
    number = node.replace("CrewBattleNode", "") + " "
    for mission, places in STORM_NODES.items():
        for place in places.split("; "):
            if place.startswith(number):
                return mission, place[len(number):]
    return "", ""


def _tau_place(where):
    """'Basalt (Perita)' -> 'Basalt (Perita, Tau)', and 'Survival (Fornax)', which only says the mission again, -> 'Fornax (Tau)'."""
    name, _, planet = where.rstrip(")").partition(" (")
    return "Tau" if not planet else f"{planet} (Tau)" if planet == "Fornax" else f"{name} ({planet}, Tau)"


def fissure_nodes(needed=(), max_age=7 * DAY):
    """{'SolNode406': 'Ukko (Void)'} from DE's Public Export, saved for a week, or until one of `needed` isn't in it. Never raises: without an answer it's
    the saved ones, and it asks again an hour later."""
    saved, now = _read_json(FISSURE_NODES_FILE, {}), time.time()
    saved = saved if isinstance(saved, dict) and isinstance(saved.get("nodes"), dict) else {"nodes": {}}
    fresh = 0 <= now - saved.get("ts", 0) < max_age and all(n in saved["nodes"] for n in needed)
    if fresh or 0 <= now - _fissure_nodes["tried"] < 3600:
        return saved["nodes"]
    _fissure_nodes["tried"] = now
    name = lambda s: (s.title() if s.isupper() else s).strip()
    try:
        nodes = {r["uniqueName"]: f"{name(r['name'])} ({name(r.get('systemName') or '').replace('Eris Mortem', 'Eris')})"
                 for r in _de_export("ExportRegions").get("ExportRegions") or [] if r.get("uniqueName") and r.get("name")}
        if nodes:
            _write_json(FISSURE_NODES_FILE, {"ts": now, "nodes": nodes})
            return nodes
    except Exception as e:  # noqa: BLE001 - it's only where they are
        logger.info("Names of the fissures' places unavailable: %s", e)
    return saved["nodes"]


def load_world():
    """What's going on in the game right now, as Warframe's own server has it: the whole file, as a dict. Never raises: None when it can't be had.
    last_world keeps it."""
    try:
        world = json.loads(http_bytes(WORLD_URL, timeout=15, packed=True))
        if not isinstance(world, dict) or not isinstance(world.get("ActiveMissions"), list):
            raise OSError("no usable reply")
    except Exception as e:  # noqa: BLE001 - the pages say so themselves
        logger.info("Warframe's world state unavailable: %s", e)
        return None
    _world.update(data=world, at=time.time())
    return world


def last_world():
    """(load_world's last one or None, when it was fetched)"""
    return _world["data"], _world["at"]


def open_fissures(world, now=None):
    """
    The fissures in load_world's file that are open: [{"id", "era" (or "Requiem", "Omnia"), "mission", "where" ("" when that's not known), "kind" (one of FISSURE_KINDS),
    "until" (epoch)}]. Can take a while: the names of places may have to be downloaded (fissure_nodes).
    """
    now, out = now or time.time(), {}
    at = lambda d: int(d["$date"]["$numberLong"]) / 1000
    for f in [*world["ActiveMissions"], *(world.get("VoidStorms") or [])]:
        try:
            node, era, storm = f["Node"], FISSURE_TIERS.get(f.get("Modifier") or f.get("ActiveMissionTier")), "ActiveMissionTier" in f
            start, until = at(f["Activation"]), at(f["Expiry"])
        except (KeyError, TypeError, ValueError):
            continue
        if era and start <= now < until:
            kind = "Railjack" if storm else "Steel Path" if f.get("Hard") else "Normal"
            called = f.get("MissionType") or ""
            mission = _storm_node(node)[0] if storm else FISSURE_MISSIONS.get(called) or called.replace("MT_", "").replace("_", " ").title()
            out[f"{era} {node} {kind}"] = {"era": era, "mission": mission, "node": node, "kind": kind, "until": until}
    known = fissure_nodes({f["node"] for f in out.values() if f["kind"] != "Railjack"}) if out else {}
    for iid, f in out.items():
        node = f.pop("node")
        f.update(id=iid, where=_storm_node(node)[1] if f["kind"] == "Railjack" else _tau_place(known.get(node, "")) if node.startswith("TauNode") else known.get(node, ""))
    return list(out.values())


def speed_order(mine=None):
    """FISSURE_SPEED in your order (a saved list): ones that aren't in it come after the one they're behind in the usual order."""
    out = [m for m in dict.fromkeys(mine if isinstance(mine, list) else ()) if m in FISSURE_SPEED]
    for n, m in enumerate(FISSURE_SPEED):
        if m not in out:
            out.insert(out.index(FISSURE_SPEED[n - 1]) + 1 if n else 0, m)
    return out


def fissure_place(f):
    """How fast its map is, in FISSURE_PLACES' seconds. One that isn't in there: in the middle of its mission's. None for missions without any."""
    if not _fissure_places:
        for mission, places in FISSURE_PLACES.items():
            _fissure_places[mission] = {name: int(secs) for name, _, secs in (p.rpartition(" ") for p in places.split(", "))}
    times = _fissure_places.get(f["mission"]) if f["kind"] != "Railjack" else None
    return times and times.get((f.get("where") or "").partition(" (")[0], sorted(times.values())[len(times) // 2])


def fissure_speed(f, order, mine=None):
    """1 = the fastest kind of mission in speed_order's list. One it doesn't know is after all of them. A Capture that's one of FISSURE_BEST counts as an
    Extermination, if you have those right before Captures."""
    kind = "Railjack" if f["kind"] == "Railjack" else f["mission"]
    if kind == "Sabotage" and fissure_place(f) >= LONG_MAP:
        kind = "Sabotage (long map)"
    if kind == "Capture" and fissure_tier(f, mine) < 3 and order.index("Capture") == order.index("Extermination") + 1:
        kind = "Extermination"
    return order.index(kind) + 1 if kind in order else len(order) + 1


def fissure_mark(f):
    """What a fissure is called in your own fast ones (fissure_fast): 'Capture, Ukko (Void)', Steel Path or not. "" when its place isn't known."""
    return f"{f['mission']}, {f['where']}" if f.get("where") else ""


def _place_name(f):
    """'Ukko (Void)' -> 'Ukko', "" for Railjack's."""
    return "" if f["kind"] == "Railjack" else (f.get("where") or "").partition(" (")[0]


def fissure_tier(f, mine=None):
    """1 = in FISSURE_BEST's top tier, 2 = second best, 3 = the rest, and one you took off your fast ones (mine, as in fissure_fast)."""
    if isinstance(mine, dict) and mine.get(fissure_mark(f)) is False:
        return 3
    return next((n for n, places in enumerate(FISSURE_BEST, 1) if _place_name(f) in places), 3)


def fissure_fast(f, mine=None):
    """Is it a fast one? FISSURE_BEST and the Exterminations and Captures up to FAST_MAP seconds are, and mine, {fissure_mark: yes or no}, goes before that."""
    own = mine.get(fissure_mark(f)) if isinstance(mine, dict) else None
    return own if isinstance(own, bool) else fissure_tier(f) < 3 or f["mission"] in ("Extermination", "Capture") and (fissure_place(f) or 99) <= FAST_MAP


def fissure_where(f):
    """'Ukko (Void) + Meso/Neo relic': where it is, and what you get for finishing it (FISSURE_EXTRA)."""
    extra = FISSURE_EXTRA.get(_place_name(f))
    return f"{f['where']} + {extra} relic" if extra else f.get("where") or ""


def fissure_rank(f, order, mine=None):
    """To sort by: the fastest kind of mission first, of those the ones that aren't Steel Path, then VRC's best (fissure_tier), then the fast ones
    (fissure_fast), then the fastest map."""
    return fissure_speed(f, order, mine), f["kind"] == "Steel Path", fissure_tier(f, mine), not fissure_fast(f, mine), fissure_place(f) or 0


def fissure_wanted(f, rules, mine=None):
    """Is a fissure one you want to hear about? rules: [{"era", "mission", "kind", "fast"}], "" or left out = any, "fast": only fissure_fast's."""
    return any(all(rule.get(k) in (None, "", f[k]) for k in ("era", "mission", "kind")) and (not rule.get("fast") or fissure_fast(f, mine)) for rule in rules)


def discord_time(ts, now=None):
    """'at <t:1798160400:t>': Discord shows that as everyone's own time. With the date when it's not in the next 20 hours."""
    return f"at <t:{int(ts)}:t>" if ts - (now or time.time()) < 20 * 3600 else f"on <t:{int(ts)}:f>"


def crack_rows(owned, detail, contents, catalogue, platform, by, cache=None):
    """
    Your Lith to Axi relics, what you get the most plat from first: relic_report's rows with "refs" {refinement: how many you have}, "at" (your
    copy that gets you the most, by its refinement) and "avg" (plat per crack of that one).
    owned, detail: current_inventory's. Relics without a price aren't in it.
    """
    out = []
    for r in relic_report({k: n for k, n in owned.items() if n and k.split(" ")[0] in FISSURE_ERAS}, contents, catalogue, platform, by, 0, cache):
        if r["price"] is None:
            continue
        refs = {ref: n for ref, n in ((detail or {}).get(r["relic"]) or {}).items() if n} or {"Intact": r["qty"]}
        have = sorted(refs, key=RUN_REFINEMENTS.index)
        avg = lambda ref: r["ev_by"].get(ref, r["ev_intact"])
        at = max(have, key=avg)                                      # (as good refined as not: the one that cost no traces)
        out.append({**r, "refs": refs, "at": at, "avg": avg(at)})
    return sorted(out, key=lambda r: (-r["avg"], -r["qty"], _relic_sort_key(r["relic"])))


def fissures_with_best(fissures, rows, order=FISSURE_SPEED, mine=None):
    """[(fissure, your best relic for it or None)] with crack_rows' rows: the fast missions first (speed_order's list), then where you get the most, then the
    fast maps, then the ones open the longest. mine: your own fast ones (fissure_fast)."""
    best = {}
    for r in rows:
        for era in (r["relic"].split(" ")[0], "Omnia"):
            best.setdefault(era, r)

    def key(fb):
        plat, (speed, *place) = -(fb[1]["avg"] if fb[1] else -1), fissure_rank(fb[0], order, mine)
        return speed, plat, place, -fb[0]["until"]
    return sorted(((f, best.get(f["era"])) for f in fissures), key=key)


def varzia_stock(contents, catalogue, platform, cache, owned):
    """relic_report of the relics Varzia sells right now, the most plat per Aya first: every relic costs 1 Aya, so that's what one brings on
    average, opened Intact as she sells it. owned: {relic: how many you have}."""
    now = {n for n, v in relic_vaulted_map(catalogue).items() if v == RESURGENCE}
    rows = relic_report({r: owned.get(r, 0) for r in contents if r.lower() in now}, contents, catalogue, platform, "steady", 0, cache)
    return sorted(rows, key=lambda r: -(r["ev_intact"] or 0))


def varzia_spares(items, cache, now=None):
    """[(row, its values)] of your spare prime parts and sets that Varzia sells next, what they're worth together first."""
    out = [(r, item_values(r, cache)) for r in (items or {}).values() if r["tab"] != "Sets" and varzia_soon(r["slug"], r.get("vaulted"), now)]
    return sorted(((r, v) for r, v in out if v["spare"]), key=lambda rv: -(rv[1]["spare_worth"] or 0))


def varzia_frames(vaulted):
    """The Warframes Varzia sells right now. vaulted: inv_vaulted's."""
    known = {names.split()[0] for _out, _shut, names in PRIME_WAVES} | set(VARZIA_WITH)
    return sorted(prime_key(slug) for slug, v in vaulted.items() if v == RESURGENCE and slug.endswith("_prime_set") and prime_key(slug) in known)


def frames_text(frames):
    """['limbo', 'silva_and_aegis'] -> 'Limbo and Silva & Aegis'"""
    names = [f.replace("_", " ").title().replace(" And ", " & ") for f in frames]
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def sell_text(sig, max_rank=None, always=False):
    """'highest in 2 years (+29p)', with the rank for something that has them: 'R10: all-time high (+40p)'. A relic's starts with what it
    goes for. '' when it isn't good to sell, unless always."""
    if not sig or not (sig["good"] or always):
        return ""
    lead = f"{int(sig['price'] + 0.5)}p, " if sig.get("price") else f"R{sig['rank']}: " if max_rank and not always else ""
    extra = f" (+{_one_plat(sig['over'])}p)" if sig["kind"] == "high" and not sig.get("peak") else ""
    return lead + sig["why"] + extra


def sell_lines(sig):
    """Why something is good to sell now, for where there's more room: [the longest text, ... the shortest]. d, Dec 25: "some of this text is confusing",
    "make better explanations"."""
    why, over, usual = sig["why"], _one_plat(sig["over"]), f"{_one_plat(sig['usual'])}p" if sig["usual"] else ""
    if sig["kind"] == "soon":
        return [f"{why}, so it'll likely drop", why]
    if sig["kind"] == "new":
        return ["it's new, and those keep getting cheaper", why]
    if sig["kind"] != "high" or not usual:
        return [sell_text(sig, always=True), why]
    if sig.get("peak"):
        return [f"still {over}p over its usual {usual}, already down from {sig['peak']}p", f"still {over}p over usual, already down from {sig['peak']}p", why]
    return [why.replace(" usual", f" its usual {usual}")] if why.endswith(" usual") else [f"{why}, usually {usual}", why]


def riven_sell(row, low, today=None):
    """sell_signal for a weapon's unrolled rivens: what they were really sold for the last two weeks (Warframe's own figures) against the
    weeks before. row: riven_history's. low: the trash price now, which has to be up too."""
    sold = (row or {}).get("sold") or []
    today = int(today or time.time() // DAY)
    if len(sold) < 20 or today - sold[-1][0] > 21 or not low:
        return None
    last, price = sold[-1][0], statistics.mean(p for _d, p in sold[-2:])
    seen = [(today - d, p) for d, p in sold[:-2] + [(d, p) for d, p in (row.get("trash") or []) if d < today]]
    got = sell_signal({(last - d) // 7: p for d, p in sold[:-2]}, min(price, low), up=SELL_UP_RIVEN, seen=seen)
    return got if got and price >= SELL_MIN else None


def daily_statistics(items, platform, stop=None, download=True):
    """{slug: what warframe.market's /statistics would say} for the items the day's file has; {} without the file.
    download=False: from the last file that's here, as long as it isn't too old."""
    ids = {it["id"]: it["slug"] for it in items if it.get("id")}
    if not ids or not (daily_ready(platform, stop) if download else daily_here(platform)):
        return {}
    out = {}
    try:
        db = _daily_db()
        try:
            known = {i for i, in db.execute("SELECT item FROM items")}
            first = daily_wanted() - DAILY_DAYS + 1
            for item, slug in ids.items():
                rows = _daily_sales(db, item, first)
                if rows or item in known:                            # (known, no sales: that's what it's worth knowing)
                    out[slug] = {"payload": {"statistics_closed": {"90days": rows}}, "file_day": _daily_newest["day"]}
        finally:
            db.close()
    except sqlite3.Error as e:
        logger.warning("daily prices: %s", e)
        return {}
    return out


def daily_has(items, platform, stop=None):
    """The ones among these items that are in the day's file. The others are asked about one by one."""
    items = list(items)
    if not items or not daily_ready(platform, stop):
        return []
    try:
        db = _daily_db()
        try:
            known = {i for i, in db.execute("SELECT item FROM items UNION SELECT DISTINCT item FROM sales")}
        finally:
            db.close()
    except sqlite3.Error:
        return []
    return [it for it in items if it.get("id") in known]


def live_checks(items, platform, stop=None):
    """How many of these items warframe.market has to be asked about one by one: what a price check's time depends on."""
    items = list(items)
    return len(items) - len(daily_has(items, platform, stop))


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

# A job on GitHub counts the sellers of every relic, prime part and set once a day (tools/seller_counts.py): the app reads that small file.
# One by one on warframe.market only without it: other platforms, or when the job didn't run for days.

POPULARITY_FILE = os.path.join(HERE, "reliquary_popularity.json")
POPULARITY_MAX_AGE = DAY  # seller counts change slowly; re-check once a day
SELLERS_URL = f"https://github.com/{GITHUB_REPO}/releases/download/prices/seller-counts.json"
SELLERS_LATE = 4 * DAY    # counts from that file are good enough this long, when the job is late or failed
_sellers_failed = {"ts": 0.0}


def load_popularity(platform):
    return _read_json(POPULARITY_FILE, {}).get(platform, {})


def sellers_due(platform, now=None):
    """Can there be a newer file with seller counts on GitHub than the one that was read last?"""
    now = now or time.time()
    if platform != "pc" or not SELLERS_URL or now - _sellers_failed["ts"] < DAILY_RETRY:
        return False
    made = (_read_json(POPULARITY_FILE, {}).get("file") or {}).get("made", 0)
    return made // DAY < steady_rollover(now) // DAY


def sellers_ready(platform, now=None):
    """Put the newest seller counts from GitHub with the saved ones, when there can be newer. True if there were. For a working thread."""
    now = now or time.time()
    if not sellers_due(platform, now):
        return False
    try:
        data = json.loads(http_bytes(SELLERS_URL, timeout=60))
        made, sellers, ranked = data["made"], data["sellers"], data.get("ranked") or {}
        whole = lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0
        if not whole(made) or made > now + DAY or not sellers or not all(whole(n) for n in sellers.values()) or \
                not all(isinstance(two, list) and len(two) == 2 and all(map(whole, two)) for two in ranked.values()):
            raise ValueError("not a list of seller counts")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as e:
        logger.warning("seller counts from GitHub: %s", e)
        _sellers_failed["ts"] = now
        return False
    new = []

    def add(d):
        if made <= (d.get("file") or {}).get("made", 0):
            return
        pop = d.setdefault(platform, {})
        for slug, n in sellers.items():
            if made > pop.get(slug, {}).get("ts", 0):                # (counted here after that: that one stays)
                pop[slug] = {**{k: v for k, v in pop.get(slug, {}).items() if k != "online"}, "ts": made, "sellers": n, "file": True}
        for slug, two in ranked.items():                             # (mods and arcanes: only from this file)
            pop[slug] = {"ts": made, "ranked": two, "file": True}
        d["file"] = {"made": made}
        new.append(made)
    _update_json(POPULARITY_FILE, add)
    if made // DAY < steady_rollover(now) // DAY:                    # today's isn't there yet
        _sellers_failed["ts"] = now
    logger.info("seller counts from GitHub: %s", f"{len(sellers)} items" if new else "nothing new")
    return bool(new)


def count_sellers(reply):
    """{'sellers': visible sell orders, 'online': of those, sellers online or in game} from /orders/item/{slug}."""
    data = (reply or {}).get("data") or []
    if isinstance(data, dict):  # {"sell": [...], "buy": [...]} shape
        data = [{**o, "type": "sell"} for o in data.get("sell") or []]
    sells = [o for o in data if o.get("type", "sell") == "sell" and o.get("visible", True)]
    online = sum((o.get("user") or {}).get("status") in ("ingame", "online") for o in sells)
    return {"sellers": len(sells), "online": online}


def count_ranked(reply, top):
    """[how many sell a mod or arcane unranked, how many maxed] from /orders/item/{slug}."""
    ranks = [o.get("rank") or 0 for o in (reply or {}).get("data") or [] if o.get("type") == "sell" and o.get("visible", True)]
    return [ranks.count(0), ranks.count(top)]


def count_trades(payload):
    """Sales in the last 90 days from warframe.market's price history (/v1/items/{slug}/statistics)."""
    days = (((payload or {}).get("payload") or payload or {}).get("statistics_closed") or {}).get("90days") or []
    return sum(d.get("volume") or 0 for d in days)


def popularity_stale(entry, now=None, trades=False):
    """Needs a re-count: never counted, over a day old (SELLERS_LATE when it's from GitHub's file), or (trades=True) no 90 day
    trade count yet."""
    now = now or time.time()
    return (not entry or now - entry.get("ts", 0) > (SELLERS_LATE if entry.get("file") else POPULARITY_MAX_AGE)
            or (trades and now - entry.get("ts_trades", 0) > POPULARITY_MAX_AGE))


def fetch_popularity(slugs, platform, progress=None, stop=None, trades=False, items=(), live=True):
    """Count sellers for each slug (one request each, rate limited) and save them. trades=True also gets each
    one's 90 day trade count (used for relics): from the day's file for those in `items` (from the catalogue), else a
    second request each. live=False: only what the day's file has, no requests. Returns the saved dict."""
    pop, now, new = load_popularity(platform), time.time(), {}
    slugs = list(slugs)

    def add(slug, got):
        pop[slug] = {**pop.get(slug, {}), **got}
        new[slug] = {**new.get(slug, {}), **got}

    def handle(slug, reply):
        add(slug, {"ts": time.time(), "file": False, **count_sellers(reply)})

    def handle_trades(slug, reply):
        add(slug, {"ts_trades": time.time(), "trades": count_trades(reply)})

    def save():                                                      # (only what's new: the file from GitHub may have come in between)
        _update_json(POPULARITY_FILE, lambda d: [d.setdefault(platform, {}).setdefault(s, {}).update(got) for s, got in new.items()])
    todo = [s for s in slugs if popularity_stale(pop.get(s), now)]
    jobs = [(s, "sellers") for s in todo]
    if trades:
        count = {s for s in slugs if now - pop.get(s, {}).get("ts_trades", 0) > POPULARITY_MAX_AGE}
        for slug, reply in daily_statistics([it for it in items if it["slug"] in count], platform, stop, download=False).items():
            handle_trades(slug, reply)
            count.discard(slug)
        jobs += [(s, "trades") for s in slugs if s in count]
    if not live:
        if new:
            save()
        return pop
    request = lambda j: (get(f"/orders/item/{j[0]}", platform) if j[1] == "sellers"
                         else get_v1(f"/items/{j[0]}/statistics", platform))
    _fetch_many(jobs, request, lambda j, r: (handle if j[1] == "sellers" else handle_trades)(j[0], r),
                save, progress, stop)
    return pop


# ----- does it sell fast or slow (d picked it on Dec 25): the listings that are up against how many sell in a week
SPEED_FAST = 1.0          # no more listings than sell in a week. On Dec 25 that was 1 in 8 prime sets and parts, and about 1 in 4 unranked mods and arcanes
SPEED_SURE = 30           # ...and this many a week have to sell, so a good day of something rare doesn't count as fast
SPEED_SLOW = 4.0          # this many weeks' worth of listings are up
SPEED_WORDS = {"fast": "Fast", "slow": "Slow", "": "Normal"}


def sellers_of(pop, item, of, now=None):
    """How many listings of exactly this are up, by the day's count (pop: load_popularity's). None when that isn't known: relics by refinement, a rank in between,
    a count that's days old."""
    e = pop.get(item["slug"]) or {}
    if not e or (now or time.time()) - e.get("ts", 0) > SELLERS_LATE or of.get("subtype") not in (None, "regular") or "relic" in (item.get("tags") or []):
        return None
    if item.get("maxRank"):
        at = {0: 0, item["maxRank"]: 1}.get(of.get("rank") or 0)
        return e["ranked"][at] if at is not None and e.get("ranked") else None
    return e.get("sellers")


def sell_speed(sold, sellers):
    """
    How fast something sells -> {"speed": "fast", "slow" or "" in between, "sold": a week, "sellers", "weeks": how long the listings that are up would last}.
    None when that can't be told: how many sold isn't known, or how many sell it. What hardly sells is slow, however few people sell it.
    """
    if sold is None or sellers is None and sold >= MANY_SOLD:
        return None
    weeks = None if sellers is None else sellers / max(sold, 0.5)
    speed = "slow" if sold < MANY_SOLD or weeks >= SPEED_SLOW else "fast" if weeks <= SPEED_FAST and sold >= SPEED_SURE else ""
    return {"speed": speed, "sold": sold, "sellers": sellers, "weeks": weeks}


def speed_text(speed):
    """'6,239 sold in the last week, 447 listings are up', for the small text over a tag."""
    if speed is None:
        return ""
    return f"{speed['sold']:,} sold in the last week" + ("" if speed["sellers"] is None else
                                                         f", {speed['sellers']:,} listing{' is' if speed['sellers'] == 1 else 's are'} up")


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
        "outlook": outlook(e, vaulted, varzia_soon(slug, vaulted)),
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


def load_history(sure=False):
    return _read_json(HISTORY_FILE, {"snapshot": None, "entries": []}, sure)


def clear_history():
    """Forget all entries but keep the current list as the starting point for the next change."""
    with _file_lock:
        h = load_history(sure=True)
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
        h = load_history(sure=True)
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
        h = load_history(sure=True)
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


REROLL_TOOL_FILE = os.path.join(HERE, "reliquary_reroll_tool.txt")        # the name of a program of yours that grades rivens while you reroll, one line. No file, no button
REROLL_TOOL_PLACES = tuple(os.path.join(os.path.expanduser("~"), *f) for f in (("Downloads",), ("Desktop",), ("Documents",), ("OneDrive", "Desktop"), ("OneDrive", "Documents")))


def reroll_tool_name():
    """What's in REROLL_TOOL_FILE, "" without one."""
    try:
        with open(REROLL_TOOL_FILE, encoding="utf-8-sig") as f:
            return f.readline().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def reroll_tool(tools=()):
    """The file that starts it if you have it, else None: one of your tools (their paths), or in a folder with its name where you'd unzip it. The newest one."""
    name = reroll_tool_name()
    if not name:
        return None
    starter, folder = f"Launch {name} - Windows.cmd", glob.escape(name) + "*"
    found = [p for p in tools if os.path.basename(p) == starter and os.path.isfile(p)]
    if not found:
        found = [p for place in REROLL_TOOL_PLACES for inside in ((folder,), (folder, folder))
                 for p in glob.glob(os.path.join(glob.escape(place), *inside, glob.escape(starter)))]
    return max(found, key=os.path.getmtime, default=None)


def tool_icon(path, size):
    """The picture of a My tools entry: its program's own icon as a PNG with see-through edges, or None. A script has
    none of its own: that's the .ico beside it with its name, the one it says it uses, or the only one there."""
    try:
        if path.lower().endswith(".lnk"):
            path, icon, nr = _shortcut(path)
            data = _read_icon(icon, size, nr) if icon else None
            if data or not path:                              # (an icon file that's gone: what it starts still has one)
                return data
        ext = os.path.splitext(path)[1].lower()
        if ext in (".exe", ".dll", ".ico"):
            return _read_icon(path, size)
        folder, stem = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0].lower()
        icons = [f for f in os.listdir(folder) if f.lower().endswith(".ico")]
        own = ([f for f in icons if f.lower() == stem + ".ico"] or (_script_icons(path) if ext in SCRIPT_EXTS else [])
               or (icons if len(icons) == 1 else []))
        return _read_icon(os.path.join(folder, own[0]), size) if own else None
    except (OSError, ValueError) as e:
        logger.info("no icon for %s: %s", path, e)
        return None


SCRIPT_EXTS = (".ahk", ".py", ".pyw", ".bat", ".cmd")


def _script_icons(path):
    """The .ico files a script names in its code (AutoHotkey's TraySetIcon, tkinter's iconbitmap) that are really there."""
    with open(path, "rb") as f:
        raw = f.read(2 ** 20)
    found = []
    for line in raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", "replace").splitlines():
        if line.lstrip()[:1] in (";", "#"):                   # a comment
            continue
        for m in re.finditer(r"\.ico\b", line, re.I):          # back to the quote, or to AutoHotkey 1's %A_ScriptDir%
            name = re.split(r"[\"'%{}()<>|*?=,]", line[:m.end()])[-1].strip()
            full = os.path.normpath(os.path.join(os.path.dirname(path), name.lstrip("\\/")))
            if full not in found and os.path.isfile(full):
                found.append(full)
    return found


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


def load_settings(sure=False):
    return _read_json(SETTINGS_FILE, {}, sure)


def save_settings(**kw):
    _update_json(SETTINGS_FILE, lambda s: s.update(kw))


def http_bytes(url, timeout=30, packed=False):
    """packed: ask for it gzipped (a tenth of the size for AlecaFrame's stats)."""
    req = urllib.request.Request(url, headers={"User-Agent": user_agent(url), "Accept": "*/*",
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
        raise ValueError(f"Didn't understand AlecaFrame's answer ({len(raw)} bytes): {raw[:80]!r}")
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
                raise RuntimeError("AlecaFrame didn't take the token. Make sure it's a PUBLIC token with 'relics' ticked (not your userHash).")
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
        raise RuntimeError("Couldn't get your relics from AlecaFrame:\n  " + "\n  ".join(errors) + "\n" + help_msg)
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
KUVA_FILE = os.path.join(HERE, "reliquary_my_kuva.json")          # your Kuva over time (note_kuva): AlecaFrame's stats don't have it
STAT_FIELDS = [  # (key in AlecaFrame's data, label, "balance" = amount you have / "count" = how many that day)
    ("plat", "Platinum", "balance"),
    ("ducats", "Ducats", "balance"),
    ("endo", "Endo", "balance"),
    ("kuva", "Kuva", "balance"),          # from the inventory instead (note_kuva)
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
    parts = [(name_of(i), i) for i in catalogue if is_prime_part(i, False)]
    out = {}
    for st in (i for i in catalogue if _is_set(i)):
        base = name_of(st).removesuffix(" Set") + " "
        out[st["slug"]] = [p for name, p in parts if name.startswith(base)]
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
    Vaulted: relics by their own flag, parts by their relics, sets when all their parts are vaulted. What Varzia sells right now counts as
    vaulted ("vaulted" is RESURGENCE then).
    Relics also get "soon": which of those parts Varzia sells next (varzia_soon).
    """
    want_v = {"Vaulted": True, "Not vaulted": False}.get(vaulted)
    vaulted_ok = lambda v: want_v is None or v is not None and bool(v) is want_v
    by_norm = {norm(name_of(i)): i for i in catalogue if is_prime_part(i, False)}
    pv = lambda it: part_vaulted(relic_index.get(norm(name_of(it)), []), it)
    soon = varzia_next() if kind == CHAT_KINDS[0] else None
    soon = {it["slug"] for it in by_norm.values() if prime_key(it["slug"]) in soon["primes"] and pv(it) is True} if soon else set()
    type_ok = lambda it: ptype == "Any type" or item_type(it) == ptype
    out = []
    if kind == "Prime parts":
        for it in by_norm.values():
            if type_ok(it) and vaulted_ok(pv(it)):
                out.append({"name": name_of(it), "link": chat_link(it, kind), "item": it, "slug": it["slug"],
                            "parts": [it], "vaulted": pv(it), "type": item_type(it)})
    elif kind == "Prime sets":
        sp = set_parts(catalogue)
        for st in (i for i in catalogue if _is_set(i)):
            v = all_vaulted(pv(p) for p in sp.get(st["slug"], []))
            if type_ok(st) and vaulted_ok(v):
                out.append({"name": name_of(st), "link": chat_link(st, kind), "item": st, "slug": st["slug"],
                            "parts": [st], "vaulted": v, "type": item_type(st)})
    else:
        vmap = relic_vaulted_map(catalogue)
        relic_slug = {name_of(i): i["slug"] for i in catalogue if "relic" in (i.get("tags") or [])}
        for relic, states in contents.items():
            if relic.startswith("Requiem"):
                continue
            v = vmap.get(relic.lower())
            if not vaulted_ok(v):
                continue
            intact = states.get("Intact") or next(iter(states.values()), {})
            parts = [by_norm[norm(n)] for n in intact if norm(n) in by_norm and type_ok(by_norm[norm(n)])]
            if parts:
                out.append({"name": f"{relic} Relic", "link": chat_link(f"{relic} Relic", kind), "item": None,
                            "slug": relic_slug.get(f"{relic} Relic"), "parts": parts, "vaulted": v, "type": "",
                            "soon": {p["slug"] for p in parts} & soon})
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
    A relic whose best part Varzia sells next ("soon" is True) "counts" for VARZIA_BUY less than that price, in the order too, but it's never dropped for it.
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
        thin, soon = bool(best) and is_thin(cache[best["slug"]], by), bool(best) and best["slug"] in c.get("soon", ())
        pop = popularity.get(c.get("slug")) or {}
        hits = [(v, p["slug"]) for v, p in priced if v >= min_price] if min_price > 0 else \
            [(cache.get(p["slug"], {}).get(by), p["slug"]) for p in c["parts"]]
        rows.append({**c, "price": price, "thin": thin, "sellers": pop.get("sellers"), "online": pop.get("online"),
                     "trades": pop.get("trades"),
                     "best": name_of(best) if best is not None and c["item"] is None else "", "hits": hits,
                     "soon": soon, "counts": None if price is None else price * (1 - VARZIA_BUY * soon)})
    if popular_only:
        rows = popular_relics(rows, min_sellers)
    by_price = lambda r: 1 if r["counts"] is None else -r["counts"]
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
RUN_WHISPER_FILE = os.path.join(HERE, "reliquary_run_whispers.txt")    # the ones you clicked Send for on Relic Runs
CHAT_ASK_FILE = os.path.join(HERE, "reliquary_chat_ask.txt")     # the auto-post script asks which chat tab is open (tab_asked)...
CHAT_TAB_FILE = os.path.join(HERE, "reliquary_chat_tab.txt")     # ...and Reliquary answers (answer_tab)
AUTOPOST_VERSION = 15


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
; Before starting: open chat in Warframe and select the Trade tab, then close chat. __L_NEXT__ sends to the tab that's open (a DM
; too), automatic posting only while that's Trade (ONLY_TRADE). Test with __L_NEXT__ once and check the message arrived in Trade before posting automatically.

; ---------- settings (edit and save, then double-click this file again) ----------
INTERVAL_SEC := 125              ; trade chat allows one message every 120 seconds
MAX_MINUTES  := 30               ; automatic posting switches itself off after this many minutes
OPEN_CHAT    := "t"              ; your Warframe key for opening chat
OPEN_DELAY   := 700              ; ms to wait after opening chat before pasting (raise it if nothing gets pasted)
PASTE        := true             ; true = paste the message; false = type it out (slower - use if pasting fails)
GAME         := "ahk_exe Warframe.x64.exe"
BACKGROUND   := true             ; automatic: true = post even while another window is in front (see above);
                                 ;      false = only while Warframe is the active window
ONLY_TRADE   := __TRADE__             ; automatic: true = never post in another tab than Trade (Reliquary: Settings > Auto-post)
; ---------------------------------------------------------------------------------

MSG_FILE := A_ScriptDir "\reliquary_chat_messages.txt"
LAST_FILE := A_ScriptDir "\reliquary_autopost_last.txt"   ; the last message sent, for Reliquary to show
WHISPER_FILE := A_ScriptDir "\reliquary_whispers.txt"     ; your list of buyers: number, when they posted, message (tabs between),
                                                          ; and for one whose Send you just clicked: click number|when
WHISPER_SENT := A_ScriptDir "\reliquary_whispers_sent.txt" ; the numbers sent, for Reliquary to tick off (-3 = click 3 wasn't sent)
BOX_FILE := A_ScriptDir "\reliquary_chat_box.txt"        ; where Trade Watch saw the text box of chat (BoxEmpty)
RUN_FILE := A_ScriptDir "\reliquary_run_whispers.txt"     ; the same for the Sends you clicked on Reliquary's Relic Runs
ASK_FILE := A_ScriptDir "\reliquary_chat_ask.txt"         ; "which tab is open?" to Reliquary: number x y w h (of the game's window)
TAB_FILE := A_ScriptDir "\reliquary_chat_tab.txt"         ; its answer: number tab
OLD_SEC := __OLD_SEC__                    ; the tips say so when a buyer's message is older than this
NOW_SEC := __NOW_SEC__                     ; a click on Send this long ago doesn't send anything anymore
whispered := Map(), givenUp := Map(), busy := false, missed := false, elsewhere := false, holdUntil := 0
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
    for old in [WHISPER_FILE, RUN_FILE] ; those are long gone
        try FileDelete old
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

; trade: only if Trade is the open tab in chat (automatic posting). Your own key press sends to whatever tab is open.
SendNext(trade := false) {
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
    if !SendChat(msg, trade) {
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
Buyers(file := WHISPER_FILE) {
    todo := []
    try {
        for line in StrSplit(FileRead(file, "UTF-8"), "`n", "`r") {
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
    if !(buyer := NextClicked())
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

; Everyone you may have clicked Send for: your buyers, and hosts on Relic Runs.
Clicked() {
    all := Buyers()
    all.Push(Buyers(RUN_FILE)*)
    return all
}

; The first buyer whose Send you clicked and who hasn't had theirs, or 0.
NextClicked() {
    first := 0, firstClick := 0
    for buyer in Clicked() {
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
    for buyer in Clicked() {
        click := buyer.Length > 3 ? StrSplit(buyer[4], "|")[1] : ""
        if (click != "" && !givenUp.Has(click)) {
            givenUp[click] := true
            try FileAppend "-" click "`n", WHISPER_SENT, "UTF-8-RAW"
        }
    }
    Tip(why " - nothing sent." (FileExist(WHISPER_FILE) ? " A buyer is still on your list: __L_NEXT__ in game sends it." : ""))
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
; tab: "trade" when it says SEND MESSAGE TO TRADING, "other" when it's someone else, "" when it can't tell.
BoxEmpty(&x := 0, &y := 0, &tab := "") {
    tab := ""
    try {
        part := StrSplit(Trim(FileRead(BOX_FILE), " `r`n"), " ")
        x := Integer(part[1]), y := Integer(part[2]), spots := StrSplit(part[3], ";")
        trading := part.Length > 3 ? StrSplit(part[4], ";") : []       ; places in the word TRADING
    } catch
        return false
    w := 1, h := 1, there := 0, isTrade := 0
    for list in [spots, trading]
        for i, spot in list {
            list[i] := StrSplit(spot, ",")
            w := Max(w, list[i][1] + 1, list[i][3] + 1), h := Max(h, list[i][2] + 1)
        }
    screen := DllCall("GetDC", "Ptr", 0, "Ptr"), dc := DllCall("CreateCompatibleDC", "Ptr", screen, "Ptr")
    bmp := DllCall("CreateCompatibleBitmap", "Ptr", screen, "Int", w, "Int", h, "Ptr")
    old := DllCall("SelectObject", "Ptr", dc, "Ptr", bmp, "Ptr")
    DllCall("BitBlt", "Ptr", dc, "Int", 0, "Int", 0, "Int", w, "Int", h, "Ptr", screen, "Int", x, "Int", y, "UInt", 0xCC0020)
    for spot in spots
        there += Light(dc, spot[1], spot[2]) - Light(dc, spot[3], spot[2]) >= 25
    for spot in trading
        isTrade += Light(dc, spot[1], spot[2]) - Light(dc, spot[3], spot[2]) >= 25
    DllCall("SelectObject", "Ptr", dc, "Ptr", old), DllCall("DeleteObject", "Ptr", bmp)
    DllCall("DeleteDC", "Ptr", dc), DllCall("ReleaseDC", "Ptr", 0, "Ptr", screen)
    if (there < spots.Length * 0.75)      ; (the mouse may lie over a few)
        return false
    if trading.Length
        tab := isTrade >= trading.Length * 0.8 ? "trade" : "other"
    return true
}

; Which tab is open in chat: "trade", "other", or "" when chat is closed or it can't tell. By the text box, or else (something is
; typed in it, chat was moved, or Trade Watch never saw it) Reliquary looks.
OpenTab() {
    static n := 0
    if (BoxEmpty(, , &tab) && tab != "")
        return tab
    if !FileExist(OWNER_FILE)             ; started without Reliquary: nobody to ask
        return ""
    n += 1
    ask := A_TickCount "-" n
    try {
        WinGetClientPos &gx, &gy, &gw, &gh, GAME
        try FileDelete TAB_FILE
        f := FileOpen(ASK_FILE, "w", "UTF-8-RAW")
        f.Write(ask " " gx " " gy " " gw " " gh "`n")
        f.Close()
    } catch
        return ""
    Loop 60 {                             ; (the first time it has to start its reader)
        Sleep 100
        try {
            said := StrSplit(Trim(FileRead(TAB_FILE), " `r`n"), " ")
            if (said[1] = ask)
                return said.Length > 1 ? said[2] : ""
        }
    }
    try FileDelete ASK_FILE
    return ""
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

; Another tab than Trade is open, or it can't tell: nothing is posted.
NotTrade(tab, saved) {
    global busy, elsewhere
    elsewhere := true
    A_Clipboard := saved
    busy := false
    Tip(tab = "" ? "Can't see which chat tab is open - nothing posted. Open chat on the Trade tab and try again."
                 : "Chat isn't on the Trade tab - nothing posted. Open the Trade tab and try again.")
    return false
}

; Open chat, paste msg, press Enter. False: nothing was sent (missed: the text didn't get into the box; elsewhere: another tab
; than Trade is open). trade: only if Trade is the open tab.
SendChat(msg, trade := false) {
    global busy, missed, elsewhere
    missed := false, elsewhere := false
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
    tab := ""
    if (!BoxEmpty(, , &tab) && !(trade && (tab := OpenTab()) != "")) {      ; chat is closed, or it can't tell
        if Lost(saved)
            return false
        Send OPEN_CHAT
        Sleep OPEN_DELAY
    }
    if (trade && tab != "trade" && (tab != "other" || !BoxEmpty()))
        tab := OpenTab()
    if (trade && tab != "trade")
        return NotTrade(tab, saved)
    Loop 2 {
        if Lost(saved)
            return false
        if BoxEmpty(&x, &y, &tab) {    ; chat is open: the key for it does nothing then, so select the box with a click
            if (trade && tab = "other")
                return NotTrade(tab, saved)            ; you just went to another tab
            ClickBox(x, y)
        }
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
    if (A_TickCount < holdUntil) {        ; the last one didn't get into chat: not again right away
        if !elsewhere
            return
        if !(WinActive(GAME) && BoxEmpty(, , &tab) && tab = "trade") {
            ToolTip("Auto-post paused - open the Trade tab in chat   (__L_AUTO__ = stop)", 20, 60, 2)
            return
        }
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
    holdUntil := 0
    if !SendNext(ONLY_TRADE)
        holdUntil := elsewhere ? A_TickCount + INTERVAL_SEC * 1000 : missed ? A_TickCount + 30000 : 0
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
    _write_whispers(WHISPER_FILE, lines, WHISPER_SENT_FILE)


def save_run_whispers(lines):
    """The ones you clicked Send for on Relic Runs, like save_whispers' with (click number, when): [(n, text, when, (n, when))].
    They're kept apart from your buyers: the send key never sends them, and auto-post goes on. None: there are none."""
    _write_whispers(RUN_WHISPER_FILE, lines and [(f"r{n}", *rest) for n, *rest in lines])


def _write_whispers(file, lines, *others):
    with _file_lock:
        if lines is None:
            for path in (file, *others):
                try:
                    os.remove(path)
                except OSError:
                    pass
            return
        tmp = file + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
            stamp = lambda t: time.strftime("%Y%m%d%H%M%S", time.localtime(t))
            f.writelines(f"{n}\t{stamp(posted)}\t{' '.join(text.split())}" + "".join(f"\t{c}|{stamp(at)}" for c, at in click) + "\n"
                         for n, text, posted, *click in lines)
        os.replace(tmp, file)


def save_chat_box(box):
    """Where chat's text box is on screen, for the auto-post script: "x y spots trading" (RqTab.Box). It clicks there before it
    pastes, looks there whether the text arrived, and whether it's the Trade tab's."""
    with _file_lock:
        tmp = CHAT_BOX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(box)
        os.replace(tmp, CHAT_BOX_FILE)


def chat_box_at():
    """(x, y) on screen of the text in chat's text box, as it was seen last, or None."""
    try:
        with open(CHAT_BOX_FILE, encoding="utf-8") as f:
            x, y = f.read(40).split()[:2]
        return int(x), int(y)
    except (OSError, ValueError):
        return None


def read_whispers_sent(failed=False):
    """The numbers (save_whispers) the auto-post script has sent. failed: the click numbers it couldn't send."""
    try:
        with open(WHISPER_SENT_FILE, encoding="utf-8") as f:
            return {abs(int(x)) for x in f.read().split() if x.lstrip("-").isdigit() and x.startswith("-") == failed}
    except OSError:
        return set()


def read_runs_sent():
    """The numbers (save_run_whispers) the auto-post script has sent."""
    try:
        with open(WHISPER_SENT_FILE, encoding="utf-8") as f:
            return {int(x[1:]) for x in f.read().split() if x[:1] == "r" and x[1:].isdigit()}
    except OSError:
        return set()


def tab_asked():
    """The auto-post script wants to know which chat tab is open: (number, the game's window (x, y, w, h)), or None."""
    try:
        with open(CHAT_ASK_FILE, encoding="utf-8") as f:
            ask, *window = f.read().split()
        window = tuple(int(n) for n in window)
    except (OSError, ValueError):                       # nothing asked, or it's still writing
        return None
    if len(window) != 4:
        return None
    try:
        os.remove(CHAT_ASK_FILE)
    except OSError:                                     # (still open there: the next look has it)
        return None
    return ask, window


def answer_tab(ask, tab):
    with _file_lock:
        tmp = CHAT_TAB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"{ask} {tab}")
        os.replace(tmp, CHAT_TAB_FILE)


def find_tab(reader, area, window):
    """Which chat tab is open, as ScreenReader.read_tab says it, wherever chat is in the game's window (x, y, w, h). area: where you said
    it is, or None. "": chat is closed, or it can't tell."""
    x, y, w, h = window
    looks = ([area] if area else []) + ([(x, y + TAB_AROUND, w, h - 2 * TAB_AROUND)] if w > 300 and h > 300 else [])
    # (the tabs are only looked for in the upper part of what it looks at)
    looks += [(x, y + h * n // 4 + TAB_AROUND, w, h - h * n // 4 - 2 * TAB_AROUND) for n in (1, 2)] if h > 600 and w > 300 else []
    for box in looks:
        tab = reader.read_tab(*box)
        if tab:
            return tab
    if not area:
        return ""
    reader.tab, reader.tab_at, reader.box_seen = "", 0, False                # chat of another size: Windows' reader
    _other_tab_in(reader, reader.read(area[0], area[1], area[2], area[3] + TAB_AROUND, passes=CHAT_PASSES))
    return reader.tab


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
            return (f"'{key}' by itself would stop you from typing it anywhere. Add Ctrl or Alt, e.g. ^{m.group('key')} "
                    f"(Ctrl+{m.group('key').upper()}).")
        norm_key = key.strip().lower()
        if norm_key in seen:
            return f"{key_label(key)} is used twice. Each action needs its own key."
        seen[norm_key] = action
    return None


def write_autopost_script(keys=None, only_trade=True):
    """Write the AutoHotkey script next to the app (kept up to date with this version), with the user's keys
    (Settings > Auto-post keys; defaults F7, F9, F10, F11, F12). only_trade: automatic posting (not the send key) never posts in another chat tab than Trade. Returns its path."""
    keys = autopost_keys(keys)
    text = AUTOPOST_AHK.replace("__TRADE__", "true" if only_trade else "false")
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
Add-Type -Namespace Rq -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v); [DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); [DllImport("user32.dll")] public static extern int GetSystemMetrics(int i);'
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
    // Which chat tab is open: "trade", "recruit" (Recruiting), "private" (a player's), "other", or "" (can't tell). By the gray text in the box you type in, or, with
    // something typed there, by the Trade tab's icon (CHAT_TAB): dark on white while it's open, light on dark otherwise.
    // CHAT_BOX is a picture of SEND MESSAGE TO TRADING, 11 rows high, column by column; compared letter by letter, so the
    // mouse can lie over a few. RECRUIT_BOX is RECRUITING, which starts at column RecruitAt; RECRUIT_TAB is that tab's icon.
    const int Tall = 11, First = 13;                     // letters before TRADING
    const int IconW = 22, IconH = 19, RecruitAt = 135;
    static int[] icon, icon2; static int[][] spots, spots2; static int[] iconAt;
    static int left, top;                                // where the picture is on the screen: `at` and `iconAt` are in the screen's pixels, whatever part is looked at
    static int[] pic, pic2; static int wide; static int[][] letters, letters2, probes, trading; static int[] at; static bool seen;
    // A picture, half a byte a pixel.
    static int[] Dots(string packed, int tall) {
        var d = Convert.FromBase64String(packed); var to = new int[d.Length * 2 / tall * tall];
        for (int i = 0; i < to.Length; i++) to[i] = i % 2 == 0 ? d[i / 2] >> 4 : d[i / 2] & 15;
        return to;
    }
    // Where each letter in it starts and ends.
    static int[][] Letters(int[] p) {
        var found = new System.Collections.Generic.List<int[]>();
        int from = -1, w = p.Length / Tall;
        for (int x = 0; x <= w; x++) {
            bool ink = false;
            for (int y = 0; y < Tall && x < w; y++) ink |= p[x * Tall + y] > 4;
            if (ink && from < 0) from = x;
            if (!ink && from >= 0) { found.Add(new[] { from, x }); from = -1; }
        }
        return found.ToArray();
    }
    // Places in an icon where it's much brighter than 4 pixels to the right, or darker.
    static int[][] Spots(int[] p) {
        var pairs = new System.Collections.Generic.List<int[]>();
        for (int x = 0; x + 4 < IconW; x += 2) for (int y = 1; y < IconH; y += 3)
            if (Math.Abs(p[x * IconH + y] - p[(x + 4) * IconH + y]) >= 12) pairs.Add(new[] { x, y, p[x * IconH + y] > p[(x + 4) * IconH + y] ? 1 : -1 });
        return pairs.ToArray();
    }
    static RqTab() {
        pic = Dots("__CHAT_BOX__", Tall); wide = pic.Length / Tall; letters = Letters(pic);
        pic2 = Dots("__RECRUIT_BOX__", Tall); letters2 = Letters(pic2);
        var pairs = new System.Collections.Generic.List<int[]>();
        for (int n = 0; n < First; n++) {                 // a bright spot of each letter and a dark one next to it
            bool done = false;
            for (int x = letters[n][0]; x < letters[n][1] && !done; x++) for (int y = 2; y < Tall - 1 && !done; y++)
                foreach (int to in new[] { 3, -3 })
                    if (!done && x + to >= 0 && pic[x * Tall + y] >= 14 && pic[(x + to) * Tall + y] == 0) {
                        pairs.Add(new[] { x, y, x + to }); done = true;
                    }
        }
        probes = pairs.ToArray();
        pairs.Clear();
        for (int n = First; n < letters.Length; n++) {    // and up to three in each letter of TRADING, for the auto-post script
            int got = 0;
            for (int y = 2; y < Tall - 1 && got < 3; y += 3) {
                bool done = false;
                for (int x = letters[n][0]; x < letters[n][1] && !done; x++) foreach (int to in new[] { 3, -3 })
                    if (!done && x + to < wide && pic[x * Tall + y] >= 14 && pic[(x + to) * Tall + y] == 0) {
                        pairs.Add(new[] { x, y, x + to }); done = true; got++;
                    }
            }
        }
        trading = pairs.ToArray();
        icon = Dots("__CHAT_TAB__", IconH); spots = Spots(icon);
        icon2 = Dots("__RECRUIT_TAB__", IconH); spots2 = Spots(icon2);
    }
    // That tab's icon there? "open", "shut" (light on dark), or "".
    static string Icon(byte[] v, int W, int x0, int y0, int[] icon, int[][] spots) {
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
        return there < n * 100 ? "" : same > 0.85 ? "open" : same < -0.8 ? "shut" : "";
    }
    // The Trade tab's icon there? Not open: maybe Recruiting is, whose icon is on the same row.
    static string Tabs(byte[] v, int W, int H, int x0, int y0) {
        string trade = Icon(v, W, x0, y0, icon, spots);
        if (trade != "shut") return trade == "open" ? "trade" : "";
        for (int y = Math.Max(0, y0 - 1); y <= Math.Min(H - IconH, y0 + 1); y++) for (int x = 0; x + IconW <= W; x++)
            if (Icon(v, W, x, y, icon2, spots2) == "open") return "recruit";
        return "other";
    }
    // Does that letter of the picture stand there, on whatever is behind it?
    static bool Fits(byte[] v, int W, int x0, int y0, int[] pic, int[] letter) {
        int a = Math.Max(0, letter[0] - 1), b = Math.Min(pic.Length / Tall, letter[1] + 1), n = (b - a) * Tall;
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
        for (int n = 0; n < First; n++) if (Fits(v, W, x0, y0, pic, letters[n])) same++;
        if (same < 9) return "";
        for (int n = First; n < letters.Length; n++) {
            if (Fits(v, W, x0, y0, pic, letters[n])) trade++;
            int lo = 255, hi = 0;
            for (int x = letters[n][0]; x < letters[n][1]; x++) for (int y = 0; y < Tall; y++) {
                int c = v[(y0 + y) * W + x0 + x]; lo = Math.Min(lo, c); hi = Math.Max(hi, c);
            }
            if (hi - lo > 40) ink++;
        }
        if (trade >= 4 || trade > 2 || ink < 3) return trade >= 4 ? "trade" : "";
        int recruit = 0;
        foreach (var l in letters2) if (x0 + RecruitAt + l[1] < W && Fits(v, W, x0 + RecruitAt, y0, pic2, l)) recruit++;
        return recruit >= 6 ? "recruit" : "other";
    }
    // Where the last Look saw the gray text: x, y, the bright and dark spots in it (probes) as x,y,dark x;... and those in TRADING, or "".
    public static string Box() {
        if (!seen) return "";
        return at[0] - left + " " + (at[1] - top) + " " + Said(probes) + " " + Said(trading);
    }
    // Where the Trade tab's icon was the last time: "x y" on the screen, or "".
    public static string IconAt() { return iconAt == null ? "" : iconAt[0] + " " + iconAt[1]; }
    static string Said(int[][] pairs) {
        var s = new System.Text.StringBuilder();
        foreach (var p in pairs) s.Append(s.Length > 0 ? ";" : "").Append(p[0]).Append(',').Append(p[1]).Append(',').Append(p[2]);
        return s.ToString();
    }
    // A player's tab? Its name makes the open tab, white, much wider than one with an icon; or, with the tabs out of view, private
    // messages start pink.
    static bool Private(byte[] px, int S, int W, int H) {
        int pink = 0;
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) {
            int i = y * S + x * 4, b = px[i], g = px[i + 1], r = px[i + 2];
            if (r >= 200 && g >= 90 && g <= 150 && b >= 140 && b <= 200 && r - b >= 30 && b - g >= 20 && ++pink >= 60) return true;
        }
        for (int y = 0; y + 17 < Math.Min(H, 180); y++) for (int x = 0, from = 0; x <= W; x++) {
            if (x < W && White(px, S, x, y) && White(px, S, x, y + 17)) continue;
            if (x - from >= 60 && x - from <= 400) return true;
            from = x + 1;
        }
        return false;
    }
    static bool White(byte[] px, int S, int x, int y) { int i = y * S + x * 4; return Math.Min(px[i], Math.Min(px[i + 1], px[i + 2])) >= 225; }
    public static string Look(Bitmap shot, int x0, int y0) {
        int W = shot.Width, H = shot.Height;
        seen = false; left = x0; top = y0;
        if (W < wide || H < Tall) return "";
        var d = shot.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride; var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        shot.UnlockBits(d);
        var v = new byte[W * H];
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) {
            int i = y * S + x * 4; v[y * W + x] = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2]));
        }
        string open = Open(v, W, H);
        return open == "other" && Private(px, S, W, H) ? "private" : open;
    }
    static string Open(byte[] v, int W, int H) {
        int ax = at == null ? -1 : at[0] - left, ay = at == null ? -1 : at[1] - top;
        if (ax >= 0 && ay >= 0 && ax + wide <= W && ay + Tall <= H) {     // where it was the last time
            string tab = Tab(v, W, ax, ay);
            if (tab != "") { seen = true; return tab; }
        }
        for (int y = H - Tall; y >= 0; y--) for (int x = 0; x + wide <= W; x++) {
            string tab = Tab(v, W, x, y);
            if (tab != "") { at = new[] { x + left, y + top }; seen = true; return tab; }
        }
        ax = iconAt == null ? -1 : iconAt[0] - left; ay = iconAt == null ? -1 : iconAt[1] - top;
        if (ax >= 0 && ay >= 0 && ax + IconW <= W && ay + IconH <= H) {
            string tab = Tabs(v, W, H, ax, ay);
            if (tab != "") return tab;
        }
        for (int y = 0; y + IconH <= Math.Min(H, Math.Max(180, H / 3)); y++) for (int x = 0; x + IconW <= W; x++) {
            string tab = Tabs(v, W, H, x, y);
            if (tab != "") { iconAt = new[] { x + left, y + top }; return tab; }
        }
        return "";
    }
}
// What's on the screen, from a few thin strips of it: a few milliseconds, so the readers only work when there's something for them (Lookout in gui).
public static class RqGlance {
    // h: the line under a menu's name, top left (Trading Post, Inventory). u: the two lines around the reroll screen's button, 48 px apart. Both strips are 340 px
    // wide at 1080p. How much of the line is there, in %. v: how many pixels have the color of a riven's words, in every second row and column.
    public static int Look(Bitmap shot, char what) {
        int W = shot.Width, H = shot.Height;
        var d = shot.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride; var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        shot.UnlockBits(d);
        if (what == 'v') {
            int n = 0;
            for (int y = 0; y < H; y += 2) for (int i = y * S, end = i + W * 4; i < end; i += 8)
                if (Math.Abs(px[i] - 213) < 14 && Math.Abs(px[i + 1] - 131) < 14 && Math.Abs(px[i + 2] - 172) < 14) n++;
            return n;
        }
        var line = new int[H]; int near = Math.Max(4, (int)Math.Round(W / 85.0)), step = Math.Max(1, W / 56), all = 0;
        for (int x = step; x < W - step; x += step) all++;
        for (int y = near + 1; y < H - near - 1; y++) {
            int n = 0;
            for (int x = step; x < W - step; x += step) {
                int on = Math.Max(V(px, S, x, y), Math.Max(V(px, S, x, y - 1), V(px, S, x, y + 1)));
                if (on - Math.Max(V(px, S, x, y - near), V(px, S, x, y + near)) >= 8) n++;
            }
            line[y] = n * 100 / all;
        }
        int best = 0, apart = (int)Math.Round(48 * W / 340.0);
        for (int y = 0; y < H; y++) {
            if (what == 'h') { best = Math.Max(best, line[y]); continue; }
            for (int k = apart - 1; k <= apart + 1 && y + k < H; k++) best = Math.Max(best, Math.Min(line[y], line[y + k]));
        }
        return best;
    }
    static int V(byte[] px, int S, int x, int y) { int i = y * S + x * 4; return Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])); }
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
    class Row { public int Y, From, To, Time = -1; public byte[] Ink; public string Text, More, Read; public int[] Pens, Off; }     // From, To: Same's columns; Time: where its [04:14] starts
    static Row[] last = new Row[0];
    const int Blank = 60;                                // so many empty columns: nothing of the message comes after them
    // Nothing a letter could hide in differs between two rows? Only where the old one has text and a bit behind it: left and right of
    // chat, and on its scroll bar, the game moves all the time.
    static bool Same(Row was, byte[] b) {
        var a = was.Ink; if (a.Length != b.Length) return false;
        int n = 0;
        for (int k = was.From * Tall; k < was.To * Tall; k++) if ((a[k] > b[k] ? a[k] - b[k] : b[k] - a[k]) > 70 && ++n > 2) return false;
        return true;
    }
    // Which columns count in Same: from the [ of the times (left < 0: no row has one, then all of them) to Blank empty ones.
    static void Mark(Row row, int left, int W) {
        row.From = 0; row.To = W; if (left < 0) return;
        row.From = Math.Max(0, left - 1); int end = row.From;
        for (int x = row.From; x < W && x - end <= Blank; x++) for (int y = 0; y < Tall; y++) if (row.Ink[x * Tall + y] > 70) { end = x; break; }
        row.To = Math.Min(W, end + 1 + Blank);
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
            foreach (var old in before) if (Same(old, row.Ink)) { row.Text = old.Text; row.Time = old.Time; break; }
            if (row.Text == null) {
                row.Read = Read(row.Ink, W, out row.Pens, out row.Off);
                var time = System.Text.RegularExpressions.Regex.Match(row.Read, "^[^\\[]*\\[\\d\\d:\\d\\d\\]"); if (time.Success) row.Time = row.Pens[row.Read.IndexOf('[')] / Ph;
            }
            now[n] = row;
        });
        int left = -1;
        foreach (var row in now) if (row.Time >= 0 && (left < 0 || row.Time < left)) left = row.Time;
        foreach (var row in now) { Mark(row, left, W); if (row.Text == null) row.Text = Said(px, S, W, H, row, more, left); }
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
    static string Said(byte[] px, int S, int W, int H, Row row, bool more, int left) {
        int[] pens = row.Pens, off = row.Off; string text = row.Read; row.Read = null; row.Pens = row.Off = null;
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
        for (int i = 0, gap = -1; i < text.Length && left >= 0; i++) {    // it ends before a gap that wide: what's behind it is the list of players
            if (pens[i] / Ph < left || text[i] != ' ') { gap = -1; continue; }
            if (gap < 0) gap = i;
            if (gap > 0 && pens[gap] / Ph > left && i + 1 < pens.Length && (pens[i + 1] - pens[gap]) / Ph > Blank) { n = gap; break; }
        }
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
public static class RqName {
    // Names of relics ("Lith C15 Relic") and prime parts ("Rhino Prime Systems Blueprint") anywhere in a picture, by the shapes of the
    // game's own letters (NAME_FONT), at any size: the trade window and the inventory screens. First the word Relic or Prime, then which
    // of the known names stands around it. Mods and arcanes have no such word: they're read in the slots of the trade window, which lie
    // where its "Trade Tax" says. Many times faster than Windows' reader, and it doesn't lose the short codes.
    const int Em = 80;                                   // the letters' own size, in pixels of NAME_FONT
    class Glyph { public int Wide, Left, Top, W, H; public bool[] On; }
    class Word { public int X, Y, W, H; public float[] T; public float Mean, Len; public int[] Bright, Dark; }     // X, Y: from the pen, on the baseline; T: mean 0, length 1
    class Hit { public double X, Y, Size, Fit; public string Word; }     // the pen before that word (Relic or Prime), on the baseline
    class Label { public int X, Y, W, H; public byte[] Px; public string Said, From; public double Mid, Base; public double[] Row; }      // Mid: the middle of its name
    class Card { public string Name; public int Top, Drain; public bool Arcane; public string[][] Lines; }       // Top: its highest rank; Drain: at rank 0 (below 0: an aura's), None = not known; Lines: how its name can be wrapped
    static readonly System.Collections.Generic.List<Card> deck = new System.Collections.Generic.List<Card>();
    static System.Collections.Generic.List<Label> dealt = new System.Collections.Generic.List<Label>();      // the slots, as before
    static readonly System.Collections.Generic.Dictionary<string, double[]> framed = new System.Collections.Generic.Dictionary<string, double[]>();      // the rows of slots with names in them, last time
    static double[] across;                              // Lines' of the whole picture
    const string Tax = "Trade Tax";
    const double Slot = 9.94;                            // how wide a slot is, in em
    const int None = -999;
    const double Beside = 0.8;                           // how far next to a name there's nothing, in em
    const double Small = 0.733;                          // a mod's name is that much smaller than an arcane's or a part's
    public static bool Asks;                             // "Are you sure you want to accept this trade?" is what the last Look saw
    static readonly System.Collections.Generic.Dictionary<char, Glyph> font = new System.Collections.Generic.Dictionary<char, Glyph>();
    static System.Collections.Generic.Dictionary<string, Word> made = new System.Collections.Generic.Dictionary<string, Word>();
    static string[] codes = new string[0], eras = new string[0];
    static readonly System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<string>> parts = new System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<string>>();     // "Rhino": "Blueprint", "Systems Blueprint", ...
    static System.Collections.Generic.Dictionary<string, bool> known = new System.Collections.Generic.Dictionary<string, bool>();
    static bool forma;                                   // look for "Forma Blueprint" too: only on the relic reward screen
    static double size; static int misses;               // the letters' size on screen (1 em), looks in a row without a name
    static readonly System.Collections.Generic.List<double> sizes = new System.Collections.Generic.List<double>();      // the ones it has seen
    static System.Collections.Generic.List<Label> before = new System.Collections.Generic.List<Label>();
    static RqName() {
        var from = new System.IO.MemoryStream(Convert.FromBase64String("__NAME_FONT__")); var to = new System.IO.MemoryStream();
        using (var z = new System.IO.Compression.DeflateStream(from, System.IO.Compression.CompressionMode.Decompress)) z.CopyTo(to);
        var d = to.ToArray();
        for (int i = 0; i < d.Length; ) {                // char, advance, left + 64, top + 128, columns, rows, then a bit a pixel, column by column
            var g = new Glyph { Wide = d[i + 1], Left = d[i + 2] - 64, Top = d[i + 3] - 128, W = d[i + 4], H = d[i + 5] };
            g.On = new bool[g.W * g.H];
            for (int k = 0; k < g.On.Length; k++) g.On[k] = (d[i + 6 + k / 8] >> (7 - k % 8) & 1) == 1;
            font[(char)d[i]] = g;
            i += 6 + (g.On.Length + 7) / 8;
        }
    }
    // Every relic and prime part there is, and mods and arcanes as "Vitality*10" (or "Vitality*10/2": what it drains at rank 0) and "Arcane Grace*5a", ';' between, and how high the screen is: the names are 19.58 px at 1080, in a trade 22.03.
    public static void Known(string names, int high) {
        if (sizes.Count == 0) foreach (double s in new[] { 19.58, 22.03 }) sizes.Add(Math.Round(s * high / 1080, 2));
        known = new System.Collections.Generic.Dictionary<string, bool>(); parts.Clear(); deck.Clear(); dealt.Clear(); forma = false;
        var a = new System.Collections.Generic.Dictionary<string, bool>(); var b = new System.Collections.Generic.Dictionary<string, bool>();
        foreach (var name in names.Split(';')) {
            int k = name.LastIndexOf(' '); bool can = k > 0;
            if (name == "Forma Blueprint") { forma = true; continue; }
            int star = name.IndexOf('*');
            if (star > 0) { Deck(name.Substring(0, star), name.Substring(star + 1)); continue; }
            foreach (char c in name) if (c != ' ' && !font.ContainsKey(c)) can = false;
            int at = name.IndexOf(" Prime ");
            if (can && at > 0) {
                string whose = name.Substring(0, at);
                if (!parts.ContainsKey(whose)) parts[whose] = new System.Collections.Generic.List<string>();
                parts[whose].Add(name.Substring(at + 7));
            }
            else if (can) { known[name] = true; a[name.Substring(0, k)] = true; b[name.Substring(k + 1)] = true; }
        }
        eras = new string[a.Count]; a.Keys.CopyTo(eras, 0); codes = new string[b.Count]; b.Keys.CopyTo(codes, 0); before.Clear();
    }
    static void Deck(string name, string top) {
        foreach (char c in name) if (c != ' ' && !font.ContainsKey(c)) return;
        var a = top.TrimEnd('a').Split('/');
        var card = new Card { Name = name, Arcane = top.EndsWith("a"), Top = int.Parse(a[0]), Drain = a.Length > 1 ? int.Parse(a[1]) : None };
        var words = name.Split(' '); int n = words.Length; var ways = new System.Collections.Generic.List<string[]>();
        for (int i = 0; i < n; i++) for (int j = i; j < n; j++) {         // a line ends after word i, another after word j (the last word: no such line)
            if (j < n - 1 && j == i || i == n - 1 && j != i) continue;
            var cuts = i == n - 1 ? new[] { 0, n } : j == n - 1 ? new[] { 0, i + 1, n } : new[] { 0, i + 1, j + 1, n };
            var lines = new string[cuts.Length - 1]; bool fits = true;
            for (int k = 0; k < lines.Length; k++) { lines[k] = string.Join(" ", words, cuts[k], cuts[k + 1] - cuts[k]); if (Wide(lines[k], 1) > 9.8) fits = false; }
            if (fits) ways.Add(lines);
        }
        if (ways.Count == 0) return;
        ways.Sort((p, q) => p.Length.CompareTo(q.Length)); ways.RemoveAll(w => w.Length > ways[0].Length + 1);
        card.Lines = ways.ToArray(); deck.Add(card);
    }
    static double Wide(string text, double size) {
        double w = 0;
        foreach (char c in text) w += (c == ' ' ? 17.5 : font[c].Wide) + 0.6;
        return w * size / Em;
    }
    // That text as it looks at that size with the pen at (fx, fy) in a pixel (quarters).
    static Word Make(string text, double size, int fx, int fy, int[] by) {      // by: quarters each letter stands off
        string key = text + "|" + size.ToString("0.00") + "|" + fx + "|" + fy; Word w; int nth = 0;
        if (by != null) foreach (int o in by) key += "," + o;
        lock (made) if (made.TryGetValue(key, out w)) return w;
        double k = size / Em, pen = fx / 4.0;
        int x0 = -1, x1 = (int)Math.Ceiling(pen + Wide(text, size)) + 1, y0 = -(int)Math.Ceiling(size * 0.76) - 1, y1 = 2;
        w = new Word { X = x0, Y = y0, W = x1 - x0, H = y1 - y0 };
        var t = new float[w.W * w.H];
        foreach (char c in text) {
            if (c == ' ') { pen += 18.1 * k; continue; }
            var g = font[c]; double off = by == null ? 0 : by[nth++] / 4.0;
            // each pixel of the letter goes to the screen's pixels it lies over
            for (int gx = 0; gx < g.W; gx++) {
                double a = pen + off + (g.Left + gx) * k - x0, b = a + k; int ia = (int)Math.Floor(a), ib = (int)Math.Floor(b);
                for (int gy = 0; gy < g.H; gy++) {
                    if (!g.On[gx * g.H + gy]) continue;
                    double e = fy / 4.0 + (g.Top + gy) * k - y0, f = e + k; int ie = (int)Math.Floor(e), iff = (int)Math.Floor(f);
                    for (int x = ia; x <= ib; x++) for (int y = ie; y <= iff; y++) {
                        if (x < 0 || y < 0 || x >= w.W || y >= w.H) continue;
                        t[y * w.W + x] += (float)((Math.Min(b, x + 1) - Math.Max(a, x)) * (Math.Min(f, y + 1) - Math.Max(e, y)));
                    }
                }
            }
            pen += (g.Wide + 0.6) * k;
        }
        double sum = 0, all = 0;
        for (int i = 0; i < t.Length; i++) t[i] = Math.Min(1f, t[i] * 1.2f);
        var bright = new System.Collections.Generic.List<int>(); var dark = new System.Collections.Generic.List<int>();
        if (text == "Relic" || text == "Prime" || text == "Forma" || text == Tax) for (int y = 1; y < w.H - 1; y += 2) for (int x = 1, last = -9; x < w.W - 4; x++)       // a letter's pixel and an empty one next to it
            if (x - last > 3) foreach (int to in new[] { 3, -3, 2, -2 }) {
                if (x + to < 0 || t[y * w.W + x] < 0.95f || t[y * w.W + x + to] > 0.02f) continue;
                bright.Add(y << 16 | x); dark.Add(y << 16 | x + to); last = x; break;
            }
        w.Bright = bright.ToArray(); w.Dark = dark.ToArray();
        foreach (float one in t) sum += one;
        float mean = (float)(sum / t.Length);
        for (int i = 0; i < t.Length; i++) { t[i] -= mean; all += t[i] * t[i]; }
        float len = (float)Math.Sqrt(all); for (int i = 0; i < t.Length; i++) t[i] /= len;
        w.T = t; w.Mean = mean; w.Len = len;
        lock (made) { if (made.Count > 40000) made.Clear(); made[key] = w; }
        return w;
    }
    // How well it fits with the pen's pixel at (x, y): 1 = exactly, whatever the colours are.
    static double Fit(byte[] v, int W, int H, Word w, int x, int y) {
        x += w.X; y += w.Y;
        if (x < 0 || y < 0 || x + w.W > W || y + w.H > H) return 0;
        double q = 0, qq = 0, pq = 0; int n = w.W * w.H;
        for (int r = 0; r < w.H; r++) {
            int i = (y + r) * W + x, j = r * w.W; float s = 0; int a = 0, b = 0;
            for (int c = 0; c < w.W; c++) { int p = v[i + c]; a += p; b += p * p; s += p * w.T[j + c]; }
            q += a; qq += b; pq += s;
        }
        double there = qq - q * q / n;
        return there < n * 60 ? 0 : pq / Math.Sqrt(there);
    }
    // The same over the columns from x0 to x1, where the rest has to be empty.
    static double Over(byte[] v, int W, int H, Word w, int x, int y, int x0, int x1) {
        x += w.X; y += w.Y; if (x0 < 0 || y < 0 || x1 > W || y + w.H > H) return 0;
        double n = (x1 - x0) * w.H, q = 0, qq = 0, pq = 0, t = 0, tt = 0;
        for (int r = 0; r < w.H; r++) for (int c = x0; c < x1; c++) {
            double p = v[(y + r) * W + c], a = c < x || c >= x + w.W ? 0 : w.T[r * w.W + c - x] * w.Len + w.Mean; q += p; qq += p * p; pq += p * a; t += a; tt += a * a;
        }
        double there = qq - q * q / n; return there < n * 60 ? 0 : (pq - q * t / n) / Math.Sqrt(there * (tt - t * t / n));
    }
    static double At(byte[] v, int W, int H, string text, double size, double x, double y, int[] by) {
        int qx = (int)Math.Round(x * 4), qy = (int)Math.Round(y * 4), ix = (int)Math.Floor(qx / 4.0), iy = (int)Math.Floor(qy / 4.0);
        return Fit(v, W, H, Make(text, size, qx - ix * 4, qy - iy * 4, by), ix, iy);
    }
    // A bit for each pixel that isn't clearly brighter than the one `to` further on (Find's pairs): once for each look.
    static ulong[] Flat(byte[] v, int W, int H, int to) {
        ulong[] all; if (flats.TryGetValue(to, out all)) return all;
        int wide = W / 64 + 2; all = new ulong[H * wide];
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x += 64) {
            ulong bits = 0; int at = y * W + x;
            for (int k = Math.Min(64, W - x) - 1; k >= 0; k--) { int q = x + k + to; bits <<= 1; if (q < 0 || q >= W || v[at + k] - v[at + k + to] < 25) bits |= 1; }
            all[y * wide + x / 64] = bits;
        }
        return flats[to] = all;
    }
    static readonly System.Collections.Generic.Dictionary<int, ulong[]> flats = new System.Collections.Generic.Dictionary<int, ulong[]>();
    // Where the words Relic and Prime stand at about that size.
    static System.Collections.Generic.List<Hit> Find(byte[] v, ushort[] edges, int W, int H, double size, bool quick) {
        var hits = new System.Collections.Generic.List<Hit>();
        if (codes.Length > 0) hits.AddRange(Find(v, edges, W, H, size, quick, "Relic"));
        if (parts.Count > 0) hits.AddRange(Find(v, edges, W, H, size, quick, "Prime"));
        if (forma) hits.AddRange(Find(v, edges, W, H, size, quick, "Forma"));
        return hits;
    }
    static System.Collections.Generic.List<Hit> Find(byte[] v, ushort[] edges, int W, int H, double size, bool quick, string word) {
        var hits = new System.Collections.Generic.List<Hit>();
        foreach (int ph in quick ? new[] { 5 } : new[] { 0, 2, 8, 10 }) {
            var w = Make(word, size, ph % 4, ph / 4, null); int n = w.Bright.Length, most = n * 3 / 10; if (n < 8) return hits;
            var a = new int[n]; var b = new int[n];
            for (int i = 0; i < n; i++) { int k = i * 7 % n; while (a[k] != 0) k = (k + 1) % n; a[k] = (w.Bright[i] >> 16) * W + (w.Bright[i] & 65535); b[k] = (w.Dark[i] >> 16) * W + (w.Dark[i] & 65535); }
            var flat = new ulong[n][]; var down = new int[n]; var right = new int[n];
            for (int i = 0; i < n; i++) { flat[i] = Flat(v, W, H, b[i] - a[i]); down[i] = a[i] / W; right[i] = a[i] % W; }
            int bits = 1, wide = W / 64 + 2, stop = W - w.W; while ((1 << bits) - 1 < most) bits++;
            int start = (1 << bits) - 1 - most;              // counted from here, one too many runs over
            System.Threading.Tasks.Parallel.For(0, Math.Max(0, H - w.H), new System.Threading.Tasks.ParallelOptions { MaxDegreeOfParallelism = 4 }, y => {
                int row = (y - w.Y - (int)(size * 0.25)) * W;            // through the middle of the small letters: a word has edges there
                var count = new ulong[bits];
                for (int x0 = 0; x0 < stop; x0 += 64) {
                    if ((ushort)(edges[row + Math.Min(W - 1, x0 + 63 + w.W)] - edges[row + x0]) < 8) continue;      // no edges anywhere in there
                    // 64 places at once, a bit for each: where too many of those pixels aren't brighter is out
                    ulong gone = stop - x0 >= 64 ? 0 : ulong.MaxValue << (stop - x0);
                    for (int k = 0; k < bits; k++) count[k] = (start >> k & 1) == 1 ? ulong.MaxValue : 0;
                    for (int i = 0; i < n && gone != ulong.MaxValue; i++) {
                        int by = right[i] & 63, at0 = (y + down[i]) * wide + (x0 + right[i] >> 6);
                        ulong one = flat[i][at0] >> by; if (by > 0) one |= flat[i][at0 + 1] << 64 - by;
                        for (int k = 0; k < bits && one != 0; k++) { ulong both = count[k] & one; count[k] ^= one; one = both; }
                        gone |= one;
                    }
                    if (gone != ulong.MaxValue) for (int x = x0; x < Math.Min(stop, x0 + 64); x++) {
                    if ((gone >> x - x0 & 1) == 1 || (ushort)(edges[row + x + w.W] - edges[row + x]) < 8) continue;
                    double fit = Fit(v, W, H, w, x - w.X, y - w.Y);
                    if (fit > (quick ? 0.5 : 0.6)) lock (hits) hits.Add(new Hit { X = x - w.X + ph % 4 / 4.0, Y = y - w.Y + ph / 4 / 4.0, Size = size, Fit = fit, Word = word });
                    }
                }
            });
        }
        hits.Sort((p, q) => q.Fit.CompareTo(p.Fit));
        var kept = new System.Collections.Generic.List<Hit>();
        foreach (var h in hits) if (!kept.Exists(k => Math.Abs(k.X - h.X) < size * 1.5 && Math.Abs(k.Y - h.Y) < size * 0.7)) kept.Add(h);
        return kept;
    }
    // More of the word Prime in the rows where it was found: a bright picture behind it (a chassis) hides it from Find.
    static void InRows(byte[] v, ushort[] edges, int W, int H, System.Collections.Generic.List<Hit> hits) {
        var w = Make("Prime", size, 0, 0, null); var more = new System.Collections.Generic.List<Hit>(); var rows = new System.Collections.Generic.List<int>();
        foreach (var h in hits) if (h.Word == "Prime" && h.Fit > 0.7) foreach (int line in new[] { -1, 0, 1 }) for (int by = -1; by <= 1; by++) {
            int y = (int)Math.Round(h.Y + line * size * 0.955) + by;
            if (!rows.Contains(y)) rows.Add(y);
        }
        foreach (int y in rows) for (int x = 1; x < W - w.W; x++) {
            int at = (y - (int)(size * 0.25)) * W + x; if (at < 0 || at + w.W >= edges.Length || (ushort)(edges[at + w.W] - edges[at]) < 8) continue;
            double fit = Fit(v, W, H, w, x, y); if (fit > 0.4) more.Add(new Hit { X = x, Y = y, Size = size, Fit = fit, Word = "Prime" });
        }
        more.Sort((p, q) => q.Fit.CompareTo(p.Fit));
        foreach (var m in more) if (!hits.Exists(h => Math.Abs(h.X - m.X) < size * 1.5 && Math.Abs(h.Y - m.Y) < size * 0.7)) hits.Add(m);
    }
    // Closer: the quarter pixel it fits best at.
    static void Settle(byte[] v, int W, int H, Hit h) {
        for (double step = 0.5; step > 0.2; step /= 2) for (bool on = true; on; ) {
            on = false;
            for (int dx = -1; dx <= 1; dx++) for (int dy = -1; dy <= 1; dy++) {
                double f = At(v, W, H, h.Word, h.Size, h.X + dx * step, h.Y + dy * step, null);
                if (f > h.Fit + 1e-6) { h.Fit = f; h.X += dx * step; h.Y += dy * step; on = true; }
            }
        }
    }
    static double Best(byte[] v, int W, int H, string text, Hit h, double x, double reach, out double at) {
        double best = 0; at = x;
        for (double d = -reach; d <= reach; d += 0.5) { double f = At(v, W, H, text, h.Size, x + d, h.Y, null); if (f > best) { best = f; at = x + d; } }
        foreach (double d in new[] { -0.25, 0.25 }) { double f = At(v, W, H, text, h.Size, at + d, h.Y, null); if (f > best) { best = f; at += d; break; } }
        return best;
    }
    // The game puts each letter on a pixel of its own: up to 1 px off. one: [fit, text, x, null], and then how far each is off.
    static void Nudge(byte[] v, int W, int H, Hit h, object[] one) {
        string text = (string)one[1]; var by = new int[text.Replace(" ", "").Length]; double fit = (double)one[0];
        for (int round = 0; round < 2; round++) for (int c = 0; c < by.Length; c++) {
            int keep = by[c];
            foreach (int to in new[] { -4, -2, 0, 2, 4 }) {
                by[c] = to;
                double f = At(v, W, H, text, h.Size, (double)one[2], h.Y, by);
                if (f > fit) { fit = f; keep = to; }
            }
            by[c] = keep;
        }
        one[0] = fit; one[3] = by;
    }
    // Which of two codes is it, by the pixels they differ in: 1 = just like a, 0 = halfway, -1 = just like b.
    static double Versus(byte[] v, int W, int H, Hit h, string a, double xa, int[] sa, string b, double xb, int[] sb) {
        int qa = (int)Math.Round(xa * 4), qb = (int)Math.Round(xb * 4), qy = (int)Math.Round(h.Y * 4), iy = (int)Math.Floor(qy / 4.0);
        int ia = (int)Math.Floor(qa / 4.0), ib = (int)Math.Floor(qb / 4.0);
        Word p = Make(a, h.Size, qa - ia * 4, qy - iy * 4, sa), q = Make(b, h.Size, qb - ib * 4, qy - iy * 4, sb);
        int x0 = Math.Min(ia + p.X, ib + q.X), x1 = Math.Max(ia + p.X + p.W, ib + q.X + q.W), y0 = iy + p.Y; double n = 0, t = 0, tt = 0, c = 0, ct = 0;
        for (int pass = 0; ; pass++) {
            double gain = pass == 0 ? 0 : (ct - c * t / n) / (tt - t * t / n), zero = pass == 0 ? 0 : (c - gain * t) / n, by = 0, all = 0;
            for (int y = 0; y < p.H; y++) for (int x = x0; x < x1; x++) {
                if (x < 0 || x >= W || y0 + y < 0 || y0 + y >= H) continue;
                int k = x - ia - p.X, m = x - ib - q.X;
                double f = k < 0 || k >= p.W ? 0 : p.T[y * p.W + k] * p.Len + p.Mean, g = m < 0 || m >= q.W ? 0 : q.T[y * q.W + m] * q.Len + q.Mean, s = v[(y0 + y) * W + x];
                if (pass == 0) { double e = (f + g) / 2; n++; t += e; tt += e * e; c += s; ct += s * e; }
                else { by += (f - g) * (2 * (s - zero) / gain - f - g); all += (f - g) * (f - g); }
            }
            if (pass == 1) return gain <= 0 || all == 0 ? 0 : by / all;
        }
    }
    // The name before that word Relic: [name ("Lith ?" when the code isn't clear), where it starts, where the code ends], or null without an era.
    static object[] Name(byte[] v, int W, int H, Hit h) {
        double gap = Wide(" ", h.Size); var all = new System.Collections.Generic.List<object[]>();
        foreach (string code in codes) {
            double at, fit = Best(v, W, H, code, h, h.X - gap - Wide(code, h.Size), 1, out at);
            if (fit > 0.4) all.Add(new object[] { fit, code, at, null });
        }
        all.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        if (all.Count > 8) all.RemoveRange(8, all.Count - 8);
        foreach (var one in all) Nudge(v, W, H, h, one);
        all.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        var able = new System.Collections.Generic.List<object[]>(); string some = null; double start = 0, stop = 0;
        for (int i = 0; i < all.Count; i++) {
            string code = (string)all[i][1]; double x = (double)all[i][2];
            string its = null; double most = 0.65, from = 0;
            foreach (string era in eras) {
                if (some != null && some != era) continue;               // the same one for all of them
                double at, e = Best(v, W, H, era, h, x - gap - Wide(era, h.Size), 1.5, out at);
                if (e > most) { most = e; its = era; from = at; }
            }
            if (its == null) continue;
            if (some == null) { some = its; start = from; stop = x + Wide(code, h.Size); }
            if (known.ContainsKey(its + " " + code)) able.Add(new object[] { (double)all[i][0], its, code, x, from, all[i][3] });
        }
        if (some == null) return null;                   // no era before it
        able.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        if (able.Count == 0) return new object[] { some + " ?", start, stop };
        var won = able[0]; double least = 2;
        for (int i = 1; i < Math.Min(6, able.Count); i++) if ((string)able[i][2] != (string)won[2]) {
            double by = Versus(v, W, H, h, (string)won[2], (double)won[3], (int[])won[5], (string)able[i][2], (double)able[i][3], (int[])able[i][5]);
            if (by < 0) { won = able[i]; least = -by; } else least = Math.Min(least, by);
        }
        if ((double)won[0] < 0.65 || least < 0.2) return new object[] { some + " ?", start, stop };
        return new object[] { won[1] + " " + won[2], won[4], (double)won[3] + Wide((string)won[2], h.Size) };
    }
    // How well those words fit in a row from there (the one that fits least), and where the last one ends.
    static double Row(byte[] v, int W, int H, Hit h, string[] words, int from, int to, double x, double y, double reach, out double end) {
        double least = 1; end = x;
        var row = new Hit { X = x, Y = y, Size = h.Size };
        for (int i = from; i < to; i++) {
            double at, fit = Best(v, W, H, words[i], row, x, i == from ? reach : 1.5, out at);
            if (fit < 0.93 && fit > 0.4) { var one = new object[] { fit, words[i], at, null }; Nudge(v, W, H, row, one); fit = (double)one[0]; }
            if (fit < least) least = fit;
            if (least < 0.5) return 0;
            end = at + Wide(words[i], h.Size); x = end + Wide(" ", h.Size);
        }
        return least;
    }
    // The part around that word Prime: [name ("Rhino Prime ?" when only that is clear), left, top, right, bottom], or null. What doesn't fit
    // next to Prime is on a second line, both in the middle of the slot.
    static object[] Part(byte[] v, int W, int H, Hit h) {
        double gap = Wide(" ", h.Size), after = h.X + Wide("Prime ", h.Size); var all = new System.Collections.Generic.List<object[]>();
        foreach (string name in parts.Keys) {
            double at, fit = Best(v, W, H, name, h, h.X - gap - Wide(name, h.Size), 1.5, out at);
            if (fit > 0.4) all.Add(new object[] { fit, name, at, null });
        }
        all.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        if (all.Count > 6) all.RemoveRange(6, all.Count - 6);
        foreach (var one in all) Nudge(v, W, H, h, one);
        all.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        if (all.Count == 0) return null;
        var won = all[0]; double least = 2;
        for (int i = 1; i < all.Count; i++) {            // "Vasto" fits in "Akvasto" too: what's in front of it counts
            double by = Versus(v, W, H, h, (string)won[1], (double)won[2], (int[])won[3], (string)all[i][1], (double)all[i][2], (int[])all[i][3]);
            if (by < 0) { won = all[i]; least = -by; } else least = Math.Min(least, by);
        }
        if ((double)won[0] < 0.65 || least < (h.Fit < 0.7 ? 0.4 : 0.2)) return null;
        string whose = (string)won[1], its = null; double start = (double)won[2], best = 0, next = 0, left = 0, right = 0, low = 0;
        foreach (string rest in parts[whose]) {
            var words = rest.Split(' '); double top = 0;
            for (int n = 0; n <= words.Length; n++) {    // n words next to Prime, the others under it
                double end = after - gap, fit = Row(v, W, H, h, words, 0, n, after, h.Y, 1.5, out end), a = start, b = n == 0 ? after - gap : end, y = h.Y;
                if (fit == 0) break;
                if (n < words.Length) {
                    double half = Wide(string.Join(" ", words, n, words.Length - n), h.Size) / 2, mid = (start + b) / 2, under = 0;
                    for (double d = -1.5; d <= 1.5; d += 0.5) {
                        double e, f = Row(v, W, H, h, words, n, words.Length, mid - half, h.Y + h.Size * 0.955 + d, 3, out e);
                        if (f > under) { under = f; y = h.Y + h.Size * 0.955 + d; a = Math.Min(start, e - 2 * half); b = Math.Max(b, e); }
                    }
                    fit = Math.Min(fit, under);
                }
                if (fit > top) top = fit;
                if (fit > best) { if (its != rest) next = best; best = fit; its = rest; left = a; right = Math.Max(b, n == 0 ? after - gap : end); low = y; }
            }
            if (its != rest && top > next) next = top;
        }
        double high = h.Size * 0.72;
        if (best < 0.62 || best - next < 0.06) return new object[] { whose + " Prime ?", start, h.Y - high, after - gap, h.Y };
        return new object[] { whose + " Prime " + its, left, h.Y - high, right, low };
    }
    // How much of a thin line each column (or row) of that part is: the slots' frames are faint, but straight all the way.
    static double[] Lines(byte[] v, int W, int H, int x0, int y0, int x1, int y1, bool columns) {
        int n = columns ? x1 - x0 : y1 - y0, m = columns ? y1 - y0 : x1 - x0, off = columns ? 3 : 3 * W; var lines = new double[Math.Max(0, n)];
        for (int a = 0; a < n; a++) {
            int x = columns ? x0 + a : x0, y = columns ? y0 : y0 + a; double sum = 0; int some = 0;
            if (x < 3 || y < 3 || x >= W - 3 || y >= H - 3) continue;
            for (int k = 0; k < m; k += 2) {
                int i = columns ? (y + k) * W + x : y * W + x + k;
                if (columns ? y + k >= H || y + k < 0 : x + k >= W - 3 || x + k < 3) continue;
                some++; sum += Math.Max(-20, Math.Min(20, v[i] - Math.Max(v[i - off], v[i + off])));
            }
            lines[a] = some == 0 ? 0 : sum / some;
        }
        return lines;
    }
    // The six slots of a row in the trade window: [left of the first, top, how wide one is, how far the next one], or null. Looked for up to
    // `far` around (left, top) at letters of that size; far = 0: anywhere.
    static double[] Row6(byte[] v, int W, int H, double left, double top, double size, int far, double[] rows) {
        int x0 = far == 0 ? 0 : (int)Math.Round(left) - far, y0 = far == 0 ? 0 : (int)Math.Round(top) - far, n = far == 0 ? H : 2 * far + 1, least = (int)(size * 9.7), most = (int)Math.Ceiling(size * 10.3);
        int a = Math.Max(3, x0), b = far == 0 ? W - 3 : (int)Math.Min(W - 3, left + size * 68); if (b - a < size * 20) return null;
        if (rows == null) rows = Lines(v, W, H, a, y0, b, y0 + n + most + 1, false); double best = far == 0 ? 5 : 2; int wide = 0, at = 0;
        for (int d = 0; d < n; d++) for (int w = least; w <= most && d + w < rows.Length; w++) { double both = Math.Min(rows[d], rows[d + w]) + 0.1 * (rows[d] + rows[d + w]); if (both > best) { best = both; wide = w; at = y0 + d; } }
        if (wide == 0 || at < 0 || at + wide > H) return null;
        var cols = Lines(v, W, H, x0, at + wide / 5, far == 0 ? W : (int)(left + size * 70) + far, at + wide * 4 / 5, true); double least2 = far == 0 ? 3 : 1.5, top2 = 0, first = 0, next = 0; var off = new int[12]; int last = Math.Min(cols.Length, W - 3 - x0);
        for (double p = wide * 1.155; p <= wide * 1.178; p += 0.2) {
            for (int k = 0; k < 12; k++) off[k] = (int)Math.Round(k / 2 * p) + k % 2 * wide;
            for (int d = Math.Max(0, 3 - x0); d < (far == 0 ? W - wide : n); d++) {
                double sum = 0; int some = 0;
                for (int k = 0; k < 12 && d + off[k] < last; k++) { sum += Math.Max(cols[d + off[k]], -5); some++; }
                if (some > (far == 0 ? 7 : 3) && sum / some > least2 && (far == 0 ? sum : sum / some) > top2) { top2 = far == 0 ? sum : sum / some; first = x0 + d; next = p; }      // (anywhere: as many of them as there are)
            }
        }
        return next == 0 ? null : new[] { first, at, wide, next };
    }
    // How well each name fits in the slot, all of them at once: first each letter at each place there, then a name is the sum of its letters.
    // Adds [fit, its Card, its lines, the last line's baseline, the middle, how well its worst word fits, and three sums for Dealt] of the best few.
    static void Guess(byte[] v, int W, int H, double left, double top, double em, bool arcane, System.Collections.Generic.List<object[]> all) {
        double s = size * (arcane ? 1 : Small), line = s * 0.955; int low = (int)Math.Round(top + em * (arcane ? 8.67 : 5.51)), mid = (int)Math.Round(left + Slot * em / 2);
        int x0 = (int)left + 2, nx = (int)(Slot * em) - 4, y0 = low - (int)Math.Ceiling(line) - 2, ny = arcane ? low + 3 - y0 : low + (int)Math.Ceiling(line) + 3 - y0;     // where a baseline can be
        int up = (int)Math.Ceiling(s * 0.76) + 1, tall = up + 2, high = y0 - up, rows = ny + tall; if (high < 0 || high + rows >= H || x0 < 0 || x0 + nx + 1 >= W) return;
        var one = new long[(rows + 1) * (nx + 1)]; var two = new long[(rows + 1) * (nx + 1)];      // sums of the picture, and of its squares, up to there
        for (int y = 0; y < rows; y++) for (int x = 0; x < nx; x++) {
            long p = v[(high + y) * W + x0 + x]; int k = (y + 1) * (nx + 1) + x + 1;
            one[k] = p + one[k - 1] + one[k - nx - 1] - one[k - nx - 2]; two[k] = p * p + two[k - 1] + two[k - nx - 1] - two[k - nx - 2];
        }
        var maps = new float[128][]; var sums = new double[128][];
        foreach (var card in deck) if (card.Arcane == arcane) foreach (char c in card.Name) {
            if (c == ' ' || maps[c] != null) continue;
            var w = Make(c.ToString(), s, 0, 0, null); var map = new float[ny * nx]; double a = 0, b = 0;
            var ink = new System.Collections.Generic.List<int>(); var how = new System.Collections.Generic.List<float>();
            for (int k = 0; k < w.T.Length; k++) { float t = w.T[k] * w.Len + w.Mean; if (t < 0.02f) continue; a += t; b += t * t; ink.Add((w.Y + k / w.W) * W + w.X + k % w.W); how.Add(t); }
            var at = ink.ToArray(); var by = how.ToArray();
            for (int y = 0; y < ny; y++) for (int x = 1; x < nx - w.W; x++) {
                int here = (y0 + y) * W + x0 + x; float sum = 0;
                for (int k = 0; k < at.Length; k++) sum += by[k] * v[here + at[k]];
                map[y * nx + x] = sum;
            }
            maps[c] = map; sums[c] = new[] { a, b, Wide(c.ToString(), s) };
        }
        var some = new System.Collections.Generic.List<object[]>(); double space = Wide(" ", s);
        foreach (var card in deck) if (card.Arcane == arcane) foreach (var lines in card.Lines) {
            double best = 0, its = 0, middle = 0, dots = 0; int n = lines.Length, to = arcane || n == 1 ? low + 2 : low + (int)Math.Ceiling(line) + 2;
            var pens = new double[n][]; var wide = new double[n]; double ta = 0, tb = 0;
            for (int i = 0; i < n; i++) {
                pens[i] = new double[lines[i].Length]; double pen = 0; wide[i] = Wide(lines[i], s);
                for (int k = 0; k < pens[i].Length; k++) { char c = lines[i][k]; pens[i][k] = pen; pen += c == ' ' ? space : sums[c][2]; if (c != ' ') { ta += sums[c][0]; tb += sums[c][1]; } }
            }
            for (int y = low - 2; y <= to; y++) for (int dx = -2; dx <= 2; dx++) {
                double pq = 0, q = 0, qq = 0; int area = 0; bool can = true;
                for (int i = 0; i < n && can; i++) {
                    int row = (int)Math.Round(y - (n - 1 - i) * line) - y0; double start = mid + dx - wide[i] / 2 - x0; if (row < 0) { can = false; break; }
                    for (int k = 0; k < lines[i].Length; k++) {
                        char c = lines[i][k]; if (c == ' ') continue;
                        int x = (int)Math.Round(start + pens[i][k]); if (x < 1 || x >= nx - 1) { can = false; break; }
                        var map = maps[c]; int at = row * nx + x; pq += Math.Max(map[at], Math.Max(map[at - 1], map[at + 1]));
                    }
                    if (can) Inside(one, two, nx, row, tall, start - s * Beside, start + wide[i] + s * Beside, ref q, ref qq, ref area);
                }
                if (!can) continue;
                double there = qq - q * q / area, its2 = tb - ta * ta / area; if (there < area * 60) continue;
                double fit = (pq - q * ta / area) / Math.Sqrt(there * its2);
                if (fit > best) { best = fit; its = y; middle = mid + dx; dots = pq; }
            }
            if (best > 0.4) some.Add(new object[] { best, card, lines, its, middle, 0.0, dots, ta, tb });
        }
        some.Sort((p, q) => ((double)q[0]).CompareTo((double)p[0]));
        for (int n = 0; n < Math.Min(12, some.Count); n++) {             // each word by itself
            var lines = (string[])some[n][2]; double least = 1;
            for (int i = 0; i < lines.Length; i++) {
                int row = (int)Math.Round((double)some[n][3] - (lines.Length - 1 - i) * line) - y0; double pen = (double)some[n][4] - Wide(lines[i], s) / 2 - x0;
                foreach (string word in lines[i].Split(' ')) {
                    double most = 0;
                    for (int dx = -1; dx <= 1; dx++) for (int dy = Math.Max(-1, -row); dy <= Math.Min(1, ny - 1 - row); dy++) {
                        double ta = 0, tb = 0, pq = 0, q = 0, qq = 0, x = pen + dx; int area = 0; bool can = true;
                        foreach (char c in word) {
                            int at = (row + dy) * nx + (int)Math.Round(x), col = (int)Math.Round(x); if (col < 1 || col >= nx - 1) { can = false; break; }
                            var map = maps[c]; pq += Math.Max(map[at], Math.Max(map[at - 1], map[at + 1])); ta += sums[c][0]; tb += sums[c][1]; x += sums[c][2];
                        }
                        if (!can) continue;
                        Inside(one, two, nx, row + dy, tall, pen + dx - 1, x + 1, ref q, ref qq, ref area);
                        double there = qq - q * q / area; if (there < area * 60) continue;
                        most = Math.Max(most, (pq - q * ta / area) / Math.Sqrt(there * (tb - ta * ta / area)));
                    }
                    least = Math.Min(least, most); pen += Wide(word, s) + space;
                }
            }
            some[n][5] = least; all.Add(some[n]);
        }
    }
    static void Inside(long[] one, long[] two, int nx, int row, int tall, double from, double to, ref double q, ref double qq, ref int area) {
        int l = Math.Max(0, (int)from), r = Math.Min(nx, (int)to), a = row * (nx + 1), b = (row + tall) * (nx + 1);
        q += one[b + r] - one[b + l] - one[a + r] + one[a + l]; qq += two[b + r] - two[b + l] - two[a + r] + two[a + l]; area += (r - l) * tall;
    }
    // The mod or arcane in the slot there: [its Card, rank (-1: not clear), left, top, right, bottom], or null.
    static object[] Dealt(byte[] v, int W, int H, double left, double top, double em) {
        var all = new System.Collections.Generic.List<object[]>();
        Guess(v, W, H, left, top, em, false, all); Guess(v, W, H, left, top, em, true, all);
        if (all.Count == 0) return null;
        int x0 = W, y0 = H, x1 = 0, y1 = 0;              // which of them says the most about all that any of them says something about
        foreach (var one in all) {
            var lines = (string[])one[2]; double s = size * (((Card)one[1]).Arcane ? 1 : Small), wide = 0; foreach (string l in lines) wide = Math.Max(wide, Wide(l, s));
            one[1] = new object[] { one[1], (double)one[4] - wide / 2, (double)one[3] - (lines.Length - 1) * s * 0.955 - s * 0.72, (double)one[4] + wide / 2 };
            if ((double)one[5] < 0.6) continue;
            x0 = Math.Min(x0, (int)((double)one[4] - wide / 2) - 1); x1 = Math.Max(x1, (int)((double)one[4] + wide / 2) + 2);
            y0 = Math.Min(y0, (int)((double)one[3] - (lines.Length - 1) * s * 0.955 - s * 0.76) - 1); y1 = Math.Max(y1, (int)(double)one[3] + 2);
        }
        all.RemoveAll(one => (double)one[5] < 0.6); if (all.Count == 0) return null;
        double sum = 0, sq = 0, area = (x1 - x0) * (y1 - y0); for (int y = y0; y < y1; y++) for (int x = x0; x < x1; x++) { double p = v[y * W + x]; sum += p; sq += p * p; }
        foreach (var one in all) { double t = (double)one[7]; one[8] = ((double)one[6] - sum * t / area) / Math.Sqrt((sq - sum * sum / area) * ((double)one[8] - t * t / area)); }
        all.Sort((p, q) => ((double)q[8]).CompareTo((double)p[8]));
        var won = all[0]; var at = (object[])won[1]; var card = (Card)at[0]; double next = 0, word = (double)won[5];
        foreach (var one in all) if (((object[])one[1])[0] != card) { next = (double)one[8]; break; }
        if ((double)won[0] < 0.6 || (double)won[8] - next < 0.03) return null;
        if (word < 0.8) {                                // (in small letters half a pixel matters)
            var lines = (string[])won[2]; double s = size * (card.Arcane ? 1 : Small), closer = 0;
            for (double d = -0.5; d <= 0.5; d += 0.5) {
                double least = 1, end; var h = new Hit { Size = s };
                for (int i = 0; i < lines.Length && least > closer; i++) {
                    var words = lines[i].Split(' ');
                    least = Math.Min(least, Row(v, W, H, h, words, 0, words.Length, (double)won[4] - Wide(lines[i], s) / 2, (double)won[3] + d - (lines.Length - 1 - i) * s * 0.955, 1.5, out end));
                }
                closer = Math.Max(closer, least);
            }
            word = closer;
        }
        if (word < 0.8) return null;
        return new object[] { card, Rank(v, W, H, card, left, top, em), at[1], at[2], at[3], top + em * (card.Arcane ? 9.8 : 7.3) };
    }
    // Its rank: how many of its lights are on (under a mod blue dots, grey ones are off; filled diamonds under an arcane), and for a mod also by
    // the number in its corner, which is one higher for each rank. -1: not clear.
    static int Rank(byte[] v, int W, int H, Card card, double left, double top, double em) {
        double mid = left + Slot * em / 2, step = em * (card.Arcane ? 0.937 : 0.3825), y0 = top + em * (card.Arcane ? 9.0 : 6.4), y1 = top + em * (card.Arcane ? 9.6 : 7.0), best = 0; int lit = 0; bool edges = false;
        if (card.Top == 0) return 0;
        for (int y = (int)y0; y <= y1; y++) for (double off = -2; off <= 2; off += 0.5) {
            int on = 0, frames = 0; double sum = 0; bool gap = false, row = true;
            for (int i = 0; i < card.Top; i++) {
                double c = mid + off + (i - (card.Top - 1) / 2.0) * step, a = Line(v, W, H, c, y), l = 255, r = 255, edge = 0;
                for (double k = 0.2; k <= 0.5; k += 0.1) { l = Math.Min(l, Line(v, W, H, c - k * step, y)); r = Math.Min(r, Line(v, W, H, c + k * step, y)); }
                if (!card.Arcane) a = Math.Max(a, Math.Max(Line(v, W, H, c - 0.12 * step, y), Line(v, W, H, c + 0.12 * step, y)));
                double over = a - Math.Max(l, r);
                if (!card.Arcane && over > 30 && a < 200) frames++;
                if (over > 60 && (card.Arcane || a >= 200)) { on++; sum += over; if (gap) row = false; } else gap = true;
                if (card.Arcane) for (double k = 0.28; k <= 0.4; k += 0.04) edge = Math.Max(edge, Math.Min(Line(v, W, H, c - k * em, y), Line(v, W, H, c + k * em, y)) - Math.Max(l, r));
                if (edge > 40) frames++;
            }
            if (frames == card.Top) edges = true; else if (card.Arcane) continue;      // (through the middle of the diamonds, where they're widest)
            if (on > 0 && sum > best) { best = sum; lit = row ? on : -1; }
        }
        if (card.Arcane || card.Drain == None) return lit == 0 && !edges ? -1 : lit;
        double size2 = em * 0.6, most = 0, next = 0; int its = -1;
        for (int k = 0; k <= card.Top; k++) {
            string text = (k + Math.Abs(card.Drain)).ToString(); double fit = 0, end = left + em * 7.87, pen = end - Wide(text, size2);
            for (double d = -1.5; d <= 1.5; d += 0.5) for (double x = -2; x <= 1; x += 0.5) {       // (over two digits' place, or 14 looks like 4 too)
                int qx = (int)Math.Round((pen + x) * 4), qy = (int)Math.Round((top + em * 4.35 + d) * 4), ix = (int)Math.Floor(qx / 4.0), iy = (int)Math.Floor(qy / 4.0);
                fit = Math.Max(fit, Over(v, W, H, Make(text, size2, qx - ix * 4, qy - iy * 4, null), ix, iy, (int)(end - Wide("00", size2)) - 1, (int)end + 2));
            }
            if (fit > most) { next = most; most = fit; its = k; } else if (fit > next) next = fit;
        }
        if (its == lit && most > 0.6) return lit;
        return most > 0.75 && most - next > 0.1 ? its : -1;
    }
    static double Line(byte[] v, int W, int H, double x, int y) {
        int i = (int)Math.Floor(x); if (i < 0 || i + 1 >= W || y < 0 || y >= H) return 0;
        return v[y * W + i] * (1 - x + i) + v[y * W + i + 1] * (x - i);
    }
    // The mods and arcanes in the trade window, beside what's already read in it. The two rows of slots lie under its "Trade Tax"es, or
    // when those aren't in the picture, where there are lines like that.
    static System.Collections.Generic.List<Label> Deal(byte[] v, ushort[] edges, int W, int H, System.Collections.Generic.List<Hit> taxes, System.Collections.Generic.List<Label> read) {
        var slots = new System.Collections.Generic.List<Label>(); var old = dealt; var rows = new System.Collections.Generic.List<double[]>(); var from = new System.Collections.Generic.List<string>();
        foreach (var tax in taxes) foreach (double down in taxes.Count > 1 ? new[] { 2.5 } : new[] { 2.5, -18.8, 23.8 }) {
            string key = Math.Round(tax.X / 2) + " " + Math.Round(tax.Y / 2) + " " + size + " " + down; double[] row;       // (our own labels lie over the lines: where names were read, the slots are)
            if (!framed.TryGetValue(key, out row)) row = Row6(v, W, H, tax.X - 59.1 * size, tax.Y + down * size, size, (int)(size * 1.3), null);
            if (row != null) { rows.Add(row); from.Add(key); }
        }
        if (taxes.Count == 0) {
            string key = W + " " + H + " " + size; double[] row;
            if (!framed.TryGetValue(key, out row)) row = Row6(v, W, H, 0, 0, size, 0, across ?? (across = Lines(v, W, H, 3, 0, W - 3, H, false)));
            if (row != null) { rows.Add(row); from.Add(key); }
        }
        for (int m = 0; m < rows.Count; m++) {
            double em = rows[m][2] / Slot;
            for (int n = 0; n < 6; n++) {
                double x = rows[m][0] + n * rows[m][3], y = rows[m][1];
                var one = new Label { X = (int)x, Y = (int)(y + em * 4), W = (int)rows[m][2], H = (int)(em * 5.8), Mid = em, Base = y, From = from[m], Row = rows[m] };
                if (one.X < 0 || one.X + one.W > W || one.Y < 0 || one.Y + one.H > H || read.Exists(r => r.Said != "" && Math.Abs(r.Mid - x - Slot * em / 2) < em * 2 && r.Base > y && r.Base < y + Slot * em)) continue;
                one.Px = new byte[one.W * one.H]; int some = 0;
                for (int k = 0; k < one.H; k++) { int i = (one.Y + k) * W + one.X; Buffer.BlockCopy(v, i, one.Px, k * one.W, one.W); some += (ushort)(edges[i + one.W - 4] - edges[i + 4]); }
                if (some < em * 6) continue;             // empty
                slots.Add(one);
            }
        }
        System.Threading.Tasks.Parallel.ForEach(slots, new System.Threading.Tasks.ParallelOptions { MaxDegreeOfParallelism = 4 }, one => {
            foreach (var was in old) if (Same(was, one)) one.Said = was.Said;
            if (one.Said != null) return;
            var got = Dealt(v, W, H, one.X, one.Base, one.Mid); one.Said = "";
            if (got != null) one.Said = string.Format(System.Globalization.CultureInfo.InvariantCulture, "[\"{0}\",{1:0},{2:0},{3:0},{4:0},{5:0},\"{6}\"]", ((Card)got[0]).Name, got[2], got[3],
                                                      (double)got[4] - (double)got[2], (double)got[5] - (double)got[3], got[4], got[1]);
        });
        framed.Clear(); foreach (var one in slots) if (one.Said != "") framed[one.From] = one.Row;
        return dealt = slots;
    }
    // The size it fits best at, around the one it was found at.
    static Hit Closer(byte[] v, int W, int H, Hit top) {
        Hit near = top; if (top == null) return null;
        for (double s = top.Size * 0.95; s < top.Size * 1.055; s += top.Size * 0.01) {
            var h = new Hit { X = top.X, Y = top.Y, Size = Math.Round(s, 2), Word = top.Word }; Settle(v, W, H, h); if (h.Fit > near.Fit) near = h;
        }
        return near;
    }
    // Where "Trade Tax" stands, the surest first.
    static System.Collections.Generic.List<Hit> Taxes(byte[] v, ushort[] edges, int W, int H, double size) {
        var some = new System.Collections.Generic.List<Hit>(); if (deck.Count == 0) return some;
        foreach (var h in Find(v, edges, W, H, size, true, Tax)) { Settle(v, W, H, h); if (h.Fit > 0.78) some.Add(h); }
        some.Sort((p, q) => q.Fit.CompareTo(p.Fit)); return some;
    }
    // Nothing but mods and arcanes, and no "Trade Tax" in the picture to say how big it all is.
    static string Only(byte[] v, ushort[] edges, int W, int H) {
        across = null; var was = dealt; var none = new System.Collections.Generic.List<Hit>(); if (deck.Count == 0) return "[]";
        foreach (double one in sizes) {
            size = one; dealt = was; var said = new System.Collections.Generic.List<string>();
            foreach (var slot in Deal(v, edges, W, H, none, before)) if (slot.Said != "") said.Add(slot.Said);
            if (said.Count > 0) return "[" + string.Join(",", said) + "]";
        }
        return "[]";
    }
    // [RADIANT] and the like, behind the name or on the row under it.
    static string Refined(byte[] v, int W, int H, Hit h, double from) {
        double end = h.X + Wide("Relic ", h.Size), mid = (from + end) / 2, best = 0.68; string said = "";
        foreach (string word in new[] { "Radiant", "Flawless", "Exceptional", "Intact" }) foreach (string text in new[] { "[" + word.ToUpper() + "]", "[" + word + "]" }) {
            string part = text.Substring(0, 6);          // the letters' own pixels add up over a long word
            double at, fit = Best(v, W, H, part, h, end, 1.5, out at), half = Wide(text, h.Size) / 2;
            if (fit > best) { best = fit; said = word; }
            for (int y = (int)(h.Size * 0.95); y < h.Size * 1.6; y++) for (int x = -6; x <= 6; x++) {
                double f = At(v, W, H, part, h.Size, mid - half + x, h.Y + y, null);
                if (f > best) { best = f; said = word; }
            }
        }
        return said;
    }
    // [[name, x, y, w, h, where its Relic ends, refinement or ""], ...]. x..h: the name without its Relic, or all of a part's. A mod or arcane: down
    // to under its rank, and that instead of the refinement (-1: not clear).
    public static string Look(Bitmap shot) {
        Asks = false;
        if (codes.Length + parts.Count + deck.Count == 0) return "null";            // Known first
        int W = shot.Width, H = shot.Height;
        var d = shot.LockBits(new Rectangle(0, 0, W, H), ImageLockMode.ReadOnly, PixelFormat.Format32bppArgb);
        int S = d.Stride; var px = new byte[S * H];
        Marshal.Copy(d.Scan0, px, 0, px.Length);
        shot.UnlockBits(d);
        var v = new byte[W * H];                         // the brightest channel: the names are blue in one theme, gold in another
        for (int y = 0; y < H; y++) for (int x = 0; x < W; x++) { int i = y * S + x * 4; v[y * W + x] = Math.Max(px[i], Math.Max(px[i + 1], px[i + 2])); }
        flats.Clear();
        var edges = new ushort[W * H];                   // how many there are in each row up to there (Find passes over what has none)
        for (int y = 0; y < H; y++) { ushort n = 0; for (int x = 0, i = y * W; x < W; x++, i++) { if (x + 2 < W && Math.Abs(v[i + 2] - v[i]) >= 20) n++; edges[i] = n; } }
        var hits = new System.Collections.Generic.List<Hit>();
        var taxes = new System.Collections.Generic.List<Hit>(); across = null;
        foreach (double one in sizes) { var some = Find(v, edges, W, H, one, false); if (some.Count > hits.Count) { hits = some; size = one; } }
        if (hits.Exists(h => h.Fit > 0.7)) { misses = 0; taxes = Taxes(v, edges, W, H, size); }
        else {                                           // (or something that looks a little like one)
            foreach (double one in sizes) { var some = Taxes(v, edges, W, H, one); if (some.Count > 0 && (taxes.Count == 0 || some[0].Fit > taxes[0].Fit)) { taxes = some; size = one; } }
            if (taxes.Count > 0) { misses = 0; hits = Find(v, edges, W, H, size, false); }
            else {
                double was = size; if (hits.Count == 0) before.Clear();
                string only = Only(v, edges, W, H); if (only != "[]") { misses = 0; return only; }
                size = was;
                if (misses++ % 3 == 0) {                 // another size: which one fits any best? (slow, so not every time)
                    Hit top = null, tax = null;
                    for (double s = 12; s < 48; s *= 1.04) {
                        if (hits.Count == 0) foreach (var h in Find(v, edges, W, H, s, true)) if (top == null || h.Fit > top.Fit) top = h;
                        if (deck.Count > 0) foreach (var h in Find(v, edges, W, H, s, true, Tax)) if (tax == null || h.Fit > tax.Fit) tax = h;
                    }
                    top = Closer(v, W, H, top); tax = Closer(v, W, H, tax);
                    if (tax != null && tax.Fit >= 0.78 && (top == null || tax.Fit > top.Fit)) top = tax;
                    if (top != null && top.Fit >= (top.Word == Tax ? 0.78 : 0.7)) {
                        size = top.Size; hits = Find(v, edges, W, H, size, false); taxes = Taxes(v, edges, W, H, size);
                        if (sizes.Count > 4) sizes.RemoveAt(2);
                        sizes.Add(size);
                    }
                }
                if (hits.Count + taxes.Count == 0) return "[]";
            }
        }
        InRows(v, edges, W, H, hits);
        var now = new Label[hits.Count]; var old = before;
        System.Threading.Tasks.Parallel.For(0, hits.Count, new System.Threading.Tasks.ParallelOptions { MaxDegreeOfParallelism = 4 }, n => {
            var h = hits[n]; if (h.Fit < 0.7) Settle(v, W, H, h); if (h.Fit < (h.Word == "Prime" ? 0.45 : h.Word == "Forma" ? 0.6 : 0.7)) return;     // (the words around Prime have to fit too)
            bool part = h.Word == "Prime";
            int x0 = Math.Max(0, (int)(h.X - size * 7.5)), y0 = Math.Max(0, (int)(h.Y - size * 0.9)), x1 = Math.Min(W, (int)(h.X + size * 7.5)), y1 = Math.Min(H, (int)(h.Y + size * 1.8));
            var one = new Label { X = x0, Y = y0, W = x1 - x0, H = y1 - y0, Px = new byte[(x1 - x0) * (y1 - y0)] };
            for (int y = 0; y < one.H; y++) Buffer.BlockCopy(v, (y0 + y) * W + x0, one.Px, y * one.W, one.W);
            foreach (var was in old) if (was.Said != null && Same(was, one)) { one.Said = was.Said; one.Mid = was.Mid; one.Base = was.Base; }
            if (one.Said == null && h.Word == "Forma") {
                Settle(v, W, H, h); one.Said = "";
                double at, from = h.X, to = h.X + Wide("Forma Blueprint", size), tall = size * 0.72;
                if (Best(v, W, H, "Blueprint", h, h.X + Wide("Forma ", size), 2, out at) > 0.6) {
                    if (Best(v, W, H, "2X", h, h.X - Wide("2X ", size), 2, out at) > 0.6) from = at;
                    one.Mid = (from + to) / 2; one.Base = h.Y;
                    one.Said = string.Format(System.Globalization.CultureInfo.InvariantCulture, "[\"Forma Blueprint\",{0:0},{1:0},{2:0},{3:0},{4:0},\"\"]", from, h.Y - tall, to - from, tall, to);
                }
            }
            if (one.Said == null) {
                Settle(v, W, H, h);
                var name = part ? Part(v, W, H, h) : Name(v, W, H, h);
                if (part && (name == null || h.Fit < 0.6 && ((string)name[0]).EndsWith("?"))) { name = null; one.Said = ""; }
                if (name != null && part) {
                    double from = (double)name[1], top2 = (double)name[2], to = (double)name[3]; one.Mid = (from + to) / 2; one.Base = h.Y;
                    one.Said = string.Format(System.Globalization.CultureInfo.InvariantCulture, "[\"{0}\",{1:0},{2:0},{3:0},{4:0},{5:0},\"\"]", name[0], from, top2, to - from,
                                             (double)name[4] - top2, to);
                }
                else if (name != null) {
                    double from = (double)name[1], tall = size * 0.72; one.Mid = (from + h.X + Wide("Relic", size)) / 2; one.Base = h.Y;
                    one.Said = string.Format(System.Globalization.CultureInfo.InvariantCulture, "[\"{0}\",{1:0},{2:0},{3:0},{4:0},{5:0},\"{6}\"]", name[0], from, h.Y - tall, (double)name[2] - from, tall,
                                             h.X + Wide("Relic", size), Refined(v, W, H, h, from));
                }
            }
            now[n] = one;
        });
        before = new System.Collections.Generic.List<Label>(); var s2 = new System.Text.StringBuilder("[");
        foreach (var one in now) if (one != null && one.Said != null) { before.Add(one); if (one.Said == "") continue; if (s2.Length > 1) s2.Append(','); s2.Append(one.Said); }
        if (deck.Count > 0) foreach (var one in Deal(v, edges, W, H, taxes, before)) if (one.Said != "") { if (s2.Length > 1) s2.Append(','); s2.Append(one.Said); }
        Label top1 = null; foreach (var one in before) if (one.Said != "") if (top1 == null || one.Base < top1.Base) top1 = one;
        Asks = top1 != null && Offering(v, W, H, top1);
        return s2.Append(']').ToString();
    }
    // In that question every line is centred, and "offering:" has one to itself, some lines above the first relic.
    static bool Offering(byte[] v, int W, int H, Label one) {
        double x = one.Mid - Wide("offering", size) / 2 - size * 0.11;
        for (double y = one.Base - size; y > Math.Max(size, one.Base - size * 20); y -= 0.5) for (double d = -4; d <= 4; d += 0.5)
            if (At(v, W, H, "offering", size, x + d, y, null) > 0.75) return true;
        return false;
    }
    static bool Same(Label a, Label b) {
        if (a.X != b.X || a.Y != b.Y || a.W != b.W || a.H != b.H) return false;
        int n = 0; for (int i = 0; i < a.Px.Length; i++) if (Math.Abs(a.Px[i] - b.Px[i]) > 40 && ++n > 6) return false;
        return true;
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
        if ($cmd.StartsWith('names ')) {
            [RqName]::Known($cmd.Substring(6), [Rq.Dpi]::GetSystemMetrics(1)); [Console]::Out.WriteLine('{"ok":true}'); [Console]::Out.Flush()
            continue
        }
        $parts = $cmd.Split(' ')
        if ($parts[0] -eq 'file') {
            $file = [System.Drawing.Image]::FromFile([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($parts[2])))
            $shot = New-Object System.Drawing.Bitmap $file.Width, $file.Height
            $g = [System.Drawing.Graphics]::FromImage($shot); $g.Clear([System.Drawing.Color]::Black)
            $g.DrawImage($file, 0, 0, $file.Width, $file.Height); $file.Dispose()
            $x, $y = $(if ($parts.Count -gt 4) { [int]$parts[3]; [int]$parts[4] } else { 0; 0 })      # (where on the screen it's from: fake_game.py)
            $parts = @('0', '0', '0', '0', $parts[1])
        } else {
            $x, $y, $w, $h = $parts[0..3] | ForEach-Object { [int]$_ }
            $shot = New-Object System.Drawing.Bitmap $w, $h
            $g = [System.Drawing.Graphics]::FromImage($shot)
            $g.CopyFromScreen($x, $y, 0, 0, $shot.Size)
        }
        if ($parts[4] -eq 'b') {
            $said = [RqTab]::Look($shot, $x, $y); $g.Dispose(); $shot.Dispose()
            [Console]::Out.WriteLine('{"tab":"' + $said + '","box":"' + [RqTab]::Box() + '","icon":"' + [RqTab]::IconAt() + '"}'); [Console]::Out.Flush()
            continue
        }
        if ('huv'.Contains($parts[4])) {
            $said = [RqGlance]::Look($shot, [char]$parts[4]); $g.Dispose(); $shot.Dispose()
            [Console]::Out.WriteLine('{"there":' + $said + '}'); [Console]::Out.Flush()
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
        if ($parts[4] -eq 'r') {
            $said = [RqName]::Look($shot); $shot.Dispose()
            [Console]::Out.WriteLine('{"names":' + $said + ',"asks":' + ([string][RqName]::Asks).ToLower() + '}'); [Console]::Out.Flush()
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
RECRUIT_BOX = (                                           # RECRUITING and that tab's icon, from a screenshot of 2026-12-24
    "AAAAAAAIzMzMzMyvqq76qqrAAKwAAKwACsAACeAAvQAAX2BN9gAAr/94//0AAhABM4AAAAAAAHqqqqqqqvzM/MzPrAA/EALqwAPxAC6sAD8QAu"
    "rAA/EALooAAQACwAAAAAAAAANndQAAD//u/5AOsAAATnfwAAAAbqwAAAAA6OAAAAA+PgAAAArArrAAfeAAAAAAAAAAAAAAAIzMzMzMyvqq76qq"
    "rAAKwAAKwACsAACeAAvQAAX2BN9gAAr/94//0AAhABM4AAAAAAAAAAAAAACu7u7usAV3d3eM9AAAAAAJ4AAAAAAPAAAAAAPwAAAAAK5pmZmZ7z"
    "nd3d3ZAAAAAAAAAAAAAAAAaIiIiIiK7u7u7u4AAAAAAAmwAAAAAKwAAAAACsAAAAAAroiIiIiK/u7t3e6sAAAAAArAAAAAAKwAAAAAAAAAAAAA"
    "AAAAAAAGiIiIiIiu7u7u7uAAAAAAAAAAAAAAAAAAAAAAr//////y36QQAAAAj/QAAAAAPvkAAAAACf4wAAAABP+ARmZmZu/K//////8AAAAAAA"
    "AAJVVAAALf///4AO0wAAj2bxAAAAr50AAAAE+dAAmwA/XyAKwAbgz4CuiPkArAr//Q"
)
RECRUIT_TAB = (
    "7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7u7upTNb7u7u7u7tMViDJN7u7u7tM97u7SPe7u7tU97uu8wp7u7uo6y7wAJ4Pu7u5ikhGiAB"
    "wt7u7kKBAJQAHCzu7ugqmIsAA8LO7u7Dnu7WesQCju7ugs7u3uoSAu7u7VKu7tco247u7u1yEiEa7u7u7u7u24i97u7u7u7u7u7u7u7u7u7u7u"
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

# The letters of the names of relics and prime parts in the trade window and on the relic screens (RqName): Roboto as it was in 2011 (Android 4.0, Apache
# License 2.0) made 0.9 as wide, 80 px to the em, a bit a pixel.
NAME_FONT = (
    "1VtJjx1Hcq5yCVM6GK6BKHjki5ISOGI3qSFGGms8pDWdJHt5XmZkz9ikN/jgZbwv4102iJcl6KCjfgJ/iorggUf+BCWhA48sggdWg8VMR8QXmVXVbC7dli"
    "CYgpCvKiuXiIzli8joS+cur86cL+Rf1UrTdNJYL03spSsO0hVH6YpBuuRlHSN/aWLk4U66yigfUldAl5Ou0bbc5U3HXW3jqSsUdU8TDkU10JMvypFWoa/p"
    "Pc/raGmaw7Y8rqCBNFlBA+mxp4H8SAP58f6IpXR9niNtSndKE8cOj+PyscfjAIqls6gDuOLQ1GBOcfHyub3Vt8/HI/8bmLTCjkxaYYJMzJQST2raJZFW0X"
    "aENM88Yc4zae6ZAzsZ+NDLwEe9DHw8FjUNXIei4oG2rZiD13tZ5nZkLpubMT4ihvsY90NhejoA521PLLDEDTrthjds6ReYoo1FU4NhhWuL7XM7q9MXZiLB"
    "3GP2086kGeUlPzpwQZpIA3geb0RAxnqUU/tYJjH3palGsN5dF9Y390QgmUh5i1MSWSmEdZO0CrOe12kgGjWmrfbxNjh56xr51t6MUAU3yPhGqBpLnskFmc"
    "mwoBbyv+POQo6Ad/6STLjzzt7qrWOJy3yvYU5PjZ0rWWWcK2rhnjlQRrC4TJwsH+PTEZ8GCwYY+cbVMp3DwbhWVo6d7XndrhHCu0oPWBuLpuGmhRAsNJPG"
    "7p7eW5njMUVVYQ3aLGgz0KEGOlRDhyroUAkd+ooGtk85hvUekXjyeCSuCyxaYNEWi3ZY1MtP3iLvlr7mn6xzX/FAkR+QWIHEEpJWrN6BCTDPNwHxgAlon2"
    "oC7ixNgOlmJqBSE7BOivw0Laf98lnRRqVzjU6iKXe26PTcKYpAnWsnRNtPRQSaLyJ31j2JgmmrkUwAuzUyAUxbSzMRNfSKBdwX0slWuJSTfJmdXvEb39tb"
    "nT66KASchhCDxiwc9OGnAZ58TQNfnLjHSuNvvrpa1eePPu63Tm+vzIX5VptBxaBYiEEygGoy+6VvV/JAVzkuPL4SrdQmMu1hnQdGwoQWMKHkXdVh6dYt2g"
    "bNx2g6bdDJUiR689vnjuY9Hk+iEw7dUrfYmfqKqE2HRvYLIFe4LwDrvJi36MWviLxzU4qKk8knjMLWMEhTxbbiUQwkRLWlqaMMKuNdmdg+CjiYAOsZ5l7d"
    "KARTtqqg/QDNSz86nmkN/790iUf8eGtv9e4xnIhCWMW3Bo+lgmEDbDE9KsJPUnD4Y9BHf8hjnU5vgU9KrF7jG5PEyk9r6zRNApf9tGldv8bWdcuLwbqoSS"
    "FJP5Nhc2SGdR8c00jHA07IL9Fp+/S3Zeyf8TYbru6Qt3V6OxzyttC3Jh721sajW5PfIQ+/eYH5Hw94eP88Dy/Eizo/AfKjenjgzevdAuQPC3NwdJDvwhFA"
    "PjbkncSxQwM8kkE+SBGLTLPFGbrtQHYnoaSshDDod48dIoqRGGEk1jASFkbCCFSRDoAX7ucOC+txxIEDzBIQj4C+TpwEu0Ij0STHkMwgMt7iweIgEmQRmj"
    "RonogP+7m8IwL6ybs7q7dtlp46ImHgQHClhDcqRw5tqWYMSYCxUBFCVqIZC5iAsZKjqweEKfUAT173cHe1d+rfVY5uqGZ8rBKkRnitNnmEiS4Hq7Z5rcNV"
    "mG5gGlthmoC2HHX1Hq3xgCKubUYAEkhUFBVnw6au/4lWZIzwpvCExjETxIeyWFXqGxIe0WxN8QvFT48vbk6B/0wGAIcY+PeIGAZEDCOWDhC35w70MpBGlB"
    "pjKCbhg3OMJGSUnPxQRLETtyIZeKaZcxBOENLI+R2yQMQZVrVCbEpsJegmvfv5BN7kN/17+ffe3lmdAjK8RitDntkl1SxNDFQ6cS5uQEopFJCzzrEKm8EO"
    "jjYdm57Nlb01MEisyXCwEgQcg/lMaJDsixfbLPrEVlCjQ40nNZDUCJLVK4I11MkT6RGwsaKJDNlAVrq7A09UDbwdX40ErmqKN1gT2MrEQUIN2ncl0tGSyg"
    "ysFw2SaJK/el3Y+vtnL602z1/7ulCMOyZs+Rq2Wlx5Z5eC2AifBpPfQi2HSrUTTY/OoDrbzZMuVcLcuqIuFRYQvF4GG/bIwUaxDDbMkrxhsWZcbMh5xRKq"
    "/yBlBClhSefC79GkV89dWp093y357JdJpjkYrGDli5gw3iL1WuujRhmaQz74aJdTTY/dwtkM85hBsVD2NS3gIGYfcwYq7cAkSANTLV26VzvvqhddNbqqBK"
    "xxMEkYwJz3VbL+YOvy6sL5dGbqeBL0TrzRRDrPUE0JM3nt4C9LwA/5SjPdsqzDV5pxnyHzGf1WJi4xQYMvncxa5bWQRFcsEyZHbxOfwuKM+9lJlHrGDjuq"
    "Yub6qHDRF3kpnrAv8m54iwrg5bHUw63mUUOVOTFmBjjZbIW4DjyqwTnlTIP16gxU2hli1qNS01j84bnt1YYKd7nQ5SoFMcMsWjVZdsAhiXtcFKzugqxBW7"
    "RRliO7LWkHNiTsjMSQ09t7MkdcSGi1DIM1noop7BkmNlaEE2Qaz8yglRnpGg68ezl7N8poesPOhd7i0MMB8DaLyVKokYB0yo2AQ+UfyUWR6v+1ZVIBQt0s"
    "opCklhpHmhQ4JsqQ00+ak9D6YqiSrzKnGUWxSyq5M/mfYpKQVahO9zp+Fhq6dCM0SztUySgNs03ZNKydhSCJxnFhbNUuKxC5qEL1x2e3CZYVcxNp4lz9Xd"
    "qRn26hyoU6V9CsOt6GKH8CBf6YB5ooKWfGL73gC3ZCdOyMNDhXGQReNFHME+EfyWwz9pEkt5xSlCsh+lpiTzvK9kyQzTbRhkk9q7ytYXZj5hKL/Oz0NI49"
    "6G7/bGPnink7JZ1YBxh/kQjZSOidLQmJagyGb57uEMopo/WNbx4O5CidI19eP/SkmnZdGCaDeE6Epp9MNgV5Ha22poitaG55+jk4+mnqvqL/XGeLa9WUYr"
    "szOXHvsvfzTcoT1f7PN3e3T24pMHmk7T1tP0vR/6HdPbwAI9Oqz4n0FKJJYOanVHtKwNOnwi36XBy+Vf+Piz/pHrTbYwHbAUewqja9XD7xb44YOMPJJ+Hk"
    "jnSwSXOCepRes7VqoDW9gqNjx/oXb23LcfES1NGrIxCjWoqyucSvKDdig2FozaE0Qnpzl5cITFgt900SkcO42PHgT/7A4lsethaKvmCNDnzX5G6wWSPRYN"
    "qIJL6YZABNlodskGV2/uXm9vYbWzN1VB+dLGyK0GduNBaZJyWHGSPAO7OMkZL1maMS2MWJ4QHobnEes+Mal6cpqrA1HfaWqofKAr9K9zF88AwbE7xUiPY0"
    "QctyqFB7+Bkd28lnHpuYz1qB3gM6ttHxsVHwOtrO8bHR+sGReNV3Pf2kY+M7+K4WhTvwkz+gY6OfD3mYdS0NezDSzzWFUUV9hwWNaSHCaDflWInKs4UVN1"
    "XBefzVL1+6/K2tjHMT7C0ORLzL7loBuJKuj6My7L4y6La2LmW0MJp2iMRii8kDJqcDtXohAFDSiqImvJuChlQLUPz15s6Vk+8nN5IwmLokA38FXlcdcPRo"
    "EFqw9yYmQrp9fVdEnQydaHKtFgQWuFf1wCMZMyiOqs70CBuCy106E0hZ/aAXRkYYIOMljK8C8kDpvmFU9nyi9guPYcnivlbj9jdkGc0P43H+scNSXqq3TI"
    "/98nFYHrkCDnUqSUDyV34REaVMSX6t4VNURJNyH7MryqDn1GvuuEWbgLb/21f2tusfRk0sDxoj4Zomphxhj6SVBo6PYSKj/7sTW9vNB0WxFOpJrCcqJ8mf"
    "fVbnz0z6jB2nprgfjSnMvpeWj1b3FYf82c302djkXRZ//+3/yzk+cUbr5X6V6woHEsRr8l1Er0gascEtSPHQAOi0IutkiZ2kBhFi0aMkToImWTzAxIjF6g"
    "4JpvfB2rKFor7My/yiMu7kP+Ac49GT4NH/o9298t5Zl83v48kCP5xs9E2YbaFV7jh8Pk0zifDhz13GlAK+kUZEfBAU+ktyjJOE2dbJBWJvsr7eCFkVJAGC"
    "BYYsXfV0dtMzbguxgTFDe8DcFPiyPPE/ESk/ZQ5aK4pDjAn/tLl7xbwgi0B9l3X/2guxqJ1YJCzup833WceFL3cnw/ZJTtwERBHMyeGfN7evvDn5Sv9sX0"
    "mui3ylQhz2lRni8EbIVz4P4nQJ4sBCOx4mqT5yAgzOuM6gGSWt1wqD6pyGkaTooOV0qGljQPdz4vbJ91X9Hy4d3YHHB/qoOR6/LlJ6N90PFHojUCteWSso"
    "9Rm+KKpJ2DQ9KvYJs0eHxBOtkIATGwPjMzK1oShn1SFaKpSAaaWWt5mC41mc8S90bORzk9lxKVqTTh1SLZHuVIokIM+OsjpvhG2J7k3sVsw7T4SEw6lePo"
    "oYb4FjxK6E7i2sYwJ4DbLkaomDeZGDS4//+iu7V048V7NuQbPaZJXhYmYKPakLnoecJJSSgAo8/be3dq68/rae/iDFl544RfG4lAhW8SPW+sEw7r/J6hTc"
    "R4SgCDp6RvyOEX8l0NFKyDlIrNZyrJZ/esLRpA5NR9CxEOTT+PoLhpXBUkBo77BdGY1GhoaDRA7aKQ6kg/6QKw6Ekn//1qUfvfqe+k31SCoZ67mXheGAVw"
    "TjNQl6K05WNdl6RdctDyJzKLLoawVhsk4J5C8rrVVR/mNz96o5K0prckQJKNVMkNSmABE1KPaAycV215mM8hmGe+pfZ1vZoJDk8ylYOFRm+v88dfnqG2d8"
    "nqwZspHS7B/0RrRySDlYpKnSiy6lBR20dswZDqQbe72/l6yZRdJukAJgjJbspEzZIGszpmtq2yf4BokEhPiv71+++u6ZPvOqCTlZFNV8t5q9RCoypwhTHs"
    "NozNelVCy/rLCDtBeL2+wBJNfqEvL2fLLozcQFJKYFVNbKlphegHGN5lwTcyqwF3lMpHmM4kpf6T1z0HrbBtztkqYisfwhHeDJM8KYD7M7FJpsTLbSqr/g"
    "Omu+QyVH2BEec+S3W84ptQj5az3mVks3KuTXgm5e0rsl5xvpSC1XvlXxDjv8AJ80qESARljuMd9wvC6K+d+nLl1989e7BcavFjnxKt8IRAXpmqwHx+H1Gi"
    "83BDRSluV0J3U7L8fn5ICDjUXKDufhZU5YDdNFQGoWV9jloqkOa9IsTaqj0cIKNPWwqFl6TZHn/5zavvr6mTHVK9SIDJPaiAiWGo30eucgcuseceX0wOmP"
    "0XJyj4YbMi2d5P3oQd40FP62DKJJbh6gBFek1qv4RWQC+iy1QzopiDJ8xXc3dlYnL6TMqjpNvZdHPqKtF1diGkl4VQqHywAUl5l7OFat5Fh/SZUcjWCuot"
    "7X6hHba2mZ/PtI4zJYeF9pwOrQVLMIzxfvbKxWr5y3h5XHaeCokUzK8qq4LuvqNEtuta7u6HVH727s7hHTAdU74V3dS460GhtUTItSsqeVErz7uAsZYcSi"
    "xVXVbaldeSTZMzM+Fvc0IqMWms9FswV3VnKBzGV6NqCGmzuJVdxJisQjOcHmJIncfO5ZrqsHQa4kRlp8hDJyDHYTyfYeKjs2MK6lNE0nR03u7Jvz+8zvQc"
    "TUjBlRaYEeBC/EBdGGxP0MFVLdJWwRRKyBiBVPipjkULVIG9XZWs+dCrm1grt5onN2c88iRuysaVo6gGqf/XhRBjdYDu0bdqi3GO9wUMFJY2IDaWCsYLgZ"
    "rhRiWFFJTQz71Y3Lq1O4AVjcOleLvzBp4lzATbrcxIUoSp3jfRglr6HEGo1FrCxsjADzAaU/I0qDxnkRO4v+GnXqFkrGOOxYf5dwtCv59zZ206G/BuDSiH"
    "3hJK7YeUSTbOFYI5r4KWzMA0Q9Y4z7TMVnA8eIXCFmUSHGu3AgmPguKVQibg0QwRpNIt6gs9LOiE7TYSSf/WctZ3llWvIjNC0JYDOyx6Nzt+Ii46fiYeLN"
    "AR5FvappZ3kM8IC83feV2umaClU/Cin4sZyni0JKJjlGlSRsnJqsIrFoC/UnppD6E2Y21594iPgAJ7KGoZSS/VFZgWzyk51i+qQ0oLnXiaSTdJHWVUHqdm"
    "vOETK1n/RC7R0U9/XTnW29dIAMYn5tY3v15ldRYqI37eBiPRnuAeG93gAHLTyE82R5lho4XLF6yT1VvShYOaBAYETR89oCR9r58eXb7W7x9zWawGrndr/4"
    "AVmyNy4k/W0GgWlGPCRfuFS4HOGUcI1syUdqOOjndV+PzhsSOfrJOJktGdvZR4PkXFyyR+KYjmTJQrZknBJ7OMi0+1KJWfItwT1Ysvu0sxu6ISv3YJxukA"
    "S25Bzkj5rybXTIVus8HTdRXaar3vnf0dW5UoKhNFBEc0MOqRx4fhJIUjFD5F7veQoBwUSg4Ga5U8h//acGimRHMBI6i4OdpXY6FKWRKjNrJC1ji+a+cKhm"
    "iEASEWj9hmgtF4X2ChF8gggpCWwT7hQW/MmJXftLH8Qv41/K5box53JTfjcV6maUtPjscfqs8n964iJtJyeIH73YBIeu8yX8829957JUB0/ubVEkPhWJDI"
    "wsmAeOr3pZ8HozGr4R4RJAkiISV3NXlJtEVpR7zW61QGEDauocaurkDyBHWUrSw6N0SgVyL66C0wy3pOSSgga+UWn6JpT7tBSBnsDQ34z2Uwm+rt8QpM0Z"
    "Qg6GBtyNBwF1yslyWUSdqjXSX77iSnsfcA1VpG6sUE4s4RmJ9zeU6e3pb+6s6lfnLLwt+Gbjtd2Lr/x0ZmYhhv1US6cVVHEqrInZSurLmF86hBhj0l8u70"
    "h1JUOKVri4N63V61/QkD9IQUxhb6Zf9X4WuHXIFxe306/Sb7528dKJn3w3vXjpWr7AiNMvnwbeTfM2d1K3FmBLXVmTYkOfowFfJK/jFSSZlENAcU9M9xpJ"
    "rnPGJ+TCd51BtRtfJk3Bq++c3PvZq984IOP/Cw=="
)


class OcrError(RuntimeError):
    pass


def _helper_parts():
    """OCR_PS1 as (what goes on the command line, first line for its stdin): Windows takes at most 32,767 characters
    of command line, so the C# in it is sent over stdin."""
    import base64
    head, rest = OCR_PS1.split("@'\n", 1)
    source, tail = rest.split("\n'@\n", 1)
    source = source.replace("__CHAT_FONT__", CHAT_FONT).replace("__CHAT_BOX__", CHAT_BOX).replace("__CHAT_TAB__", CHAT_TAB) \
        .replace("__RECRUIT_BOX__", RECRUIT_BOX).replace("__RECRUIT_TAB__", RECRUIT_TAB).replace("__NAME_FONT__", NAME_FONT)
    script = head + "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadLine())))\n" + tail
    return base64.b64encode(script.encode("utf-16-le")).decode(), base64.b64encode(source.encode()).decode()


TABS_UP = 5           # how far above it find_tabs looks, in steps of 160 pixels
TAB_AROUND = 60       # how far above and under the picked area the tabs and the box you type in are looked for (pixels)


class _Helper:
    """The program that reads the screen (OCR_PS1): one for all ScreenReaders, however many are on. It starts with the first question and ends when the last reader is closed."""

    def __init__(self):
        self.proc, self.lock = None, threading.RLock()  # (one question at a time)
        self.users, self.users_lock = set(), threading.Lock()         # the readers that asked it something and aren't closed
        self.fresh()

    def fresh(self):
        """What a program that just started knows: nothing."""
        self.known = self.font = None                   # the names it looks for (read_names), the learned letters (use_font)
        self.icon_at = None                             # where the Trade tab's icon was (chat_there)

    def drop(self, reader):
        """That reader is closed. The last one takes the program with it."""
        with self.users_lock:                            # (not the other lock: that would wait for what someone else is reading)
            self.users.discard(reader)
            p, self.proc = (None, self.proc) if self.users else (self.proc, None)
        if p and p.poll() is None:
            try:
                p.stdin.write("quit\n")
                p.stdin.flush()
                p.wait(timeout=2)
            except (OSError, ValueError, Exception):  # noqa: BLE001 - it's going away either way
                p.kill()


_helper = _Helper()


class ScreenReader:
    """Reads the text in a part of the screen. All of them share one helper process (_Helper), started on first use; close() is for
    good: a read after that raises OcrError instead of starting a new helper nobody would close.
    alone: with a helper of its own, for one that takes seconds a look (chat in another size), so the others don't wait for it."""

    def __init__(self, alone=False):
        self.helper = _Helper() if alone else _helper
        self.closed = False
        self.skip = []                          # [(x, y, w, h)] on screen that's painted over before it's read
        self.cover = []                         # ...and these, only for the look going on now (read_trade)
        self.box = None                         # where chat's text box is, as in CHAT_BOX_FILE
        self.asking = False                     # the game asked "...accept this trade?" in the last look (read_names)
        self.learner = None                     # a ChatLearner: gets the new rows of chat, and gives the letters it learned

    @property
    def proc(self):
        return self.helper.proc

    @property
    def known(self):
        """The names the helper looks for (read_names), whichever reader told it."""
        return self.helper.known

    @known.setter
    def known(self, names):
        self.helper.known = names

    def _start(self):
        import subprocess
        enc, source = _helper_parts()
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.helper.proc = proc
        self.helper.fresh()
        if self.closed:                         # Stop pressed while it was starting: close() missed this one
            self._end(proc)
            self.helper.proc = None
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
            self.helper.proc = None
            raise
        if not first.get("ready"):
            self._end(proc)                     # (not close(): the next look may try again)
            self.helper.proc = None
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
        return [_ocr_line(line, x, y) for line in _as_list(self._ask(x, y, w, h, passes).get("lines"))]

    def read_picture(self, path, passes=OCR_PASSES):
        """read() for a picture file: the boxes are in its pixels."""
        import base64
        said = self._tell(f"file {passes} {base64.b64encode(os.path.abspath(path).encode()).decode()}")
        return [_ocr_line(line, 0, 0) for line in _as_list(said.get("lines"))]

    def read_chat(self, x, y, w, h):
        """Trade chat by the shapes of the game's letters (RqRead): [(middle of the row, text, where it ends)], top to
        bottom. Nothing where chat has another size. In the text the character 1 is a picture, 2 the platinum one."""
        with self.helper.lock:
            font = getattr(self.learner, "font", None)
            if font and font != self.helper.font:       # (a helper that started for someone else has only the built-in letters)
                try:
                    self.use_font(font)
                except OcrError as e:                   # (it goes on with the built-in letters)
                    logger.warning("chat letters: the learned ones don't load: %s", e)
                    self.helper.font = font
            rows = self._ask(x, y, w, h, "l" if self.learner else "t").get("chat") or []
        if self.learner:
            try:
                # (seen just now: the last tab it saw counts a while longer when it can't tell)
                recruit = getattr(self, "tab", "") == "recruit" and time.monotonic() - self.tab_at < 1
                self.learner.saw(rows, recruit=recruit)
            except Exception:  # noqa: BLE001 - reading goes on without
                logger.exception("chat letters: couldn't look at the new rows")
        return [(y + r[0], r[1], x + r[2]) for r in rows]

    def read_names(self, x, y, w, h, known, parts=None, ranked=None):
        """The relics named ('Lith C15 Relic') in that rectangle by the shapes of the game's letters (RqName), at any size:
        found as trade_relics_on_screen gives it, in reading order. relic None where only the era was clear.
        parts (part_names): these prime parts too, with their "slug". ranked (ranked_names): mods and arcanes in the slots of a trade, with
        their "slug", "kind", "rank" (None: not clear) and "top" (their highest)."""
        known, names, self.asking = sorted(known) + sorted(parts or ()) + sorted(ranked or ()), None, False
        cards = {token.partition("*")[0]: its for token, its in (ranked or {}).items()}
        with self.helper.lock:                  # (nobody else's names in between)
            for _ in range(2):                  # (a new helper doesn't know the names yet)
                if self.known != known:
                    self._tell("names " + ";".join(known))
                    self.known = known
                said = self._ask(x, y, w, h, "r")
                names, self.asking = said.get("names"), bool(said.get("asks"))
                if names is not None:
                    break
                self.known = None
        found = []
        for name, left, top, wide, high, end, ref in names or []:
            box = (x + left, y + top, wide, high)
            if name in cards:
                its, slug, most, kind = cards[name]
                rank = int(ref) if ref and int(ref) >= 0 else None
                found.append({"relic": its, "slug": slug, "ref": None, "box": box, "name_box": box, "tier": its, "maybe": None,
                              "raw": f"{its} R{'?' if rank is None else rank}", "rank": rank, "top": most, "kind": kind})
                continue
            if " Prime " in name or name in (parts or {}):       # (or FORMA)
                if not any(overlap(box, f["box"]) for f in found if "slug" in f):        # (the surest come first)
                    slug = (parts or {}).get(name)
                    found.append({"relic": name if slug else None, "slug": slug, "ref": None, "box": box, "name_box": box,
                                  "tier": name[:name.index(" Prime ") + 6] if " Prime " in name else name, "maybe": None, "raw": name})
                continue
            tier, code = name.rsplit(" ", 1)
            found.append({"relic": None if code == "?" else name, "ref": ref or None, "box": box, "name_box": (*box[:2], end - left, high),
                          "tier": tier, "maybe": None, "raw": name})
        return _by_slots(found) if cards and any("rank" in f for f in found) else sorted(found, key=_reading_order)

    def use_font(self, packed):
        """Read chat with these letters from now on (packed like CHAT_FONT)."""
        self._tell(f"font {packed}")
        self.helper.font = packed

    def check(self, inks):
        """What RqRead makes of pieces of ink (base64 of its bytes): [(text, misfit)]."""
        return [tuple(x) for x in self._tell("check " + ";".join(inks))["said"]]

    def _say(self, proc, line):
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as e:
            self.helper.proc = None
            raise OcrError(f"Windows text recognition stopped: {e}") from None
        return self._reply(proc)

    def read_tab(self, x, y, w, h):
        """Which chat tab is open: "trade", "recruit" (Recruiting), "private" (a player's), "other", or "" when it can't tell (chat is closed or has another size). By the
        box you type in, or, with something typed there, by the Trade tab's icon. The area needn't have either in it:
        it looks a bit further up and down. Where the box is goes to the auto-post script (CHAT_BOX_FILE)."""
        said = self._ask(x, y - TAB_AROUND, w, h + 2 * TAB_AROUND, "b")
        if said.get("box"):
            bx, by, spots = said["box"].split(" ", 2)
            box = f"{int(x) + int(bx)} {int(y) - TAB_AROUND + int(by)} {spots}"
            if box != self.box:
                try:
                    save_chat_box(box)
                    self.box = box
                except OSError as e:            # (the next look tries again)
                    logger.warning("chat's text box not saved for the auto-poster: %s", e)
        if said.get("icon"):
            self.helper.icon_at = tuple(int(n) for n in said["icon"].split())
        return said.get("tab") or ""

    def find_tabs(self, x, y, w, h):
        """Chat was read there, but chat_there says it's closed: something is typed in the text box, and the tabs aren't in the area you picked. So look for the Trade tab's icon
        further up, where chat_there finds it from then on. True: there it is."""
        for up in range(TABS_UP):
            if (top := y - TAB_AROUND - 160 * (up + 1)) + 180 < 0:
                break
            said = self._ask(x - 40, max(0, top), w + 80, 180, "b")
            if said.get("tab") and said.get("icon"):
                self.helper.icon_at = tuple(int(n) for n in said["icon"].split())
                return True
        return False

    def chat_there(self):
        """Is chat on screen, by only the two spots where its text box and the Trade tab's icon were? None: it was never read by those, so it can't tell."""
        spots = [chat_box_at(), self.helper.icon_at]
        if not spots[0]:
            return None
        return any(self._ask(x - 2, y - 2, 240, 23, "b").get("tab") for x, y in filter(None, spots))

    def glance(self, x, y, w, h, what):
        """How much of what is there in that strip (RqGlance): "h" a menu's line (or the one under the rewards of a relic), "u" the reroll screen's button, "v" a riven's words."""
        return self._ask(x, y, w, h, what).get("there") or 0

    def _ask(self, x, y, w, h, passes):
        x, y, w, h = int(x), int(y), max(1, int(w)), max(1, int(h))
        skip = ";".join(f"{a - x},{b - y},{c},{d}" for a, b, c, d in self.skip + self.cover if overlap((a, b, c, d), (x, y, w, h)))
        return self._tell(f"{x} {y} {w} {h} {passes} {skip}".rstrip())

    def _tell(self, line):
        with self.helper.lock:
            if self.closed:
                raise OcrError("stopped")
            with self.helper.users_lock:
                self.helper.users.add(self)
            if self.proc is None or self.proc.poll() is not None:
                self._start()
            proc = self.proc                    # (None: it was closed just now)
            reply = self._say(proc, line) if proc else {}
        if self.closed:                         # Stop pressed while it was reading
            self.helper.drop(self)
            raise OcrError("stopped")
        if reply.get("error"):
            raise OcrError(reply["error"])
        return reply

    def close(self):
        self.closed = True
        self.helper.drop(self)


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


def _reading_order(f):
    return (round(f["box"][1] / max(f["box"][3], 1) / 1.5), f["box"][0]) if f["box"] else (0, 0)


def _by_slots(found):
    """What's in a trade, one side after the other. A mod's name stands higher in its slot than a part's."""
    far, rows = 4 * max(f["box"][3] for f in found if "rank" in f), []
    for f in sorted(found, key=lambda f: f["box"][1]):
        if not rows or f["box"][1] - rows[-1][0]["box"][1] > far:
            rows.append([])
        rows[-1].append(f)
    return [f for row in rows for f in sorted(row, key=lambda f: f["box"][0])]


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
        out.sort(key=_reading_order)
    return out[:limit] if limit else out


SLOT_PASSES = "6x4x,8x6x,4x3x"   # one name, bigger: reads codes the whole-area passes lose ('Meso 4' = B14)
NAMES_BLIND = 10                        # looks without a name after which Windows' reader gets one, where RqName can read names...
NAMES_REST = 60                         # ...and how many between its tries after the first three: each takes 2 seconds of CPU
NAMES_KEEP = 10                         # seconds the places of the names in the trade count, for look_at_chat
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


def _row_under(box):
    """Where the refinement stands when it's under the name."""
    return box[0], box[1] + box[3], box[2], box[3]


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
    names = {_close(re.sub(r"[^A-Z]", "", t.upper()), ["TRADING", "RECRUITING"], 0.7) for t in said}
    return _tab_is(reader, "trade" if "TRADING" in names else "recruit" if "RECRUITING" in names else "other" if said else "")


def _tab_is(reader, seen):
    if seen:
        reader.tab, reader.tab_at = seen, time.monotonic()
    elif getattr(reader, "tab", "") in ("private", "recruit", "other") and time.monotonic() - reader.tab_at > TAB_KEEP:
        reader.tab = ""
    return getattr(reader, "tab", "") in ("private", "recruit", "other")


def read_trade(reader, area, known, memory, limit=6, chat_at=None, parts=None, ranked=None):
    """
    One look at the trade: (lines read, [{"relic", "tier", "ref", "box", "name_box"}]).
    A slot whose code wasn't made out ('Neo … Relic') gets what was read there before (memory: a list this
    keeps between calls - so a card doesn't flicker when one read misses), or else a closer, stretched read of
    just that name. relic stays None if neither works.
    chat_at: where chat is on screen now (look_at_chat). It can lie over the area, and a relic someone names there isn't in the trade.
    The enlargement follows the size of the names (reader.text_h, measured each look).
    parts (part_names): prime parts too, with a "slug"; only by the game's letters. ranked (ranked_names): and mods and arcanes, with a "rank".
    """
    reader.cover = [chat_at] if chat_at else []
    try:
        return _read_trade(reader, area, known, memory, limit, parts, ranked)
    finally:
        reader.cover = []


def part_names(catalogue):
    """{name: slug} of every prime part, as read_trade wants them."""
    return {name_of(it): it["slug"] for it in catalogue if is_prime_part(it, False) and " Prime " in name_of(it)}


def ranked_names(catalogue):
    """{what RqName gets: (name, slug, highest rank, "Mod" or "Arcane")} of every mod and arcane, as read_trade wants them: 'Vitality*10/2' (it drains 2 at
    R0; left out when that's not known), 'Arcane Grace*5a'. The names as the game writes them. No rivens: what one is worth is up to its stats."""
    saved, out = _saved_effects(), {}
    for it in catalogue:
        tab, name, top = _tab_of(it), name_of(it), it.get("maxRank") or 0
        if tab not in ("Mods", "Arcanes") or name.endswith("Riven Mod"):
            continue
        path = _effect_path(it)
        card = saved["cards"].get(path) if path else None
        shown = (path and saved.get("called", {}).get(path) or name).split("\n")[0].strip()
        if not re.search(r"[*;/]", shown):
            out[f"{shown}*{top}" + ("a" if tab == "Arcanes" else f"/{card[2]}" if card else "")] = name, it["slug"], top, tab[:-1]
    return out


def effects_at():
    """Changes when the names and numbers of mods and arcanes were loaded again (ranked_names)."""
    return _saved_effects()["at"]


def full_sets(found, sets):
    """The prime sets whose parts are all on one side of the trade: {set slug: [the parts' slugs]}. sets: set_parts'. How many of
    a part there are isn't read, so a set that takes two of one counts with one."""
    out = {}
    for f in found:
        side = {o["slug"] for o in found if o.get("slug") and _same_row(o, f)} if f.get("slug") else set()
        for st, parts in sets.items() if side else ():
            its = {p["slug"] for p in parts}
            if len(its) > 1 and f["slug"] in its and its <= side:
                out[st] = sorted(its)
    return out


def _same_row(a, b):
    """Two names in one row of slots: they end at the same height, on one line or two."""
    if not a.get("name_box") or not b.get("name_box"):
        return False
    (_, ay, _, ah), (_, by, _, bh) = a["name_box"], b["name_box"]
    return abs(ay + ah - by - bh) < min(ah, bh)


def _same_side(a, b):
    """The same row of slots, also when one is a mod, whose name stands higher in its slot."""
    if "rank" not in a and "rank" not in b or not a.get("name_box") or not b.get("name_box"):
        return _same_row(a, b)
    far = 4 * max(f["name_box"][3] for f in (a, b) if "rank" in f)
    return abs(a["name_box"][1] - b["name_box"][1]) < far


def _names_in_trade(reader, area, known, parts=None, ranked=None):
    """The relics, prime parts, mods and arcanes in the trade by the shapes of the game's letters: a fraction of a second for a screen full of them. None: let
    Windows' reader try. It's slower and drops short codes, so where this has read names before (by_shape), or chat could be read by its letters (exact),
    it's only asked now and then. While it finds names this doesn't (slow_found) it goes on."""
    if not hasattr(reader, "read_names"):
        return None
    found = reader.read_names(*area, known, parts, ranked) if ranked else reader.read_names(*area, known, parts) if parts else reader.read_names(*area, known)
    reader.names_at, reader.names_when = [f["box"] for f in found], time.monotonic()
    if any(f["relic"] for f in found):
        reader.by_shape, reader.slow_found, reader.no_names = True, False, 0
        return found
    reader.no_names = n = getattr(reader, "no_names", 0) + 1
    if getattr(reader, "slow_found", False) or not (getattr(reader, "by_shape", False) or getattr(reader, "exact", False)):
        return None
    return [] if n % (NAMES_BLIND if n <= 3 * NAMES_BLIND else NAMES_REST) else None


def _in_a_text(found):
    """Names on lines right under each other: a text that lists them, not the trade or a grid."""
    mid = lambda f: f["name_box"][0] + f["name_box"][2] / 2
    boxed = [f for f in found if f["box"]]
    return any(0 < b["box"][1] - a["box"][1] < 3 * (high := min(a["box"][3], b["box"][3])) and abs(mid(a) - mid(b)) < 2 * high for a in boxed for b in boxed)


def _read_trade(reader, area, known, memory, limit, parts=None, ranked=None):
    found = _names_in_trade(reader, area, known, parts, ranked)
    exact = found is not None
    if exact:
        found = found[:limit] if limit else found
        lines = [f["raw"] if "slug" in f else f"{f['raw']} Relic" + (f" [{f['ref']}]" if f["ref"] else "") for f in found]
    else:
        h = getattr(reader, "text_h", None)
        lines = reader.read(*area, passes=_scaled(OCR_PASSES, TEXT_H / h) if h else OCR_PASSES)
        reader.text_h = _text_height(lines) or h
        found = trade_relics_on_screen(lines, known, limit)
        reader.slow_found = any(f["relic"] for f in found)
        if reader.slow_found:
            reader.by_shape = False
    if getattr(reader, "asking", False) and exact or _in_a_text(found):       # "Are you sure you want to accept this trade?": labels would
        was = getattr(reader, "last_trade", ((), ()))                         # pile up there. The trade is still what it was
        return was if was[1] else (lines, [{**f, "box": None, "name_box": None} for f in found])
    seen, close_left, known_set = set(), CLOSE_PER_LOOK, set(known)
    for f in found:
        if not f["box"]:
            continue
        m = next((m for m in memory if m["tier"] == f["tier"] and _same_slot(m["box"], f["box"])), None)
        if exact and m and f["relic"] and f["relic"] == m.get("relic") and any(overlap(_row_under(f["name_box"]), s) for s in getattr(reader, "skip", ())):
            f["ref"] = f["ref"] or m["ref"]          # our own label lies over it now
        if not exact and m and _extends(m.get("relic"), f["relic"]):
            f["relic"] = m["relic"]                  # read whole here before ('D11'): the short read lost a digit
        if not exact and f["relic"] and close_left and _longer(f["relic"], known_set) and (m or {}).get("checked") != f["relic"]:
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
        due = f["relic"] is None and "slug" not in f and (looks < SLOT_TRIES or looks % SLOT_EVERY == 0)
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
        if "slug" in f:                              # a prime part ('Rhino Prime ?' this time: what it was)
            f["slug"] = f["slug"] or (parts or {}).get(f["relic"])
        m.update(box=f["box"], miss=0, zeros=zeros, relic=f["relic"] or m.get("relic"), ref=f["ref"] or m.get("ref"),
                 unread=(looks if waiting else looks + 1) if f["relic"] is None and not m.get("relic") else 0)
        seen.add(id(m))
    for m in list(memory):
        if id(m) not in seen:
            m["miss"] = m.get("miss", 0) + 1
            if m["miss"] >= SLOT_FORGET:
                memory.remove(m)
    reader.last_trade = lines, [{**f, "box": None, "name_box": None} for f in found]
    return lines, found


def _relics_in_chat(reader, lines, known, memory):
    """The relics named in chat, as Windows' reader made it out. Clean reads only: a guess added to the list stays there (chat's
    font reads I as I). No cap, and nothing filled in from where it was before: chat scrolls, that spot is another message now.
    Names not made out get a close read; what that made of one is kept by its text and place, so a still chat isn't read again
    and again."""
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
          "nueros": "neuroptics", "neruo": "neuroptics", "neruos": "neuroptics", "recvr": "receiver", "recv": "receiver", "rec": "receiver", "rev": "revenant"}
# 'riven', 'rivs', 'AnyRivenOf' - and what's only said of rivens
_RIVEN_WORD = re.compile(r"(?<![a-z])(?:any)?r[il1(]v(?:e-?n)?s?(?:of\w?)?(?![a-z])|(?<![a-z])(?:unroll|g?roll|spliced)", re.I)
_NOT_VEILED = re.compile(r"(?<![a-z])(?:unveil|(?:un)?roll|spliced|trash|stats?|r1?[80])", re.I)
_VARIANTS = {"coda", "kuva", "tenet", "prisma", "mara", "rakta", "sancti", "secura", "synoid", "teios", "vaykor", "dex"}   # (folded)
_RELIC_NAME = re.compile(r"\[?\b(?:Lith|Meso|Neo|Axi|Requiem)\s+\w{1,4}\s+Relic\]?", re.I)
_RELIC_WORD = re.compile(r"(?<![a-z])relics?(?![a-z])|(?<![a-z])any\s+(?:lith|meso|neo|axi)(?![a-z])", re.I)
RIVEN_TYPES = ("rifle", "shotgun", "pistol", "melee", "kitgun", "zaw", "archgun")
# picked on 14 chat screenshots (374 messages, 2026-12-22): 99% of what people wanted and 93% of the names right
CHAT_PASSES = "4x3n,4x3p,5x4s"
NAME_WORDS = 8        # longest item name, in words
CHAT_BLIND = 60       # looks without any chat after which Windows' reader gets a try (the game's resolution changed?)


@lru_cache(maxsize=1 << 14)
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

    def names_in(self, text):
        """The things a message names, whoever wants or sells them, as in buyer_wants."""
        if ("named", text) not in self._read:
            clean = _SIDE_RE.sub(" ", _fix_parts(_fix_numbers(_fix_links(text, self.knows))))
            self._read["named", text] = _wants(clean, self, missing=True)
        return self._read["named", text]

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
        """How many you can sell at the rank asked for, and which rank they are: '1 R0', '1 max', '6 R0 / 1 max' (rank
        None), '302 R0-R3'. Just the number for something without ranks."""
        n, top = self.copies(slug, rank)[0], self.have[slug][1].get("max_rank")
        if not top:
            return n
        ranks = self.free_ranks(slug) if rank is None else {top if rank == "max" else min(rank, top): n}
        low, maxed = {k: q for k, q in ranks.items() if k < top}, sum(q for k, q in ranks.items() if k >= top)
        if sum(ranks.values()) != n:                        # (which ranks isn't known)
            return n
        span = "-".join(f"R{k}" for k in sorted({min(low), max(low)})) if low else ""
        return " / ".join([f"{sum(low.values())} {span}"] * bool(low) + [f"{maxed} max"] * bool(maxed))

    def unranked(self, slug):
        """How many you can sell at R0, which is what a buyer means who names no rank. None if it has no ranks, or it isn't
        known which ones yours are."""
        n, r = self.have.get(slug) or (0, {})
        ranks = free_copies(r) if r.get("max_rank") and n else {}
        return ranks.get(0, 0) if ranks else None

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
            f"{none}, and {rank_text(of, top)} isn't enough to make one"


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
_AND_BEFORE = re.compile(r"(?<![A-Za-z])(?:and|x?or|not?|nor|except|without|excluding)$", re.I)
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
            if any(t[1] < start or t[2] > end for t in inside) or re.search(r"[/+]", text[start:end]):
                continue                                  # would cut a link in two, or 'Sys/Bp', '[Volt Prime Systems] + BP': two parts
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
    more = f"\n+ {len(rivens) - most} more on the Rivens page" if len(rivens) > most else ""
    return "\n".join(riven_text(r) for r in rivens[:most]) + more


_NO = r"(?<![A-Za-z])(?:not?|nor|except(?:\s+for)?|without|excluding|other\s+than|do\s?n[o'’`]?t\s+(?:want|need))"
_NO_BEFORE = re.compile(rf"{_NO}[\s_:]+(?:\[[^\[\]]*\]\s*)*[\[(]?$", re.I)              # (links it can't make out in between too)
_NO_EARLIER = re.compile(rf"{_NO}[\s_:]+(?:\[[^\[\]]*\][\s,/&]*)+[\[(]?$", re.I)
_NO_RELICS = re.compile(rf"{_NO}[\s:]+(?:[\s,/&|]*(?:(?:and|or|nor)\s)?\s*\[?(?:Lith|Meso|Neo|Axi|Requiem)\s+\w{{1,4}}(?:\s+Relic)?\]?)+", re.I)
# ((?=(...))\1: each piece is taken one way only. With two ways to read '[]', a message with 30 of those would keep this busy for hours)
_NO_ON = re.compile(r"(?:(?=([\[(][^\[\]()]*[\])]|[\s\[\](),/|\\&_]|(?:and|x?or|nor|prime|sets?|relics?|r[i1l]v(?:en)?s?)(?![a-z])))\1)*", re.I)
_JUST_PARTS = re.compile(r"[\s\]:]*(?:(?:only|just|i|need|the|for|its)(?![a-z])[\s:]*)+$", re.I)
_SHORT_WEAPON = re.compile(r"(?<![A-Za-z\[])([A-Za-z]{4,})(?=\s+r[il1]v(?:en)?s?(?![a-z]))", re.I)


def _ruled_out(text, names, prices=True):
    """Which of _find_names (their numbers) the buyer says no to: 'no [Gauss][Xaku], Lavos' is all three. The list ends at
    another word ('no Gauss, also Xaku') or at a name with a price of its own ('no [Gauss], [Xaku] 60p'; not in a message
    about relics, whose price is for those: prices=False)."""
    out = set()
    for n, (start, end, _) in enumerate(names):
        gap = text[names[n - 1][1]:start] if n - 1 in out else None
        if _NO_BEFORE.search(text[:start]) or gap and re.fullmatch(r"\]\s*\[", gap) or \
                (gap is not None and _NO_ON.fullmatch(gap) or _NO_EARLIER.search(text[:start])) and \
                not (prices and (_price_after(text[end:]) is not None or _several(text[end:]))):
            out.add(n)
    return out


def _wants(text, book, missing=False):
    junk = re.search(r"(?<![a-z])prime\s+(?:(?P<frames>(?:war)?frames?)\s+|weapons?\s+)?(?:junk|trash|parts?)(?![a-z])|(?<![a-z])ducats?(?![a-z])", text, re.I)
    trash = re.search(r"(?<![a-z])trash(?![a-z])", text, re.I) and "[" in text      # 'WTB trash [Torid]': rivens
    riven_msg = bool(_RIVEN_WORD.search(text) or trash) and not junk
    if riven_msg:                                         # 'magi riven': the only weapon that starts like that
        text = _SHORT_WEAPON.sub(lambda m: book.weapon_like(m[1]) or m[0], text)
    relics = _wants_relics(text, book, missing)
    about_relics = _RELIC_WORD.search(_RELIC_NAME.sub(" ", text))
    out, text = ([], text) if riven_msg or relics else _wants_augments(text, book, missing)
    not_veiled = _NOT_VEILED.search(text)
    totals, veiled = _totals(text), False
    first = re.match(rf"\W*(?:{_RANK})", text, re.I)      # 'WTB R5 [Arcane Fury] 20p [Arcane Aegis] 50p': both R5
    names = _find_names(text, _name_finder(book, riven_msg, missing))
    unwanted = _ruled_out(text, names, prices=not about_relics)
    for n, (start, end, (kind, key)) in enumerate(names):
        if n in unwanted:                                 # 'GOD rivens! NO Sobeks_NO Ocucors'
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
            if about_relics and r.get("prime", "_prime_" in key) and not re.search(r"prime|(?<![a-z])set", text[start:end], re.I):
                continue                                  # (also when you have none of those relics)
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
    for relic, _ref in trade_relics_from_text([_NO_RELICS.sub(" , ", text)], book.known, None, strict=True):
        if book.relics.get(relic) or missing:
            era, code = relic.split()                    # (its whole name first: 'Lith B1 5p, Axi B1 20p'. 'Lith B1 B2' has the era only once)
            at = next(filter(None, (re.search(rf"(?<![A-Za-z0-9]){lead}{re.escape(code)}(?![A-Za-z0-9])(?:\s*relics?)?\]?", text, re.I)
                                    for lead in (rf"{era}[\s_-]*", ""))), None) or re.search(re.escape(code) + r"(?:\s*relics?)?\]?", text, re.I)
            if at:
                after = text[at.end():]
                offer, several = _price_after(after) or _price_each_later(after), _several(after)
            slug = relic.lower().replace(" ", "_") + "_relic"
            out.append({"kind": "relic", "key": relic, "name": f"{relic} Relic",
                        "slug": slug if slug in book.items else None, "have": book.relics.get(relic, 0),
                        **({"offer": offer, "unsure": not several and _amount_unsure(text, at.start(), at.end(), offer), **several}
                           if at else {})})
    prose = _RELIC_NAME.sub(" ", text)
    if not _RELIC_WORD.search(prose):
        return out
    without = re.search(rf"{_NO}[\s:](.*?)(?=(?<![a-z])(?:also|but\s(?!no))(?![a-z])|$)", prose, re.I)
    keep, drop = (f"{prose[:without.start()]} , {prose[without.end():]}", without[1]) if without else (prose, "")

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
    elif re.search(r"(?<![a-z])(?:any|all|random|vault(?:ed)?)(?![a-z])|(?<![a-z])(?:lith|meso|neo|axi)\s+relics(?![a-z])",
                   prose, re.I):                          # 'any relic', 'Neo relics 5p per stack'
        eras = [e for e in ("Lith", "Meso", "Neo", "Axi") if re.search(rf"(?<![a-z]){e}(?![a-z])", keep, re.I)]
        vaulted = re.search(r"(?<![a-z])vault(?:ed)?(?![a-z])", prose, re.I)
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


def _relics_in(messages, book):
    """Every relic named in messages_in_chat's messages, as look_at_chat gives them."""
    named = [x for _, _, text in messages for x in trade_relics_from_text([text], book.known, None, strict=True)]
    return [{"relic": relic, "ref": ref, "tier": relic.split()[0], "box": None} for relic, ref in dict.fromkeys(named)]


def _parts_in(messages, book):
    """Every prime part and prime set named in messages_in_chat's messages, bought or sold: like a relic in _relics_in, with the
    part's name as "relic" and its "slug"."""
    out = {}
    for _, _, text in messages:
        for w in book.names_in(text):
            if w["kind"] != "item" or not w["slug"] or want_group(w, book) not in ("parts", "sets") or not is_prime_part(book.items[w["slug"]], True):
                continue
            base = re.escape(name_of(book.items[w["slug"]]).removesuffix(" Prime Set"))
            if not w["slug"].endswith("_set") or re.search(rf"\[{base}\]|(?<![a-z]){base}\W{{1,3}}(?:prime|set)(?![a-z])", text, re.I):     # ('thanks ash': no)
                out[w["slug"]] = {"relic": name_of(book.items[w["slug"]]), "slug": w["slug"], "ref": None, "tier": "", "box": None}
    return list(out.values())


def rank_price(r, rank):
    """What a mod or arcane is worth at that rank, by its row of part_report: (price, is it from few sales). None for a rank in between, or when
    it isn't clear which one it has: warframe.market says nothing about those."""
    top = r.get("max_rank")
    if not top or rank == 0:
        return r["price"], r["thin"]
    return (r["max"], r["max_thin"]) if rank == top else (None, False)


def part_report(slugs, catalogue, relic_index, cache, by, have=None):
    """relic_report's rows for prime parts and sets: one is its own best part, and there's nothing in it to crack. have: {slug: copies}.
    Mods and arcanes too: "price" is what they sell for at R0, "max" maxed ("max_rank"; rank_price)."""
    items, rows = {it["slug"]: it for it in catalogue}, []
    for slug in slugs:
        it, e = items.get(slug), cache.get(slug)
        if not it:
            continue
        r = part_row(it, e, relic_index.get(norm(name_of(it)), []), by)
        if _tab_of(it) in ("Mods", "Arcanes"):
            top = (e or {}).get("max") or {}
            rows.append({"relic": r["name"], "slug": slug, "known": True, "qty": (have or {}).get(slug, 0), "best": r["name"],
                         "price": item_price(e), "thin": is_thin(e or {}, "steady"), "max_rank": it.get("maxRank") or 0, "max": top.get("steady"),
                         "max_thin": is_thin(top, "steady"), "age_min": r["age_min"], "outlook": None, "ducats": None, "set": False, "parts": [],
                         "ev_intact": None, "ev_radiant": None, "ev_by": {}, "ev_thin": False})
            continue
        rows.append({"relic": r["name"], "slug": slug, "known": True, "qty": (have or {}).get(slug, 0), "best": r["name"],
                     "price": (e or {}).get(by), "thin": is_thin(e or {}, by), "age_min": r["age_min"], "outlook": r["outlook"],
                     "ducats": r["ducats"], "set": _is_set(it, False), "parts": [],
                     "ev_intact": None, "ev_radiant": None, "ev_by": {}, "ev_thin": False})
    return rows


def _no_slow_try(reader):
    """One more look without chat, which could be read by the game's letters before (reader.exact). True: leave Windows' reader out of it, chat is
    most likely closed and that one takes seconds of CPU. It gets a try after CHAT_BLIND looks, a few more soon after, and then one now and then."""
    reader.blind = n = getattr(reader, "blind", 0) + 1
    return n < CHAT_BLIND or n % (10 if n < 2 * CHAT_BLIND else CHAT_BLIND) != 0


def look_at_chat(reader, area, book, memory=None):
    """
    One look at trade chat: (its lines, [] when no chat was seen; buyers_in_chat, things you don't have included; every relic named,
    as in read_trade). In a player's private messages only the relics and prime parts count: buyers is None then. By the shapes of the game's letters; Windows' reader is for chat of another size, which that can't read.
    memory: a list this keeps between calls. reader.chat_at says where chat was seen, None if it wasn't. reader.recruit: what's on the
    Recruiting tab, as look_at_recruiting gives it, for Relic Runs; None on another one.
    """
    began, reader.chat_at = time.monotonic(), None
    tab_seen = lambda: getattr(reader, "tab_at", -1) >= began
    reader.recruit = None
    if _other_tab(reader, area):
        reader.chat_at = tuple(area) if tab_seen() else None
        if reader.tab == "recruit" and hasattr(reader, "read_chat"):
            reader.recruit = messages_in_chat(reader.read_chat(*area))
        elif reader.tab == "private" and hasattr(reader, "read_chat"):
            messages = messages_in_chat(reader.read_chat(*area))
            return [f"[{when}] {who}: {text}" for when, who, text in messages], None, \
                _relics_in(messages, book) + _parts_in(messages, book)
        return [], [], []
    if hasattr(reader, "read_chat"):
        if not hasattr(reader, "best"):
            reader.best = {}
        rows = reader.read_chat(*area)
        messages = messages_in_chat(rows, reader.best)
        if messages:
            reader.exact, reader.blind = True, 0
            top, right = min(r[0] for r in rows), max(r[2] for r in rows)
            reader.chat_at = (area[0], int(top) - 14, int(right) - area[0] + 14, int(max(r[0] for r in rows) - top) + 28)
            return ([f"[{when}] {who}: {text}" for when, who, text in messages],
                    _buyers([(when, who, [text]) for when, who, text in messages], book, str.__eq__),
                    _relics_in(messages, book))
        if getattr(reader, "exact", False):               # another chat tab, or something in front of it
            if _no_slow_try(reader):
                return [], [], []
    names = [b for b in getattr(reader, "names_at", ()) if began - reader.names_when < NAMES_KEEP and overlap(b, area)]
    if names:                                             # relics of the trade window or a relic screen: no chat there...
        reader.no_chat = getattr(reader, "no_chat", 0) + 1
        if reader.no_chat % 10:
            return [], [], []                             # ...most likely: looking is slow
    h = getattr(reader, "chat_h", None)                   # enlarged for the size of the chat's text
    lines = reader.read(*area, passes=_scaled(CHAT_PASSES, TEXT_H / h) if h else CHAT_PASSES)
    hs = sorted(w[4] for x in lines if not isinstance(x, str) and not x.get("pass")
                for w in x.get("words") or [] if len(w) == 5 and w[4] and len(str(w[0])) >= 4)
    reader.chat_h = hs[len(hs) // 2] if hs else h
    other = _other_tab_in(reader, lines)
    if tab_seen() or any(_TIME_RE.search((x if isinstance(x, str) else x.get("text", ""))[:12]) for x in lines):
        reader.chat_at = tuple(area)
    if other or names and not reader.chat_at:
        return [], [], []
    found = buyers_in_chat(lines, book)
    if found:
        reader.exact = False                              # names can be a letter off from here on
    return lines, found, _relics_in_chat(reader, lines, book.known, [] if memory is None else memory)


# ---------- Trade Watch and Relic Runs: learning the letters of chat (off unless chat_learn is ticked in Settings) ----------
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


def _load_chat_lines(sure=False):
    lines = _read_json(CHAT_LINES_FILE, {}, sure)
    lines = lines.get("lines") if isinstance(lines, dict) else None
    # (the first versions kept a lot that nobody needs to look at)
    return [x for x in lines if isinstance(x, dict) and x.get("id") and x.get("ink") and x.get("read")
            and (x.get("right") or _worth_asking(x["read"], x.get("odd")))] if isinstance(lines, list) else []


def chat_lines_to_check():
    """The rows it wasn't sure about, oldest first: [{"id", "read", "pens", "ink", "odd": which letters}]."""
    return [x for x in _load_chat_lines() if not x.get("right")]


def _change_chat_lines(fn):
    with _file_lock:
        lines = fn(_load_chat_lines(sure=True))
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
    ScreenReader.read_chat (saw) and by the reading threads of Trade Watch and Relic Runs (work, through learn_chat)."""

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

    def saw(self, rows, now=None, recruit=False):
        """RqRead's rows with `more`: [y, text, end] and, for a new one, [..., letters, pens, misfits, ink]. recruit: the Recruiting tab is open."""
        import base64

        def group(row):                                   # is it about a squad?
            m = _ROW_RE.match(row.lstrip())
            return bool(m and m[4] and any(x.search(m[4]) for x in (_RUN_HOSTS, _RUN_LOOKS, _GROUP_SPOTS)))
        if sum(bool(re.search(r"\bWT[BS]\b", r[1], re.I)) for r in rows) < 2 and not (recruit and sum(group(r[1]) for r in rows) >= 2):
            return                                        # not trade chat or Recruiting: that's nobody's business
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
        """Who says what, without the time and how full their squad is: the same message posted again needs no second look."""
        return re.sub(r"(?<![\d/])\d\s?/\s?\d(?![\d/])", "/", read[read.find("]") + 1:].strip())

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
    """'[Primed Flow] r10 60p' (lowercase but the [links]): what you're selling, at the buyer's price or yours. want["maxed"]: they
    named no rank, but offer what a maxed one costs, '[Primed Flow] maxed 60p'."""
    name = want["name"]
    if want["kind"] == "item":
        name, _, rank = name.partition(" R") if want.get("rank") is not None else (name, "", "")
        name = game_link(name[:-len(" Set")] if name.endswith(" Set") else name) + (f" r{rank}" if rank else "")
        name += " maxed" if want.get("maxed") else ""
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
    name = next(l.strip() for l in index.splitlines() if l.startswith((kind + "_en.json", kind + ".json")))      # (ExportManifest has no language)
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


FORMA = "Forma Blueprint"
FORMA_PATHS = {"built": ("MiscItems", "/Lotus/Types/Items/MiscItems/Forma"), "blueprints": ("Recipes", "/Lotus/Types/Recipes/Components/FormaBlueprint")}


def aleca_dat_forma(inv):
    """How much Forma is in a lastData.dat inventory: {"built", "blueprints"}."""
    return {k: sum(int(m.get("ItemCount") or 0) for m in inv.get(where) or [] if m.get("ItemType") == path) for k, (where, path) in FORMA_PATHS.items()}


def load_forma():
    """How much Forma you have, as aleca_dat_forma gives it. None when that isn't saved yet."""
    return _read_json(MY_ITEMS_FILE, {}).get("forma")


KUVA_PATH = "/Lotus/Types/Items/MiscItems/Kuva"
KUVA_POINTS_MAX = 10000


RIVEN_SLOTS_FIRST, RIVEN_SLOTS_MR = 15, (30, 30)        # everybody starts with 15; 30 more from mastery rank 30 on


def aleca_dat_riven_slots(inv):
    """How many unveiled rivens a lastData.dat inventory has room for, None if that can't be told. Veiled ones don't take a slot."""
    try:
        room = inv.get("RandomModBin") or {}
        slots, extra, mr = int(room["Slots"]), int(room.get("Extra") or 0), int(inv.get("PlayerLevel") or 0)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if slots < RIVEN_SLOTS_FIRST + extra:                # (not how many there are in all)
        return None
    return slots + (RIVEN_SLOTS_MR[1] if mr >= RIVEN_SLOTS_MR[0] else 0)


def riven_slots():
    """How many unveiled rivens you have room for, as of the last lastData.dat read, None when that isn't known."""
    return _read_json(MY_ITEMS_FILE, {}).get("riven_slots")


def aleca_dat_kuva(inv):
    """How much Kuva is in a lastData.dat inventory, None if it isn't in there."""
    return next((int(m.get("ItemCount") or 0) for m in inv.get("MiscItems") or [] if m.get("ItemType") == KUVA_PATH), None)


def load_kuva(sure=False):
    """[{"ts", "kuva"}], oldest first: what you had at each sync that note_kuva kept."""
    return _read_json(KUVA_FILE, {}, sure).get("points") or []


def note_kuva(amount, ts):
    """
    Remember how much Kuva you had at ts, for Stats: when it changed, and once a day when it didn't. amount None (not in the
    inventory): you have none left, unless there never was any. Of old days only the last amount is kept, once there are too many.
    """
    with _file_lock:
        points = load_kuva(sure=True)
        last = points[-1] if points else None
        if amount is None:
            if last is None:
                return
            amount = 0
        if last and (ts <= last["ts"] or amount == last["kuva"] and ts // STAT_DAY == last["ts"] // STAT_DAY):
            return
        points.append({"ts": ts, "kuva": amount})
        if len(points) > KUVA_POINTS_MAX:
            old, new = points[:-KUVA_POINTS_MAX // 2], points[-KUVA_POINTS_MAX // 2:]
            points = list({p["ts"] // STAT_DAY: p for p in old}.values()) + new
        _write_json(KUVA_FILE, {"points": points})


def import_aleca_dat(catalogue, path=None, last_mtime=None):
    """
    Read lastData.dat if it changed since last_mtime: saves the prime parts you have (MY_PARTS_FILE) and your Kuva, and returns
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
    try:
        note_kuva(aleca_dat_kuva(inv), synced)
    except Exception:  # noqa: BLE001 - only for Stats
        logger.exception("Kuva not saved")
    try:                                          # Sets, Mods, Arcanes, Rivens, Misc
        info = de_item_info()
        save_my_items(inventory_items(inv, catalogue, info), synced, inventory_rivens(inv, info), aleca_dat_forma(inv), aleca_dat_riven_slots(inv))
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
        qty, by_slug = saved_part_counts(), {i["slug"]: i for i in catalogue}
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


# What a mod or arcane does, at every rank (d, Dec 23: "I should be able to click on the picture of a mod/arcane to see what it
# does"). From the same export files as above; a picture of the card can't be counted on, some show no text.
EFFECTS_FILE = os.path.join(HERE, "reliquary_item_effects.json")
_effects = {"at": None, "paths": {}, "names": {}, "cards": {}}       # what was in it at that (file, modified time)


def effect_text(stats):
    """DE's lines for one rank as plain text: '<DT_FIRE_COLOR>Heat' -> 'Heat', '<ACTIVATE_ABILITY_1>' -> '[Ability 2]'."""
    def tag(m):
        name, after = m.group(1), m.group(2)
        if name.startswith("DT_") or name.endswith(("_COLOR", "_CLEAN")) or name in ("LOWER_IS_BETTER", "LINE_SEPARATOR"):
            return after
        if after.strip().lower().startswith(name.split("_")[0].lower()):         # '<ENERGY> Energy/s', '<SHIELD>Shields': says it itself
            return after
        if name == "ENERGY":                                             # 'costs 50<ENERGY>.'
            return " Energy" + after
        n = re.fullmatch(r"ACTIVATE_ABILITY_(\d)", name)
        return "[" + (f"Ability {int(n.group(1)) + 1}" if n else name.replace("_", " ").title()) + "]" + after
    lines = []
    for text in stats:
        text = str(text).replace("\\n", "\n").replace("<LINE_SEPARATOR>", "\n")
        text = re.sub(r"\|[A-Z_]+\|", "?", re.sub(r"<([A-Z0-9_]+)>((?:\s*\w+)?)", tag, text))
        for line in re.sub(r"<[^>]*>", "", text).split("\n"):
            line = re.sub(r"[ \t]+", " ", line).strip()
            if line and line not in lines:                              # (an arcane's '+1 Arcane Revive' comes twice)
                lines.append(line)
    return "\n".join(lines)


def load_item_effects(max_age=7 * DAY):
    """Get EFFECTS_FILE again if it's older than max_age: {"items": {game path: [name, [what it does at R0, R1, ...]]}, "cards": what
    _card_facts gives, "looks": what _mod_looks gives}. One text when DE has none per rank. True if it's new. Never raises."""
    saved = _read_json(EFFECTS_FILE, {})
    if saved.get("items") and "looks" in saved and time.time() - saved.get("ts", 0) < max_age:
        return False
    try:
        items, cards, index, upgrades, manifest, looks = {}, {}, _de_index(), {}, {}, {}
        for kind in ("ExportUpgrades", "ExportRelicArcane"):
            data = _de_export(kind, index)
            if kind == "ExportUpgrades":
                upgrades, manifest = data, _de_export("ExportManifest", index)
                cards = _card_facts(upgrades, manifest)
            else:
                looks = _mod_looks(upgrades, data, manifest)
            for u in (data.get(kind) or []) + (data.get("ExportAvionics") or []):       # (Railjack's mods have their own list in there)
                info = u.get("description") or ""
                texts = [effect_text(level.get("stats") or ()) for level in u.get("levelStats") or ()]
                if not any(texts):
                    texts = [effect_text([info] if isinstance(info, str) else info)]
                if any(texts) and u.get("uniqueName") and "/Projections/" not in u["uniqueName"]:        # (not the relics)
                    items[u["uniqueName"]] = [u.get("name") or "", texts]
        if items:
            _write_json(EFFECTS_FILE, {"ts": time.time(), "items": items, "cards": cards, "looks": looks})
            _effects["at"] = None                    # (two saves within a tick of Windows' clock have the same time)
            return True
    except Exception as e:  # noqa: BLE001 - the ones on this PC still show, or none
        logger.info("item effects unavailable: %s", e)
    return False


def _saved_effects():
    """EFFECTS_FILE as item_effect and mod_card look things up in it."""
    try:
        at = EFFECTS_FILE, os.stat(EFFECTS_FILE).st_mtime_ns
    except OSError:
        return {"at": None, "paths": {}, "names": {}, "cards": {}}
    if _effects["at"] != at:
        saved = _read_json(EFFECTS_FILE, {})
        items = saved.get("items") or {}
        # a few have another path there. The beginner's copy of a mod shares its name, not its numbers
        _effects.update(at=at, paths={k: k for k in items}, names={name.lower(): k for k, (name, _texts) in items.items() if "/Beginner/" not in k},
                        called={k: name for k, (name, _texts) in items.items()},
                        texts={k: texts for k, (_name, texts) in items.items()}, cards=saved.get("cards") or {}, looks=saved.get("looks") or {})
    return _effects


def _effect_path(item):
    """Where a mod or arcane of warframe.market's list is in EFFECTS_FILE, or None."""
    saved = _saved_effects()
    return saved["paths"].get(item.get("gameRef")) or saved["names"].get(name_of(item).lower())


def item_effect(item):
    """What a mod or arcane of warframe.market's list does: [text at R0, R1, ... max rank], one text if it's the same at every
    rank, [] if it isn't known."""
    path = _effect_path(item)
    texts = _effects["texts"][path] if path else []
    texts = texts[:(item.get("maxRank") or 0) + 1]                      # (some list more ranks than there are)
    return texts[:1] if len(set(texts)) == 1 else list(texts)


# Mods and rivens as cards that look like the game's: what's on one (reliquary_cards draws it). d, Dec 23: "yes do mods and rivens".
# The facts come from the same export files as the effects, the artwork from Warframe's own site (DE_ART_URL).
DE_ART_URL = "https://content.warframe.com/PublicExport"
_CARD_POLARITY = {"AP_ATTACK": "Madurai", "AP_DEFENSE": "Vazarin", "AP_TACTIC": "Naramon", "AP_POWER": "Zenurik", "AP_WARD": "Unairu",
                  "AP_PRECEPT": "Penjaga", "AP_UNIVERSAL": "Universal"}
# these have frames of their own, which aren't drawn (yet): they keep warframe.market's picture
_OTHER_FRAMES = re.compile(r"/(Randomized|Immortal|Antiques|TransmuteCores|Kahl|Umbra|DataSpike/Cipher)/")
_OTHER_FRAME_NAMES = ("Galvanized ", "Amalgam ", "Archon ", "Umbral ", "Sacrificial ", "Peculiar ")
RIVEN_ART = "riven"                                      # the rivens' artwork in there
# the rivens' stats, where the game's words are longer than the lists'
_RIVEN_WORDS = {"Crit Chance": "Critical Chance", "Crit Damage": "Critical Damage", "Magazine": "Magazine Capacity", "Ammo Max": "Ammo Maximum",
                "Recoil": "Weapon Recoil", "Weak Point Crit Chance": "Weak Point Critical Chance",
                "Holstered Reload/s": "Magazine Reloaded/s when Holstered", "Slide Crit Chance": "Critical Chance for Slide Attack",
                "Chance to Gain Combo": "Chance to Gain Combo Count", "Extra Combo Chance": "Additional Combo Count Chance",
                "Heavy Attack Damage": "Melee Damage on Heavy Attack", "Heavy Wind Up Speed": "Heavy Attack Wind Up Speed",
                "Slam Damage": "Slam Attack Damage",
                **{who: f"Damage to {who}" for who in ("Corpus", "Grineer", "Infested", "Orokin", "Techrot", "Scaldra")}}


def _card_facts(upgrades, manifest):
    """{game path of a mod: [rarity, polarity, drain at R0, max rank, what it's for, artwork, its set's [mods, first bonus] or None]}, and
    the rivens' artwork under RIVEN_ART."""
    art = {m.get("uniqueName"): (m.get("textureLocation") or "").replace("\\", "/") for m in manifest.get("Manifest") or []}
    sets = {x.get("uniqueName"): x for x in upgrades.get("ExportModSet") or []}
    cards = {}
    for u in upgrades.get("ExportUpgrades") or []:
        path, name = u.get("uniqueName") or "", u.get("name") or ""
        if not u.get("rarity") or _OTHER_FRAMES.search(path) or name.startswith(_OTHER_FRAME_NAMES):
            continue
        group = sets.get(u.get("modSet")) or {}
        cards[path] = [u["rarity"].capitalize(), _CARD_POLARITY.get(u.get("polarity"), ""), u.get("baseDrain") or 0, u.get("fusionLimit") or 0,
                       (u.get("compatName") or "").upper(), art.get(path) or "",
                       [group.get("numUpgradesInSet") or len(group["stats"]), effect_text(group["stats"][:1])] if group.get("stats") else None]
    mark = next((art[path] for path in _UNVEILED_TYPES if art.get(path)), "")
    return {**cards, RIVEN_ART: mark}


def _mod_looks(upgrades, arcanes, manifest):
    """{name in small letters: [name, rarity, max rank, artwork]} of every mod and arcane, also the ones whose card isn't drawn: a build shows them small (mod_look)."""
    art = {m.get("uniqueName"): (m.get("textureLocation") or "").replace("\\", "/") for m in manifest.get("Manifest") or []}
    looks = {}
    for u in (upgrades.get("ExportUpgrades") or []) + (arcanes.get("ExportRelicArcane") or []):
        path, name = u.get("uniqueName") or "", u.get("name") or ""
        if name and u.get("rarity") and "/Beginner/" not in path and "/Projections/" not in path:
            top = u.get("fusionLimit")
            looks[name.lower()] = [name, u["rarity"].capitalize(), max(0, len(u.get("levelStats") or ()) - 1) if top is None else top, art.get(path) or ""]
    return looks


def mod_look(name):
    """{"name", "tier", "top": its max rank, "art": for card_art, "does": what it does at its max rank} of a mod or arcane by its name, None if there's none like that."""
    saved = _saved_effects()
    got = saved.get("looks", {}).get(str(name).lower())
    if not got:
        return None
    texts = saved["texts"].get(saved["names"].get(got[0].lower())) or [""]
    return {"name": got[0], "tier": got[1], "top": got[2], "art": got[3], "does": texts[min(got[2], len(texts) - 1)]}


def mod_card(item):
    """What's on the card of a mod of warframe.market's list, at its max rank, for reliquary_cards.layout, with "art" for card_art. None for
    arcanes, for mods with a frame that isn't drawn, and before the effects are here."""
    path = _effect_path(item)
    facts = _effects["cards"].get(path) if path else None
    texts = item_effect(item) if facts else None
    if not texts or facts[0] not in ("Common", "Uncommon", "Rare", "Legendary"):
        return None
    tier, polarity, drain, top, what, art, group = facts
    return {"tier": tier, "name": name_of(item), "body": texts[-1].split("\n"), "for": what, "polarity": polarity, "rank": top, "top": top,
            "drain": f"+{top - drain}" if drain < 0 else str(drain + top) if drain + top else "", "art": art, "set": group}


# A riven shows the artwork of the mod for the first stat in its name. Rifle, Shotgun, Pistol, Melee, Archgun; the first line for the rest
_RIVEN_ART = {stat: tuple(n.strip() for n in names.split(",")) for stat, names in {
    "Damage": "Serration, Point Blank, Hornet Strike, Pressure Point, Rubedo-Lined Barrel",
    "Multishot": "Split Chamber, Hell's Chamber, Barrel Diffusion,, Dual Rounds",
    "Crit Chance": "Point Strike, Blunderbuss, Pistol Gambit, True Steel, Parallax Scope",
    "Crit Damage": "Vital Sense, Ravage, Target Cracker, Organ Shatter, Hollowed Bullets",
    "Status Chance": "Rifle Aptitude, Shotgun Savvy, Sure Shot, Melee Prowess, Modified Munitions",
    "Status Duration": "Continuous Misery, Lingering Torment, Perpetual Agony, Lasting Sting,",
    "Status Damage": "Rifle Elementalist, Shotgun Elementalist, Pistol Elementalist, Melee Elementalist,",
    "Fire Rate": "Speed Trigger, Shotgun Barrage, Gunslinger, Fury, Automatic Trigger",
    "Attack Speed": ",,, Fury,",
    "Reload Speed": "Fast Hands, Tactical Pump, Quickdraw,,",
    "Magazine": "Magazine Warp, Ammo Stock, Slip Magazine,, Magazine Extension",
    "Ammo Max": "Ammo Drum, Shell Compression, Trick Mag,, Ammo Chain",
    "Projectile Speed": "Terminal Velocity, Fatal Acceleration, Lethal Momentum,,",
    "Punch Through": "Metal Auger, Seeking Force, Seeker,,",
    "Recoil": "Stabilizer,, Steady Hands,,",
    "Zoom": "Eagle Eye,, Hawk Eye,,",
    "Impact": "Rupture, Disruptor, Concussion Rounds, Heavy Trauma,",
    "Puncture": "Piercing Hit, Flechette, No Return, Sundering Strike, Quasar Drill",
    "Slash": "Sawtooth Clip, Shredder, Razor Shot, Jagged Edge, Zodiac Shred",
    "Heat": "Hellfire, Incendiary Coat, Heated Charge, Molten Impact, Combustion Rounds",
    "Cold": "Cryo Rounds, Chilling Grasp, Deep Freeze, North Wind, Polar Magazine",
    "Electricity": "Stormbringer, Charged Shell, Convulsion, Shocking Touch, Electrified Barrel",
    "Toxin": "Infected Clip, Contagious Spread, Pathogen Rounds, Fever Strike, Venomous Clip",
    "Grineer": "Bane of Grineer, Cleanse Grineer, Expel Grineer, Smite Grineer,",
    "Corpus": "Bane of Corpus, Cleanse Corpus, Expel Corpus, Smite Corpus,",
    "Infested": "Bane of Infested, Cleanse Infested, Expel Infested, Smite Infested,",
    "Range": ",,, Reach,", "Combo Duration": ",,, Body Count,", "Slide Crit Chance": ",,, Maiming Strike,",
    "Finisher Damage": ",,, Finishing Touch,", "Heavy Attack Efficiency": ",,, Focus Energy,", "Initial Combo": ",,, Corrupt Charge,",
}.items()}


def _riven_scene(r):
    """The artwork on that riven's card in the game: that of the mod for the first stat in its name. '' if it isn't known."""
    saved = _saved_effects()
    kind = {"Shotgun": 1, "Pistol": 2, "Kitgun": 2, "Melee": 3, "Zaw": 3, "Archgun": 4}.get(r.get("type"), 0)
    said = r["name"][len(r.get("weapon") or ""):].strip().lower()
    fronts = {"Attack Speed": "croni", **{label.partition(" ")[2]: front for front, _end, label, _base in _RIVEN_STATS.values()}}
    stats = sorted((x["stat"] for x in r["pos"]), key=lambda x: not (fronts.get(x) and said.startswith(fronts[x])))       # the one the name begins with
    names = [_RIVEN_ART[x][kind] for x in stats[:1] if x in _RIVEN_ART] + [_RIVEN_ART["Damage"][kind]]
    art = (saved["cards"].get(saved["names"].get(name.lower())) for name in names if name)
    return next((facts[5] for facts in art if facts and facts[5]), "")


def riven_card(r, scene=True):
    """The same for one of your rivens (a row of rivens_you_have), at R8 like its stats. scene: with the game's artwork, else the riven mark."""
    def words(stat):
        return stat["text"].removesuffix(stat["stat"]) + _RIVEN_WORDS.get(stat["stat"], stat["stat"])
    scene = scene and _riven_scene(r)
    return {"tier": "Riven", "name": r["name"], "body": [words(x) for x in r["pos"] + r["neg"]], "left": f"MR {r['mr']}" if r.get("mr") else "",
            "rolls": r.get("rolls") or 0, "polarity": r.get("polarity") or "", "drain": str(10 + RIVEN_MAX_RANK), "rank": RIVEN_MAX_RANK,
            "top": RIVEN_MAX_RANK, "art": scene or _saved_effects()["cards"].get(RIVEN_ART) or "", "scene": bool(scene)}


def card_art(rel, size):
    """The artwork of a card, size x size pixels of 4 bytes each, from this PC or Warframe's site. None if it can't be had."""
    if not rel:
        return None
    path = image_file("card_" + rel.rsplit("/", 1)[-1].replace("!", "_"))       # (the end changes when the picture does)
    try:
        if not os.path.exists(path):
            data = http_bytes(DE_ART_URL + urllib.parse.quote(rel, safe="/!"), timeout=20)
            if not data.startswith((b"\xff\xd8\xff", b"\x89PNG")):
                raise OSError("not a picture")
            os.makedirs(IMAGE_DIR, exist_ok=True)
            tmp = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        return picture_pixels(path, size)[2]
    except Exception as e:  # noqa: BLE001 - offline, not on Windows: the card shows without it, or warframe.market's picture does
        logger.info("no artwork %s: %s", rel, e)
        return None


_NUMBER = re.compile(r"[+\-−]?\d[\d,]*(?:\.\d+)?(?:%|[xsm]\b)?")


def effect_table(texts):
    """What changes from rank to rank, for item_effect's texts: {"moving": which numbers of the text do (0 = its first one), "rows": [what
    is at R0: ['+4 Health', '+110 Armor'], ...]}, whole lines that a rank adds at the end of its row. None if the words change too."""
    lines = [t.split("\n") for t in texts]
    same = [_NUMBER.sub("#", line) for line in lines[0]] if lines else []
    if len(texts) < 2 or any([_NUMBER.sub("#", line) for line in more[:len(same)]] != same for more in lines):
        return None
    found = [list(_NUMBER.finditer("\n".join(more[:len(same)]))) for more in lines]
    moving = [k for k, column in enumerate(zip(*found)) if len({m.group() for m in column}) > 1]

    def say(m):                                          # a bare number says what it counts: '25 Energy', '1/s'
        unit = re.match(r" [A-Za-z]+|/s", m.string[m.end():]) if m.group()[-1].isdigit() else None
        return m.group() + (unit.group() if unit else "")
    return {"moving": moving, "rows": [[say(row[k]) for k in moving] + more[len(same):] for row, more in zip(found, lines)]}


def number_spans(text):
    """Where the numbers of an effect's text are: [(start, end)]."""
    return [m.span() for m in _NUMBER.finditer(text)]


def big_picture(item):
    """The full-size picture of an item of warframe.market's list ('' if it has none)."""
    return ((item.get("i18n") or {}).get("en") or {}).get("icon") or ""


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


def saved_part_counts():
    """{built path: {part path: how many it takes}}, where it isn't 1, from the copy of DE's data on this PC."""
    return _read_json(DE_ITEMS_FILE, {}).get("qty") or {}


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


def _with_fish_sizes(by_ref):
    """The game has every size of a fish under its own path ('...FishItemLarge', '...FishALargeItem'), warframe.market only has the smallest one's."""
    for ref, it in list(by_ref.items()):
        if len(it.get("subtypes") or []) == 3 and ref.endswith("Item"):
            for size in ("Medium", "Large"):
                by_ref[ref + size] = by_ref[ref[:-len("Item")] + size + "Item"] = it
    return by_ref


def _inventory_kind(item, entry, unseen, sockets):
    """Which one of listing_kinds an inventory entry is, or None when it doesn't say. unseen: is it a veiled riven you haven't looked at yet? sockets: does this
    inventory say which stars are in your Ayatans? It has a bit for each filled one but not its color, so a half full one is None."""
    kinds, path = listing_kinds(item), entry["ItemType"]
    subs = [of["subtype"] for of in kinds if "subtype" in of]
    if not kinds:
        return None
    if not subs:
        fits = [of for of in kinds if sum(of.values()) == bin(int(entry.get("Sockets") or 0)).count("1")]
        return fits[0] if sockets and len(fits) == 1 else None
    if "unrevealed" in subs:
        return {"subtype": "unrevealed" if unseen else "revealed"}
    if "crafted" in subs:
        return {"subtype": "blueprint" if path.endswith("Blueprint") else "crafted"}
    size = re.search(r"(Medium|Large)(?:Item)?$", path)
    return {"subtype": subs[0 if not size else 1 if size[1] == "Medium" else 2]} if len(subs) == 3 else None


def inventory_items(inv, catalogue, info=None):
    """
    What you have that warframe.market trades, from a lastData.dat inventory:
    {slug: {"slug", "name", "tab" (ITEM_TABS), "have", "ranks" {rank: copies}, "equipped" (mod copies in a
    build), "in_use" ({rank: those copies}), "built", "mastered" (True / False / None), "prime", "vaulted", "ducats", "max_rank", "item"}}.
    "kinds": [[which one, copies]] where warframe.market sells it by size, stars or the like (listing_kinds) and the inventory says which you have.
    Sets are added for every set you have a part of or have built, with "parts": [{"slug", "name", "need",
    "have"}] and "complete" (full sets your parts make). Relics are left out (they have their own list).
    """
    info = info or {"caps": {}, "qty": {}}
    by_ref = _with_fish_sizes(_with_sub_mods({i.get("gameRef"): i for i in catalogue if i.get("gameRef")}))
    by_slug = {i["slug"]: i for i in catalogue}
    out, sockets = {}, any("Sockets" in m for m in inv.get("FusionTreasures") or [])

    def row(it):
        if it["slug"] not in out:
            out[it["slug"]] = _item_row(it)
        return out[it["slug"]]

    def which(r, entry, n, unseen=False):
        of = _inventory_kind(r["item"], entry, unseen, sockets)
        if of is not None:
            same = next((k for k in r.setdefault("kinds", []) if k[0] == of), None)
            if same is None:
                r["kinds"].append([of, n])
            else:
                same[1] += n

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
        which(r, u, 1)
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
            which(r, m, n, coll == "RawUpgrades")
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
        found = all_vaulted(out.get(p["slug"]) for p in parts)
        if found is not None:
            out[slug] = found
    return out


def save_my_items(items, ts, rivens=(), forma=None, slots=None):
    """slots: how many rivens you have room for (aleca_dat_riven_slots)."""
    keep = ("have", "ranks", "equipped", "in_use", "built", "mastered", "complete", "parts", "owned", "kinds")
    note_gone_rivens(rivens, ts)
    _write_json(MY_ITEMS_FILE, {"ts": ts, "rivens": list(rivens), "forma": forma, "riven_slots": slots,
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


def price_trend(entry):
    """How much a saved price changed in two weeks, in %, or None when a sale or two decide it: under TREND_SALES in the last week,
    or a fall of 90% or more, which is the end of a joke price (Ammo Drum R5 'fell' 99% after one sale at 99,999p)."""
    e = entry or {}
    return e.get("trend") if (e.get("n_steady") or 0) >= TREND_SALES and (e.get("trend") or 0) > -90 else None


def _times(copies, price):
    """What `copies` go for at `price` each, or None."""
    return None if price is None else round(copies * price, 1)


def item_values(r, cache, listed=()):
    """
    The numbers a row shows, from saved prices: R0 / max price, set vs parts, plat per ducat, listed.
    one: a single copy, the best you have (none: the best there is); one_rank: its rank. total, spare_worth: every copy, or every
    spare one, times the price at its rank, however slowly they'd sell (d, Dec 23: "the time frame isn't needed").
    An arcane has no spares until you own a maxed one: d, Dec 23, "they should only count as spare after I own a max rank". to_max:
    how many more at R0 it takes to make that one (0: you have enough), None for anything else.
    """
    e = cache.get(r["slug"]) or {}
    price, top = item_price(e), item_price(e, "max")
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
        v = {"price": price, "max": None, "one": price, "total": _times(r["complete"], price) if r.get("complete") else None,
             "spare": spare, "spare_worth": _times(spare, price),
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
        spares = free_copies(r) if r["equipped"] else dict(r["ranks"])
        if not r["equipped"] and spares:
            spares[max(spares)] -= 1                     # the best one is yours to keep
        to_max = None
        if r["tab"] == "Arcanes" and maxed and r["have"] and not n_top:
            best_rank = max(r["ranks"], default=0)
            to_max = max(0, arcane_copies(maxed) - (arcane_copies(best_rank) if best_rank else 0) - r["ranks"].get(0, 0))
            spare, spare_top, spare_low, spares = 0, 0, 0, {}
        both = lambda a, b: None if a is None and b is None else round((a or 0) + (b or 0), 1)
        best = top is not None and (n_top or not r["have"])
        v = {"price": price, "max": top, "spare": spare, "spare_top": spare_top,
             "spares": {rk: n for rk, n in spares.items() if n > 0} if maxed else {}, "to_max": to_max,
             "one": top if best else price, "one_rank": (maxed if best else 0) if maxed else None,
             "total": both(_times(n_low, price) if n_low else None, _times(n_top, top) if n_top else None),
             "spare_worth": both(_times(max(0, spare_low), price), _times(spare_top, top) if spare_top else None)}
    v["ppd"] = round(price / r["ducats"], 2) if price and r.get("ducats") else None
    v["listed"] = r["slug"] in set(listed)
    v["sold"] = e.get("n_steady")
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
            if not e or entry_ts(e, "steady") is None or not steady_fresh(e, now) or \
                    e.get("fmt_steady", 1) < STEADY_FORMAT or (_needs_split(it) and not e.get("split")):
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
    """{0: 2, 10: 1} -> '2× R0, 1× R10'; '' for things without ranks."""
    if not max_rank:
        return ""
    return ", ".join(f"{n:,}× R{rk}" for rk, n in sorted(ranks.items()) if n)


def to_max_text(r, v):
    """An arcane you have no maxed one of: how far you are, '8 more for R5'. '' for anything else."""
    left = v.get("to_max")
    return "" if left is None else f"{left} more for R{r['max_rank']}" if left else f"enough to make an R{r['max_rank']}"


def spare_text(v):
    """How many spares, and of which rank: '30 R0', '2 R0 + 1 R5', '3' for things without ranks."""
    return " + ".join(f"{n:,} R{rk}" for rk, n in sorted((v.get("spares") or {}).items())) or f"{v['spare']:,}"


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


def _riven_names(weapons):
    """warframe.market's riven weapons as {slug: display name and riven type ('Rifle', 'Melee', 'Kitgun'...)}"""
    return {w["slug"]: {"name": name_of(w), "type": (w.get("rivenType") or "").replace("_", " ").title()}
            for w in weapons if w.get("slug")}


def fetch_my_rivens(user, platform):
    """Your open riven auctions on warframe.market (public, by username), saved to RIVENS_FILE."""
    user = user.strip()
    reply = http_json(f"{API_V1}/profile/{urllib.parse.quote(user)}/auctions",
                      {"Platform": platform, "Language": "en"})
    if reply is None:
        raise RuntimeError(f"Couldn't get the rivens of '{user}' from warframe.market. Check the name in Settings (it's your warframe.market name, "
                           "like in your profile link)")
    weapons = get("/riven/weapons", platform) or {}
    rivens = parse_rivens(reply, _riven_names(weapons.get("data") or []))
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
        raise RuntimeError(f"Couldn't find '{text}' on warframe.market. In Settings, paste your warframe.market profile link instead of the name")
    save_settings(wfm_slugs={**known, text: slug})
    return slug


def listing_kind(item):
    tags = set(item.get("tags") or [])
    if tags & {"mod", "arcane_enhancement"}:
        return "mod"
    if item.get("setRoot") or "set" in tags or item.get("slug", "").endswith("_set"):
        return "set"
    return "part" if "prime" in tags else "other"


def parse_listings(reply, catalogue, hidden=False):
    """Your visible sell orders (/v2/orders/user/{slug}) -> rows with name, link, price, quantity, rank, kind, type. hidden: the other ones."""
    by_id = {i["id"]: i for i in catalogue if i.get("id")}
    rows = []
    for o in (reply or {}).get("data") or []:
        it = by_id.get(o.get("itemId"))
        if not it or o.get("type") != "sell" or bool(o.get("visible", True)) == hidden:
            continue
        name, kind, rank = name_of(it), listing_kind(it), o.get("rank")
        if kind == "set" and name.endswith(" Set"):
            link = f"[{name[:-len(' Set')]}]"             # sets aren't items in game: link the frame / weapon
        else:
            link = game_link(name) + (f" r{rank}" if rank else "")
        rows.append({"name": name, "link": link, "price": o.get("platinum"), "qty": o.get("quantity") or 1,
                     "rank": rank, "kind": kind, "slug": it.get("slug"),
                     "type": "Mods & arcanes" if kind == "mod" else item_type(it),
                     "of": {k: o[k] for k in ("rank", "subtype", "amberStars", "cyanStars") if o.get(k) is not None}, "per": o.get("perTrade") or 1,
                     **({"id": o["id"], "updated": _iso_ts(o.get("updatedAt")), "created": _iso_ts(o.get("createdAt"))} if o.get("id") else {})})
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
        raise RuntimeError(f"Couldn't get the listings of '{user}' from warframe.market")
    rows, saved = parse_listings(reply, catalogue), load_my_listings()
    up = {listing_key(r["slug"], listing_of(r)) for r in rows}
    same = (saved.get("user"), saved.get("platform")) == (user.strip(), platform)          # (hidden ones aren't public: the last ones you were signed in for)
    hidden = [r for r in saved.get("hidden") or [] if same and listing_key(r["slug"], listing_of(r)) not in up]
    _write_json(LISTINGS_FILE, {"user": user.strip(), "slug": slug, "platform": platform, "ts": time.time(),
                                "items": rows, "hidden": hidden, "seen": _seen_orders(saved if same else {}, rows + hidden)})
    logger.info("listings for %s (%s): %d sell orders", user, slug, len(rows))
    return rows


def _seen_orders(saved, rows):
    """How many of each listing were up, from one look at them to the next, so a sale that never came off shows up (missed_sales): {order id: {"qty", "since":
    sales count from then on, "down": how many came off since, "drop": when that last happened, "fine": settle_sales'}}. rows: as they are now. saved: the last look."""
    was, out, now = saved.get("seen") or {}, {}, time.time()
    for r in rows:
        if r.get("id"):
            e, when = was.get(r["id"]), r.get("updated") or now
            if e is None or r["qty"] > e["qty"]:         # (new here, or you put more up: whatever sold before that is settled)
                e = {"qty": r["qty"], "since": when, "down": 0, "drop": 0}
            elif r["qty"] < e["qty"]:
                e = {**e, "qty": r["qty"], "down": e["down"] + e["qty"] - r["qty"], "drop": when}
            out[r["id"]] = e
    return out


def load_my_listings():
    """{"user", "slug", "platform", "ts", "items": parse_listings' rows, "hidden": the ones buyers can't see}"""
    return _read_json(LISTINGS_FILE, {})


def load_my_rivens():
    return _read_json(RIVENS_FILE, {})


# ---------- signing in to warframe.market, and listing things there ----------
# warframe.market's safe sign-in (OAuth) isn't open to other apps yet, so this is the older one its documentation points to: your
# email and password are sent to it once, and it gives a token back. The password is never kept, logged or shown. The token stays in
# memory, or, if you tick "Stay signed in", in Windows' Credential Manager: never in a file of the app or in the log.
# Nothing here changes a listing by itself: every one is a press of a button by the user. (The status can: StatusKeeper, if you turn that on.) Changes are never tried twice, since
# a reply that got lost could mean it's up already.
# Items: docs.warframe.market (v2 orders). Rivens: only in the older v1 API, as an auction with the same starting price and buyout, which
# is what the site calls a direct sale (checked on 600 listings, 2026-12-23). How to change or remove a riven there isn't documented.

# Asking strangers for their password waits for the safe sign-in: all of this is hidden unless this file is there.
LISTING_ON_FILE = os.path.join(HERE, "reliquary_listing_on.txt")
WFM_CREDENTIAL = "Reliquary: warframe.market"
WFM_PRICE_MOST, WFM_QTY_MOST = 900_000, 9_999
_WFM_WHY = {"unauthorized": "you're not signed in anymore", "forbidden": "it's not allowed for your account (is it verified on their site?)",
            "field_required": "something is missing", "not_found": "it's not there anymore"}


def listing_on():
    return os.path.exists(LISTING_ON_FILE)


class MarketError(Exception):
    """Something with your warframe.market account didn't work. kind: "login" (sign in again), "refused" (it said no), "offline"
    (it never got there), "unsure" (it may have worked: no clear answer to a change), "local" (not sent at all).
    code: the HTTP answer, if there was one. moved: the address it sent us to instead (not followed)."""

    def __init__(self, kind, text, code=0, moved=""):
        super().__init__(text)
        self.kind, self.code, self.moved = kind, code, moved


class MarketAccount:
    """Who is signed in to warframe.market. The token shows nowhere, not even when this is printed or logged."""
    __slots__ = ("name", "slug", "saved", "_token")

    def __init__(self, name, token, saved=False, slug=""):
        self.name, self._token, self.saved, self.slug = name, token, saved, slug             # (the slug: market_slug)

    def __repr__(self):
        return f"<MarketAccount {self.name}>"

    def __reduce__(self):
        raise TypeError("an account isn't saved this way")


def _credentials():
    """(advapi32, its CREDENTIALW) of Windows' Credential Manager. Raises OSError where that isn't there."""
    from ctypes import wintypes as wt
    if not hasattr(ctypes, "WinDLL"):
        raise OSError("this isn't Windows")

    class Credential(ctypes.Structure):
        _fields_ = [("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR), ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME),
                    ("CredentialBlobSize", wt.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wt.DWORD),
                    ("AttributeCount", wt.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR)]
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredWriteW.argtypes, api.CredWriteW.restype = [ctypes.POINTER(Credential), wt.DWORD], wt.BOOL
    api.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype = wt.BOOL
    api.CredDeleteW.argtypes, api.CredDeleteW.restype = [wt.LPCWSTR, wt.DWORD, wt.DWORD], wt.BOOL
    api.CredFree.argtypes, api.CredFree.restype = [ctypes.c_void_p], None
    return api, Credential


def credential_save(name, user, secret):
    """Keep a secret (bytes) in Windows' Credential Manager: encrypted for this Windows user, and only on this PC."""
    api, Credential = _credentials()
    blob = (ctypes.c_ubyte * len(secret)).from_buffer_copy(secret)
    c = Credential(Type=1, TargetName=name, UserName=user, CredentialBlobSize=len(secret), CredentialBlob=blob,
                   Persist=2)                                    # 1: a generic one, 2: this PC, not a roaming profile
    if not api.CredWriteW(ctypes.byref(c), 0):
        raise OSError(f"Windows didn't save it (error {ctypes.get_last_error()})")


def credential_load(name):
    """(user, secret) as credential_save kept them, or None."""
    api, Credential = _credentials()
    found = ctypes.POINTER(Credential)()
    if not api.CredReadW(name, 1, 0, ctypes.byref(found)):
        if ctypes.get_last_error() == 1168:                      # ERROR_NOT_FOUND
            return None
        raise OSError(f"Windows didn't give it (error {ctypes.get_last_error()})")
    try:
        c = found.contents
        return c.UserName or "", ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
    finally:
        api.CredFree(found)


def credential_delete(name):
    api, _ = _credentials()
    if not api.CredDeleteW(name, 1, 0) and ctypes.get_last_error() != 1168:
        raise OSError(f"Windows didn't remove it (error {ctypes.get_last_error()})")


def _token_ends(token):
    """When a token stops working (it says so itself), or None."""
    import base64
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _market_codes(reply):
    """[(which field, what's wrong)] in either API's error: [('item.name', 'app.form.invalid')]."""
    out = []

    def walk(x, at):
        if isinstance(x, str):
            out.append((".".join(at), x))
        elif isinstance(x, (list, dict)):
            for k, y in x.items() if isinstance(x, dict) else (("", y) for y in x):
                walk(y, at + [str(k)] * bool(k))
    walk(reply.get("error") if isinstance(reply, dict) else None, [])
    return out


def _market_why(reply):
    """What warframe.market says is wrong: 'exceeded order limit', or '' when it doesn't say."""
    out = []
    for _, code in _market_codes(reply)[:3]:
        last = code.rsplit(".", 1)[-1][:80]
        out.append(_WFM_WHY.get(last) or re.sub(r"(?<=[a-z])(?=[A-Z])|_", " ", last).lower())
    return ", ".join(dict.fromkeys(out))


_MARKET_DOING = (("GET", "/auctions", "show your riven listings"), ("GET", "/orders/my", "show your listings"), ("GET", "/me", "say who you are"),
                 ("POST", "/auctions/create", "list this riven"), ("POST", "/order", "list this"), ("PATCH", "/order/", "change this listing"),
                 ("DELETE", "/order/", "take this listing down"), ("POST", "/auth/signin", "sign you in"), ("POST", "/auth/signout", "sign you out"))


def _market_doing(method, url):
    """What a request is for, in words: "warframe.market wouldn't ..." """
    return next((what for m, part, what in _MARKET_DOING if m == method and part in url), "do that")


def _market_path(url):
    """An address of warframe.market's API for the log: without your name in it, or anything after a "?"."""
    at = urllib.parse.urlsplit(url)
    return ("" if at.hostname in (None, "api.warframe.market") else at.hostname) + re.sub(r"(?<=/profile/)[^/]+", "(you)", at.path)


def _market_send(method, url, body, auth, platform):
    """One request to warframe.market with your account -> (reply, its headers). Never sent twice, never to another address."""
    if not url.startswith("https://api.warframe.market/"):
        raise MarketError("local", "That isn't warframe.market's address.")
    headers = {"Accept": "application/json", "User-Agent": user_agent(url), "Platform": platform, "Language": "en", "Authorization": auth}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    _LIMITER.wait()
    what, doing = f"{method} {_market_path(url)}", _market_doing(method, url)                            # (what: for the log)
    try:
        with open_url(urllib.request.Request(url, data=data, headers=headers, method=method), 30, follow=False) as r:
            raw, got = r.read(5_000_000), r.headers
    except urllib.error.HTTPError as e:
        try:
            reply = json.loads(e.read(100_000))
        except (OSError, ValueError, http.client.HTTPException):
            reply = None
        moved, why = (e.headers or {}).get("Location") or "" if 300 <= e.code < 400 else "", _market_why(reply)
        codes = [] if "/auth/" in url else [f"{at} {code}".strip() for at, code in _market_codes(reply)[:8] if re.fullmatch(r"[\w.]{1,60}", code, re.A)]
        logger.info("warframe.market account: %s -> HTTP %s%s", what, e.code, f", moved to {_market_path(moved)}" if moved else
                    f" ({'; '.join(codes)})" if codes else "")
        if e.code == 401:
            raise MarketError("login", "warframe.market wants you to sign in again.", 401) from None
        if 300 <= e.code < 400:                                  # never followed: your sign-in only goes to the addresses written here
            raise MarketError("refused", f"warframe.market moved the address Reliquary uses to {doing} (HTTP {e.code}). Nothing was changed there. "
                                         "Reliquary needs an update for this.", e.code, moved) from None
        if e.code == 429:
            raise MarketError("refused", "That's too many requests for warframe.market. Try again in a minute.", 429) from None
        if e.code >= 500 and method != "GET":
            raise MarketError("unsure", "warframe.market had a problem and didn't say if it worked.") from None
        if e.code >= 500:
            raise MarketError("offline", "warframe.market is having problems right now. Try again in a bit.") from None
        raise MarketError("refused", f"warframe.market wouldn't {doing}" + (f": {why}." if why else f" (HTTP {e.code})."), e.code) from None
    except urllib.error.URLError as e:                           # it never got there: no internet, or not a certificate to trust
        logger.info("warframe.market account: %s failed: %s", what, type(e.reason).__name__)
        bad = isinstance(e.reason, ssl.SSLCertVerificationError)
        raise MarketError("offline", "The connection to warframe.market isn't safe (its certificate can't be checked), so nothing was sent."
                          if bad else "Couldn't reach warframe.market. Are you online?") from None
    except (OSError, http.client.HTTPException) as e:            # sent, but the answer got lost
        logger.info("warframe.market account: %s, no answer: %s", what, type(e).__name__)
        raise MarketError("offline" if method == "GET" else "unsure", "warframe.market didn't answer.") from None
    logger.info("warframe.market account: %s ok", what)
    try:
        reply = json.loads(raw) if raw.strip() else {}
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise MarketError("offline" if method == "GET" else "unsure", "Reliquary didn't understand warframe.market's answer.")
    return reply, got


def _market_ask(account, method, path, body=None, platform="pc", v1=False):
    """What warframe.market answers to something only you can ask. Its two APIs take the same token with another word before it."""
    words = ("JWT", "Bearer") if v1 else ("Bearer", "JWT")
    for word in words:
        try:
            reply = _market_send(method, (API_V1 if v1 else API) + path, body, f"{word} {account._token}", platform)[0]
            break
        except MarketError as e:                                 # (a 401 is turned down before anything happens)
            if e.kind != "login" or word == words[-1]:
                raise
    if reply.get("error"):
        raise MarketError("refused", f"warframe.market wouldn't {_market_doing(method, path)}: {_market_why(reply)}.")
    return reply.get("payload" if v1 else "data")


def market_sign_in(email, password, platform="pc", keep=False):
    """Sign in to warframe.market. keep: also save the token (not the password) in Windows' Credential Manager. -> MarketAccount"""
    email = email.strip()
    if not email or not password:
        raise MarketError("local", "Type your email and password.")
    import uuid
    device = load_settings().get("wfm_device")
    if not device:                                               # just a random number: it tells sign-ins apart
        device = uuid.uuid4().hex
        save_settings(wfm_device=device)
    try:
        reply, headers = _market_send("POST", f"{API_V1}/auth/signin", {"email": email, "password": password, "auth_type": "header",
                                                                       "device_id": device}, "JWT", platform)
    except MarketError as e:
        if e.code in (400, 401, 422):
            raise MarketError("refused", "Wrong email or password, warframe.market didn't take it.", e.code) from None
        if e.kind == "unsure":
            raise MarketError("offline", str(e).replace(" and didn't say if it worked", "") + " Try again in a bit.") from None
        raise
    token = re.sub(r"^\s*(?:JWT|Bearer)\s+", "", headers.get("Authorization") or "", flags=re.I).strip()
    if not re.fullmatch(r"[\w.=-]{20,4000}", token, re.A):
        raise MarketError("refused", "warframe.market answered, but Reliquary can't use the sign-in it got. They might have changed how it works.")
    user = (reply.get("payload") or {}).get("user") or {}
    account = MarketAccount(str(user.get("ingame_name") or ""), token, slug=str(user.get("slug") or ""))
    if not account.name:
        me = _market_ask(account, "GET", "/me", platform=platform) or {}
        account.name, account.slug = str(me.get("ingameName") or ""), str(me.get("slug") or "")
    if not account.name:
        raise MarketError("refused", "warframe.market answered, but without your name. They might have changed how signing in works.")
    try:
        if keep:
            credential_save(WFM_CREDENTIAL, account.name, token.encode())
            account.saved = True
        else:                                                    # one from before isn't kept either
            credential_delete(WFM_CREDENTIAL)
    except (OSError, AttributeError, ctypes.ArgumentError) as e:
        logger.warning("warframe.market sign-in %s: %s", "not kept" if keep else "from before not removed", e)
    logger.info("signed in to warframe.market%s", ", kept in Credential Manager" if account.saved else "")
    return account


def market_saved_account():
    """The MarketAccount kept in Windows' Credential Manager, or None. Asks nobody."""
    try:
        got = credential_load(WFM_CREDENTIAL)
        if got is None:
            return None
        name, token = got[0], got[1].decode("ascii")
        ends = _token_ends(token)
        if ends is not None and ends < time.time():
            credential_delete(WFM_CREDENTIAL)
            return None
        return MarketAccount(name, token, True)
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError) as e:
        logger.info("no saved warframe.market sign-in: %s", type(e).__name__)
        return None


def market_forget():
    """Take the saved sign-in off this PC. Raises OSError when Windows won't."""
    try:
        credential_delete(WFM_CREDENTIAL)
    except OSError:
        if hasattr(ctypes, "WinDLL"):
            raise


def market_sign_out(account, platform="pc"):
    """Off this PC first, then tell warframe.market to end it there too, all the more when Windows won't let go of it. -> did it say
    it's ended? Raises MarketError when it's still in Credential Manager."""
    stuck = None
    try:
        market_forget()
    except OSError as e:
        stuck = e
    try:
        _market_ask(account, "POST", "/auth/signout", platform=platform)
        ended = True
    except MarketError as e:
        ended = e.kind == "login"                                # it had ended already
    finally:
        account._token = ""
    if stuck:
        raise MarketError("local", f"{stuck}. " + ("warframe.market ended it, so it doesn't work anymore." if ended else
                                                   "warframe.market didn't confirm it either, so it might still work."))
    return ended


# ----- items

def market_kinds(item):
    """What a listing of this item has to say besides price and number: {"rank": 0..10, "subtype": [...], "amberStars": 0..2, ...}"""
    out = {}
    if item.get("maxRank"):
        out["rank"] = list(range(item["maxRank"] + 1))
    if item.get("subtypes"):
        out["subtype"] = list(item["subtypes"])
    for key, most in (("amberStars", item.get("maxAmberStars")), ("cyanStars", item.get("maxCyanStars"))):
        if most:
            out[key] = list(range(most + 1))
    return out


def listing_kinds(item):
    """The kinds warframe.market sells an item by besides its rank, when you have to say which: [{"subtype": "small"}, ...] for a fish, the full one, the empty one
    and then the rest for an Ayatan. [] for anything else, also relics: how many you have of each refinement is known."""
    kinds = market_kinds(item)
    subs, stars = kinds.get("subtype") or [], {k: kinds[k] for k in ("amberStars", "cyanStars") if k in kinds}
    if stars:
        every = [dict(zip(stars, n)) for n in itertools.product(*stars.values())]
        return sorted(every, key=lambda of: (0 < sum(of.values()) < sum(every[-1].values()), -sum(of.values())))
    return [] if "relic" in (item.get("tags") or []) or "regular" in subs or len(subs) < 2 else [{"subtype": sub} for sub in subs]


def _whole(value, most, what):
    try:
        n = int(str(value).strip())
    except ValueError:
        raise MarketError("local", f"{what} needs to be a whole number.") from None
    if not 1 <= n <= most:
        raise MarketError("local", f"{what} needs to be from 1 to {most:,}.")
    return n


def market_orders(account, platform="pc"):
    """Your sell orders on warframe.market as they are now, the hidden ones too."""
    got = _market_ask(account, "GET", "/orders/my", platform=platform)
    if not isinstance(got, list):
        raise MarketError("offline", "Reliquary didn't understand warframe.market's answer.")
    return [o for o in got if isinstance(o, dict) and o.get("type") == "sell"]


def market_order_of(orders, item, kind):
    """Your order for exactly this (same rank, kind and stars), or None. kind: {"rank": 5}, as market_kinds has them."""
    return next((o for o in orders if o.get("itemId") == item.get("id") and all(o.get(k) == v for k, v in kind.items())), None)


def market_list_item(account, item, price, quantity, kind, visible=True, platform="pc"):
    """Put one item up for sale. kind: a value for everything market_kinds asks for. -> the order"""
    body = {"itemId": item.get("id"), "type": "sell", "platinum": _whole(price, WFM_PRICE_MOST, "The price"),
            "quantity": _whole(quantity, WFM_QTY_MOST, "The number"), "visible": bool(visible)}
    if not body["itemId"]:
        raise MarketError("local", "This item isn't on warframe.market.")
    for key, values in market_kinds(item).items():
        if kind.get(key) not in values:
            raise MarketError("local", "Pick which kind it is first.")
        body[key] = kind[key]
    if item.get("bulkTradable"):
        body["perTrade"] = 1                                     # sold one by one, so the price is for one
    order = _market_ask(account, "POST", "/order", body, platform)
    if not isinstance(order, dict) or not order.get("id"):
        raise MarketError("unsure", "Reliquary didn't understand warframe.market's answer.")
    return order


def market_change_order(account, order, price, quantity, visible, platform="pc"):
    """Another price, number or visibility for an order you have up. -> the order"""
    n, per = _whole(quantity, WFM_QTY_MOST, "The number"), order.get("perTrade") or 1
    if n % per:
        raise MarketError("local", f"This listing sells {per} at a time, so the number needs to be {per}, {2 * per}, {3 * per}...")
    body = {"platinum": _whole(price, WFM_PRICE_MOST, "The price"), "quantity": n, "visible": bool(visible)}
    got = _market_ask(account, "PATCH", f"/order/{urllib.parse.quote(str(order['id']), safe='')}", body, platform)
    return got if isinstance(got, dict) and got.get("id") else {**order, **body}


def market_note_orders(orders, user, platform, catalogue):
    """Your orders as market_orders gave them, kept as your listings (as fetch_my_listings does)."""
    saved = load_my_listings()
    slug, same = saved.get("slug") if saved.get("user") == user.strip() else None, (saved.get("user"), saved.get("platform")) == (user.strip(), platform)
    items, hidden = (parse_listings({"data": orders}, catalogue, off) for off in (False, True))
    _write_json(LISTINGS_FILE, {"user": user.strip(), "slug": slug, "platform": platform, "ts": time.time(), "items": items, "hidden": hidden,
                                "seen": _seen_orders(saved if same else {}, items + hidden)})


def market_remove_order(account, order, platform="pc"):
    _market_ask(account, "DELETE", f"/order/{urllib.parse.quote(str(order['id']), safe='')}", platform=platform)


# ----- your listings next to the other sellers
LISTING_SELLERS_FILE = os.path.join(HERE, "reliquary_listing_sellers.json")
LISTING_AMOUNT = "+10"           # d, Dec 24: "i want options to go +10 above the cheapest seller, or other amounts"
LISTING_JOKE = 0.5               # a seller under this much of what it usually goes for doesn't count, as long as there are others
LISTING_HIGH = 2                 # a new price over this many times what it usually goes for only goes out when you say so (+10 on a 2p arcane)
GALVANIZED_VITUS = 20            # Vitus Essence for one Galvanized mod (Arbitration Honors in any relay, all 12 cost the same: wiki, Dec 2026)


def listing_of(row):
    """Which kind of the item a listing of yours is: {"rank": 5}, {"amberStars": 2, "cyanStars": 2}, or {}."""
    return row["of"] if isinstance(row.get("of"), dict) else {} if row.get("rank") is None else {"rank": row["rank"]}


def listing_key(slug, of):
    return slug + "".join(f" {k}={v}" for k, v in sorted(of.items()))


def listing_own(item, of, items, relics=None):
    """How many you have of exactly what a listing sells: copies at that rank, full sets out of your parts (one you built can't be traded), relics
    refined like that. None when the app can't tell. items: load_my_items'. relics: current_inventory's {relic: {refinement: how many}}."""
    kind = of.get("subtype")
    if "relic" in (item.get("tags") or []):
        return (relics.get(name_of(item).removesuffix(" Relic")) or {}).get(str(kind or "intact").capitalize(), 0) if relics else None
    if not items or kind not in (None, "regular") and "rank" not in of:
        return None
    r = items.get(item["slug"])
    if r is None:                                        # (not everything they trade is in what AlecaFrame saves)
        return None if listing_kind(item) == "other" else 0
    return r.get("complete", 0) if r["tab"] == "Sets" else r["have"] if of.get("rank") is None else r["ranks"].get(of["rank"], 0)


def _rank_up(left, rank, arcane, most=None):
    """How many you could rank up to this rank out of lower ones, `most` at most: left = {rank: copies}, and what's used comes off it. A mod only takes Endo
    and credits, an arcane takes unranked copies. The highest ones go first, they need the fewest."""
    made = 0
    for rk in sorted((k for k in left if k < rank), reverse=True):
        eats = 0 if not arcane else arcane_copies(rank) - arcane_copies(rk) if rk else arcane_copies(rank) - 1
        spare = left.get(0, 0)
        n = left[rk] if not eats else min(left[rk], spare // eats) if rk else spare // (eats + 1)
        n = n if most is None else min(n, most - made)
        left[rk] -= n
        if eats:
            left[0] -= n * eats
        made += n
    return made


def listing_stock(item, rows, items, relics=None, vitus=None):
    """
    What you have for each of your listings of one item: rows = compare_listings' ("of", "qty", "hidden") -> [{"own": listing_own, "rank_up": how many more
    you could rank up to that rank, "buy": how many more Galvanized ones your Vitus Essence buys}]. "buy" is None for anything you can't buy like that, and 0
    when it isn't known how much you have. A copy counts once: one that's listed itself isn't there to rank up, nor is one in a build.
    """
    tags, r = item.get("tags") or [], (items or {}).get(item["slug"]) or {}
    galvanized = "mod" in tags and item["slug"].startswith("galvanized_")
    out = [{"own": listing_own(item, row["of"], items, relics), "rank_up": 0, "buy": (vitus or 0) // GALVANIZED_VITUS if galvanized and items else None} for row in rows]
    left, by_rank = free_copies(r), sorted(range(len(rows)), key=lambda i: rows[i]["of"].get("rank") or 0)
    for row in rows:
        rk = row["of"].get("rank")
        if rk in left and not row.get("hidden"):
            left[rk] = max(0, min(left[rk], r["ranks"][rk] - row["qty"]))
    for i in by_rank:
        row, mine = rows[i], out[i]
        rk = row["of"].get("rank")
        if mine["own"] is not None and rk:
            arcane = "arcane_enhancement" in tags
            mine["rank_up"] = _rank_up(dict(left), rk, arcane)
            if not row.get("hidden"):                                          # (the next one has what this one leaves)
                _rank_up(left, rk, arcane, max(0, row["qty"] - mine["own"]))
    return out


def listing_sellers(reply, me=()):
    """What others who are online ask for one, cheapest first: [[plat, how many], ...], from warframe.market's top orders (5 at most). me: your
    names there, so your own listing doesn't count."""
    me = {str(m).lower() for m in me if m}
    out = []
    for o in ((reply or {}).get("data") or {}).get("sell") or []:
        user = o.get("user") or {}
        if o.get("platinum") and not {str(user.get("slug")).lower(), str(user.get("ingameName")).lower()} & me:
            per = o["platinum"] / (o.get("perTrade") or 1)                      # (sold 6 at a time: the price is for all 6)
            out.append([int(per) if per == int(per) else round(per, 1), o.get("quantity") or 1])
    return sorted(out)


def fetch_listing_sellers(wanted, platform, me=(), progress=None, stop=None):
    """Who else sells these right now: [(slug, of)] -> {listing_key: {"ts", "asks"}}, one request each, kept in LISTING_SELLERS_FILE."""
    saved = load_listing_sellers(platform)
    items = [{"slug": slug, "of": of} for slug, of in dict((listing_key(*w), w) for w in wanted).values()]

    def handle(item, reply):
        if isinstance(reply.get("data"), dict):
            saved[listing_key(item["slug"], item["of"])] = {"ts": time.time(), "asks": listing_sellers(reply, me)}

    def request(item):
        ask = "?" + urllib.parse.urlencode(item["of"]) if item["of"] else ""
        return get(f"/orders/item/{urllib.parse.quote(item['slug'])}/top{ask}", platform)
    _fetch_many(items, request, handle, lambda: _write_json(LISTING_SELLERS_FILE, {"platform": platform, "items": saved}), progress, stop)
    return saved


def load_listing_sellers(platform):
    saved = _read_json(LISTING_SELLERS_FILE, {})
    return dict(saved.get("items") or {}) if saved.get("platform") == platform else {}


def listing_amount(text):
    """'+10', '10', '-1', '5%' -> (10, False), (10, False), (-1, False), (5, True); None for anything else. '' and 'same' are 0."""
    text = text.strip().lower().replace("−", "-").replace("plat", "p")
    if text in ("", "same"):
        return 0, False
    m = re.fullmatch(r"([+-]?)\s*(\d{1,5})\s*(p|%)?", text, re.A)
    return (int(m[2]) * (-1 if m[1] == "-" else 1), m[3] == "%") if m else None


def cheapest_seller(asks, usual=None):
    """(the cheapest one that counts, how many cheaper ones were jokes). None without sellers."""
    low = [a[0] for a in asks or []]
    real = [p for p in low if not usual or p >= usual * LISTING_JOKE] or low
    return (min(real), len(low) - len(real)) if low else (None, 0)


def listing_price(start, amount):
    """What you'd ask with `amount` (listing_amount's) on top of a price, the cheapest seller's or your own, in whole plat, 1 at least."""
    if start is None or amount is None:
        return None
    n, percent = amount
    return max(1, int((start * (1 + n / 100) if percent else start + n) + 0.5))


def adjust_price(row, base, amount):
    """
    Another price for one of your listings (compare_listings'), `amount` (listing_amount's) from your own price (base "mine") or the cheapest seller's
    ("low") -> (the new price or None, why). why: "" change it. "same": it's that already. "nobody": no seller to go by. "pack": sold 6 at a time, say, so
    the app leaves it alone. "low" / "high": it would go far from what it goes for, so only when you say so.
    """
    start, usual, now = row["price"] if base == "mine" else row["low"], row["usual"], row["price"] or 0
    new = listing_price(start, amount)
    if amount is None or start is None:
        return None, "" if amount is None else "nobody"
    if (row.get("per") or 1) > 1:
        return None, "pack"
    n, percent = amount
    if new < now and ((start * (1 + n / 100) if percent else start + n) < 0.5 or usual and new < usual * LISTING_JOKE):
        return new, "low"
    return new, "same" if new == now else "high" if usual and now < new > max(1, usual) * LISTING_HIGH else ""


LISTING_SITS = 14 * DAY          # up this long without selling one: "Not selling"


def last_sales(trades, rater, since=0):
    """{(slug, rank or None: no ranks): when you last sold one}, from your trades after `since`."""
    out = {}
    for t in trades:
        if t["ts"] > since:
            for slug, rank, _n in sold_in(t, rater):
                out[slug, rank] = max(out.get((slug, rank), 0), t["ts"])
    return out


def listing_idle(row, last, seen=None, now=None):
    """How long (seconds) a listing of yours has been up without selling one: since you listed it, or since the last sale. last: last_sales'. seen: _seen_orders' of
    it, for a sale AlecaFrame took off that isn't in your trades. None when that isn't known (listings saved before 2.49), or for a hidden one."""
    if not row.get("created") or row.get("hidden"):
        return None
    rank = listing_of(row).get("rank")
    return max(0, (now or time.time()) - max(row["created"], last.get((row["slug"], rank), 0), last.get((row["slug"], None), 0), (seen or {}).get("drop") or 0))


def compare_listings(listings, sellers, cache, stock=None):
    """
    Your warframe.market listings next to the cheapest seller: load_my_listings' items with "low" (the cheapest seller who's online and isn't
    you; None: nobody, or not looked up yet), "ts" (when that was), "asks" (listing_sellers'), "jokes" (cheaper ones that don't count), "usual" (what it goes for, None when
    that isn't known for this kind), "sold" (a week), "each" (your price for one) and "over" (how much that's over the cheapest).
    stock(slug, your listings of it) -> listing_stock's, None when you don't know: "own", "rank_up" and "buy", with "extra": how many too many are listed
    (0 for a hidden one, and for what you can always buy), and "later": how many of the others aren't ready to trade yet. The ones furthest over the
    cheapest come first, the hidden ones last.
    """
    out, same = [], {}
    listings = [{**r, "of": listing_of(r)} for r in listings]
    for r in listings:
        same.setdefault(r["slug"], []).append(r)
    have = {id(r): h for slug, rows in same.items() for r, h in zip(rows, stock(slug, rows) or [])} if stock else {}
    for r in listings:
        of, e = r["of"], cache.get(r["slug"]) or {}
        top = of.get("rank") and of["rank"] == (e.get("max_rank") or of["rank"])
        usual = item_price(e, "max") if top else None if of.get("rank") else item_price(e)
        seen, per = sellers.get(listing_key(r["slug"], of)) or {}, r.get("per") or 1
        low, jokes = cheapest_seller(seen.get("asks"), usual)
        each = (r["price"] or 0) / per
        mine = have.get(id(r)) or {"own": None, "rank_up": 0, "buy": None}
        short = 0 if mine["own"] is None or r.get("hidden") else max(0, r["qty"] - mine["own"])
        extra = 0 if mine["buy"] is not None else max(0, short - mine["rank_up"])
        out.append({**r, **mine, "extra": extra, "later": short - extra, "each": each, "low": low, "ts": seen.get("ts"), "asks": seen.get("asks") or [], "jokes": jokes, "usual": usual,
                    "sold": (e.get("max") or {}).get("n_steady") if top else None if of.get("rank") else e.get("n_steady"),
                    "over": None if low is None else round(each - low, 1)})
    return sorted(out, key=lambda r: (bool(r.get("hidden")), r["over"] is None, -(r["over"] or 0), r["name"]))


def none_left(row):
    """Is a listing (compare_listings') still up while you have none of it, and none to rank up?"""
    return bool(row["extra"]) and not row["own"] and not row["rank_up"]


def lower_listing(row):
    """What to change so a listing (compare_listings') has no more up than you have or could rank up: another number, or hidden when that's none. None: nothing."""
    if not row["extra"]:
        return None
    n = row["own"] + row["rank_up"]
    n -= n % (row.get("per") or 1)
    return listing_change(row, "qty", n) if n else listing_change(row, "show", False)


# ----- deals: what was just listed for a lot less than it goes for
# warframe.market gives everyone's new and changed orders of about the last 8 minutes in one go (/orders/recent, no sign-in). The usual price
# alone finds too many: when prices are falling, or one odd sale pulled the average up, everybody asks less than that. So each possible deal is
# also held against the cheapest sellers of the same thing, one request each. That tells if it's still up, too.
DEAL_SAVES, DEAL_UNDER = 3, 0.15     # a deal is this much plat and this much of its price cheaper, at least. The page can ask for more
DEAL_KEEP = 1800                     # seconds after it was listed that one is still shown, if nobody bought it
DEAL_CHECKS = 25                     # so many are looked at one by one each time at most, the newest first


def deal_kind(order, item):
    """Which kind of the item an order is about, as listing_of has it. None: one without a usual price to go by (a mod that's ranked, but not maxed)."""
    of = {k: order[k] for k in ("rank", "subtype", "amberStars", "cyanStars") if order.get(k) is not None}
    return None if of.get("rank") not in (None, 0, item.get("maxRank")) else of


def usual_price(db, item, of, now=None):
    """(what exactly this kind of an item sells for, how many sold in a week) from the daily file (db: _daily_db's), as the Steady price is worked out."""
    kind = None if of.get("subtype") == "regular" else of.get("subtype")
    same = lambda d: (d.get("mod_rank") or 0) == (of.get("rank") or 0) and d.get("subtype") == kind and \
        (d.get("amber_stars") or 0) == (of.get("amberStars") or 0) and (d.get("cyan_stars") or 0) == (of.get("cyanStars") or 0)
    got = summarize_stats({"statistics_closed": {"90days": [d for d in _daily_sales(db, item["id"]) if same(d)]}}, now)
    return got["steady"], got["n_steady"]


def deal_saves(price, usual, others=()):
    """How much less than it's worth this is. Worth: the usual price, or what the other sellers ask when that's less (the one in the middle: two deals at once
    don't cancel each other out). 0 when it's no deal."""
    worth = min([usual, *([statistics.median_low(others)] if others else [])])
    saves = worth - price
    return round(saves, 1) if saves >= DEAL_SAVES and saves >= worth * DEAL_UNDER else 0


class RecentOrders:
    """Everyone's new and changed orders of about the last 8 minutes (/orders/recent). Deals and the wanted list both look once a minute, so they share an answer.
    get() is for a working thread."""

    def __init__(self, keep=50):
        self.keep, self.ts, self.orders, self._lock = keep, 0.0, None, threading.Lock()              # (keep: seconds an answer is good for)

    def get(self, platform):
        with self._lock:
            if self.orders is None or not 0 <= time.time() - self.ts < self.keep:
                _LIMITER.wait()
                reply = get("/orders/recent", platform)
                if not isinstance((reply or {}).get("data"), list):
                    raise RuntimeError("Couldn't get the new listings from warframe.market")
                self.orders, self.ts = reply["data"], time.time()
            return self.orders

    def forget(self):
        """Ask again the next time, however short ago the last one was."""
        self.ts = 0.0


class DealFinder:
    """What was just listed on warframe.market for a lot less than it goes for (PC). look() is for a working thread."""

    def __init__(self, recent=None):
        self.recent = recent or RecentOrders(keep=0)
        self.deals, self._known = {}, set()              # {order id: deal}; the orders that were looked at already, as (id, when it was changed)

    def look(self, catalogue, platform, me=(), stop=None):
        """Ask what's new, and if the deals from before are still up -> (the deals, newest first, how many new things were for sale). me: your names there."""
        if not daily_ready(platform, stop):
            raise RuntimeError("Deals only works on PC" if platform != "pc" else "Couldn't get today's prices, so there's nothing to compare with")
        recent = self.recent.get(platform)
        now, by_id, me = time.time(), {i["id"]: i for i in catalogue if i.get("id")}, {str(m).lower() for m in me if m}
        orders = [o for o in recent if o.get("type") == "sell" and o.get("visible", True) and o.get("platinum") and (o.get("perTrade") or 1) == 1]
        version = lambda o: (o.get("id"), o.get("updatedAt"))
        maybe = {k: d for k, d in self.deals.items() if now - d["ts"] < DEAL_KEEP}
        db = _daily_db()
        try:
            for o in orders:
                item, user = by_id.get(o.get("itemId")), o.get("user") or {}
                of = deal_kind(o, item) if item else None
                if of is None or version(o) in self._known or {str(user.get("slug")).lower(), str(user.get("ingameName")).lower()} & me:
                    continue
                maybe.pop(o["id"], None)                 # (another price than before)
                usual, sold = usual_price(db, item, of, now)
                if usual and sold >= MANY_SOLD and deal_saves(o["platinum"], usual):
                    maybe[o["id"]] = {"id": o["id"], "slug": item["slug"], "name": name_of(item), "of": of, "price": o["platinum"], "qty": o.get("quantity") or 1,
                                      "usual": usual, "sold": sold, "next": None, "seller": str(user.get("ingameName") or ""),
                                      "in_game": user.get("status") == "ingame", "ts": min(now, _iso_ts(o.get("updatedAt")) or now), "seen": version(o)}
        finally:
            db.close()
        newest = sorted(maybe.values(), key=lambda d: -d["ts"])[:DEAL_CHECKS]
        same, found = {}, {}
        for d in newest:
            same.setdefault(listing_key(d["slug"], d["of"]), []).append(d)
            if d["id"] in self.deals:
                found[d["id"]] = d                       # (no answer this time: it stays)

        def handle(ask, answer):
            sells = [o for o in (answer.get("data") or {}).get("sell") or [] if o.get("platinum")]
            for d in same[ask["key"]]:
                mine = next((o for o in sells if o.get("id") == d["id"]), None)
                others = sorted(o["platinum"] / (o.get("perTrade") or 1) for o in sells
                                if o is not mine and (o.get("user") or {}).get("ingameName") != d["seller"] and
                                not {str((o.get("user") or {}).get(k)).lower() for k in ("slug", "ingameName")} & me)
                self._known.add(d["seen"])
                saves = deal_saves(mine["platinum"], d["usual"], others) if mine else 0                # (not among the 5 cheapest: sold, or no deal)
                found.pop(d["id"], None)
                if saves:
                    user = mine.get("user") or {}
                    found[d["id"]] = {**d, "price": mine["platinum"], "qty": mine.get("quantity") or 1, "saves": saves, "next": others[0] if others else None,
                                      "in_game": user.get("status", "ingame" if d["in_game"] else "") == "ingame"}
        asks = [{"slug": ds[0]["slug"], "of": ds[0]["of"], "key": key} for key, ds in same.items()]
        _fetch_many(asks, lambda a: get(f"/orders/item/{urllib.parse.quote(a['slug'])}/top" + ("?" + urllib.parse.urlencode(a["of"]) if a["of"] else ""), platform),
                    handle, lambda: None, stop=stop)
        there = {version(o) for o in recent}
        self._known = {k for k in self._known if k in there}                                            # (the others can't come by again)
        self.deals = found
        return sorted(found.values(), key=lambda d: -d["ts"]), len(orders)


def deal_whisper(deal):
    """The whisper warframe.market's own Buy button copies: '/w Name Hi! I want to buy: "Serration (rank 10)" for 45 platinum. (warframe.market)'
    deal: {"name", "of", "price", "seller"}"""
    of = deal["of"]
    kind = f" (rank {of['rank']})" if of.get("rank") is not None else f" ({of['subtype']})" if of.get("subtype") not in (None, "regular") else ""
    return f"{whisper_to(deal['seller'])} Hi! I want to buy: \"{deal['name']}{kind}\" for {deal['price']} platinum. (warframe.market)"


# ----- the wanted list: what you want to buy, the most you'd pay, and a notification when somebody lists it for that (d picked it on Dec 25)
# The same /orders/recent as Deals, so what's listed or gets cheaper is seen within a minute. A seller who only comes online with an old listing isn't in there: each
# thing on the list is also looked up by itself every half hour, one request each, and what was found every minute to see if it's still up.
WANTED_FILE = os.path.join(HERE, "reliquary_wanted.json")
WANTED_UNDER = 0.15              # the price a new one starts with is this far under what it goes for
WANTED_AGAIN = 1800              # seconds until something is looked up by itself again
WANTED_CHECKS = 25               # so many are looked up each time at most


def load_wanted():
    """[{"slug", "of" (which kind: listing_of's, {} = any), "most": what you'd pay for one, "ts": when you added it, "told": {order id: price} you know of}]"""
    got = _read_json(WANTED_FILE, {})
    rows = got.get("items") if isinstance(got, dict) else None
    return [{"ts": 0, "told": {}, **w} for w in rows or [] if isinstance(w, dict) and w.get("slug") and isinstance(w.get("of"), dict) and isinstance(w.get("most"), int)]


def save_wanted(items):
    _write_json(WANTED_FILE, {"items": items})


def wanted_key(w):
    return listing_key(w["slug"], w["of"])


def wanted_kinds(item):
    """Which kinds of an item you can want, the usual one first: [{"rank": 0}, {"rank": 10}, {}], every refinement of a relic, or only {} (any)."""
    kinds = market_kinds(item)
    if "rank" in kinds:
        return [{"rank": 0}, {"rank": kinds["rank"][-1]}, {}]
    subs = kinds.get("subtype") or []
    return [{"subtype": sub} for sub in subs] + [{}] if len(subs) > 1 and "regular" not in subs else [{}]


def wanted_usual(item, of, platform="pc"):
    """(what this goes for, how many sold in a week), (None, 0) when that isn't known. Any kind: the one that's usually the cheapest."""
    kinds = market_kinds(item)
    of = of or ({"rank": 0} if "rank" in kinds else {"subtype": kinds["subtype"][0]} if "subtype" in kinds else {})
    if platform == "pc" and item.get("id") and os.path.exists(DAILY_DB):
        try:
            db = sqlite3.connect(DAILY_DB, timeout=2)
            try:
                price, sold = usual_price(db, item, of)
            finally:
                db.close()
            if price is not None:
                return price, sold or 0
        except sqlite3.Error as e:                       # a new file is being saved
            logger.info("wanted: %s", e)
    e = load_cache(platform).get(item["slug"]) or {}
    top = of.get("rank") and of["rank"] == item.get("maxRank")
    return item_price(e, "max" if top else None) if not of.get("subtype") else None, ((e.get("max") or {}) if top else e).get("n_steady") or 0


def wanted_most(usual):
    """The top price a new one starts with, None when it isn't known what it goes for."""
    return None if not usual else max(1, int(usual * (1 - WANTED_UNDER)))


def add_wanted(items, new):
    """The list with these ({"slug", "of", "most"}) in it. One that's in there already gets the new price."""
    out, by = list(items), {wanted_key(w): i for i, w in enumerate(items)}
    for w in new:
        key, w = wanted_key(w), {"ts": time.time(), "told": {}, **w}
        if key in by:
            out[by[key]] = {**out[by[key]], "most": w["most"], "told": {}}
        else:
            by[key] = len(out)
            out.append(w)
    return out


class WantedFinder:
    """Looks for what's on your wanted list (PC). look() is for a working thread."""

    def __init__(self, recent=None):
        self.recent = recent or RecentOrders(keep=0)
        self.state = {}                                  # {wanted_key: {"ts": last looked up, "low": the cheapest one online, "asks": [an order, cheapest first]}}

    @staticmethod
    def _order(o):
        user = o.get("user") or {}
        return {"id": o.get("id"), "price": o["platinum"], "qty": o.get("quantity") or 1, "seller": str(user.get("ingameName") or ""), "in_game": user.get("status") == "ingame",
                "ts": _iso_ts(o.get("updatedAt")) or time.time(), "of": {k: o[k] for k in ("rank", "subtype", "amberStars", "cyanStars") if o.get(k) is not None}}

    @staticmethod
    def hits(w, state):
        """The orders in a state that are cheap enough, who's in game first."""
        return sorted((a for a in (state or {}).get("asks") or [] if a["price"] <= w["most"]), key=lambda a: (not a["in_game"], a["price"]))

    def look(self, wanted, catalogue, platform, me=(), stop=None):
        """Look for these (load_wanted's) -> {wanted_key: its state}. me: your names there. Raises RuntimeError when warframe.market doesn't answer."""
        if platform != "pc":
            raise RuntimeError("The wanted list only works on PC")
        now, by_slug, me = time.time(), {i["slug"]: i for i in catalogue}, {str(m).lower() for m in me if m}
        mine = lambda o: bool({str((o.get("user") or {}).get(k)).lower() for k in ("slug", "ingameName")} & me)
        sells = lambda orders: [o for o in orders if o.get("type", "sell") == "sell" and o.get("visible", True) and o.get("platinum") and (o.get("perTrade") or 1) == 1 and not mine(o)]
        fits = lambda o, of: all((o.get(k) or 0 if k == "rank" else o.get(k)) == v for k, v in of.items())
        wanted = [w for w in wanted if w["slug"] in by_slug]
        self.state = {key: st for key, st in self.state.items() if key in {wanted_key(w) for w in wanted}}
        new = {}
        for o in sells(self.recent.get(platform)):
            new.setdefault(o.get("itemId"), []).append(o)
        first, later = [], []
        for w in wanted:
            st, item = self.state.get(wanted_key(w)) or {}, by_slug[w["slug"]]
            fresh = any(fits(o, w["of"]) and o["platinum"] <= w["most"] for o in new.get(item.get("id"), []))
            if fresh or self.hits(w, st):
                first.append(w)
            elif now - st.get("ts", 0) >= WANTED_AGAIN:
                later.append(w)
        later.sort(key=lambda w: (self.state.get(wanted_key(w)) or {}).get("ts", 0))

        def handle(w, reply):
            if isinstance(reply.get("data"), dict):
                asks = [self._order(o) for o in sells(reply["data"].get("sell") or []) if fits(o, w["of"])]
                asks.sort(key=lambda a: a["price"])
                self.state[wanted_key(w)] = {"ts": time.time(), "low": asks[0]["price"] if asks else None, "asks": asks}
        _fetch_many((first + later)[:WANTED_CHECKS], lambda w: get(f"/orders/item/{urllib.parse.quote(w['slug'])}/top" + (
            "?" + urllib.parse.urlencode(w["of"]) if w["of"] else ""), platform), handle, lambda: None, stop=stop)
        return dict(self.state)


def wanted_news(wanted, state):
    """
    What there is to tell about: ([(the wanted one, the order)] of sellers who are in game now and that you don't know of yet, the cheapest one of each thing, and the
    list with those noted in "told"). An order that got cheaper counts again.
    """
    found, out = [], []
    for w in wanted:
        hits = [a for a in WantedFinder.hits(w, state.get(wanted_key(w))) if a["in_game"]]
        new = [a for a in hits if w["told"].get(a["id"]) is None or a["price"] < w["told"][a["id"]]]
        if new:
            found.append((w, new[0]))
            told = {**w["told"], **{a["id"]: a["price"] for a in new}}
            w = {**w, "told": dict(list(told.items())[-30:])}
        out.append(w)
    return found, out


# ----- sales that never came off your listings (d, Dec 24: "alecaframe already does this automatically. sometimes I don't have it open though and it misses
# it, it would be nice for reliquary to go through and make sure it was all accounted for". Dec 25: "this should only show things that are listed more than
# I own", and no galvanized mods, "since I can easily buy these")
SALE_CLOCKS = 180                # seconds a listing's last change can be before the trade it's for: the clocks aren't the same
SALE_GRACE = 60                  # a sale this short before your listings were loaded doesn't count yet: AlecaFrame could still be on it
SALE_CREDIT = 2 * DAY            # when more came off than was sold (lowered by hand, or a trade that isn't in the list yet), that's forgotten after this long


def sold_in(trade, rater):
    """[(slug, rank or None: no ranks, how many)] sold for plat in one trade. All the parts of a set are the set."""
    if not trade.get("plat_in"):
        return []
    trade = rater.without_presents(trade)
    found, _odd = rater.things([trade], "gave")
    if any(rank is None for _it, _n, rank in found):     # (AlecaFrame doesn't say an arcane's rank)
        found = [x[:3] for x in rater._worth(found, trade["ts"], trade["plat_in"])]
    return [(it["slug"], rank if it.get("maxRank") else None, n) for it, n, rank in found]


def listing_sales(saved, trades, rater):
    """
    What sold of each of your listings (saved: load_my_listings) since it went up -> {order id: {"sold": [(when, to who, how many)] and "gone": how many of
    those never came off the listing, "late": how many sold after the listings were loaded, so the number on them can be right by now, "fine": settle_sales'}}
    """
    seen, until = saved.get("seen") or {}, (saved.get("ts") or 0) - SALE_GRACE
    rows = [r for r in [*(saved.get("items") or []), *({**r, "hidden": True} for r in saved.get("hidden") or [])] if r.get("id") in seen]
    by_slug, sales, late, first = {}, {r["id"]: [] for r in rows}, {r["id"]: 0 for r in rows}, min((seen[r["id"]]["since"] for r in rows), default=until)
    for r in rows:
        by_slug.setdefault(r["slug"], []).append({**r, "of": listing_of(r)})

    def take(t, slug, rank, n):
        fits = [r for r in by_slug.get(slug, []) if (rank is None or r["of"].get("rank") in (None, rank)) and r["of"].get("subtype") in (None, "regular", "intact")]
        if len(fits) == 1 and t["ts"] > until:           # (more: listed at several ranks, and nobody said which one sold)
            late[fits[0]["id"]] += n
        elif len(fits) == 1:
            sales[fits[0]["id"]].append((t["ts"], t.get("user") or "", n))
        return bool(fits)
    for t in trades:
        for slug, rank, n in sold_in(t, rater) if first < t["ts"] else ():
            if not take(t, slug, rank, n) and slug in rater.sets:              # a set you don't list, but maybe its parts
                for part, need in rater.sets[slug][1].items():
                    take(t, part, None, n * need)
    out = {}
    for r in rows:
        e = seen[r["id"]]
        after = lambda when, r=r: [x for x in sales[r["id"]] if x[0] > when + SALE_CLOCKS]
        sold, down = after(e["since"]), e["down"]
        if down and sum(n for *_x, n in sold) <= down and until - e["drop"] > SALE_CREDIT:
            sold, down = after(e["drop"]), 0
        gone = max(0, min(r["qty"], sum(n for *_x, n in sold) - down))
        out[r["id"]] = {"sold": sold if gone else [], "gone": gone, "late": late[r["id"]], "fine": e.get("fine")}
    return out


def missed_sales(rows, sales):
    """
    Your listings with more up than you own and could rank up, whether the trade is known or not: rows (compare_listings') with sales' (listing_sales')
    "sold" and "gone", and "to": how many should be left (0: none). The ones you have none of come first ("none"). Not the hidden ones, nobody can buy those,
    and no galvanized mods, you can always get more. When it isn't known what you own, it's what sold and never came off.
    """
    out = []
    for r in rows:
        s, per = sales.get(r.get("id")) or {"sold": [], "gone": 0, "late": 0, "fine": None}, r.get("per") or 1
        if r.get("hidden") or r["buy"] is not None or r["slug"].startswith("galvanized_"):
            continue
        have = r["qty"] - s["gone"] if r["own"] is None else r["own"] + r["rank_up"]
        # (just sold: it's on the listing by now, or will be, so that's not a missed one yet)
        if have + (0 if r["own"] is None else s["late"]) < r["qty"] and (s["fine"] is None or have < s["fine"]):
            out.append({**r, "sold": s["sold"], "gone": s["gone"], "to": have // per * per, "none": none_left(r)})
    return sorted(out, key=lambda r: (not r["none"], -r["sold"][-1][0] if r["sold"] else 0, r["name"]))


def settle_sales(rows):
    """These listings (missed_sales') are right the way they are: they only count again when you have fewer than now, or put more up."""
    saved, now, have = load_my_listings(), time.time(), {r.get("id"): None if r["own"] is None else r["own"] + r["rank_up"] for r in rows}
    if saved.get("seen"):
        _write_json(LISTINGS_FILE, {**saved, "seen": {k: {**e, "since": now, "down": 0, "drop": 0, "fine": have[k]} if k in have else e
                                                      for k, e in saved["seen"].items()}})


def sold_change(row):
    """What puts a listing of missed_sales right, for market_change_listings: lower it, or take it down when you have none left."""
    return {**listing_change(row, "qty", row["to"]), **({} if row["to"] else {"what": "down", "to": None})}


def listing_change(row, what, to=None):
    """One thing to change about a listing of yours, for market_change_listings. what: "price", "qty", "show" (to: can buyers see it) or "down"."""
    return {"slug": row["slug"], "of": row["of"], "what": what, "to": to,
            "was": {"price": row["price"], "qty": row["qty"], "show": not row.get("hidden"), "down": None}[what]}


def market_change_listings(account, changes, items, platform="pc", progress=None):
    """
    Changes to listings you have up: changes = listing_change's, what you saw and agreed to. items: {slug: warframe.market's item}. Looks at what's
    up there first: one that's gone, or isn't what you saw anymore, is left alone. One by one; the first real problem ends it.
    -> {"done": [change], "left": [(change, why)], "problem": a MarketError or None}
    """
    unlike = {"price": lambda now, was: f"it's {now}p there now, not {was}p", "qty": lambda now, was: f"you have {now} listed there now, not {was}"}
    done, left = [], []
    try:
        orders = market_orders(account, platform)
        for n, c in enumerate(changes):
            order = market_order_of(orders, items[c["slug"]], c["of"]) if c["slug"] in items else None
            now = order and {"price": order.get("platinum"), "qty": order.get("quantity") or 1, "show": bool(order.get("visible", True))}
            what = c["what"]
            if order is None:
                left.append((c, "it isn't listed anymore"))
            elif what != "down" and now[what] == c["to"]:                      # (it's like that already)
                done.append(c)
            elif what == "down" and c["was"] not in (None, now["qty"]):
                left.append((c, unlike["qty"](now["qty"], c["was"])))
            elif what in unlike and now[what] != c["was"]:
                left.append((c, unlike[what](now[what], c["was"])))
            else:
                try:
                    if what == "down":
                        market_remove_order(account, order, platform)
                    else:
                        now[what] = c["to"]
                        market_change_order(account, order, now["price"], now["qty"], now["show"], platform)
                    done.append(c)
                except MarketError as e:
                    if e.kind not in ("refused", "local") or e.code == 429:
                        raise
                    left.append((c, str(e)))
            if progress:
                progress(n + 1, len(changes))
        return {"done": done, "left": left, "problem": None}
    except MarketError as e:
        return {"done": done, "left": left, "problem": e}


MANY_SOLD = 10           # List several only has what sells this often a week: under that a "usual price" is one or two odd sales (Warm Coat, 71p)


def not_listed(items, cache, listings, catalogue, least=0):
    """
    Your spares that aren't on warframe.market yet, for List several: [{"slug", "name", "of", "item", "own" (how many are spare), "usual", "sold"}], the most
    plat first. items: load_my_items'. listings: load_my_listings', the hidden ones too. least: worth this much at least. A mod or arcane counts unranked or
    maxed. Not in here: anything you have a listing for at any rank, and the parts of a set that's in here or listed.
    """
    listed, out = {r["slug"] for r in listings}, []
    for r in items.values():
        e, kinds = cache.get(r["slug"]) or {}, market_kinds(r["item"])
        ranked, of = kinds.pop("rank", None), {}
        if r["slug"] in listed or not (r["tab"] in ("Sets", "Mods", "Arcanes") or r.get("prime")):
            continue
        if kinds == {"subtype": kinds.get("subtype")} and "regular" in kinds["subtype"]:
            of = {"subtype": kinds.pop("subtype") and "regular"}
        if kinds:                                        # (AlecaFrame doesn't say which kind yours is)
            continue
        v = item_values(r, cache)
        for rank, n in v["spares"].items() if ranked else [(None, v["spare"])]:
            top = bool(rank) and rank == ranked[-1]
            usual, sold = item_price(e, "max" if top else None), ((e.get("max") or {}) if top else e).get("n_steady") or 0
            if n > 0 and (not rank or top) and usual and usual >= least and sold >= MANY_SOLD:
                out.append({"slug": r["slug"], "name": r["name"], "of": {**({"rank": rank} if ranked else {}), **of}, "item": r["item"], "own": n, "usual": usual,
                            "sold": sold})
    parts = set_parts(catalogue)
    spoken = {p["slug"] for slug in listed | {r["slug"] for r in out} for p in parts.get(slug, [])}
    return sorted((r for r in out if r["slug"] not in spoken), key=lambda r: (-r["usual"] * min(r["own"], 3), r["name"]))


KIND_SPANS = ((7, 3, MANY_SOLD), (30, 3, 5), (90, 2, 3))        # what a kind goes for: over this many days, when it sold on so many of them and so often


def kind_steady(items, platform="pc"):
    """{listing_key: (what it goes for, how many sold in the last week)} for every refinement, size or number of stars of these items, out of the daily file: the
    middle price of the last 7 days, or of more days when it hardly sells. One that sold once or twice in 90 days isn't in there. (item_price has one price for
    all of them, the cheapest kind's.)"""
    out = {}
    if platform != "pc" or not items or not os.path.exists(DAILY_DB):
        return out
    try:
        db = sqlite3.connect(DAILY_DB, timeout=2)
        try:
            last = db.execute("SELECT MAX(day) FROM days WHERE items > 0").fetchone()[0] or 0
            if time.time() / DAY - last > 14:            # (old prices say nothing about now)
                return out
            for item in items:
                by, kinds = {}, market_kinds(item)
                for r in _daily_sales(db, item.get("id"), last - KIND_SPANS[-1][0] + 1):
                    if r.get("median") and r.get("volume"):
                        of = {k: r.get(col) or 0 for k, col in (("amberStars", "amber_stars"), ("cyanStars", "cyan_stars")) if k in kinds}
                        of.update({"subtype": r.get("subtype") or kinds["subtype"][0]} if "subtype" in kinds else {})
                        by.setdefault(listing_key(item["slug"], of), []).append((_day_of(r["datetime"][:10]), r["median"], r["volume"]))
                for key, sales in by.items():
                    for span, days, least in KIND_SPANS:
                        got = [(p, n) for day, p, n in sales if day > last - span]
                        if len(got) >= days and sum(n for _p, n in got) >= least:
                            out[key] = round(_middle_sale(got), 1), sum(n for day, _p, n in sales if day > last - 7)
                            break
        finally:
            db.close()
    except sqlite3.Error as e:                           # a new file is being saved
        logger.info("prices by kind: %s", e)
    return out


def picked_to_list(rows, relics, cache, listings, steady=None):
    """
    What you picked on a page, as not_listed has your spares: ([{"slug", "name", "of", "item", "own", "spare" (how many of those you don't need yourself),
    "usual" (None: no steady price), "sold", "tick" (list it unless you say no?), "listed" (your listing of it, or None)}], [names of what you have none of to
    trade]). rows: load_my_items'. relics: [(warframe.market's item, {refinement: how many})]. listings: load_my_listings', the hidden ones with "hidden": True.
    steady: kind_steady's. A mod or arcane counts unranked and maxed, at another rank only when that's all you have. Of a relic the Intact ones are ticked,
    unless you have none. An Ayatan, a fish and the like: each kind you have, and where the inventory doesn't say, "of" is None until you pick one of
    "choices" ([{"of", "usual", "sold", "listed"}]); that row's "id" stays the same.
    """
    up, out, none, steady = {listing_key(r["slug"], listing_of(r)): r for r in listings}, [], [], steady or {}

    def add(item, of, own, spare, usual, sold, tick=True, **more):
        out.append({"slug": item["slug"], "name": name_of(item).removesuffix(" Relic"), "of": of, "item": item, "own": own, "spare": spare, "usual": usual,
                    "sold": sold or 0, "tick": tick, "listed": of is not None and up.get(listing_key(item["slug"], of)) or None, **more})
    for r in rows:
        e, kinds, item = cache.get(r["slug"]) or {}, market_kinds(r["item"]), r["item"]
        ranked, subs, choices = kinds.get("rank"), kinds.get("subtype") or [], listing_kinds(r["item"])
        of = {"subtype": "regular" if "regular" in subs else subs[0]} if subs and not choices else {}
        have = r.get("complete", 0) if r["tab"] == "Sets" else r["have"]
        if not have:
            none.append(r["name"])
            continue
        v = item_values(r, cache)
        if choices:
            known, left = r.get("kinds") or [], have
            for of, n in known:
                n = min(n, left)                         # (some may be traded away since)
                left -= n
                if n:
                    add(item, of, n, min(n, v["spare"]), *(steady.get(listing_key(item["slug"], of)) or (None, 0)))
            choices = [{"of": of, "usual": usual, "sold": sold, "listed": up.get(listing_key(item["slug"], of))} for of in choices if all(of != k for k, _n in known)
                       for usual, sold in [steady.get(listing_key(item["slug"], of)) or (None, 0)]]
            if left and choices:
                add(item, None, left, min(left, v["spare"]), None, 0, id=item["slug"] + " ?", choices=choices)
            continue
        if not ranked:
            add(item, of, have, v["spare"], v["price"], e.get("n_steady"))
            continue
        free, top = free_copies(r) or dict(r["ranks"]), ranked[-1]
        for rank in sorted({0, top} & set(free)) or [max(free)]:
            usual, sold = (v["max"], (e.get("max") or {}).get("n_steady")) if rank == top else (v["price"], e.get("n_steady")) if not rank else (None, 0)
            add(item, {"rank": rank, **of}, free[rank], min(free[rank], max(0, v["spares"].get(rank, 0))), usual, sold)
    for item, refs in relics:
        for ref in REFINEMENTS[:4]:
            if refs.get(ref):
                of = {"subtype": ref.lower()}
                add(item, of, refs[ref], refs[ref], *(steady.get(listing_key(item["slug"], of)) or (None, 0)), ref == "Intact" or not refs.get("Intact"))
    return out, none


def leave_for_sets(rows, items, listings):
    """picked_to_list's rows without the parts that are spoken for: a part can't go up by itself and in a set too. "spare" is what's left of it after the sets
    in here and the ones you have up already, and a part with nothing left is out. items: load_my_items'."""
    used, sets = {}, [(r["slug"], r["listed"]["qty"] if r["listed"] else r["spare"]) for r in rows]
    for slug, n in dict([*sets, *((r["slug"], r["qty"]) for r in listings)]).items():
        for p in (items.get(slug) or {}).get("parts") or []:
            used[p["slug"]] = used.get(p["slug"], 0) + n * p["need"]
    out = [{**r, "spare": min(r["spare"], items[r["slug"]]["have"] - used[r["slug"]])} if r["slug"] in used and not r["listed"] else r for r in rows]
    return [r for r in out if r["listed"] or r["slug"] not in used or r["spare"] > 0]


RIVEN_GOOD = ("God", "Top", "Good")         # riven_rating's: worth more than its weapon's trash price


def picked_rivens_to_list(rivens):
    """The same for rivens (rivens_you_have's, with "rate" where it's known): "usual" is the weapon's trash price. A good roll or one in a build isn't ticked."""
    rows = []
    for n, r in enumerate(rivens):
        listed = {"price": r.get("price"), "qty": 1} if r.get("listed") or r.get("price") else None
        rows.append({"slug": f"riven {r.get('id') or n}", "name": r["name"], "of": {}, "own": 1, "spare": 1, "usual": (r.get("low") or {}).get("low"), "sold": 0,
                     "tick": not r.get("equipped") and r.get("rate") not in RIVEN_GOOD, "listed": listed, "riven": r})
    return rows


def _list_each(wanted, do, progress=None):
    """do(each one) -> why it was left alone, or None when it's up. The first real problem ends it, like your listing limit there.
    -> as market_change_listings"""
    done, left = [], []
    for n, c in enumerate(wanted):
        try:
            why = do(c)
        except MarketError as e:
            if e.kind not in ("refused", "local") or e.code == 429 or "limit" in str(e):
                return {"done": done, "left": left, "problem": e}
            why = str(e)
        if why is None:
            done.append(c)
        else:
            left.append((c, why))
        if progress:
            progress(n + 1, len(wanted))
    return {"done": done, "left": left, "problem": None}


def market_list_several(account, wanted, items, platform="pc", progress=None):
    """
    Put these up for sale, one by one: wanted = [{"slug", "of", "what": "new", "to": the price, "qty"}]. One that's up already, hidden or not, is left alone.
    The first real problem ends it. -> as market_change_listings
    """
    try:
        orders = market_orders(account, platform)
    except MarketError as e:
        return {"done": [], "left": [], "problem": e}

    def put_up(c):
        item = items.get(c["slug"])
        if item is None:
            return "warframe.market doesn't have it"
        if market_order_of(orders, item, c["of"]) is not None:
            return "it's listed already"
        market_list_item(account, item, c["to"], c["qty"], c["of"], True, platform)
        return None
    return _list_each(wanted, put_up, progress)


def market_list_rivens(account, wanted, _items=None, platform="pc", progress=None):
    """The same for rivens, each with "riven" (rivens_you_have's). Always a normal sale at that price, never an auction."""
    try:
        weapons, up = market_riven_weapons(platform), market_rivens(account, platform)
    except MarketError as e:
        return {"done": [], "left": [], "problem": e}

    def put_up(c):
        riven = market_riven(c["riven"], weapons)
        if market_riven_of(up, riven) is not None:
            return "it's listed already"
        _listing, direct = market_list_riven(account, riven, c["to"], platform)
        return None if direct else "it's up already, but as an auction instead of a normal sale. Check it on your profile there"
    return _list_each(wanted, put_up, progress)


# ----- rivens

# a stat as _riven_stat names it: warframe.market's name for it (its /v2/riven/attributes, 2026-12-23)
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


def riven_number(stat, rank):
    """The number a stat shows in the game at this rank (your saved ones are at R8): 131.6, -48.2, or 1.42 for a faction. None if not known."""
    m = re.match(r"(x|[+-])(\d+(?:\.\d+)?)", stat["text"])
    if not m:
        return None
    n, part = float(m[2]), (rank + 1) / (RIVEN_MAX_RANK + 1)
    return round(1 + (n - 1) * part, 2) if m[1] == "x" else round(n * part * (-1 if m[1] == "-" else 1), 1)


def riven_at(stat, rank):
    """'+14.6% Crit Chance': a stat as the game shows it at this rank."""
    n = riven_number(stat, rank)
    if n is None:
        return stat["text"]
    return re.sub(r"^(?:x|[+-])\d+(?:\.\d+)?", f"x{n:.2f}" if stat["text"][0] == "x" else f"{n:+.1f}", stat["text"])


def market_riven(r, weapons):
    """One of your rivens (rivens_you_have) as warframe.market wants it. weapons: its /riven/weapons. Raises MarketError when
    something about it isn't known, rather than listing a riven that isn't yours."""
    names = {riven_slug(x) for x in (r["weapon"], re.sub(r"\s*\(.*\)$", "", r["weapon"]))}
    exact = next((w for w in weapons if w.get("slug") and riven_slug(r["weapon"]) in (riven_slug(w["slug"]), riven_slug(name_of(w)))), None)
    weapon = exact or next((w for w in weapons if w.get("slug") and (w.get("gameRef") == r.get("path") or riven_slug(name_of(w)) in names)), None)
    suffix = r["name"][len(r["weapon"]):].strip().lower() if r["name"].startswith(r["weapon"]) else ""
    stats = [(x, True) for x in r["pos"]] + [(x, False) for x in r["neg"]]
    values = [{"url_name": _WFM_STATS.get(x["stat"]), "positive": good, "value": riven_number(x, r["rank"])} for x, good in stats]
    odd = next((x["stat"] for (x, _), v in zip(stats, values) if v["url_name"] is None or v["value"] is None), None)
    lacks = "its weapon" if not weapon else f"the stat {odd}" if odd else "its name" if not suffix else \
        "its polarity" if not r.get("polarity") else "" if r.get("mr") else "the mastery rank it needs"
    if lacks:
        raise MarketError("local", f"Reliquary isn't sure about {lacks}, so it can't list this riven. List it on warframe.market instead.")
    return {"type": "riven", "weapon_url_name": weapon["slug"], "name": suffix, "mastery_level": r["mr"], "re_rolls": r["rolls"],
            "polarity": r["polarity"].lower(), "mod_rank": r["rank"], "attributes": values}


def market_riven_weapons(platform="pc"):
    got = (get("/riven/weapons", platform) or {}).get("data")
    if not got:
        raise MarketError("offline", "Couldn't get the riven weapons from warframe.market. Try again in a bit.")
    return got


def market_slug(account, platform="pc"):
    """Your profile's own address on warframe.market: 'tenno-1234' for 'tenno'. With the name it answers with a redirect to this one, or it
    could be somebody else's: 'tenno' can be another player's address."""
    if not account.slug:
        me = _market_ask(account, "GET", "/me", platform=platform)
        account.slug = str(me.get("slug") or "") if isinstance(me, dict) else ""
    if not account.slug:                                         # it says so in that redirect too
        try:
            _market_ask(account, "GET", f"/profile/{urllib.parse.quote(account.name, safe='')}/auctions", platform=platform, v1=True)
        except MarketError as e:
            to = re.fullmatch(re.escape(API_V1) + r"/profile/([^/?#]+)/auctions", e.moved)
            if not to:
                raise
            account.slug = urllib.parse.unquote(to[1])
    if not account.slug:
        raise MarketError("offline", "warframe.market didn't say where your profile is, so Reliquary can't see which rivens you have up.")
    return account.slug


def market_rivens(account, platform="pc"):
    """Your open riven listings on warframe.market as they are now."""
    slug = urllib.parse.quote(market_slug(account, platform), safe="")
    got = _market_ask(account, "GET", f"/profile/{slug}/auctions", platform=platform, v1=True)
    if not isinstance(got, dict) or not isinstance(got.get("auctions"), list):
        raise MarketError("offline", "Reliquary didn't understand warframe.market's answer.")
    return [a for a in got["auctions"] if (a.get("item") or {}).get("type") == "riven" and not a.get("closed")]


def market_note_rivens(auctions, user, platform, weapons):
    """Your riven listings as market_rivens gave them, kept as fetch_my_rivens does."""
    _write_json(RIVENS_FILE, {"user": user.strip(), "platform": platform, "ts": time.time(),
                              "rivens": parse_rivens({"payload": {"auctions": auctions}}, _riven_names(weapons))})


def market_riven_of(auctions, riven):
    """Your listing of this riven (market_riven's), or None. Its stats' numbers don't count: someone may have typed them by hand."""
    same = ("weapon_url_name", "name", "mastery_level", "re_rolls")
    return next((a for a in auctions if all(str(a["item"].get(k)).lower() == str(riven[k]).lower() for k in same)), None)


def market_list_riven(account, riven, price, platform="pc"):
    """Put one riven up as a direct sale: a set price, no bidding. -> (the listing, is it really a direct sale)"""
    plat = _whole(price, WFM_PRICE_MOST, "The price")
    got = _market_ask(account, "POST", "/auctions/create", {
        "item": riven, "note": "", "starting_price": plat, "buyout_price": plat, "minimal_reputation": 0, "minimal_increment": 1,
        "private": False}, platform, v1=True)
    listing = (got.get("auction") or got.get("auctions")) if isinstance(got, dict) else None               # (clients expect either)
    if not isinstance(listing, dict) or not listing.get("id"):
        raise MarketError("unsure", "Reliquary didn't understand warframe.market's answer.")
    direct = listing.get("is_direct_sell")
    return listing, listing.get("starting_price") == listing.get("buyout_price") if direct is None else bool(direct)


# ----- your status there: in game, online, invisible
# Only their websocket sets it. What's known of that comes from the open-source clients wf-market (Rust) and tennoworth: sign in with the token, then
# status/set with how many seconds it's for (60 to 21,600). It stays that long after the connection closes, so nothing has to stay connected.
# Reading it needs no sign-in: it's on your public profile, where invisible looks like offline.
MARKET_SOCKET = "wss://ws.warframe.market/socket"
STATUS_NAMES = {"ingame": "In game", "online": "Online", "invisible": "Invisible", "offline": "Offline"}


def market_status(user, platform="pc"):
    """How others see you on warframe.market: "ingame", "online", "offline", or None if it couldn't be found out."""
    try:
        got = ((get(f"/user/{wfm_user_slug(user, platform)}", platform) or {}).get("data") or {}).get("status")
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as e:
        logger.info("warframe.market status not looked up: %s", type(e).__name__)
        return None
    return got if got in STATUS_NAMES else None


class _Socket:
    """Just enough of a websocket (RFC 6455) to send warframe.market a few messages and read what it says. Only ever to MARKET_SOCKET, its certificate
    checked like open_url does."""
    MOST = 2_000_000                                             # bytes in one message

    def __init__(self, url, timeout=15):
        import base64, hashlib, socket
        at = urllib.parse.urlsplit(url)
        if at.scheme != "wss" or at.hostname != "ws.warframe.market":
            raise MarketError("local", "That isn't warframe.market's address.")

        def connect(context):
            raw = socket.create_connection((at.hostname, at.port or 443), timeout)
            try:
                return context.wrap_socket(raw, server_hostname=at.hostname)
            except BaseException:
                raw.close()
                raise
        try:
            self.sock = connect(ssl.create_default_context())
        except ssl.SSLCertVerificationError:
            if not hasattr(ssl, "enum_certificates"):
                raise
            self.sock = connect(_roots_only())
        try:
            self.file, self.until, key = self.sock.makefile("rb"), time.time() + 2 * timeout, base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET {at.path} HTTP/1.1\r\nHost: {at.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                               f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: wfm\r\nUser-Agent: {user_agent('https' + url[3:])}\r\n\r\n").encode("ascii"))
            code = (self.file.readline(2000).split() + [b"", b""])[1]
            headers = {}
            while (line := self.file.readline(8000).strip()):
                name, _, value = line.partition(b":")
                headers[name.strip().lower()] = value.strip()
            right = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            if code != b"101" or headers.get(b"sec-websocket-accept") != right:
                code = int(code) if code.isdigit() else 0
                logger.info("warframe.market account: status connection -> HTTP %s", code)
                raise MarketError("offline" if code in (0, 429) or code >= 500 else "refused", f"warframe.market didn't let Reliquary connect (HTTP {code}).", code)
        except BaseException:
            self.close()
            raise

    def send(self, data, kind=1):
        """One message (kind 1: text). What we send is masked, as it has to be."""
        n, mask = len(data), os.urandom(4)
        size = bytes([128 | n]) if n < 126 else b"\xfe" + n.to_bytes(2, "big") if n < 65536 else b"\xff" + n.to_bytes(8, "big")
        self.sock.sendall(bytes([128 | kind]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n):
        if time.time() > self.until:
            raise TimeoutError("too long")
        got = self.file.read(n)
        if len(got or b"") < n:
            raise ConnectionError("closed")
        return got

    def read(self):
        """The next text message. Answers a ping on the way."""
        out = b""
        while True:
            first, size = self._read(2)
            size = size & 127
            size = int.from_bytes(self._read(2 if size == 126 else 8), "big") if size > 125 else size
            if size + len(out) > self.MOST:
                raise ConnectionError("too much")
            data, kind = self._read(size) if size else b"", first & 15
            if kind == 8:
                raise ConnectionError("closed")
            if kind == 9:
                self.send(data, 10)
            elif kind < 3:
                out += data
                if first & 128:
                    return out.decode("utf-8", "replace")

    def close(self):
        for do in (lambda: self.send(b"\x03\xe8", 8), lambda: self.file.close(), lambda: self.sock.close()):
            try:
                do()
            except (OSError, AttributeError, ValueError):
                pass


def market_set_status(account, status, seconds=None):
    """Show you as "ingame", "online" or "invisible" on warframe.market. seconds: how long, 60 to 21,600 (None: it's up to the site).
    Invisible is always sent for a minute: without a time, the site keeps the timer of the status before it ("Invisible, expires in 58 minutes").
    When the minute is over you stay invisible, just without a timer."""
    if account is None:
        raise MarketError("login", "Sign in to warframe.market first.")
    if status not in ("ingame", "online", "invisible"):
        raise MarketError("local", "Reliquary doesn't know that status.")
    if status == "invisible":
        seconds = 60
    steps = [("auth/signIn", {"token": account._token}), ("status/set", {"status": status, **({"duration": max(60, min(21_600, int(seconds)))} if seconds else {})})]
    sock, at = None, ""
    try:
        sock = _Socket(MARKET_SOCKET)
        for at, payload in steps:
            name = os.urandom(6).hex()[:11]
            sock.send(json.dumps({"route": f"@wfm|cmd/{at}", "payload": payload, "id": name}).encode())
            while True:                                          # (other news comes in between)
                try:
                    reply = json.loads(sock.read())
                except ValueError:
                    continue
                route, _, how = str(reply.get("route") if isinstance(reply, dict) else "").partition(f"cmd/{at}")[2].partition(":")
                if how and not route:
                    break
            if how != "ok":
                got = reply.get("payload")
                why = _market_why(got if isinstance(got, dict) and "error" in got else {"error": got})
                logger.info("warframe.market account: %s -> %s", at, how if re.fullmatch(r"\w{1,20}", how, re.A) else "?")
                if at == "auth/signIn":
                    raise MarketError("login", "warframe.market wants you to sign in again.", 401)
                raise MarketError("refused", "warframe.market wouldn't change your status" + (f": {why}." if why else "."))
    except (OSError, ValueError) as e:                           # (ssl's and socket's errors are OSErrors too)
        logger.info("warframe.market account: status, %s: %s", at or "no connection", type(e).__name__)
        raise MarketError("offline", "The connection to warframe.market isn't safe (its certificate can't be checked), so nothing was sent."
                          if isinstance(e, ssl.SSLCertVerificationError) else "Couldn't change your status, warframe.market didn't answer.") from None
    finally:
        if sock:
            sock.close()
    logger.info("warframe.market account: status %s ok", status)


class StatusKeeper:
    """Keeps you in game on warframe.market while Warframe runs, if you turned that on: AlecaFrame does it too, so this only sets it when nobody did. Each
    time it's for STAYS seconds and set again halfway, so it runs out by itself soon after Reliquary or the game closes."""
    STAYS, LOOK = 600, 300                                       # LOOK: how often it looks

    def __init__(self):
        self.until = self.next = self.fails = 0                  # (until: how long the one from here lasts)
        self.alone = False                                       # leave it: you picked something else yourself, until the game starts again

    def picked(self, status, seconds, now):
        """You picked one yourself: that goes first."""
        self.alone, self.until, self.next = status != "ingame", 0, now + (seconds or 0)

    def step(self, running, now, look, send):
        """Once a minute. running: is the game open. look() -> the status now, send(status, seconds). -> what it is, None: it didn't look."""
        if not running:
            ours, self.alone, self.fails = self.until, False, 0
            if ours:
                self.until = self.next = 0
            if ours > now + 60:
                send("ingame", 60)                               # (the shortest there is: over in a minute)
            return None
        if self.alone or now < self.next:
            return None
        try:
            status = look()
            if status is None:
                raise MarketError("offline", "Couldn't look up your status.")
            if status != "ingame" and self.until > now + 30:     # it should have been: you or something else changed it
                self.alone, self.until = True, 0
                return status
            if status != "ingame" or self.until:
                send("ingame", self.STAYS)
                status, self.until = "ingame", now + self.STAYS
            self.next, self.fails = now + self.LOOK, 0
            return status
        except MarketError:
            self.fails += 1
            self.next = now + min(3600, self.LOOK * 2 ** self.fails)
            raise


def game_running():
    """Is Warframe open on this PC? (The game itself, its launcher doesn't count.)"""
    from ctypes import wintypes as wt
    if not hasattr(ctypes, "WinDLL"):
        return False

    class Process(ctypes.Structure):                             # PROCESSENTRY32W
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
    k = ctypes.WinDLL("kernel32")
    k.CreateToolhelp32Snapshot.argtypes, k.CreateToolhelp32Snapshot.restype = [wt.DWORD, wt.DWORD], wt.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(Process)]
    k.CloseHandle.argtypes = [wt.HANDLE]
    snap = k.CreateToolhelp32Snapshot(2, 0)                      # TH32CS_SNAPPROCESS
    if snap in (None, wt.HANDLE(-1).value):
        return False
    try:
        p = Process(dwSize=ctypes.sizeof(Process))
        more = k.Process32FirstW(snap, ctypes.byref(p))
        while more:
            if p.szExeFile.lower() in ("warframe.x64.exe", "warframe.exe"):
                return True
            more = k.Process32NextW(snap, ctypes.byref(p))
        return False
    finally:
        k.CloseHandle(snap)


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
    "WeaponMeleeHeavyAttackDamageMod": ("tori", "bo", "% Heavy Attack Damage", 0.0133),
    "WeaponMeleeHeavyAttackChargeMod": ("uti", "tia", "% Heavy Wind Up Speed", 0.0133),
    "WeaponMeleeParryAngleMod": ("defi", "so", "# Parry Angle", 0.009),              # (#: a percentage the game shows without its %)
    "WeaponMeleeSlamDamageMod": ("proci", "lam", "% Slam Damage", 0.0133),
}


# these have names of their own on a melee riven; on a Zaw's they're all called like the extra combo chance (DE's export, December 2026)
_RIVEN_ZAW = {tag: ("laci", "nus") for tag in ("WeaponMeleeHeavyAttackDamageMod", "WeaponMeleeHeavyAttackChargeMod", "WeaponMeleeParryAngleMod", "WeaponMeleeSlamDamageMod")}


def _riven_parts():
    """[(tag, front, end, stat)]: every name a stat can have in a riven's name."""
    return [(tag, *names, _RIVEN_STATS[tag][2].partition(" ")[2]) for table in (_RIVEN_STATS, _RIVEN_ZAW) for tag, names in ((t, v[:2]) for t, v in table.items())]


def _riven_suffix(buffs, kind=""):
    """The stat part of a riven's name: 'crita-acrican' (3 positives) / 'satitis' (2), highest roll first."""
    zaw = _RIVEN_ZAW if kind == "Zaw" else {}
    parts = [zaw.get(b["Tag"]) or _RIVEN_STATS[b["Tag"]][:2] for b in sorted(buffs, key=lambda b: -b["Value"]) if b.get("Tag") in _RIVEN_STATS]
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


def riven_zones():
    """[(grade, where it starts, where it ends)], the worst first: 0 is the worst a stat can roll, 1 the best."""
    steps = [(-10, "F"), *reversed(_RIVEN_GRADES), (10, "")]
    return [(grade, (low + 10) / 20, (high + 10) / 20) for (low, grade), (high, _g) in zip(steps, steps[1:])]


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
    number = f"x{1 + x:.2f}" if unit == "x" else f"{x * 100 if unit in ('%', '#') else x:+.1f}{unit.strip('#')}"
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
        name = riven_name(weapon, _riven_suffix(buffs, kind))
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


# Rivens you don't have anymore, with their stats: AlecaFrame's trades only have a riven's name, which says its positives

RIVENS_GONE_FILE = os.path.join(HERE, "reliquary_my_gone_rivens.json")      # it can't be made again
RIVENS_GONE_MOST = 2000
RIVENS_GONE_NEAR = 7 * DAY   # a sale and the sync that missed the riven are at most this far apart


def note_gone_rivens(rivens, ts):
    """Keep the rivens you had at the last sync that aren't in `rivens`, the ones you have at ts: sold, given away or dissolved."""
    have = {r.get("id") for r in rivens}
    gone = [r for r in _read_json(MY_ITEMS_FILE, {}).get("rivens") or [] if r.get("id") and r["id"] not in have and "pos" in r]         # (an old version saved them without stats)
    if not have or not gone:                             # (no rivens at all: more likely it couldn't read them)
        return
    keep = ("id", "weapon", "name", "type", "rank", "rolls", "mr", "pos", "neg")
    try:
        with _file_lock:
            saved = _read_json(RIVENS_GONE_FILE, {}, sure=True).get("rivens") or []
            known = {r["id"] for r in saved}
            saved += [{"ts": ts, **{k: r.get(k) for k in keep}} for r in gone if r["id"] not in known]
            _write_json(RIVENS_GONE_FILE, {"rivens": saved[-RIVENS_GONE_MOST:]})
    except OSError as e:
        logger.warning("rivens that are gone not saved: %s", e)


@lru_cache(maxsize=1 << 12)
def riven_name_stats(name, melee=False):
    """The positives in a riven's name, highest roll first: 'Crita-acrican' -> ('Crit Chance', 'Crit Damage', 'Multishot'). Two stats share a name here and there:
    then it's both ('Ammo Efficiency / Holstered Reload/s'). () when it isn't one."""
    first, last = {}, {}
    for _tag, pre, suf, stat in _riven_parts():
        stat = "Attack Speed" if melee and stat == "Fire Rate" else stat
        for said, names in ((pre, first), (suf, last)):
            if said and stat not in names.setdefault(said, []):
                names[said].append(stat)
    any_of = lambda names: "|".join(sorted(names, key=len, reverse=True))
    m = re.fullmatch(rf"(?:({any_of(first)})-)?({any_of(first)})({any_of(last)})", name.strip().lower())
    if not m:
        return ()
    say = lambda stats: " / ".join(stats) if len(stats) < 3 else "Heavy attack or combo stat"
    return tuple(say(names[said]) for said, names in zip(m.groups(), (first, first, last)) if said)


def my_riven_sales(trades, since=None):
    """
    The rivens you sold for plat, the newest first: [{"ts", "weapon", "name", "type" ("": not known), "pos": its positives, "neg": its negatives, "rolls" (both None: not
    known), "price": its share of the plat, "with": what else was in the trade, as many things, 0 = only this one, "trash": the weapon's trash price then or None}].
    trades: load_stats'. A riven's name has its positives; the rest is known for the ones that were in your inventory since 2.54 (note_gone_rivens).
    """
    gone = {}
    for r in _read_json(RIVENS_GONE_FILE, {}).get("rivens") or []:
        gone.setdefault((r["name"] or "").lower(), []).append(r)
    items = _read_json(MY_ITEMS_FILE, {})
    saved, synced = items.get("rivens") or [], items.get("ts") or 0
    for r in (r for r in saved if "pos" in r):           # sold after the last sync: still in there
        gone.setdefault((r["name"] or "").lower(), []).append({**r, "ts": None})
    kinds = {_fold(w): k for w, k in ((_read_json(RIVEN_KINDS_FILE, {}).get("weapons") or {}).items())}
    kinds.update({_fold(r["weapon"]): r["type"] for r in saved})
    out, used = [], set()
    for t in trades:
        if not t["plat_in"] or since is not None and t["ts"] < since:
            continue
        ayatan = lambda path: "/FusionTreasures/" in path        # (a present: it doesn't count)
        gave = [(path, n) for path, n in t["gave"] if path != PLAT_PATH and not ayatan(path)]
        things = sum(n for _p, n in gave)
        others = things - 1 + sum(n for path, n in t["got"] if path != PLAT_PATH)
        for path, n in gave:
            if not path.startswith(AF_RIVEN):
                continue
            weapon, _, word = path[len(AF_RIVEN):].partition("/")
            for _ in range(n):
                was = next(  # (its stats, when it was still there at a sync)
                    (r for r in gone.get(f"{weapon} {word}".lower(), []) if id(r) not in used and (t["ts"] > synced if r["ts"] is None else -DAY < r["ts"] - t["ts"] < RIVENS_GONE_NEAR)), None)
                used.add(id(was))
                kind = was["type"] if was else kinds.get(_fold(weapon), "")
                past = [plat for d, plat in riven_history(riven_slug(weapon))["trash"] if 0 <= t["ts"] // DAY - d <= 7]
                out.append({"ts": t["ts"], "weapon": weapon, "name": f"{weapon} {word}", "type": kind,
                            "pos": tuple(x["stat"] for x in was["pos"]) if was else riven_name_stats(word, kind in ("Melee", "Zaw")),
                            "neg": tuple(x["stat"] for x in was["neg"]) if was else None, "rolls": was["rolls"] if was else None,
                            "price": round(t["plat_in"] / things), "with": others, "trash": past[-1] if past else None})
    return sorted(out, key=lambda r: -r["ts"])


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


# ---------- which rolls are good: a public Google Sheet players keep ----------
# Per weapon the positives to look for, slot by slot, and the negatives that do no harm. It's its makers' work, so none of it is in
# this repository or in a release: what's needed of the first tab is picked out on the user's PC, when they ask for it
# (update_riven_sheet), and kept there. Who made it comes from the sheet too (sheet_by).
# A guide, not a verdict: plenty of good combinations aren't in it. So a roll it doesn't have is "Unclear", never bad for that.

RIVEN_SHEET_PAGE = "https://docs.google.com/spreadsheets/d/1OQGKpWXeoPaN0Cy7mTvVZMRcwvZXgIC3EO1AIRAkwDg"
RIVEN_SHEET_URL = RIVEN_SHEET_PAGE + "/gviz/tq?tqx=out:csv&headers=0&gid=0"
RIVEN_SHEET_FILE = os.path.join(HERE, "reliquary_riven_sheet.json")
RIVEN_SHEET2_PAGE = "https://docs.google.com/spreadsheets/d/1zbaeJBuBn44cbVKzJins_E3hTDpnmvOk8heYN-G8yy8"     # another one: only shown,
RIVEN_SHEET2_URL = RIVEN_SHEET2_PAGE + "/gviz/tq?tqx=out:csv&headers=0&sheet="                                 # it doesn't rate anything
RIVEN_SHEET2_TABS = ("primary", "secondary", "melee", "archgun", "robotic")
RIVEN_SHEET_LEAST = 200        # weapons it must have to be believed (it had 429 on 2026-12-23)
RIVEN_RANKS = ["God", "Top", "Good", "Decent", "Unclear", "Trash?"]      # best first; "" = nothing to go by for the weapon
RIVEN_MY_ROLLS_FILE = os.path.join(HERE, "reliquary_my_riven_rolls.json")       # rolls you added (an update of the sheet doesn't touch it)
RIVEN_MY_NEGS_FILE = os.path.join(HERE, "reliquary_my_riven_negs.json")         # negatives you called harmless on a weapon: {weapon: [stats]}
RIVEN_BUILDS_FILE = os.path.join(HERE, "reliquary_riven_builds.json")           # rolls per build with their damage, put there by hand
RIVEN_BUILDS_BY = "Best in Slots"        # the Discord they come from, named and linked wherever they show (its staff asked for the credit)
RIVEN_BUILDS_PAGE = "https://discord.gg/bestinslots"
RIVEN_BUILD_RANKS = ((0.97, "God"), (0.90, "Top"), (0.80, "Good"), (0, "Decent"))       # at least this much of a build's best damage
RIVEN_BUILD_LEAST = 0.5        # a file of theirs has every mix there is: rolls that add less than this much of what the best one adds aren't kept
RIVEN_FINE_NEG = ("Impact", "Puncture", "Slash", "Zoom")     # less impact, puncture or slash even helps: more of the other statuses
RIVEN_MY_RANKS = RIVEN_RANKS[:4]                                                # what a roll of yours can count as
_SHEET_STATS = {
    "MS": "Multishot", "DMG": "Damage", "CC": "Crit Chance", "CD": "Crit Damage", "WPC": "Weak Point Crit Chance",
    "WPD": "Weak Point Damage", "SDMG": "Status Damage", "SC": "Status Chance", "SD": "Status Duration", "FR": "Fire Rate",
    "AS": "Attack Speed", "RNG": "Range", "PT": "Punch Through", "RLS": "Reload Speed", "HDMG": "Heavy Attack Damage",
    "WUP": "Heavy Wind Up Speed", "SLAM": "Slam Damage", "IC": "Initial Combo", "CCC": "Extra Combo Chance",
    "FIN": "Finisher Damage", "SLIDE": "Slide Crit Chance", "PARRY": "Parry Angle", "TOX": "Toxin", "ELEC": "Electricity",
    "HEAT": "Heat", "COLD": "Cold", "COR": "Corrosive", "VIR": "Viral", "VIRAL": "Viral", "GAS": "Gas", "BLAST": "Blast",
    "RAD": "Radiation", "MAG": "Magnetic", "IMP": "Impact", "PUNC": "Puncture", "SL": "Slash", "MC": "Magazine",
    "PFS": "Projectile Speed", "REC": "Recoil", "Z": "Zoom", "AMMO": "Ammo Max", "DTG": "Grineer", "DTC": "Corpus",
    "DTI": "Infested", "BANE": "Any faction", "EFF": "Ammo Efficiency", "ANY": "Anything", "NONE": "Nothing"}
# positives that rarely help any weapon (one the sheet does want on this weapon never counts as one of these)
_RIVEN_FILLER = {"Zoom", "Recoil", "Ammo Max", "Projectile Speed", "Status Duration", "Impact", "Puncture", "Finisher Damage",
                 "Slide Crit Chance", "Slam Damage", "Parry Angle", "Holstered Reload/s"}
# what the second sheet calls otherwise
_SHEET2_STATS = {**_SHEET_STATS, "CORRO": "Corrosive", "WEAKDMG": "Weak Point Damage", "ZOOM": "Zoom", "SLASH": "Slash", "RECOIL": "Recoil",
                 "RANGE": "Range", "MAG": "Magazine", "AEFF": "Ammo Efficiency", "EFF": "Heavy Attack Efficiency", "SLAMDAM": "Slam Damage",
                 "DTO": "Orokin", "DTS": "Scaldra", "DTT": "Techrot", "ELEMENT": "Any element"}
_SHORT_STATS = {**{stat: word for word, stat in reversed(_SHEET_STATS.items())}, "Heavy Attack Efficiency": "EFF", "Any element": "ELEMENT", "Orokin": "DTO", "Scaldra": "DTS", "Techrot": "DTT"}
_SHEET_TOKEN = re.compile(r"(>+)|([A-Za-z]+)\**\s*(?:\(([^)]*)\))?")


def riven_short(stat):
    """A stat the way the sheet writes it: 'MS' for Multishot. d, Dec 26: "For example MS>CD FR CC/SD"."""
    return _SHORT_STATS.get(stat, stat)


def sheet_cell(text, melee=False):
    """
    A cell of the sheet, 'CD > ELEC(infl) / FR', as steps of equally good stats, best first:
    [[("Crit Damage", "")], [("Electricity", "infl"), ("Fire Rate", "")]]. Raises KeyError for an abbreviation not known here.
    """
    steps = [[]]
    for more, word, extra in _SHEET_TOKEN.findall(text):
        if more:
            steps.append([])
            continue
        stat = "Heavy Attack Efficiency" if melee and word.upper() == "EFF" else _SHEET_STATS[word.upper()]
        steps[-1].append((stat, extra.lower() if extra.lower() in ("infl", "inc") else ""))
    return [s for s in steps if s]


def parse_riven_sheet(text):
    """
    The sheet's first tab (CSV) -> {weapon: [{"pos": ['MS', 'CD', 'VIR > FR'], "neg": 'Z > REC', "note": '...'}]}, a row per kind of
    roll. A row without negatives has those of the row above. Raises ValueError when it doesn't look like the sheet any more.
    """
    rows = list(csv.reader(io.StringIO(text)))
    head = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Name"
                 and any(c.strip().startswith("Positives") for c in r)), None)
    if head is None:
        raise ValueError("the sheet doesn't have a row with Name and Positives anymore")
    place = {c.strip().split(" ")[0].lower(): i for i, c in enumerate(rows[head]) if c.strip()}
    if not {"positives", "negatives", "notes"} <= set(place):
        raise ValueError("the sheet's columns changed")
    first, neg, note = place["positives"], place["negatives"], place["notes"]
    out, rolls, odd, cells = {}, None, 0, 0
    for r in rows[head + 1:]:
        r = [c.strip() for c in r] + [""] * (note + 1 - len(r))
        named = re.match(r"\[(.+?)\]\s*(\(Melee\))?", r[0])
        if named:
            rolls = out.setdefault(" ".join(filter(None, named.groups())), [])
        if rolls is None:
            continue
        pos, says = [c for c in r[first:neg] if c], " ".join(filter(None, r[note:]))
        if pos:
            for c in pos + [r[neg]]:
                cells += 1
                try:
                    sheet_cell(c)
                except KeyError as e:
                    odd += 1
                    logger.warning("riven sheet: %s has %s, not known here", r[0] or "a row", e)
                    break
            else:
                rolls.append({"pos": pos, "neg": r[neg] or (rolls[-1]["neg"] if rolls else ""), "note": says})
        elif rolls and says:                              # the note goes on
            rolls[-1]["note"] = f"{rolls[-1]['note']} {says}".strip()
    # two cells for one list, spread over both rows: the second goes on where the first stops
    for rolls in out.values():
        if len(rolls) == 2 and rolls[1]["neg"].startswith("SLIDE") and re.search(r"IMP|PUNC", rolls[0]["neg"]) \
                and "SLIDE" not in rolls[0]["neg"]:
            rolls[0]["neg"] = rolls[1]["neg"] = f"{rolls[0]['neg']} > {rolls[1]['neg']}"
    out = {w: rolls for w, rolls in out.items() if rolls}
    if len(out) < RIVEN_SHEET_LEAST or odd > cells / 20:
        raise ValueError(f"can't read the sheet anymore: {len(out)} weapons, {odd} odd rows")
    return out


def sheet_by(text):
    """The sheet's own line about who made it ('By ...', above the table), or ''."""
    top = itertools.islice(csv.reader(io.StringIO(text)), 5)
    return next((c.strip() for r in top for c in r if re.match(r"\s*by\s", c, re.I)), "")


def parse_second_sheet(tabs):
    """
    The second sheet's tabs (CSV) -> {weapon: {"rolls": [[['Crit Damage'], ['Multishot', 'Damage']]], "neg": ['Zoom']}}: per roll its groups
    of stats, "CD MS/DMG or CC FR" being two rolls. Raises ValueError when it doesn't look like the sheet any more.
    """
    names = lambda cell: [_SHEET2_STATS[w.upper()] for w in cell.split("/") if w.strip()]
    out, odd = {}, 0
    for text in tabs:
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text))]
        head = rows[0] if rows else []
        neg = next((i for i, c in enumerate(head) if c.upper().startswith("NEGATIVE")), None)
        if neg is None or len(head) < 2 or not head[1].upper().startswith("POSITIVE"):
            raise ValueError("the second sheet's columns changed")
        here = {}
        for r in rows[1:]:
            if len(r) <= neg or not r[0] or not r[1]:
                continue
            try:
                here[r[0]] = {"rolls": [[g for g in map(names, roll.split()) if g] for roll in re.split(r"\s+or\s+", r[1])],
                              "neg": names(r[neg].replace(" ", ""))}
            except KeyError as e:
                odd += 1
                logger.warning("second riven sheet: %s has %s, not known here", r[0], e)
        out.update({f"{w} (Melee)" if w in out else w: x for w, x in here.items()})        # (Vinquibus is a gun and a melee)
    if len(out) < RIVEN_SHEET_LEAST or odd > len(out) / 20:
        raise ValueError(f"can't read the second sheet anymore: {len(out)} weapons, {odd} odd rows")
    return out


def _read_second_sheet():
    """{"by": who made it, as its first tab says, "weapons": parse_second_sheet's}."""
    get = lambda tab: http_bytes(RIVEN_SHEET2_URL + tab).decode("utf-8", "replace")
    weapons = parse_second_sheet([get(tab) for tab in RIVEN_SHEET2_TABS])
    by = re.search(r"\bby:\s*([^\",\r\n]{1,40})", get("INFO"))
    return {"by": by[1].strip() if by else "", "weapons": weapons}


def update_riven_sheet():
    """Read both sheets from Google and keep what's needed of them. What was saved stays when that fails; without the second, the first is
    still new. Returns the number of weapons in the first."""
    text = http_bytes(RIVEN_SHEET_URL).decode("utf-8", "replace")
    weapons, now = parse_riven_sheet(text), time.time()
    try:
        second = {"ts": now, **_read_second_sheet()}
    except Exception as e:  # noqa: BLE001 - it's an extra
        logger.warning("second riven sheet: %s", e)
        second = load_riven_sheet().get("second") or {}
    _write_json(RIVEN_SHEET_FILE, {"ts": now, "by": sheet_by(text), "weapons": weapons, "second": second})
    logger.info("riven sheets: %d and %d weapons", len(weapons), len(second.get("weapons") or {}))
    return len(weapons)


def load_riven_sheet():
    """{"ts", "by", "weapons", "second": {"ts", "by", "weapons"}} as update_riven_sheet saved it, {} without it."""
    saved = _read_json(RIVEN_SHEET_FILE, {})
    return saved if isinstance(saved, dict) and isinstance(saved.get("weapons"), dict) else {}


def _sheet_name(weapon, names):
    """What a sheet calls the weapon, one of `names`, or None: 'Kuva Hek' may be just 'Hek' there."""
    names, key = {_fold(n): n for n in names}, _fold(weapon)
    if key not in names:                                  # 'Dark Split-Sword (Dual Swords)'
        key = _fold(re.sub(r"\s*\(.*\)$", "", weapon))
    bare = lambda k: re.sub(r"^(?:kuva|tenet|coda|mk1)|(?:prime|vandal|wraith)$", "", k)
    return names.get(key) or names.get(bare(key)) or next((n for k, n in names.items() if bare(k) == key), None)


def second_rolls(weapon, sheet):
    """
    The second sheet's rolls for a weapon, in sheet_rolls' shape, [] without any. A roll's "two": that slot has to give two of its stats
    ('CD MS/DMG/FR' = Crit Damage and two of the others). The harmless negatives are on the last one, they go for all.
    """
    try:
        weapons = sheet["second"]["weapons"]
        got = weapons[_sheet_name(weapon, weapons)]
        flat = lambda stats: [[(str(s), "") for s in stats]] if stats else []
        out = [{"pos": [flat(g) for g in groups], "neg": [], "note": "", "any": len(groups) == 1,
                "two": 1 if len(groups) == 2 and len(groups[0]) == 1 and len(groups[1]) > 1 else None} for groups in got["rolls"] if groups]
        if out:
            out[-1]["neg"] = flat(got["neg"])
        return out
    except (KeyError, TypeError, AttributeError):         # not read yet, or not on it
        return []


def sheet_rolls(weapon, kind, sheet):
    """
    The sheet's rolls for a weapon: [{"pos": [steps of slot 1, 2, 3], "neg": steps, "note"}], as sheet_cell gives steps. [] if it isn't
    in there. sheet: load_riven_sheet's.
    """
    name = _sheet_name(weapon, (sheet or {}).get("weapons") or {})
    melee, out = kind in ("Melee", "Zaw"), []
    for r in sheet["weapons"][name] if name else ():
        slots = [sheet_cell(c, melee) for c in r["pos"]]
        # one list for all of it (Latron): any three of those
        out.append({"pos": slots * 3 if len(slots) == 1 else slots, "neg": sheet_cell(r["neg"], melee), "note": r["note"],
                    "any": len(slots) == 1})
    return out


def riven_stat_names(kind):
    """The stats a riven for this kind of weapon can have, sorted."""
    melee, names = kind in ("Melee", "Zaw"), set()
    guns = {"Projectile Speed", "Punch Through", "Recoil", "Weak Point Damage", "Weak Point Crit Chance", "Ammo Efficiency", "Holstered Reload/s"}
    for tag, (_pre, _suf, label, base) in _RIVEN_STATS.items():
        name, only_melee = label.partition(" ")[2], re.search(r"Melee(?!Faction)|Combo|SlideAttack", tag)
        if (name not in guns and not (isinstance(base, dict) and "Melee" not in base)) if melee else not only_melee:
            names.add("Attack Speed" if melee and name == "Fire Rate" else name)
        elif melee and name == "Damage":
            names.add(name)
    return sorted(names)


def load_my_rolls():
    """The rolls you added: {weapon: [{"pos": [2 or 3 stats, the third can be "Anything"], "neg": [harmless ones, or "Anything"],
    "rank": what it counts as, "note"}]}."""
    saved = _read_json(RIVEN_MY_ROLLS_FILE, {})
    names = lambda x: isinstance(x, list) and all(isinstance(s, str) for s in x)
    good = lambda r: (isinstance(r, dict) and names(r.get("pos")) and len(r["pos"]) in (2, 3) and names(r.get("neg"))
                      and r.get("rank") in RIVEN_MY_RANKS)
    out = {w: [{"note": "", **r} for r in rolls if good(r)] for w, rolls in (saved.items() if isinstance(saved, dict) else ())
           if isinstance(rolls, list)}
    return {w: rolls for w, rolls in out.items() if rolls}


def save_my_rolls(weapon, rolls):
    """All the rolls you have for a weapon ([] = none any more). Raises OSError rather than writing over a file it can't read."""
    with _file_lock:
        saved = _read_json(RIVEN_MY_ROLLS_FILE, None if os.path.exists(RIVEN_MY_ROLLS_FILE) else {})
        if not isinstance(saved, dict):
            raise OSError(f"can't read {os.path.basename(RIVEN_MY_ROLLS_FILE)}, so it wasn't changed")
        saved = {w: r for w, r in saved.items() if _fold(w) != _fold(weapon)}
        _write_json(RIVEN_MY_ROLLS_FILE, {**saved, **({weapon: rolls} if rolls else {})})


RIVEN_NO_NEG = ("Heat", "Cold", "Electricity", "Toxin", "Blast", "Corrosive", "Gas", "Magnetic", "Radiation", "Viral")       # never a negative


def riven_neg_names(kind):
    """The negatives a riven for this kind of weapon can have, sorted."""
    return [s for s in riven_stat_names(kind) if s not in RIVEN_NO_NEG]


def load_my_negs():
    """The negatives you called harmless, each for one weapon only: {weapon: [stats]}."""
    saved = _read_json(RIVEN_MY_NEGS_FILE, {})
    out = {w: [s for s in stats if isinstance(s, str)] for w, stats in (saved.items() if isinstance(saved, dict) else ()) if isinstance(stats, list)}
    return {w: stats for w, stats in out.items() if stats}


def save_my_neg(weapon, neg, harmless):
    """That negative is harmless on the weapon, or not after all. Raises OSError rather than writing over a file it can't read."""
    with _file_lock:
        saved = _read_json(RIVEN_MY_NEGS_FILE, None if os.path.exists(RIVEN_MY_NEGS_FILE) else {}, sure=True)
        if not isinstance(saved, dict):
            raise OSError(f"can't read {os.path.basename(RIVEN_MY_NEGS_FILE)}, so it wasn't changed")
        was = next((stats for w, stats in saved.items() if _fold(w) == _fold(weapon)), None) or []
        stats = sorted({*was, neg} if harmless else {*was} - {neg})
        saved = {w: s for w, s in saved.items() if _fold(w) != _fold(weapon)}
        _write_json(RIVEN_MY_NEGS_FILE, {**saved, **({weapon: stats} if stats else {})})


def my_negs(weapon, sheet):
    """The negatives you called harmless on a weapon. sheet: riven_rolls'."""
    return frozenset(next((stats for w, stats in ((sheet or {}).get("fine") or {}).items() if _fold(w) == _fold(weapon)), ()))


def load_riven_builds():
    """{weapon: [{"name": 'fire, 12m', "general": do its rolls hold for the weapon in general, so they count for the rating (you said so), "neg": the negatives
    it was worked out with, "pick": the roll its makers highlight, {"pos": [the stats for a spot], "neg": stats} or None, "note": their notes (you add those two, they aren't in the file),
    "mods": the build itself, what read_mods gives, or None (you add that too), "file": what its file calls it (its name can be changed), "rolls": [{"pos": stats, "gain": how many % it adds to the build's damage}]}]}, best roll first."""
    saved = _read_json(RIVEN_BUILDS_FILE, {})
    out, words = {}, lambda x: [str(s) for s in x or ()]
    mods = lambda x: {"mods": [str(m) for m in x["mods"]], **{k: str(x.get(k) or "") for k in ("exilus", "arcane", "evolutions")}} if x and x.get("mods") else None
    pick = lambda x: {"pos": [words(slot) for slot in x["pos"] if slot], "neg": words(x.get("neg"))} if x and any(x["pos"]) else None
    try:
        for weapon, builds in saved["weapons"].items():
            out[weapon] = [{"name": str(b["name"]), "general": b.get("general") is True, "neg": words(b.get("neg")), "pick": pick(b.get("pick")), "note": str(b.get("note") or ""), "mods": mods(b.get("mods")), "file": str(b.get("file") or b["name"]),
                            "rolls": sorted(({"pos": [str(s) for s in x["pos"]], "gain": float(x["gain"])} for x in b["rolls"]),
                                            key=lambda x: -x["gain"])} for b in builds if b["rolls"]]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        if saved:
            logger.warning("riven builds can't be read: %r", e)
        return {}
    return {w: builds for w, builds in out.items() if builds}


_VARIANTS = {"kuva", "tenet", "coda", "mk1", "prisma", "mara", "synoid", "telos", "vaykor", "secura", "sancti", "rakta", "carmine", "dex"}


_NICKNAMES = {"dtox": "Dual Toxocyst", "dualtox": "Dual Toxocyst"}       # what their files call a weapon
_FILE_WORDS = {"roll", "rolls", "data", "copy", "riven", "rivens"}        # in a file's name, but not part of the build's
NO_BUILD_NAME = "Unnamed build"


def build_file_name(path, weapons):
    """What a build's file is about, by its name: 'phantasma_nonviral_splice v2 (1).csv' is ("Phantasma", "Nonviral splice", version), a higher version is newer. The weapon is what it starts with, or the longest one that's in
    there; words for a version of it stay with the build. (None, name, version) when no weapon is. weapons: names."""
    name = re.sub(r"\s*\(\d+\)$", "", os.path.splitext(re.split(r"[\\/]", path)[-1])[0].strip())
    version, known, found = (0, 0), {_fold(w): w for w in weapons}, []
    known = {**{_fold(nick): w for nick, w in _NICKNAMES.items() if w in weapons}, **known}
    words = re.findall(r"[^\s_-]+", re.sub(r"(?i)(?<![a-z])(ver(?:sion)?\.?|v)[\s_]+(?=\d)", r"\1", name))
    while len(words) > 1:
        m = re.fullmatch(r"[(\[]*(?:v(?:er(?:sion)?)?\.?(\d+(?:\.\d+)?)|(updated?|new|newest|latest|fixed|revised))[)\]]*", words[-1], re.I)
        if m:
            version = max(version, (float(m[1]), 0) if m[1] else (0, 1))
        elif words[-1].lower() not in _FILE_WORDS:
            break
        words.pop()
    first = next((k for k, w in enumerate(words) if _fold(w) not in _VARIANTS), 0)
    for a in range(len(words)):
        for b in range(a + 1, len(words) + 1):
            if (key := _fold("".join(words[a:b]))) in known:
                found.append((a <= first, len(key), -a, a, b, known[key]))
    if not found:
        return None, name, version
    *_, a, b, weapon = max(found)
    rest = " ".join(words[:a] + words[b:])
    return weapon, rest[:1].upper() + rest[1:] or NO_BUILD_NAME, version


def _build_stat(word, names):
    """A stat as their files write it ('Critical Chance', 'Cold Damage', 'Fire Rate/Attack Speed', 'Ammo Maximum'), as it's called here. names: riven_stat_names'.
    Raises ValueError for one it doesn't know."""
    for one in word.split("/"):
        said = re.sub(r"^damage to ", "", re.sub(r"\s+", " ", one.strip().lower())).replace("critical", "crit").replace("maximum", "max")
        for stat in names:
            if stat.lower() in (said, said.removesuffix(" damage"), said.removesuffix(" capacity"), said.removeprefix("weapon "), said.removeprefix("melee "), said.replace(" flight", "")):
                return stat
        if said == "additional combo count chance" and "Extra Combo Chance" in names:
            return "Extra Combo Chance"
    raise ValueError(f"it has a stat that isn't known here: {word.strip()[:40] or 'an empty one'}")


def parse_build_file(text, kind):
    """
    One of their files, a build with every mix of stats: {"neg", "rolls"} as load_riven_builds has them. The same stats are in there once for each mod the riven can replace: the best one
    counts. Raises ValueError with what's wrong, in words for the user. kind: the weapon's riven type.
    """
    rows = csv.DictReader(io.StringIO(text))
    if not {"positives", "dps_delta_percent"} <= set(rows.fieldnames or ()):
        raise ValueError("it isn't one of their roll files")
    names, best, negs = riven_stat_names(kind), {}, set()
    for row in rows:
        pos = tuple(sorted(_build_stat(s, names) for s in (row["positives"] or "").split("+")))
        try:
            gain = float((row["dps_delta_percent"] or "").strip().rstrip("%").replace(",", ""))
        except ValueError:
            gain = math.nan
        if not math.isfinite(gain):
            raise ValueError("a number in it can't be read")
        best[pos] = max(gain, best.get(pos, gain))
        if (row.get("negative_stat") or "").strip():
            neg = _build_stat(row["negative_stat"], names)
            negs.add("Chance to Gain Combo" if neg == "Extra Combo Chance" else neg)         # (as a negative it's the game's other one)
    top = max(best.values(), default=0)
    rolls = [{"pos": list(pos), "gain": gain} for pos, gain in sorted(best.items(), key=lambda x: -x[1]) if gain > 0 and gain >= RIVEN_BUILD_LEAST * top]
    if not rolls:
        raise ValueError("there are no rolls in it")
    return {"neg": sorted(negs), "rolls": rolls}


def _change_builds(change):
    """change(weapons) on what's saved, and saved again. Raises OSError rather than writing over a file it can't read."""
    with _file_lock:
        saved = _read_json(RIVEN_BUILDS_FILE, None if os.path.exists(RIVEN_BUILDS_FILE) else {"weapons": {}}, sure=True)
        if not isinstance(saved, dict) or not isinstance(saved.get("weapons"), dict):
            raise OSError(f"can't read {os.path.basename(RIVEN_BUILDS_FILE)}, so it wasn't changed")
        change(saved["weapons"])
        saved["weapons"] = {w: builds for w, builds in saved["weapons"].items() if builds}
        _write_json(RIVEN_BUILDS_FILE, saved)


def read_build_files(paths, kinds):
    """What's in the files you picked, nothing saved yet: ({(weapon, build): parse_build_file's}, [(file, why not)], [(weapon, build)] that were there more than once). They post a new file
    when a build changes and leave the old one: of two with the same name the highest version counts, then the newest file. kinds: load_riven_kinds'."""
    got, left, twice = {}, [], []
    for path in paths:
        name = os.path.basename(path)
        weapon, build, version = build_file_name(path, kinds)
        if weapon is None:
            left.append((name, "there's no weapon in its name"))
            continue
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                new, age = parse_build_file(f.read(), kinds[weapon]), (version, os.path.getmtime(path))
        except UnicodeDecodeError:
            left.append((name, "it isn't one of their roll files"))
        except (OSError, ValueError, csv.Error) as e:
            left.append((name, str(e)))
        else:
            key = next((k for k in got if k[0] == weapon and _fold(k[1]) == _fold(build)), (weapon, build))
            if key in got and new != got[key][1]:
                twice += [key] if key not in twice else []
            if key not in got or age > got[key][0]:
                got[key] = age, new
    return {key: new for key, (_age, new) in got.items()}, left, twice


def _is_build(b, build):
    """Is that the name of build b, in its file or as you changed it?"""
    return _fold(build) in (_fold(b.get("file") or b["name"]), _fold(b["name"]))


def builds_like(weapon, build, builds):
    """The names of builds you have for the weapon that might be an older version of this one: the same words, but another number or order. [] when it's clear: one with the same name (that's
    replaced), or nothing like it. A file that doesn't name its build is only like another one that didn't: that can be a different build. builds: load_riven_builds'."""
    names, same = [b["name"] for b in builds.get(weapon, [])], [b["name"] for b in builds.get(weapon, []) if _is_build(b, build)]
    if same:
        return same if build == NO_BUILD_NAME else []
    words = lambda name: sorted(w for w in re.findall(r"[a-z]+", re.sub(r"\d+(?:\.\d+)?(?:m|p)?\b", " ", name.lower())))
    return [n for n in names if words(n) == words(build)]


def add_builds(found, instead=None):
    """Saves read_build_files' builds. One with the same name is replaced; so is the one instead[(weapon, build)] names, and with None there both stay. Whether it counts, the roll they highlight and the notes stay.
    -> [(weapon, build)] that had a roll, notes or mods from before."""
    kept, instead = [], instead or {}

    def change(weapons):
        for (weapon, build), got in found.items():
            builds = weapons.setdefault(weapon, [])
            said = instead.get((weapon, build), "")
            old = next((b for b in builds if (b["name"] == said if said else _is_build(b, build))), None) if said is not None else None
            if old is None:
                taken, name = {b["name"] for b in builds}, build
                while name in taken:
                    name = f"{build} {int(name[len(build):] or 1) + 1}"
                builds.append({"name": name, "file": build, "general": False, **got})
                continue
            if (old.get("pick") or old.get("note") or old.get("mods")) and old["rolls"] != got["rolls"]:
                kept.append((weapon, build))
            renamed = old.get("file") and old["file"] != old["name"]
            builds[builds.index(old)] = {**old, "name": old["name"] if renamed or not said or build == NO_BUILD_NAME else build, "file": build, **got}
    if found:
        _change_builds(change)
    return kept


def set_build(weapon, build, **what):
    """Changes a build of yours: name, general (does it count for the rating), pick (the roll they highlight, {"pos": [stats for a spot], "neg": stats}, None = none), note and mods (read_mods').
    Nothing = take it out. Raises ValueError for a name another one has."""
    def change(weapons):
        if what.get("name", build) != build and any(_fold(b["name"]) == _fold(what["name"]) for b in weapons.get(weapon, []) if b["name"] != build):
            raise ValueError("There's already a build with that name.")
        if not what:
            weapons[weapon] = [b for b in weapons.get(weapon, []) if b["name"] != build]
        for b in weapons.get(weapon, []):
            if b["name"] == build:
                b.setdefault("file", build)
                b.update(what)
                break
    _change_builds(change)


_MOD_NICKNAMES = {"caustic trigger": "Caustic Induction"}               # what their build site calls a mod
RIVEN_SPOT = "Riven"


def read_mods(text):
    """
    A build's mods, typed in the order of the slots: 'Vital Sense, riven, ..., exilus Vigilante Supplies, Primary Deadhead, evolutions II.1 III.3' -> ({"mods": names, RIVEN_SPOT where the
    riven goes, "exilus", "arcane", "evolutions": '' = none}, [names it doesn't know]). None for nothing. An arcane is known by its name, or by the word in front. A rank that isn't the highest
    stays behind the name: 'Targeting Subsystem R2'.
    """
    out, odd = {"mods": [], "exilus": "", "arcane": "", "evolutions": ""}, []
    for part in re.split(r"[,;\n]", text):
        part = " ".join(part.split())
        said = re.match(r"(exilus|arcane|evolutions?|incarnon)\s*:?\s+(.+)", part, re.I)
        what, name = (said[1].lower(), said[2]) if said and not mod_look(mod_rank(part)[0]) else ("", part)
        if not name:
            continue
        if what.startswith(("evo", "inc")):
            out["evolutions"] = " ".join(name.upper().split())
            continue
        if re.fullmatch(r"(?:the )?riven(?: mod)?", name, re.I):
            out["mods"].append(RIVEN_SPOT)
            continue
        name, rank = mod_rank(name)
        look = mod_look(_MOD_NICKNAMES.get(name.lower(), name))
        if look is None:
            odd.append(name)
        elif rank is not None and rank >= look["top"]:
            rank = None
        said_as = (look["name"] if look else name) + ("" if rank is None else f" R{rank}")
        if what == "arcane" or not what and look and "/CosmeticEnhancers/" in look["art"]:
            out["arcane"] = said_as
        elif what == "exilus":
            out["exilus"] = said_as
        else:
            out["mods"].append(said_as)
    return (out if out["mods"] else None), odd


def mod_rank(name):
    """('Targeting Subsystem', 2) of 'Targeting Subsystem R2', and None for the rank when there's none in it."""
    m = re.fullmatch(r"(.+?)[ (]+(?:r|rank ?)(\d+)\)?", name, re.I)
    return (m[1], int(m[2])) if m else (name, None)


def mods_text(mods):
    """A build's mods on one line, the way read_mods takes them."""
    if not mods:
        return ""
    return ", ".join([*mods["mods"], *(f"{word} {mods[key]}" for key, word in (("exilus", "exilus"), ("arcane", "arcane"), ("evolutions", "evolutions")) if mods.get(key))])


def build_ties(build):
    """How many rolls of a build do as much as its best one. More than 1 = which of them is on top means nothing."""
    return sum(x["gain"] == build["rolls"][0]["gain"] for x in build["rolls"])


def weapons_without_build(rivens, builds):
    """[(weapon, how many rivens you have for it)] without a build, the most first. rivens: rivens_you_have's, builds: load_riven_builds'."""
    have, count = {_fold(w) for w in builds}, {}
    for r in rivens:
        if "pos" in r and _fold(r["weapon"]) not in have:
            count[r["weapon"]] = count.get(r["weapon"], 0) + 1
    return sorted(count.items(), key=lambda x: (-x[1], x[0]))


def riven_rolls():
    """What rivens are rated by: load_riven_sheet's, your own rolls under "mine", load_riven_builds' under "builds" and the negatives you called harmless
    under "fine". {} without any."""
    sheet, mine, builds, fine = load_riven_sheet(), load_my_rolls(), load_riven_builds(), load_my_negs()
    return {**sheet, "mine": mine, "builds": builds, "fine": fine} if sheet or mine or builds or fine else {}


def can_rate_rivens(sheet):
    """Is there anything to rate them by? A harmless negative alone isn't, nor are builds that don't count. sheet: riven_rolls'."""
    sheet = sheet or {}
    return bool(sheet.get("weapons") or sheet.get("mine") or any(b.get("general") for builds in (sheet.get("builds") or {}).values() for b in builds))


def riven_builds(weapon, pos, sheet):
    """
    The weapon's builds: [{"name", "general", "rolls", "share", "gain"...}], the general ones first, then the ones a riven with these positives does best in. share: its damage
    as a part of what the build's best roll does (1 = it is that one), None = the build doesn't list it. sheet: riven_rolls'.
    """
    builds = next((b for w, b in ((sheet or {}).get("builds") or {}).items() if _fold(w) == _fold(weapon)), [])
    out = []
    for b in builds:
        gain = max((x["gain"] for x in b["rolls"] if set(x["pos"]) == set(pos)), default=None)
        out.append({**b, "gain": gain, "share": None if gain is None else (100 + gain) / (100 + b["rolls"][0]["gain"])})
    return sorted(out, key=lambda b: (not b.get("general"), -(b["share"] or 0)))


def build_note(builds):
    """What to say about a riven that's at least Good for a build that doesn't count, "" when it isn't. builds: riven_builds'."""
    b = max((b for b in builds if not b.get("general") and (b["share"] or 0) >= RIVEN_BUILD_RANKS[2][0]), key=lambda b: b["share"], default=None)
    return f" In one build, {b['name']}, it does {b['share']:.0%} of the damage of the best roll." if b else ""


def _rate_by_builds(builds, pos, neg, fine=(), yours=()):
    """
    (rank, why) in the build a riven fits best, or None when none lists its positives. builds: riven_builds'. fine: negatives that do no harm
    on this weapon, beside RIVEN_FINE_NEG. Only general ones rate a riven, build_note says it fits another. Any other one, or one on a stat the build uses, costs a tier, but never one in yours (my_negs).
    """
    fine = {*fine, *RIVEN_FINE_NEG, *yours}
    found = []
    for i, b in enumerate(builds):
        if b["share"] is None or not b.get("general"):
            continue
        rank, whole = next(r for least, r in RIVEN_BUILD_RANKS if b["share"] >= least), len(pos) == 3 and neg
        cuts = [n for n in neg if n not in yours and any(n in x["pos"] for x in b["rolls"])]
        at = max(RIVEN_RANKS.index(rank), 0 if whole else 1)             # (God takes a negative too, as in the sheet)
        why = f"Does {b['share']:.0%} of the damage of the best roll for the build {b['name']}."
        if cuts:
            at = min(at + 1, RIVEN_RANKS.index("Decent"))
            why += f" -{' and -'.join(cuts)} hurts something the build uses, so it's one tier lower."
        elif neg:
            bad = [] if "Anything" in fine else [n for n in neg if n not in fine and n not in b.get("neg", ())]
            if bad:
                at = min(at + 1, RIVEN_RANKS.index("Decent"))
                why += f" -{' and -'.join(bad)} might not be harmless here, so it's one tier lower."
            else:
                why += " The negative is harmless."
        found.append((at, i, why))
    if not found:
        return None
    at, _i, why = min(found)
    return RIVEN_RANKS[at], why


def my_rolls(weapon, sheet):
    """Your rolls for a weapon. sheet: riven_rolls'."""
    return next((rolls for w, rolls in ((sheet or {}).get("mine") or {}).items() if _fold(w) == _fold(weapon)), [])


def _rate_by_mine(mine, pos, neg, yours=()):
    """(rank, why, which of your rolls, is it all there) for the one a riven comes closest to, or None. yours: my_negs'."""
    found = []
    for i, r in enumerate(mine):
        want, loose = [s for s in r["pos"] if s != "Anything"], "Anything" in r["pos"]
        fine = "Anything" in r["neg"] or all(n in r["neg"] or n in yours for n in neg)
        n, rank = sum(s in pos for s in want), RIVEN_RANKS.index(r["rank"])
        if n == len(want) and (loose or len(pos) == n):
            why = f"You added this roll as {r['rank']}" + (", and you said the negative is fine." if neg and fine else ".")
            if not fine:
                rank = min(rank + 1, len(RIVEN_MY_RANKS) - 1)
                why = f"You added this roll as {r['rank']}, but -{' and -'.join(neg)} isn't one of the negatives you said are fine."
            found.append((not fine, rank, i, why))
        elif n >= 2:
            found.append((True, len(RIVEN_MY_RANKS) - 1, i, f"It has {n} positives from a roll you added."))
    if not found:
        return None
    part, rank, i, why = min(found)
    return RIVEN_RANKS[rank], why, i, not part


def _fit_roll(stats, slots):
    """The best way to put a riven's positives in a roll's slots, one each: (how many fit, how many only as 'Anything', slots filled)."""
    best = (0, 0, frozenset())
    wants = [{s for step in slot for s, _ in step} for slot in slots]
    for order in itertools.permutations(range(max(len(slots), len(stats))), len(stats)):
        fit, loose, filled = 0, 0, set()
        for stat, i in zip(stats, order):
            if i < len(slots) and stat in wants[i]:
                fit += 1
            elif i < len(slots) and "Anything" in wants[i] and stat not in _RIVEN_FILLER:
                loose += 1
            else:
                continue
            filled.add(i)
        key = lambda f, l, s: (f, len(s & {0, 1}), l)
        if key(fit, loose, filled) > key(*best):
            best = (fit, loose, frozenset(filled))
    return best


def rate_riven(weapon, kind, pos, neg, sheet):
    """
    How a riven's stats compare with your own rolls and the sheet: {"rank" (RIVEN_RANKS, "" = nothing to go by), "why", "roll" (which
    of "rolls" it's closest to, None = none), "rolls" (yours first, those have "mine": what it counts as; then sheet_rolls), "builds" (riven_builds), "fits": is it good for a build that doesn't count}. pos, neg: names of stats, as
    _riven_stat gives them ('Crit Chance'), so any riven can be rated, not only yours.

    A negative you called harmless on this weapon (my_negs) is, whatever the rest says. A roll you added decides. Then the weapon's builds, if one lists these positives: RIVEN_BUILD_RANKS. Else, from
    the sheet:
    God: three positives, each the best the sheet has for its place on one roll, and a negative that does no harm.
    Top: every positive is on one roll's list with its first two filled, and the negative does no harm. Good: those two, and
    something else beside it. Decent: two positives that go together. Trash? needs a reason of its own: at most one positive that
    isn't filler, or a negative on what every roll here is about. All else is Unclear.
    """
    mine, yours, rolls = my_rolls(weapon, sheet), my_negs(weapon, sheet), sheet_rolls(weapon, kind, sheet)
    got = _rate_by_mine(mine, pos, neg, yours)
    builds = riven_builds(weapon, pos, sheet)
    said = _rate_by_sheet(rolls, pos, neg, mine, yours)
    listed = _rate_by_builds(builds, pos, neg, {s for r in rolls for step in r["neg"] for s, _ in step}, yours)
    if listed:
        said = {"rank": listed[0], "why": listed[1], "roll": said["roll"]}
    elif any(b.get("general") for b in builds):
        said["why"] += " It's not one of the best rolls for its builds either."
    step = lambda s: [[(s, "")]]
    shown = [{"pos": [step(s) for s in r["pos"]], "neg": [[(s, "") for s in r["neg"]]] if r["neg"] else [], "note": r["note"], "any": False,
              "mine": r["rank"]} for r in mine] + rolls
    order = lambda rank: RIVEN_RANKS.index(rank) if rank else len(RIVEN_RANKS)
    if got and (got[3] or order(got[0]) < order(said["rank"])):
        return {"rank": got[0], "why": got[1], "roll": got[2], "rolls": shown, "builds": builds, "fits": bool(build_note(builds))}
    if mine and not rolls and not builds:
        said["why"] = "It's not like any roll you added, and this weapon isn't on the sheet."
    said["why"] += build_note(builds)
    return {**said, "roll": None if said["roll"] is None else said["roll"] + len(mine), "rolls": shown, "builds": builds, "fits": bool(build_note(builds))}


def _rate_by_sheet(rolls, pos, neg, mine=(), yours=()):
    """rate_riven by the sheet's rolls alone. mine: your rolls, whose stats are never filler and whose negatives never harm. yours: my_negs'."""
    if not rolls:
        return {"rank": "", "why": "This weapon isn't on the sheet.", "roll": None}
    named = lambda steps: {s for step in steps for s, _ in step}
    core_of = lambda r: named(r["pos"][0]) | named(r["pos"][1] if len(r["pos"]) > 1 and not r["any"] else [])
    # what a roll can't do without: the first two slots, where only one stat is best
    musts = lambda r: set() if r["any"] else {slot[0][0][0] for slot in r["pos"][:2] if len(slot[0]) == 1}
    rated = [(i, r) for i, r in enumerate(rolls) if named(r["pos"][0]) != {"Anything"}]      # (Penta's 'anything with magazine')
    wanted = set().union(*(named(slot) for _, r in rated for slot in r["pos"]))
    liked, fine = {s for r in mine for s in r["pos"]}, {s for r in mine for s in r["neg"]} | set(yours)
    known_fine = (set() if any(named(r["neg"]) for r in rolls) else set(RIVEN_FINE_NEG) - wanted) | set(yours)       # (the sheet's own list goes first)
    best = (len(RIVEN_RANKS), 0, None, "")
    for i, r in rated:
        fit, loose, filled = _fit_roll(pos, r["pos"])
        harmless = all(n in named(r["neg"]) | known_fine or "Anything" in named(r["neg"]) for n in neg)
        clash = [n for n in neg if n in musts(r) and n not in yours]
        spare = lambda n: len(r["pos"]) <= n or "Nothing" in named(r["pos"][n])          # that slot may stay empty
        full = all(n in filled or spare(n) for n in (0, 1))
        whole = len(pos) > 2 or neg or spare(2)
        if clash or fit + loose < 2 or not fit:
            continue
        if full and fit == len(pos) and harmless and whole:
            rank, why = "Top", "All its positives are on the sheet for this weapon"
            if len(pos) == 3 and neg and not r["any"] and _fit_roll(pos, [slot[:1] for slot in r["pos"]])[0] == 3:
                rank, why = "God", "It has the 3 best positives for this weapon"
        elif full and (harmless or not any(n in core_of(x) for _, x in rated for n in neg)):
            rank, why = "Good", "It has the 2 main positives" if fit >= 2 else "It fits one of the sheet's rolls"
        else:
            rank, why = "Decent", f"{fit + loose} of its positives go together"
        why += "" if not neg else ", and the negative is harmless." if harmless else \
            f". -{' and -'.join(neg)} isn't on the list of harmless negatives."
        if len(why) and why[-1] != ".":
            why += "."
        here = (RIVEN_RANKS.index(rank), -fit, i, why)
        best = min(best, here, key=lambda b: (b[0], b[1], -1 if b[2] is None else b[2]))
    if best[2] is not None:
        return {"rank": RIVEN_RANKS[best[0]], "why": best[3], "roll": best[2]}
    filler = [s for s in pos if s in _RIVEN_FILLER and s not in wanted | liked]
    clash = [n for n in neg if n not in fine and all(n in musts(r) for _, r in rated)]
    if len(filler) >= max(1, len(pos) - 1):
        rank, why = "Trash?", f"{' and '.join(filler)} rarely help{'s' if len(filler) == 1 else ''}, and there's not much else on it."
    elif clash and rated:
        rank, why = "Trash?", f"-{clash[0]} hurts the main thing every roll on the sheet for this weapon needs."
    else:
        known = [s for s in pos if s in wanted]
        rank = "Unclear"
        why = (f"{' and '.join(known)} are on the sheet here, but not together." if len(known) > 1 else
               f"{known[0]} is the only positive that's on the sheet for this weapon." if known else
               "None of its positives are on the sheet for this weapon.") + " That doesn't mean it's bad, plenty of good mixes aren't on there."
    return {"rank": rank, "why": why, "roll": None}


def riven_rating(r, sheet):
    """rate_riven for one of your rivens (a row of rivens_you_have)."""
    return rate_riven(r["weapon"], r["type"], [x["stat"] for x in r["pos"]], [x["stat"] for x in r["neg"]], sheet)


# A weapon's trash price: the middle one of the 3 cheapest unrolled rivens of it on warframe.market (riven_trash; another way
# to tell only has to change that). The very cheapest is one seller in a hurry: against what unrolled ones were really traded for
# (6 weeks to Dec 20, 2026) the middle of 3 was within 5p or 20% for 77% of weapons, of 5 for 75%, the cheapest for 68%.
# RIVEN_URL has every weapon's in one file (PC), with the days before and what unrolled ones sold for each week (Warframe's own
# figures), made once a day by a job on GitHub (tools/riven_prices.py). Only what isn't in it is looked up one by one.

# ---------- checking a riven you don't have ----------
# From the stats someone shows you: the same grades, rating and prices your own get

RIVEN_KINDS_FILE = os.path.join(HERE, "reliquary_riven_weapons.json")       # warframe.market's riven weapons, for their type
RIVEN_KINDS_AGE = 7 * DAY
# where the type warframe.market gives isn't the riven's: shotguns you hold in one hand take pistol rivens
_RIVEN_KINDS = {"archgun": "Archgun", "secondary": "Pistol", "Bubonico": "Shotgun"}
RIVEN_FACTIONS = ("Corpus", "Grineer", "Infested", "Orokin", "Techrot", "Scaldra")          # these show a multiplier, x1.42
# what people write for a stat, beside its own name and _SHEET_STATS
_RIVEN_SAID = {"critical chance": "Crit Chance", "critical damage": "Crit Damage", "crit": "Crit Chance", "magazine capacity": "Magazine", "mag": "Magazine",
               "ammo maximum": "Ammo Max", "weapon recoil": "Recoil", "elec": "Electricity", "electric": "Electricity", "tox": "Toxin",
               "fire": "Heat", "ice": "Cold", "reload": "Reload Speed", "flight speed": "Projectile Speed", "projectile flight speed": "Projectile Speed",
               "melee damage": "Damage", "dmg": "Damage", "firerate": "Fire Rate", "status": "Status Chance", "multi": "Multishot", "punch": "Punch Through",
               "efficiency": "Heavy Attack Efficiency", "melee range": "Range", "weakpoint damage": "Weak Point Damage",
               "weakpoint crit chance": "Weak Point Crit Chance", "slide": "Slide Crit Chance", "finisher": "Finisher Damage",
               "critical chance for slide attack": "Slide Crit Chance", "fire rate / attack speed": "Fire Rate", "attack speed": "Fire Rate"}


def load_riven_kinds(platform="pc", max_age=RIVEN_KINDS_AGE):
    """{weapon: its riven type ('Rifle', 'Zaw'...)}, from warframe.market's list of riven weapons, saved for a week. An old one, or {}, when it
    can't be had. For a working thread."""
    saved = _read_json(RIVEN_KINDS_FILE, {})
    if saved.get("weapons") and time.time() - saved.get("ts", 0) < max_age:
        return saved["weapons"]
    try:
        got = (get("/riven/weapons", platform) or {}).get("data") or []
        weapons = {name_of(w): _RIVEN_KINDS.get(name_of(w)) or _RIVEN_KINDS.get(w.get("group")) or w["rivenType"].replace("_", " ").title()
                   for w in got if w.get("rivenType")}
        if weapons:
            _write_json(RIVEN_KINDS_FILE, {"ts": time.time(), "weapons": weapons})
            return weapons
    except Exception as e:  # noqa: BLE001 - offline: the one from before will do
        logger.info("riven weapons: %s", e)
    return saved.get("weapons") or {}


def _riven_tag(stat, kind):
    """The game's name for a stat of riven_stat_names(kind)."""
    melee, stat = kind in ("Melee", "Zaw"), "Fire Rate" if stat == "Attack Speed" else stat
    fits = [tag for tag, (_pre, _suf, label, _base) in _RIVEN_STATS.items() if label.partition(" ")[2] == stat]
    ours = [tag for tag in fits if tag.startswith("WeaponMelee") == melee]
    return (ours or fits or [None])[0]


def _riven_said_names(kind):
    """{what people or the game write for a stat, in lowercase: its name in riven_stat_names(kind)}."""
    names = {n.lower(): n for n in riven_stat_names(kind)}
    said = {**{k.lower(): v for k, v in _SHEET_STATS.items()}, **_RIVEN_SAID, **names, **{long.lower(): short for short, long in _RIVEN_WORDS.items()}}
    said = {k: "Attack Speed" if kind in ("Melee", "Zaw") and v == "Fire Rate" else v for k, v in said.items()}
    return {k: v for k, v in said.items() if v in names.values()}


def riven_said(text, kind):
    """
    The stats in something typed or pasted: 'cd 100.1 ms 140 -zoom 68' or '+100.1% Critical Damage' -> [(stat, number)], a negative has a number
    under 0. Numbers can be before or after their stat, but the same way for all of them.
    """
    said = _riven_said_names(kind)
    words = "|".join(sorted((re.escape(k) for k in said), key=len, reverse=True))
    text = re.sub(r"\bdamage to (?=\w)", "", text.lower().replace("\u2212", "-").replace(",", "."))
    found = [(m.start(), m.group()) for m in re.finditer(rf"(?<![a-z])-?\s?(?:{words})(?![a-z])|[x+-]?\s?\d+(?:\.\d+)?", text)]
    number = lambda t: float(re.sub(r"[^\d.]", "", t))
    is_number = lambda t: bool(re.search(r"\d", t))
    items = [t.replace(" ", "") if is_number(t) else t for _at, t in found]
    out, first = [], bool(items) and is_number(items[0])
    for a, b in zip(items, items[1:]):
        num, stat = (a, b) if first else (b, a)
        if not is_number(num) or is_number(stat):
            continue
        n, times = number(num), num.startswith("x")
        down = num.startswith("-") or stat.startswith("-") or times and n < 1
        name = said[stat.lstrip("- ")]
        if name in RIVEN_FACTIONS and not times and n > 3:
            n = 1 + (-n if down else n) / 100            # (+42% to Grineer is x1.42)
        elif name == "Recoil":                           # less of it is the good one
            down = num.startswith("+") or stat.startswith("-")
        if name not in [x for x, _n in out]:
            out.append((name, -n if down else n))
    return out


def _riven_roll(stat, number, kind, factor, disposition, bases, rank):
    """(the stat's tag, how well it rolled for the number a riven shows at that rank: 0.9 to 1.1 times the middle, how far the number's rounding
    can put that off). None for what isn't known."""
    tag = _riven_tag(stat, kind)
    if tag is None:
        return None, None, 0
    label, base = _RIVEN_STATS[tag][2:]
    base = base.get({"Kitgun": "Pistol", "Zaw": "Melee"}.get(kind, kind)) if isinstance(base, dict) else base
    if not base:
        return tag, None, 0
    base = abs((bases or {}).get(tag) or base)
    middle = base * 10 * (rank + 1) * disposition * abs(factor)
    unit = label.partition(" ")[0]
    part = 100 if unit in ("%", "#") else 1
    shown = abs(abs(number) - 1) if unit == "x" else abs(number) / part
    return tag, shown / middle, (0.006 if unit == "x" else 0.06 / part) / middle


def _riven_base(weapon, kind):
    """(the weapon's path or None, its disposition, what its kind's stats start from): what a riven for it can roll."""
    info = _read_json(DE_ITEMS_FILE, {})
    disposition = next((d for name, d in (info.get("weapons") or {}).values() if d and _fold(name) == _fold(weapon)), None) or 1.2     # (all are, since U44)
    path = next((p for p, (name, _d) in (info.get("weapons") or {}).items() if _fold(name) == _fold(weapon)), None)
    return path, disposition, (info.get("rivens") or {}).get(kind)


def warm_riven_rows():
    """Reads the files check_riven, riven_rating and riven_past go by, so the first riven isn't slower than the ones after it."""
    riven_saved_day(), riven_rolls(), _sales_of(""), load_riven_lows()


def check_riven(weapon, kind, pos, neg, rank=RIVEN_MAX_RANK, rolls=0, mr=None, polarity=""):
    """
    A riven someone shows you as a row like rivens_you_have's, with "theirs": True and the weapon's trash price: weapon, its type (load_riven_kinds),
    pos / neg: [(stat, the number it shows at `rank`)]. Raises ValueError with what's wrong, in words for the user.
    """
    if (len(pos), len(neg)) not in _RIVEN_FACTOR:
        raise ValueError("A riven has 2 or 3 positives, and one negative at most.")
    names = [s for s, _n in pos + neg]
    twice = next((s for s in names if names.count(s) > 1), None)
    if twice:
        raise ValueError(f"{twice} is in there twice.")
    path, disposition, bases = _riven_base(weapon, kind)
    good, bad = _RIVEN_FACTOR[len(pos), len(neg)]

    def at(rank):
        return [(s, factor, *_riven_roll(s, n, kind, factor, disposition, bases, rank)) for stats, factor in ((pos, good), (neg, bad or -1)) for s, n in stats]
    fits = lambda roll, off: roll is not None and 0.898 - off <= roll <= 1.102 + off
    got = at(rank)
    odd = next((x for x in got if not fits(*x[3:])), None)
    if odd:
        other = next((r for r in (0, *range(RIVEN_MAX_RANK, 0, -1)) if r != rank and all(fits(*x[3:]) for x in at(r))), None)
        if other is not None:
            raise ValueError(f"Those numbers fit a rank {other} riven, not rank {rank}. Set Rank to {other}.")
        odd, factor, tag, roll, _off = odd
        n = next(n for s, n in pos + neg if s == odd)
        if roll is None:
            raise ValueError(f"Don't know what {odd} can roll on this weapon.")
        texts = [riven_at(_riven_stat({"Tag": tag, "Value": v * _RIVEN_ROLL}, factor, kind, disposition, bases), rank).split(" ")[0].lstrip("+") for v in (0, 1)]
        raise ValueError(f"{odd} can't be {n:g} here. With {len(pos)} positives and {'a' if neg else 'no'} negative it's {texts[0]} to {texts[1]} at rank {rank}. "
                         "Check the number, and that every stat is in.")
    raw = lambda tag, roll: {"Tag": tag, "Value": round(min(1, max(0, (roll - 0.9) / 0.2)) * _RIVEN_ROLL)}
    how = lambda value, factor: value / _RIVEN_ROLL if factor > 0 else 1 - value / _RIVEN_ROLL                 # (1 is the best, for a negative too: riven_zones')
    stats = [({**_riven_stat(r, factor, kind, disposition, bases), "how": round(how(r["Value"], factor), 4)}, r)
             for r, factor in ((raw(tag, roll), factor) for _s, factor, tag, roll, _off in got)]
    name = riven_name(weapon, _riven_suffix([r for _x, r in stats[:len(pos)]], kind))
    day, file = riven_saved_day()
    slug = riven_slug(weapon)
    row = file.get(slug) or {}
    low = load_riven_lows().get(weapon) or ({"low": riven_low(row["asks"], row["trash"], day), "offline": row["offline"], "sold": riven_sold(row, day), "slug": slug} if row else None)
    return {"id": None, "weapon": weapon, "path": path, "name": name, "link": f"[{name}]", "type": kind, "rank": rank, "rolls": rolls, "mr": mr,
            "polarity": polarity, "equipped": False, "pos": [x for x, _r in stats[:len(pos)]], "neg": [x for x, _r in stats[len(pos):]],
            "price": None, "low": low, "theirs": True}


# ----- a riven in a picture: what Windows' text reader makes of its card, back into a weapon and its stats
RIVEN_PASSES = "3m,3p,4x3x,2m"           # (ScreenReader's: the words are purple on dark, which reads best from the brightest channel)
_READ_NUMBER = re.compile(r"(?<![A-Za-z\d])([+~\-\u2212\u2013\u2014]|[xX×]{1,2})?\s?(\d{1,4}|[\dlIOS]{1,4}(?=[.,]\d)|[\dlIOS]{2,4}(?=\s?%))"
                          r"(?:(\s?[.,·:]\s?|\s(?=\d\s?%|\d\s+D))(\d{1,3})?)?\d*\s?%?")       # (the reader makes "13 1.1%" of 131.1%, "108 8%" of 108.8%, "xO.71")
_AS_NUMBER = str.maketrans("lIOS", "1105")


def _one_i(word):
    """An i for every l: the reader mixes those two up ('Call-decicta', 'SIash')."""
    return word.replace("l", "i")


def _riven_name_says(texts, kind):
    """What the second half of a riven's name says about its positives, 'cali-decicta': [{the stats that part can stand for}] for each of them. None when it can't be read."""
    said = _one_i("".join(re.findall(r"[a-z-]+", " ".join(texts).lower())))
    halves = ({}, {})
    for tag, pre, suf, name in _riven_parts():
        if tag in _RIVEN_ZAW and (kind == "Zaw") != (pre == "laci"):
            continue
        for table, word in zip(halves, (pre, suf)):
            table.setdefault(_one_i(word), set()).add("Attack Speed" if kind in ("Melee", "Zaw") and name == "Fire Rate" else name)
    pre, suf = ("(" + "|".join(sorted(filter(None, table), key=len, reverse=True)) + ")" for table in halves)
    got = re.search(f"{pre}-{pre}{suf}$", said) or re.search(f"{pre}{suf}$", said)
    return [halves[n == len(got.groups()) - 1][word] for n, word in enumerate(got.groups())] if got else None


def _riven_suffixes():
    """Matches the second half of a riven's name: 'croni-armamag', 'satitis'."""
    pre, suf = ({v[n] for v in _RIVEN_STATS.values() if v[n]} for n in (0, 1))
    some = lambda words: "(?:" + "|".join(sorted(words, key=len, reverse=True)) + ")"
    return re.compile(rf"{some(pre)}-?{some(pre)}?{some(suf)}")


def _reads_as(words, names, least=0.8, most=7):
    """(the value in names whose key the words start with, or have after a word or two of junk; how close; the first word of it). The key with the
    most words that fits wins: 'critical chance for slide attack' over 'critical chance'. Skipping a word costs more than a misread letter does:
    'statis damage' is status damage, not damage."""
    import difflib
    best = (None, 0, 0)
    for at in range(min(3, len(words))):
        for n in range(1, min(most, len(words) - at) + 1):
            said = "".join(words[at:at + n])
            for key, value in names.items():
                if abs(len(key) - len(said)) <= 3:
                    close = 1.0 if key == said else difflib.SequenceMatcher(None, key, said, autojunk=False).ratio()
                    if close >= (least if len(key) > 4 else 1) and close + 0.05 * n - 0.1 * at > best[1]:
                        best = value, close + 0.05 * n - 0.1 * at, at
    return best


def _riven_weapon_read(text, names):
    """(weapon, how sure) in the words over a riven's stats. names: {folded name: weapon}. One with a riven's name after it is the one."""
    text = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", text)         # ('TonkkattCari-')
    words, best, tail = re.findall(r"[A-Za-z0-9&'.-]+", text), (None, 0), _riven_suffixes()
    for at in range(len(words)):
        for n in range(1, min(4, len(words) - at) + 1):
            weapon, close, _at = _reads_as([_fold("".join(words[at:at + n]))], names, 0.75, 1)
            rest = "".join(words[at + n:at + n + 2]).lower()
            named = bool(tail.match(re.sub(r"[^a-z-]", "", rest)))
            sure = close + 0.02 * n + 0.5 * named if weapon and (named or close >= 0.89) else 0          # (_reads_as adds 0.05 for a word)
            if sure > best[1]:
                best = weapon, sure
    return best


def _riven_weapon_known(text, names, known={}):
    """_riven_weapon_read, remembered: it takes a while, and while you reroll it's the same riven all the time."""
    key = text, len(names)
    if key not in known:
        if len(known) > 500:
            known.clear()
        known[key] = _riven_weapon_read(text, names)
    return known[key]


@lru_cache(4096)
def _riven_stat_read(words, kind, times):
    """(the stat those words are, how close they are). times: there's an x in front of its number, only factions have that."""
    names = {_one_i(re.sub(r"[^a-z]", "", k)): v for k, v in _riven_said_names(kind).items() if len(k) > 3 or k == v.lower()}
    words = [_one_i(w) for w in words]
    icon = next((s for s in map(_one_i, map(str.lower, _RIVEN_ICONS)) if words and re.fullmatch(f".{{1,2}}{s}", words[0])), None)
    words[:1] = [icon] if icon else words[:1]            # (the picture in front of it was read as a letter: 'OGas')
    stat, close, _at = _reads_as(words, {k: v for k, v in names.items() if v in RIVEN_FACTIONS}, 0.7) if times else (None, 0, 0)
    stat, close = (stat, close) if stat else _reads_as(words, names)[:2]
    return (None, 0) if times and stat == "Damage" else (stat, close)          # ("x1.43 Damage to", and the rest is gone)


def _riven_lines(texts, kind):
    """The stats in one look at a riven's card: ([(stat, sign, digits before the point, after it: None without a point)], how well the words fit
    this kind's stats, mastery rank, rerolls). A stat's number comes first, and its words can go on in the next line. stat None: there's a number, but
    no telling what it's for (the reader often drops a short name behind its picture)."""
    sure = 0
    text = re.sub(r"\(?\s*x\s?2\s*for\s*bows?\s*\)?", " ", "\n".join(texts), flags=re.I)
    text = re.sub(r"([+\-xX]\d{1,2}) (?=\d{1,2}[.,]\d)", r"\1", text)
    text = re.sub(r"([xX×]\s?[01O])[.,]?L(?=\d)", r"\1.4", text)                  # ("x1L6 Damage to Grineer": a point and a 4)
    end = re.search(r"(?<![A-Za-z])M\s?[RA]\s*(\d{1,2})(?!\d)(?:[^\d\n]{1,6}(\d{1,3})(?!\d))?", text)
    found, out = list(_READ_NUMBER.finditer(text[:end.start()] if end else text)), []
    for m, after in zip(found, found[1:] + [None]):
        words = re.findall(r"[a-z]+", text[m.end():after.start() if after else end.start() if end else None].lower())
        stat, close = _riven_stat_read(tuple(words[:9]), kind, (m[1] or "").lower() in ("x", "xx", "×"))
        if stat and stat not in [s for s, *_ in out]:
            out.append((stat, "-" if m[1] and m[1] in "~-\u2212\u2013\u2014" else m[1] or "", m[2].translate(_AS_NUMBER), (m[4] or "") if m[3] else None))
            sure += close
        elif not stat and m[1] and (m[3] or "%" in m[0]):
            out.append((None, "-" if m[1] in "~-\u2212\u2013\u2014" else m[1], m[2].translate(_AS_NUMBER), (m[4] or "") if m[3] else None))
    return out, sure, int(end[1]) if end else None, int(end[2]) if end and end[2] else None


def _riven_numbers(stat, sign, whole, part):
    """[(how much had to be made up, the number)] a stat's digits can stand for: a lost point ('698' for 69.8), a + read as a digit, a 4 read as 14 (its left
    side comes loose when it's small: '104.14%' for 104.4%, 'x1.514' for x1.54)."""
    many, out = stat in RIVEN_FACTIONS, []
    if part:
        shows = 2 if many else 1                         # (digits after the point)
        long = len(part) > shows
        out.append((0.5 if long else 0.3 if len(part) < shows else 0, float(f"{whole}.{part[:shows]}")))
        if long and "14" in part:
            out.append((0.2, float(f"{whole}.{part.replace('14', '4', 1)[:shows]}")))
        if "14" in whole:
            out.append((1, float(f"{whole.replace('14', '4', 1)}.{part[:shows]}")))
        if many and len(whole) == 2:
            out.append((1, float(f"{whole[0]}.{whole[1]}{part[0]}")))
        if not sign and len(whole) > 2 and not many:
            out.append((2, float(f"{whole[1:]}.{part[0]}")))
        return out
    out.append((3 if many and len(whole) > 1 else 0 if part is None else 0.5, float(whole)))              # ("79.%": the digit after the point is gone)
    if part is None and len(whole) > (1 if many or stat in ("Range", "Punch Through", "Combo Duration", "Initial Combo") else 2):
        out.append((1, float(f"{whole[0]}.{whole[1:]}" if many else f"{whole[:-1]}.{whole[-1]}")))
    return out


_READ_PERCENT = re.compile(r"(?<=[\d.,])\s?[0OoQ]\s?/\s?(?:[0OoQ]{1,2}|50?)(?=[^\w%]|$|[A-Z])")            # ("+141.70/0 Toxin", "+107.20/00Gas")
_READ_LOCK = re.compile(r"^\W*[Oo0QD]\W{0,2}(?=[+\-~\u2212\u2013\u2014xX×]\s?\d)")      # (the padlock of a locked stat reads as an O)
_RIVEN_ICONS = ("Heat", "Cold", "Electricity", "Toxin", "Blast", "Corrosive", "Gas", "Magnetic", "Radiation", "Viral", "Impact", "Puncture", "Slash")        # with a picture in front


def riven_in_picture(lines, kinds, weapon=None):
    """
    The riven in a picture. lines: ScreenReader's, a few looks at it. kinds: load_riven_kinds', weapon: the one it's for if the picture doesn't say. -> {"weapon" ("" when it can't tell), "kind",
    "pos" / "neg": [(stat, number)] as check_riven takes them, "rank", "mr", "rolls" (None: can't tell), "fits": do these numbers make a riven?,
    "named": is that also what its name says (None: that can't be read)?, "looks": how many looks read each number like that}, or None without two stats in it. What the reader lost (a point, a minus, one
    of the positives' names) is put back where only that gives numbers a riven can have, or the riven's name says it.
    """
    looks = {}
    for line in lines:
        looks.setdefault(line.get("pass", 0), []).append(_READ_LOCK.sub("", _READ_PERCENT.sub("%", line["text"])))
    names = {_fold(n): n for n in kinds}
    above = lambda texts: list(itertools.takewhile(lambda t: not re.match(r"\W*[xX]?\s?\d+[.,]\d", t), texts))
    read_as, sure = max((_riven_weapon_known(" ".join(above(t)) or " ".join(t), names) for t in looks.values()), key=lambda w: w[1], default=(None, 0))
    weapon = read_as or (weapon if weapon in kinds else None)
    guesses = [kinds[weapon]] if weapon else ["Rifle", "Melee"]
    read = {kind: [_riven_lines(t, kind) for t in looks.values()] for kind in guesses}
    known = lambda got: tuple(s for s, *_ in got if s)
    kind = max(guesses, key=lambda k: max(((len(known(got)), sure) for got, sure, *_ in read[k]), default=(0, 0)))
    orders = [known(got)[:4] for got, *_ in read[kind]]
    stats = max(orders, key=lambda o: (len(o), orders.count(o)), default=())             # the most stats, and what most looks agree on
    says = next((x for x in (_riven_name_says(above(t), kind) for t in looks.values()) if x), None)
    gots = [got for got, *_ in read[kind]]
    first = lambda table: next((x for x in table if x is not None), None)
    out = {"weapon": weapon or "", "kind": kind if weapon else "", "mr": first(mr or None for *_, mr, _r in read[kind]), "rolls": first(r for *_, r in read[kind])}
    base = _riven_base(weapon or "", kind)[1:]

    def agrees(best, order):
        good = [s for n, s in enumerate(order) if n != best[1]]
        return len(good) == len(says) and any(all(s in part for s, part in zip(p, says)) for p in itertools.permutations(good))
    best = _riven_fit(stats, gots, kind, *base) if len(stats) > 1 else None
    if not (best and (not says or agrees(best, stats))):
        for order in _riven_orders(gots, says or []):    # a number without a name, or a name that was read wrong
            got = _riven_fit(order, gots, kind, *base)
            if got and says and agrees(got, order):      # (two names are gone: the one that rolled higher comes first in the riven's name)
                rolled = {s: _riven_roll(s, n, kind, 1, *base, got[2])[1] for s, n in zip(order, got[3])}
                good = sorted((s for n, s in enumerate(order) if n != got[1]), key=lambda s: -rolled[s])
                got = got[0] + 0.5 * (not all(s in part for s, part in zip(good, says))), *got[1:]
            if got and (agrees(got, order) if says else True) and (best is None or says and not agrees(best, stats) or got[0] < best[0]):
                best, stats = got, order
    if len(stats) < 2:
        return None
    if best:
        _cost, lost, rank, numbers = best
        pairs, named = list(zip(stats, numbers)), agrees(best, stats) if says else None
        good, said = [p for n, p in enumerate(pairs) if n != lost], _riven_said_numbers(stats, gots)
        many = min(-sum(x[1] for (value, _minus), x in said[s].items() if value == number) for s, number in pairs)
        return {**out, "looks": many, "pos": good, "neg": [p for n, p in enumerate(pairs) if n == lost], "rank": rank, "named": named or (None if says and len(says) < len(good) else named),
                "fits": bool(weapon) and not (says and len(says) > len(good))}                   # (its name has a part for each positive; half of it can be missing)
    said = _riven_said_numbers(stats, gots)
    plain = [(s, *min(said[s].items(), key=lambda x: x[1])[0]) for s in stats]          # nothing fits: as it was read, for you to look at
    lost = next((n for n, x in reversed(list(enumerate(plain))) if _riven_down(*x)), None)
    lost = 3 if lost is None and len(plain) == 4 else lost
    return {**out, "pos": [x[:2] for n, x in enumerate(plain) if n != lost][:3], "neg": [x[:2] for n, x in enumerate(plain) if n == lost],
            "rank": RIVEN_MAX_RANK, "fits": False, "named": None, "looks": 0}


def _riven_down(stat, number, minus):
    """Is that a negative, as it was read?"""
    return number < 1 if stat in RIVEN_FACTIONS else minus != (stat == "Recoil")


def _riven_said_numbers(stats, gots):
    """{stat: {(number, was there a minus): (the least that was made up, minus how many looks)}} out of a few looks (_riven_lines). A number without a name,
    or the one name that's different, counts for the stat in its place."""
    said = {s: {} for s in stats}
    for got in gots:
        in_place = len(got) == len(stats) and sum(s not in (None, x) for (s, *_), x in zip(got, stats)) < 2
        for n, (stat, sign, whole, part) in enumerate(got):
            stat = stats[n] if in_place else stat
            for cost, number in _riven_numbers(stat, sign, whole, part) if stat in said else ():
                key = number, sign == "-"
                least, looks_like = said[stat].get(key, (9, 0))
                said[stat][key] = min(cost + 0.1 * (len(got) < len(stats)), least), looks_like - 1
    return said


def _riven_orders(gots, says):
    """The stats those looks (_riven_lines) can stand for together, when none of them has them all: each look can have missed another name, and what's in the riven's name
    but not among the stats goes where one is missing or doesn't belong. says: _riven_name_says', [] without one."""
    out = []
    for many in sorted({len(got) for got in gots if 2 <= len(got) <= 4}, reverse=True):
        slots = []
        for column in zip(*([s for s, *_ in got] for got in gots if len(got) == many)):
            names = [s for s in column if s and s not in slots]
            slots.append(max(names, key=names.count) if names else None)
        empty = [n for n, s in enumerate(slots) if s is None]
        if not empty:
            out.append(tuple(slots))
        odd = [n for n, s in enumerate(slots) if s and not any(s in part for part in says)]
        for gaps in ([empty] if empty else [[n] for n in odd]) if len(empty) < 3 else ():
            for wanted in itertools.product(*map(sorted, says)):
                left = [s for s in wanted if s not in slots]
                for put in itertools.permutations(left, len(gaps)) if len(left) >= len(gaps) else ():
                    order = tuple(put[gaps.index(n)] if n in gaps else s for n, s in enumerate(slots))
                    if len(set(order)) == many and order not in out:
                        out.append(order)
    return out


def _riven_fit(stats, gots, kind, disposition, bases):
    """Which numbers those stats have to have to be a riven: (how much had to be made up, which one is the negative: its place, its rank, the numbers). None: it can't be one."""
    said, best = _riven_said_numbers(stats, gots), None
    for lost in (None, *(range(len(stats) - 1, -1, -1) if len(stats) > 2 else ())):              # which one is the negative: it's the last one
        shape = _RIVEN_FACTOR.get((len(stats) - (lost is not None), int(lost is not None)))
        for rank in (RIVEN_MAX_RANK, 0, *range(1, RIVEN_MAX_RANK)) if shape else ():
            cost, picked = (0 if rank == RIVEN_MAX_RANK else 1 if rank == 0 else 3) + (4 if lost is not None and lost < len(stats) - 1 else 0), []
            for n, stat in enumerate(stats):
                fits = []
                for (number, minus), (made_up, looks_like) in said[stat].items():
                    _tag, roll, off = _riven_roll(stat, number, kind, shape[n == lost], disposition, bases, rank)
                    if roll is not None and 0.898 - off <= roll <= 1.102 + off:
                        fits.append((made_up + 2 * (_riven_down(stat, number, minus) != (n == lost)), looks_like, number))
                if not fits:
                    break
                cost, picked = cost + min(fits)[0], picked + [min(fits)[2]]
            else:
                if best is None or cost < best[0]:
                    best = cost, lost, rank, picked
    return best


RIVEN_URL = f"https://github.com/{GITHUB_REPO}/releases/download/prices/riven-history.json.gz"
RIVEN_DAY_FILE = os.path.join(HERE, "reliquary_riven_history.json.gz")      # the last one downloaded
RIVEN_LATE = 7                                 # days old it may be before one by one
RIVEN_ASKS = 3                                 # how many of the cheapest make it (the job has to make the old days again)
# a jump that isn't one: with a single seller the trash price is whatever they ask (Dex Nikana: 50p, 1,500p for a day, 30p)
RIVEN_JUMP = 2                                 # this many times the usual price
RIVEN_JUMP_PAST = 4                            # in the days before, where the file doesn't say how many sold it: this many times what's around it
RIVEN_JUMP_DAYS = 14                           # what's usual: the middle one of this many days before, if at least RIVEN_JUMP_LEAST are known
RIVEN_JUMP_LEAST = 5
RIVEN_SOLD_WEEKS = 4                           # nobody traded one last week: the week before, this far back
_riven_day_failed = {"ts": 0.0}
_riven_getting = threading.Lock()              # one download at a time: the app gets these by itself, and at Check prices
_riven_unfiled = {}                            # {weapon: the day of the file that turned out not to have it}
_riven_read = {"key": None, "got": (None, {})}
RIVEN_LOWS_FILE = os.path.join(HERE, "reliquary_riven_prices.json")
RIVEN_LOWS_KIND = "unrolled"                   # (before 2.47 the file held the cheapest of any riven: not kept)
RIVEN_LOWS_AGE = 12 * 3600
RIVEN_LOWS_DELAY = 6.0   # warframe.market's terms: 10 searches a minute for contracts (its rivens), not 3 a second
_riven_asked = {"ts": None}   # when the last search went out (time.monotonic), also in an earlier check


def load_riven_lows():
    """{weapon: {"low": its trash price or None, "cheap": the cheapest one's, "offline": True if nobody selling one is on, "slug",
    "sold": what unrolled ones sold for (None: not known), "ts", "day" if it's from the daily file}}, as last checked."""
    return _read_json(RIVEN_LOWS_FILE, {}).get("weapons") or {}


def riven_trash(asks):
    """The trash price from what unrolled rivens of a weapon are offered at (one per seller, cheapest first): the middle one of
    the first RIVEN_ASKS. None without any. The job, lookups and the graph all use this."""
    asks = asks[:RIVEN_ASKS]
    return asks[(len(asks) - 1) // 2] if asks else None


def _riven_usual(past):
    """What a weapon's trash price usually is, from [(day, plat)] up to then. None: not enough days."""
    past = [plat for d, plat in past if d >= past[-1][0] - RIVEN_JUMP_DAYS]
    return int(statistics.median_low(past)) if len(past) >= RIVEN_JUMP_LEAST else None


def riven_low(asks, trash, day=None):
    """riven_trash to show and count with: the usual price instead when only one player sells it, wants RIVEN_JUMP times that or more, and it wasn't
    already up the two days before. Looked up for 22 days of Nov and Dec 2026: with one seller nine of ten such jumps were gone within three days, with two or more
    they often stayed (Exergis, Vitrica). trash: the weapon's [(day, plat)] in the daily file, day: the one asks are from (None: now)."""
    low, past = riven_trash(asks), [x for x in trash if day is None or x[0] < day]
    usual = _riven_usual(past) if low and len(asks) == 1 else None
    if usual is None or low < RIVEN_JUMP * usual or all(plat >= 1.5 * usual for _d, plat in past[-2:]):
        return low
    return usual


def riven_days(row, day):
    """A weapon's [(day, plat)] trash prices without the jumps that weren't real: the last day's (riven_low), and before that one or two days at
    over RIVEN_JUMP_PAST times both what was usual and what came after. row: riven_file_check's, day: the file's."""
    trash, out = row["trash"], []
    for n, (d, plat) in enumerate(trash):
        if d == day:
            if riven_low(row["asks"], trash, day) != riven_trash(row["asks"]):
                continue
        else:
            usual = _riven_usual(trash[:n]) if n else None
            if usual and plat > RIVEN_JUMP_PAST * usual and any(plat > RIVEN_JUMP_PAST * p for _d, p in trash[n + 1:n + 3]):
                continue
        out.append((d, plat))
    return out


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


def riven_saved_day():
    """riven_file_check of the file that's here, (None, {}) without one. Read again only when it changed."""
    try:
        st = os.stat(RIVEN_DAY_FILE)
        key = RIVEN_DAY_FILE, st.st_mtime_ns, st.st_size
        if _riven_read["key"] != key:
            with open(RIVEN_DAY_FILE, "rb") as f:
                got = riven_file_check(f.read())
            _riven_read.update(key=key, got=got)
        return _riven_read["got"]
    except (OSError, ValueError):
        return None, {}


def riven_day(platform, now=None):
    """The daily riven file, as riven_file_check gives it: downloaded when there can be a newer one (tried again after
    DAILY_RETRY). (None, {}) without one, or when it's over RIVEN_LATE days old."""
    if platform != "pc":                                             # (only PC's listings are in it)
        return None, {}
    now = now or time.time()
    last = int(now // DAY) - 1
    with _riven_getting:
        day, weapons = riven_saved_day()
        if RIVEN_URL and (day is None or day < last) and now - _riven_day_failed["ts"] >= DAILY_RETRY:
            try:
                raw = http_bytes(RIVEN_URL, timeout=60)
                got = riven_file_check(raw)
                if day is None or got[0] > day:
                    day, weapons = got
                    with open(RIVEN_DAY_FILE + ".tmp", "wb") as f:
                        f.write(raw)
                    os.replace(RIVEN_DAY_FILE + ".tmp", RIVEN_DAY_FILE)
            except (OSError, ValueError, http.client.HTTPException) as e:
                logger.warning("riven prices from GitHub: %s", e)
            if day is None or day < last:
                _riven_day_failed["ts"] = now
    return (day, weapons) if day is not None and day >= last - RIVEN_LATE else (None, {})


@lru_cache(maxsize=1 << 12)
def riven_slug(weapon):
    """A weapon's name as warframe.market's addresses have it, as good as always."""
    return re.sub(r"[^a-z0-9]+", "_", weapon.lower().replace("&", "and")).strip("_")


def riven_history(slug):
    """{"trash": [(day since 1970, plat)], "sold": [(day a week's figures came out, plat)]} of a weapon, oldest first. Without jumps
    that weren't real (riven_days)."""
    day, file = riven_saved_day()
    row = file.get(slug)
    return {"trash": riven_days(row, day), "sold": row["sold"]} if row else {"trash": [], "sold": []}


# What buyers pay for: likely sales of single rivens, per weapon with their stats and what was asked. They're listings that are gone
# from warframe.market, which never says whether one was sold (about 2 in 3 are), so never call them just "sales". Made once a day by
# a job on GitHub (tools/riven_sales.py), without player names.

RIVEN_SALES_URL = f"https://github.com/{GITHUB_REPO}/releases/download/prices/riven-sales.json.gz"
RIVEN_SALES_FILE = os.path.join(HERE, "reliquary_riven_sales.json.gz")      # the last one downloaded
RIVEN_PAID_OF, RIVEN_PAID_LEAST = 10, 5         # the stats of this many of the dearest are counted, if at least that many went for
RIVEN_PAID_OVER = 1.5                          # this much more than usual (else it's only what unrolled ones cost)
_riven_sales_failed = {"ts": 0.0}
_riven_sales_read = {"key": None, "got": (None, {})}


def riven_sales_check(raw):
    """(day since 1970, {slug: [(day it was gone, plat asked, rerolls, positives, negatives)], newest first}) of a
    riven-sales.json.gz, stats as _riven_stat names them. Raises ValueError."""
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


def riven_sales_saved():
    """riven_sales_check of the file that's here, (None, {}) without one. Read again only when it changed."""
    try:
        st = os.stat(RIVEN_SALES_FILE)
        key = RIVEN_SALES_FILE, st.st_mtime_ns, st.st_size
        if _riven_sales_read["key"] != key:
            with open(RIVEN_SALES_FILE, "rb") as f:
                got = riven_sales_check(f.read())
            _riven_sales_read.update(key=key, got=got)
        return _riven_sales_read["got"]
    except (OSError, ValueError):
        return None, {}


def fetch_riven_sales(platform, now=None):
    """Download the likely sales when there can be newer ones (tried again after DAILY_RETRY). What's here stays when that
    doesn't work."""
    with _riven_getting:
        _riven_sales_download(platform, now or time.time())


def _riven_sales_download(platform, now):
    day, last = riven_sales_saved()[0], int(now // DAY) - 1
    if platform != "pc" or not RIVEN_SALES_URL or day is not None and day >= last or now - _riven_sales_failed["ts"] < DAILY_RETRY:
        return
    try:
        raw = http_bytes(RIVEN_SALES_URL, timeout=60)
        got = riven_sales_check(raw)[0]
        if day is None or got > day:
            with open(RIVEN_SALES_FILE + ".tmp", "wb") as f:
                f.write(raw)
            os.replace(RIVEN_SALES_FILE + ".tmp", RIVEN_SALES_FILE)
            day = got
    except (OSError, ValueError, http.client.HTTPException) as e:
        logger.warning("riven sales from GitHub: %s", e)
    if day is None or day < last:
        _riven_sales_failed["ts"] = now


def riven_paid(weapon, kind, most=4, tops=6):
    """
    What buyers pay for on a weapon, from the likely sales: {"usual": the middle price of all, "of": how many of the dearest ones are
    counted (0 = too few went for more than usual), "stats": [(stat, in how many of those)] most first, "tops": the dearest ones [{"price",
    "pos", "neg", "rerolls", "day"}], "since": the first day in the file}. None without any. kind: the riven's type.
    (Counting them, 93% were stats a list of good rolls has; the middle price of each stat's sales, 77%: most are unrolled ones.)
    """
    _day, by = riven_sales_saved()
    sales = _sales_of(weapon)
    if not sales:
        return None
    named = lambda stats: tuple("Attack Speed" if kind in ("Melee", "Zaw") and s == "Fire Rate" else s for s in stats)
    rows = [{"day": d, "price": plat, "rerolls": n, "pos": named(pos), "neg": named(neg)}
            for d, plat, n, pos, neg in sorted(sales, key=lambda r: (-r[1], -r[0]))]
    usual = int(statistics.median(r["price"] for r in rows))
    dear = [r for r in rows[:RIVEN_PAID_OF] if r["price"] >= RIVEN_PAID_OVER * usual]
    dear = dear if len(dear) >= RIVEN_PAID_LEAST else []
    has = {}
    for stat in (s for r in dear for s in r["pos"]):
        has[stat] = has.get(stat, 0) + 1
    return {"usual": usual, "of": len(dear), "tops": rows[:tops], "since": min(r[0] for x in by.values() for r in x),
            "stats": sorted(((s, n) for s, n in has.items() if n >= max(2, 0.3 * len(dear))), key=lambda x: (-x[1], x[0]))[:most]}


def _sales_of(weapon):
    """A weapon's likely sales as riven_sales_saved has them, [] without any."""
    _day, by = riven_sales_saved()
    if _riven_sales_read.get("of") is not by:                        # {its name as riven_slug has it: its name in the file}, the first one counts
        slugs = {}
        for s in by:
            slugs.setdefault(riven_slug(s), s)
        _riven_sales_read.update(slugs=slugs, of=by)
    slugs = _riven_sales_read["slugs"]
    slug = slugs.get(riven_slug(weapon)) or slugs.get(riven_slug(re.sub(r"\s*\(.*\)$", "", weapon)))
    return by.get(slug) or []


def _sales_by_roll(weapon):
    """{frozenset of positives: a weapon's likely sales with just those}, as the file names them."""
    sales = _sales_of(weapon)                            # (this also notices a new file)
    if _riven_sales_read.get("rolls_of") is not _riven_sales_read["got"][1]:
        _riven_sales_read.update(rolls={}, rolls_of=_riven_sales_read["got"][1])
    done = _riven_sales_read["rolls"]
    if weapon not in done:
        rolls = {}
        for row in sales:
            rolls.setdefault(frozenset(row[3]), []).append(row)
        done[weapon] = rolls                             # (only now: another thread can ask for them too)
    return done[weapon]


def riven_harmless(weapon, kind, sheet, yours=True):
    """The negatives that do no harm on a weapon, as rate_riven sees it: the sheet's for it, else RIVEN_FINE_NEG without the stats its rolls want, what's
    harmless in a roll of your own, and what you called harmless on it (my_negs; not with yours=False). "Anything" in it = any does. sheet: riven_rolls'."""
    named = lambda steps: {s for step in steps for s, _ in step}
    rolls = sheet_rolls(weapon, kind, sheet or {})
    fine = set().union(*(named(r["neg"]) for r in rolls)) or set(RIVEN_FINE_NEG) - set().union(*(named(slot) for r in rolls for slot in r["pos"]))
    return frozenset(fine.union(my_negs(weapon, sheet) if yours else (), *(r["neg"] for r in my_rolls(weapon, sheet)))) - {"Nothing"}


def riven_past(weapon, kind, pos, neg, sheet, mine=()):
    """
    What rivens with this very roll likely sold for, the newest first: [{"price", "neg", "rerolls", "day", "yours", "same": the same negative too}]. d, Dec 26: "Show past sales but only for
    similar rolls. A harmless neg can equate to any other harmless but the positives should match. If the neg isn't harmless it shouldn't match". So: all the
    same positives, and a harmless negative on both or none on both. pos / neg: names of stats. mine: my_riven_sales', the ones whose negative is known count too.
    """
    fine = riven_harmless(weapon, kind, sheet)
    harmless = lambda stats: "Anything" in fine or fine.issuperset(stats)
    named = lambda stats: tuple("Attack Speed" if kind in ("Melee", "Zaw") and s == "Fire Rate" else s for s in stats)
    if not harmless(neg):
        return []
    want, filed = frozenset(pos), frozenset("Fire Rate" if s == "Attack Speed" else s for s in pos)         # (as the file calls it)
    rows = [{"price": plat, "neg": named(bad), "rerolls": n, "day": day, "yours": False} for day, plat, n, _good, bad in _sales_by_roll(weapon).get(filed, ())]
    own = [{"price": r["price"], "neg": tuple(r["neg"]), "rerolls": r["rolls"], "day": int(r["ts"] // DAY), "yours": True} for r in mine
           if r["neg"] is not None and not r["with"] and _fold(r["weapon"]) == _fold(weapon) and frozenset(r["pos"]) == want]
    twice = lambda r: any(r["rerolls"] == o["rerolls"] and set(r["neg"]) == set(o["neg"]) and abs(r["day"] - o["day"]) <= 3 for o in own)
    rows = own + [r for r in rows if not twice(r)]       # (yours was on warframe.market too)
    return sorted(({**r, "same": set(r["neg"]) == set(neg)} for r in rows if bool(r["neg"]) == bool(neg) and harmless(r["neg"])), key=lambda r: -r["day"])


RIVEN_LISTED_DAYS = 90       # a listing nobody touched for longer has often sold already


def rivens_listed_like(found, pos, neg, fine, now):
    """
    Of the rivens for sale (riven_finds' rows), the ones like yours, + "same": the identical ones first, then the cheapest. d, Dec 26: "can show similar (different harmless neg) and
    identical". Identical = the same positives and the same negative, similar = the same positives and another harmless negative (riven_past's rule). pos / neg: names of
    stats, fine: riven_harmless'.
    """
    harmless, out = lambda stats: "Anything" in fine or fine.issuperset(stats), []
    for r in found:
        bad = [x["stat"] for x in r["neg"]]
        same = set(bad) == set(neg)
        if {x["stat"] for x in r["pos"]} == set(pos) and now - r["ts"] <= RIVEN_LISTED_DAYS * DAY and (same or bad and neg and harmless(bad) and harmless(neg)):
            out.append({**r, "same": same})
    return sorted(out, key=lambda r: (not r["same"], r["price"]))


def riven_past_says(past, short=False):
    """'Same roll likely sold for 900p, similar ones for 500p to 1,200p', '' without any. short: for where that doesn't fit. d, Dec 26: "don't say "same roll" unless identical"."""
    span = lambda rows: riven_past_text(rows).removeprefix("likely sold for ")
    same, close = [r for r in past if r["same"]], [r for r in past if not r["same"]]
    if short and same and close:
        return f"Likely sold for {span(same)}, similar {span(close)}"
    if same:
        return f"Same roll likely sold for {span(same)}" + (f", {'similar ones' if len(close) > 1 else 'a similar one'} for {span(close)}" if close else "")
    return f"{'Similar ones' if len(close) > 1 else 'A similar one'} likely sold for {span(close)}" if close else ""


def riven_past_text(past):
    """'likely sold for 500p' (or '300p to 900p'), '' without any."""
    if not past:
        return ""
    lo, hi = min(r["price"] for r in past), max(r["price"] for r in past)
    return f"likely sold for {lo:,}p" + (f" to {hi:,}p" if hi > lo else "")


def riven_sold_price(low, past):
    """(plat, is it from a sale?) for Rivens' Sold price. d, Dec 26: "Make that use the highest price, either trash or more likely what the similar roll sold for".
    low: a riven's own (its trash price), past: riven_past's."""
    trash, sold = (low or {}).get("low"), max((r["price"] for r in past), default=0)
    return (sold, True) if sold and sold >= (trash or 0) else (trash, False)


RIVEN_KEEP_OVER = 1.5        # a roll that sold for this many times the trash price isn't one to reroll


def riven_reroll(r):
    """Should you reroll this one instead of keeping it as it is? Why, "" = no. Not one you list or have in a build, only one that's rated Trash? or Unclear and isn't good for any build, and not
    when the same roll sold for clearly more than a trash one. r: a rivens_you_have row with "rate" and "past" (riven_past's)."""
    low = (r.get("low") or {}).get("low")
    if r.get("rate") not in ("Trash?", "Unclear") or r.get("fits") or r["equipped"] or r.get("price") or r.get("listed") or \
            any(x["price"] >= RIVEN_KEEP_OVER * (low or 0) for x in r.get("past") or ()):
        return ""
    return "It's not a good roll as far as the sheet knows, you don't have it listed, and it's not in a build." + (
        f" It's unrolled though, so you could also sell it as is for about {low:,}p." if low and not r["rolls"] else "")


def riven_says(r, past, asked=None):
    """What there is to say about the price of a riven someone shows you, a sentence each. r: check_riven's, past: riven_past's, asked: what they
    want for it, if you typed that."""
    low, out = (r.get("low") or {}).get("low"), []
    if low:
        out.append(f"Unrolled {r['weapon']} rivens go for about {low:,}p.")
    if past:
        out.append(riven_past_says(past) + ".")
    elif riven_sales_saved()[0] is not None:
        out.append("No past sales of this roll or a similar one.")
    if asked:
        under = sum(asked < x["price"] for x in past)
        if low and asked <= low:
            out.append(f"{asked:,}p is no more than an unrolled one goes for.")
        elif past:
            than = f"less than {under} of those {len(past)}" if 0 < under < len(past) else ("less than all of those" if len(past) > 1 else "less than that") if under else \
                ("more than all of those" if len(past) > 1 else "more than that") if asked > max(x["price"] for x in past) else \
                "as much as the most expensive of those" if len(past) > 1 else "the same"
            out.append(f"{asked:,}p is {than}.")
        elif low:
            out.append(f"{asked:,}p is {asked / low:.1f}\u00d7 an unrolled one.".replace(".0\u00d7", "\u00d7"))
    return out


def riven_weapon_rows(names, rivens=()):
    """
    Which weapons' rivens go for the most: [{"weapon", "slug", "low" (trash price), "change" (its % in 30 days, None if not known), "moved" (the
    same in plat), "sold" (what unrolled ones went for last week), "week" (likely sales a week), "rolled" (what rolled ones usually went for, from 5 on), "top" (the most
    expensive one), "have" (your unveiled ones)}], the highest trash price first. names: weapon names. PC only, from the saved files.
    """
    day, file = riven_saved_day()
    if day is None:
        return []
    names, mine = {riven_slug(n): n for n in names}, {}
    for r in rivens:
        mine[riven_slug(r["weapon"])] = mine.get(riven_slug(r["weapon"]), 0) + 1
    out, last = [], riven_sales_saved()[0]
    for slug, row in file.items():
        weapon, low, past = names.get(slug) or slug.replace("_", " ").title(), riven_low(row["asks"], row["trash"], day), dict(riven_days(row, day))
        before = next((past[day - 30 - k] for k in range(4) if day - 30 - k in past), None)
        sales = _sales_of(slug)
        rolled = [plat for _d, plat, n, _p, _n in sales if n]
        out.append({"weapon": weapon, "slug": slug, "low": low, "offline": row["offline"], "sold": riven_sold(row, day),
                    "change": round((low / before - 1) * 100) if low and before else None, "moved": round(low - before) if low and before else None,
                    "week": round(sum(d > last - 28 for d, *_ in sales) / 4, 1) if last else None,
                    "rolled": int(statistics.median(rolled)) if len(rolled) >= 5 else None,
                    "top": max((plat for _d, plat, *_ in sales), default=None), "have": mine.get(slug, 0)})
    return sorted(out, key=lambda r: (-(r["low"] or 0), r["weapon"]))


def riven_sold(row, day):
    """What unrolled ones sold for (the middle one of all trades of the last week that had any), None if that's long ago."""
    past = [plat for d, plat in (row or {}).get("sold") or [] if d > day - 7 * RIVEN_SOLD_WEEKS]
    return past[-1] if past else None


def riven_real(prices):
    """Prices, one per seller, cheapest first, without the ones that aren't meant: 1p with "PMO" (send me an offer) on a Torid that
    everyone else has at 300. That's under 5p where the next two sellers want 25p or more. (5p for one at 40 can be real.)"""
    meant = [p for p in prices if p >= 5]
    return meant if len(meant) > 1 and meant[0] >= 25 else prices


def riven_asks(reply, me=""):
    """(what others than `me` ask for an unrolled one, one price per seller, cheapest first; only offline sellers?) in a riven
    auction search. Someone online counts first: an old listing of a player who's gone isn't a price you can get. Without
    prices that aren't meant (riven_real)."""
    on, off = {}, {}
    for a in ((reply or {}).get("payload") or {}).get("auctions") or []:
        price = a.get("buyout_price")
        owner = a.get("owner") or {}
        if price and not a.get("closed") and a.get("visible", True) and not (a.get("item") or {}).get("re_rolls") and \
                (owner.get("ingame_name") or "").lower() != (me.strip().lower() or None):
            side, who = off if owner.get("status") in (None, "offline") else on, owner.get("ingame_name")
            side[who] = min(price, side.get(who, price))
    return riven_real(sorted((on or off).values())), bool(off) and not on


def fetch_riven_lows(rivens, platform, me="", progress=None, stop=None, now=None, status=None, ask=None, live=False,
                     look=True):
    """The trash price of every weapon in `rivens`: from the daily file, and what's not in it looked up on warframe.market
    (one request each). Lookups under RIVEN_LOWS_AGE old are kept if they're newer than the file and you asked for them.
    live: you ask for these, look them all up now. look=False: only the file. me: your warframe.market name, so your own listings don't count. When warframe.market says to slow down it
    waits as long as asked (status(text) says so), twice at most, then carries on where it was.
    ask(count): as in scan.
    Keeps what it has, returns how many got a price now. Raises Stopped / RuntimeError."""
    now = now or time.time()
    fetch_riven_sales(platform, now)
    saved = _read_json(RIVEN_LOWS_FILE, {})
    lows = dict(saved.get("weapons") or {}) if (saved.get("platform"), saved.get("kind")) == (platform, RIVEN_LOWS_KIND) else {}
    age = lambda weapon: (lows.get(weapon) or {}).get("ts", 0)
    old = lambda weapon: live or now - age(weapon) > RIVEN_LOWS_AGE
    rivens = sorted(rivens, key=lambda r: age(r["weapon"]))                    # oldest first: Stop and later carry on
    day, daily = file_day, file = riven_day(platform, now)
    if live:
        day, daily = None, {}
    # (the file goes before what one look found, unless you asked for that after the file's day was over)
    yours = lambda weapon: (lows.get(weapon) or {}).get("asked") and age(weapon) >= (day + 1) * DAY
    todo = {r["weapon"]: r.get("path") for r in rivens if (old(r["weapon"]) if day is None else
            (old(r["weapon"]) or not yours(r["weapon"])) and (lows.get(r["weapon"]) or {}).get("day") != day)}
    if day is not None:                                  # known not to be in this file: nothing to ask for again
        todo = {w: path for w, path in todo.items() if _riven_unfiled.get(w) != day or look and old(w)}
    if not todo or not look and day is None:
        return 0
    market = (get("/riven/weapons", platform) or {}).get("data") or []
    by_ref = {w.get("gameRef"): w["slug"] for w in market if w.get("slug")}
    by_name = {name_of(w).lower(): w["slug"] for w in market if w.get("slug")}
    slug_of = lambda weapon, path=None: path and by_ref.get(path) or by_name.get(weapon.lower()) or \
        riven_slug(weapon)
    filed = 0
    if daily:
        listed = load_my_rivens().get("rivens") or [] if me.strip() else []
        own = {}
        for r in listed:
            if r.get("weapon"):
                own.setdefault(slug_of(r["weapon"]), []).append(r["price"])
        for weapon, path in list(todo.items()):
            slug = slug_of(weapon, path)
            if slug not in daily:
                _riven_unfiled[weapon] = day
                if not old(weapon):
                    del todo[weapon]
            else:
                row = daily[slug]
                asks = list(row["asks"])
                for price in own.get(slug, ()):                                  # not your own
                    if price in asks:
                        asks.remove(price)
                lows[weapon] = {"low": riven_low(asks, row["trash"], day), "cheap": asks[0] if asks else None, "offline": row["offline"],
                                "sold": riven_sold(row, day), "slug": slug, "ts": (day + 1) * DAY, "day": day}
                del todo[weapon]
                filed += 1
        _write_json(RIVEN_LOWS_FILE, {"platform": platform, "kind": RIVEN_LOWS_KIND, "weapons": lows})
        logger.info("riven prices: %d weapons from the file of %s, %d to look up", filed, _day_name(day), len(todo))
    if not look:
        return filed
    if ask and todo:
        ask(len(todo))
    done = waits = 0
    short = lambda why: RuntimeError(f"{why}. {done} of {len(todo)} weapons are done and saved. Press Check prices again in a few minutes for the "
                                     "rest")

    def pause(seconds):
        nonlocal waits
        waits += 1
        if waits > 2:
            raise short("warframe.market is limiting us")
        if status:
            status(f"warframe.market wants us to slow down, going again in {seconds:.0f} s ({done} of {len(todo)} weapons done)")
        rest(time.monotonic() + seconds)

    def rest(until):
        while time.monotonic() < until:
            if stop is not None and stop.is_set():
                raise Stopped()
            time.sleep(min(0.5, max(0, until - time.monotonic())))
    save = lambda: _write_json(RIVEN_LOWS_FILE, {"platform": platform, "kind": RIVEN_LOWS_KIND, "weapons": lows})
    try:
        for weapon, path in todo.items():
            if stop is not None and stop.is_set():
                raise Stopped()
            slug = slug_of(weapon, path)
            if _riven_asked["ts"] is not None:
                rest(_riven_asked["ts"] + RIVEN_LOWS_DELAY)
            _riven_asked["ts"] = time.monotonic()
            reply = get_v1(f"/auctions/search?type=riven&sort_by=price_asc&re_rolls_max=0&weapon_url_name={urllib.parse.quote(slug)}", platform,
                           on_limit=pause)
            if reply is None:
                raise short("warframe.market didn't answer")
            asks, offline = riven_asks(reply, me)
            past = (file.get(slug) or {}).get("trash") or []
            lows[weapon] = {"low": riven_low(asks, past), "cheap": asks[0] if asks else None, "offline": offline, "slug": slug,
                            "sold": riven_sold(file.get(slug), file_day) if file else None, "ts": now,
                            **({"asked": True} if live else {})}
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
    slug = riven_slug(weapon)
    return f"https://warframe.market/auctions/search?type=riven&weapon_url_name={slug}&sort_by=price_asc"


RIVEN_FIND_GAP = 0.4                                     # seconds between two searches: warframe.market takes 3 a second


def riven_finds(reply, weapon, kind, me=()):
    """
    The rivens for sale in a search on warframe.market, as rows like check_riven's with "id" (the listing's), "price", "seller", "status" ("ingame", "online", "offline") and "ts":
    when the listing was last changed. Only the ones with a price to buy them for, not yours (me: your names). "old": its numbers can't be, most are from before rivens lost their
    dispositions (U44): it still has those stats, but nobody knows how good they are.
    """
    me = {name.lower() for name in me}
    names, out = {url: stat for stat, url in _WFM_STATS.items() if stat != "Attack Speed"}, []
    if kind in ("Melee", "Zaw"):
        names[_WFM_STATS["Attack Speed"]] = "Attack Speed"
    for a in ((reply or {}).get("payload") or {}).get("auctions") or []:
        item, owner, price = a.get("item") or {}, a.get("owner") or {}, a.get("buyout_price")
        if not price or a.get("closed") or not a.get("visible", True) or a.get("private") or (owner.get("ingame_name") or "").lower() in me:
            continue
        stats = [(names.get(s.get("url_name")), abs(s.get("value") or 0), bool(s.get("positive"))) for s in item.get("attributes") or []]
        good = sum(x[2] for x in stats)
        if good not in (2, 3) or len(stats) - good > 1 or not all(x[0] for x in stats):
            continue
        listed, r = item.get("mod_rank") if isinstance(item.get("mod_rank"), int) else RIVEN_MAX_RANK, None
        for rank in dict.fromkeys((min(max(listed, 0), RIVEN_MAX_RANK), RIVEN_MAX_RANK, 0)):                  # (some type the numbers of another rank than they say)
            try:
                r = check_riven(weapon, kind, [(s, n) for s, n, good in stats if good], [(s, n) for s, n, good in stats if not good], rank, item.get("re_rolls") or 0,
                                item.get("mastery_level"), (item.get("polarity") or "").title())
                break
            except ValueError:
                continue
        if not r:
            only = lambda side: [{"stat": s, "text": s, "grade": "", "how": 0 if good else 1} for s, _n, good in stats if good == side]
            name = f"{weapon} {(item.get('name') or '').capitalize()}".strip()
            r = {"weapon": weapon, "type": kind, "name": name, "link": f"[{name}]", "rank": listed, "rolls": item.get("re_rolls") or 0, "mr": item.get("mastery_level"),
                 "pos": only(True), "neg": only(False), "old": True}
        out.append({**r, "id": a.get("id"), "price": price, "seller": owner.get("ingame_name") or "", "status": owner.get("status") or "offline",
                    "ts": _iso_ts(a.get("updated") or a.get("created")) or 0})
    return out


def fetch_riven_finds(weapon, kind, searches, platform, me=(), progress=None):
    """
    Rivens for sale: riven_finds' for a few searches, each listing once, the cheapest first. searches: reliquary_rolls.Goal.searches', one request each (the
    100 cheapest that have all of that). progress(done, of how many). Raises RuntimeError when warframe.market doesn't answer.
    """
    slug, found = (load_riven_lows().get(weapon) or {}).get("slug") or riven_slug(weapon), {}
    for n, (pos, neg) in enumerate(searches):
        if progress:
            progress(n, len(searches))
        ask = {"type": "riven", "weapon_url_name": slug, "sort_by": "price_asc"}
        ask.update({key: ",".join(_WFM_STATS[s] for s in stats) for key, stats in (("positive_stats", pos), ("negative_stats", neg)) if stats})
        reply = get_v1("/auctions/search?" + urllib.parse.urlencode(ask), platform)
        if reply is None:
            raise RuntimeError("warframe.market didn't answer. Try again in a minute.")
        found.update({r["id"]: r for r in riven_finds(reply, weapon, kind, me)})
        if n + 1 < len(searches):
            time.sleep(RIVEN_FIND_GAP)
    logger.info("rivens for sale: %d for %s, %d searches", len(found), weapon, len(searches))
    return sorted(found.values(), key=lambda r: (r["price"], r["id"]))


def riven_listing_url(listing):
    """One riven listing on warframe.market."""
    return f"https://warframe.market/auction/{listing}"


def riven_text(r):
    """'Crita-acrican 1000p: +98.1% Crit Chance, ..., -40.2% Zoom' - one riven of a weapon already named."""
    name = r["name"][len(r["weapon"]):].strip() if r["name"].startswith(r["weapon"]) else r["name"]
    stats = riven_stats((r.get("pos") or []) + (r.get("neg") or []))
    return (name + (f" {r['price']}p" if r.get("price") else "") + (" (in use)" if r.get("equipped") else "")
            + (f": {stats}" if stats else ""))


# ---------- a picture of rivens, for selling them ----------
# The cards are drawn by reliquary_cards; Windows puts the words on them (PowerShell with System.Drawing, like the screen reader).

RIVEN_PICTURE_MAX = 30


def riven_picture_cards(rivens, prices=True):
    """What's on each riven's card in the picture, for reliquary_cards.picture: riven_card with the grades, the price under it, and what
    the card doesn't say."""
    return [{**riven_card(r), "grades": [x["grade"] for x in r["pos"] + r["neg"]], "price": f"{r['price']:,}p" if prices and r.get("price") else "",
             "note": "  \u00b7  ".join(x for x in ("" if r.get("rolls") else "Unrolled", f"Rank {r['rank']}" if r.get("rank") is not None else "") if x)}
            for r in rivens]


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
    static Bitmap Copy(Image old, int w, int h) {
        var to = new Bitmap(w, h, PixelFormat.Format24bppRgb);
        using (var g = Graphics.FromImage(to)) using (var at = new ImageAttributes()) {
            at.SetWrapMode(WrapMode.TileFlipXY);
            g.InterpolationMode = w == old.Width ? InterpolationMode.NearestNeighbor : InterpolationMode.HighQualityBicubic;
            g.PixelOffsetMode = PixelOffsetMode.HighQuality;
            g.DrawImage(old, new Rectangle(0, 0, w, h), 0, 0, old.Width, old.Height, GraphicsUnit.Pixel, at);
        }
        return to;
    }
    public static void Draw(string spec, string cards, string path, string small, int wide) {
        Bitmap bmp; using (var file = Image.FromFile(cards)) bmp = Copy(file, file.Width, file.Height);
        using (bmp) {
            using (var g = Graphics.FromImage(bmp)) {
                g.SmoothingMode = SmoothingMode.AntiAlias; g.TextRenderingHint = TextRenderingHint.AntiAlias;
                foreach (string line in spec.Split('\n')) {
                    string[] p = line.Split('\t');
                    if (p[0] == "box") Box(g, F(p[1]), F(p[2]), F(p[3]), F(p[4]), F(p[5]), C(p[6]));
                    if (p[0] == "text") Text(g, F(p[1]), F(p[2]), F(p[3]), F(p[4]), F(p[5]), p[6], C(p[7]), p[8]);
                }
            }
            bmp.Save(path, ImageFormat.Png);
            int w = Math.Min(wide, bmp.Width);
            using (var s = Copy(bmp, w, Math.Max(1, bmp.Height * w / bmp.Width))) s.Save(small, ImageFormat.Png);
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


def save_picture(cards, words, path, preview, wide):
    """A picture of cards as a PNG at `path`, and one at most `wide` pixels wide at `preview`. cards: them without their words, a BMP file's
    bytes; words: the instructions of reliquary_cards.picture. Raises RuntimeError."""
    drawn = os.path.abspath(path) + ".bmp"
    with open(drawn, "wb") as f:
        f.write(cards)
    try:
        _powershell("Add-Type -AssemblyName System.Drawing\n"
                    "Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition (Next)\n"
                    f"[RqPicture]::Draw((Next), (Next), (Next), (Next), {int(wide)})",
                    PICTURE_CS, words, drawn, os.path.abspath(path), os.path.abspath(preview))
    finally:
        os.remove(drawn)


def copy_picture(path):
    """Put a picture file on the clipboard, to paste in Discord. Raises RuntimeError."""
    _powershell("Add-Type -AssemblyName System.Drawing, System.Windows.Forms\n"
                "$i = [Drawing.Image]::FromFile((Next))\n"
                "[Windows.Forms.Clipboard]::SetDataObject($i, $true, 5, 100)\n$i.Dispose()", os.path.abspath(path))


def paste_picture(path):
    """The picture on the clipboard (or the picture file that was copied) as a BMP file at `path`. Raises RuntimeError without one."""
    _powershell("Add-Type -AssemblyName System.Drawing, System.Windows.Forms\n"
                "$to = Next\n$i = [Windows.Forms.Clipboard]::GetImage()\n"
                "if (-not $i) { foreach ($f in [Windows.Forms.Clipboard]::GetFileDropList()) { if ($f -match '\\.(png|jpe?g|bmp|gif)$') "
                "{ $i = [Drawing.Image]::FromFile($f); break } } }\n"
                "if (-not $i) { throw 'There is no picture on your clipboard.' }\n"
                "$i.Save($to, [Drawing.Imaging.ImageFormat]::Bmp)\n$i.Dispose()", os.path.abspath(path))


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


# ---------- trades from Warframe's own log (EE.log) ----------
# The game writes what's in a trade to its log when it asks "Are you sure you want to accept this trade?", and "The trade
# was successful!" when it's done. Read from there, trades count without AlecaFrame too, and with an arcane's rank, which
# AlecaFrame leaves out. English only. The log starts over each time the game starts, so its trades are kept in
# LOG_TRADES_FILE. The game writes it 8 KB at a time, so a trade can take from seconds to minutes to get there and
# AlecaFrame is often first. with_log_trades makes one trade of the two.

GAME_LOG = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Warframe", "EE.log")
LOG_TRADES_FILE = os.path.join(HERE, "reliquary_log_trades.json")
LOG_TRADES_MAX = 5000
LOG_NEAR = 15                        # seconds: AlecaFrame's time for a trade is within one of the log's
_LOG_LINE = re.compile(rb"(\d+\.\d{3}) \w+ \[")
_LOG_ASKS, _LOG_ASKED = b"accept this trade? You are offering:", b", title="
_LOG_DONE = b"The trade was successful!"
_LOG_CLOCK = re.compile(rb"(\d+\.\d{3}) .*Current time: .*\[UTC: \w{3} (\w{3}) +(\d+) (\d+):(\d+):(\d+) (\d{4})\]")
_LOG_LOGIN = re.compile(rb"\d+\.\d{3} Sys \[Info\]: Logged in (.+?)\.?\r?$")
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _open_shared(path):
    """Open a file another program is writing to read it, without being in its way: it can still write, rename and
    delete it."""
    if sys.platform != "win32":
        return open(path, "rb")
    import msvcrt
    from ctypes import wintypes as wt
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(path, 0x80000000, 7, None, 3, 0x80, None)      # read; others read, write, delete; has to exist
    if h is None or h == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return os.fdopen(msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY), "rb")


def log_began(line):
    """When the game started (epoch), if this line of its log says what time it is; else None."""
    m = _LOG_CLOCK.match(line)
    if not m or m[2].decode() not in _MONTHS:
        return None
    from datetime import datetime, timezone
    day, hour, minute, sec, year = map(int, m.groups()[2:])
    return datetime(year, _MONTHS.index(m[2].decode()) + 1, day, hour, minute, sec, tzinfo=timezone.utc).timestamp() - float(m[1])


class GameLog:
    """Reads trades from Warframe's log as it grows. It only ever reads."""

    def __init__(self, path=None):
        self.path = path or GAME_LOG
        self._start_over()

    def _start_over(self):
        self.head, self.at, self.rest = b"", 0, b""      # how the file starts, how far it's read, a line not whole yet
        self.began, self.until, self.account = None, None, None      # the times (epoch) it covers, who is logged in
        self._asking, self._offer = None, None           # the question while it's read, and what it said
        self.unread = 0                                  # trades that were done but couldn't be read

    def read(self):
        """Trades done since the last look, oldest first, for log_trade. OSError when there's no log."""
        done = []
        with _open_shared(self.path) as f:
            head = f.read(4096)
            if self.at and (f.seek(0, 2) < self.at or not head.startswith(self.head)):
                self._start_over()                       # the game was started again
            self.head = head
            f.seek(self.at)
            while data := f.read(1 << 20):
                self.at += len(data)
                lines = (self.rest + data).split(b"\n")
                self.rest = lines.pop()
                done += filter(None, map(self._line, lines))
                last = next((m for m in map(_LOG_LINE.match, reversed(lines)) if m), None)
                if last and self.began:
                    self.until = self.began + float(last[1])
        return done

    def _line(self, line):
        """One line of the log -> a trade, if it says one is done."""
        if self._asking and not _LOG_LINE.match(line):
            self._asking.append(line)
            if _LOG_ASKED in line:
                self._offer, self._asking = self._read_offer(self._asking), None
            return None
        self._asking = None                              # (another line in the middle of the question)
        if _LOG_ASKS in line:
            self._offer, self._asking = None, [line]
        elif _LOG_DONE in line:
            offer, self._offer = self._offer, None
            if offer:
                return offer
            self.unread += 1
        elif b"Logged in " in line and (m := _LOG_LOGIN.match(line)):
            self.account = _plain_name(m[1].decode("utf-8", "replace"))
        elif self.began is None:
            self.began = log_began(line)
        return None

    def _read_offer(self, lines):
        """The question's lines -> {"ts", "user", "account", "gave": [(name as the game says it, how many)], "got"}."""
        ts, text = float(_LOG_LINE.match(lines[0])[1]), b"\n".join(lines).decode("utf-8", "replace")
        text = text[:text.rindex(_LOG_ASKED.decode())].partition(_LOG_ASKS.decode())[2]
        m = re.search(r"\n\s*and will receive from (.+?) the following:", text)
        if not m or self.began is None:
            return None

        def things(part):
            out = []
            for name in filter(None, map(str.strip, re.split(r"[\r\n]+", part))):
                n = re.fullmatch(r"(.+?) x ([\d,.]+)", name)
                out.append((n[1], int(re.sub(r"\D", "", n[2]))) if n else (name, 1))
            return out
        return {"ts": round(self.began + ts, 3), "user": hidden_name(m[1]), "account": self.account,
                "gave": things(text[:m.start()]), "got": things(text[m.end():])}


class MissionLog:
    """
    Says from Warframe's log if you're in a mission that isn't a fissure. It only ever reads. The level that loaded says mission or ship (relays, the dojo and the open worlds
    count as the ship here), and the mission you picked says fissure, before it loads.
    """
    _SAYS = re.compile(rb"Game successfully connected to: (?P<level>[^\s]+)|Set squad mission:(?P<picked>[^\n]*)|(?P<fissure>activeMissionTag=Void|Got Mission: [^\n]*Fissure)")

    def __init__(self, path=None):
        self.path = path or GAME_LOG
        self.at, self.head, self.rest = 0, b"", b""      # how far it's read, how the file starts, a line not whole yet
        self.mission = self.fissure = False

    def resting(self):
        """In a mission that isn't a fissure, as far as the log says. False without a log."""
        return self.where() == "mission"

    def where(self):
        """"ship", "mission" or "fissure"."""
        try:
            with _open_shared(self.path) as f:
                head = f.read(256)
                if f.seek(0, 2) < self.at or not head.startswith(self.head):
                    self.at, self.rest, self.mission, self.fissure = 0, b"", False, False         # the game was started again
                self.head = head
                f.seek(self.at)
                while data := f.read(1 << 20):
                    self.at += len(data)
                    lines, _, self.rest = (self.rest + data).rpartition(b"\n")
                    for m in self._SAYS.finditer(lines):
                        self._says(m)
        except OSError:
            return "ship"
        return "ship" if not self.mission else "fissure" if self.fissure else "mission"

    def _says(self, m):
        if m["level"]:
            self.mission = b"/Levels/Proc/" in m["level"] and b"/PlayerShip/" not in m["level"]
            if not self.mission:
                self.fissure = False
        elif m["picked"] is not None:
            self.fissure = b'VoidT' in m["picked"]
        else:
            self.fissure = True


def _plain_name(name):
    """A player's name without the platform's icon after it."""
    return re.sub(r"[\ue000-\uf8ff]", "", name).strip()


def hidden_name(name):
    """'Somebody' -> 'Som*****', the way AlecaFrame gives them: whole names of other players aren't kept."""
    return _plain_name(name)[:3] + "*****"


def _riven_word(name):
    """The stat part a riven's name ends with ('Crita-acrican') -> True for one the game can make."""
    starts, ends = ("|".join({v[i] for v in _RIVEN_STATS.values() if v[i]}) for i in (0, 1))
    return bool(re.fullmatch(rf"(?:(?:{starts})-)?(?:{starts})(?:{ends})", name, re.I))


def _log_item(name, find):
    """An item as the game's log names it -> (path like AlecaFrame's, rank or None). find: trade_finder's."""
    if name == "Platinum":
        return PLAT_PATH, None
    it, state, rank = find(AF_OTHER + name)
    bare = re.sub(r"\s*[\[(][^\])]*[\])]", "", _plain_name(name)).strip()
    if not it and bare.endswith("Riven Mod"):
        it = find(AF_OTHER + bare + " (Veiled)")[0]
    if it:
        veiled = next((p for p, slug in VEILED_RIVENS.items() if slug == it["slug"]), None)
        ref, was = split_refinement(it.get("gameRef") or "")
        if was or "relic" in (it.get("tags") or []) and ref:
            ref += next(k for k, v in REFINE_SUFFIX.items() if v == (state or "Intact"))
        return veiled or ref or AF_OTHER + name, rank
    weapon, _, stats = bare.rpartition(" ")
    if weapon and _riven_word(stats):
        return f"{AF_RIVEN}{weapon}/{stats}", rank
    return AF_OTHER + name, rank


def log_trade(raw, catalogue):
    """One of GameLog.read's trades -> a trade as parse_trades gives them, plus "account": whose it is."""
    find, t = trade_finder(catalogue), {k: raw[k] for k in ("ts", "user", "account")}
    for side in ("gave", "got"):
        count = {}
        for name, n in raw[side]:
            key = _log_item(name, find)
            count[key] = count.get(key, 0) + n
        t[side] = [[path, n] for (path, _rank), n in count.items()]
        t[f"{side}_ranks"] = [rank for _path, rank in count]
    t["plat_in"], t["plat_out"] = (sum(n for p, n in t[side] if p == PLAT_PATH) for side in ("got", "gave"))
    return t


def load_log_trades(sure=False):
    return _read_json(LOG_TRADES_FILE, {}, sure).get("trades") or []


def save_log_trades(trades):
    """Keep trades from the log. Returns the ones that weren't there yet (it's read from the start each time)."""
    with _file_lock:
        kept = load_log_trades(sure=True)
        new = [t for t in trades if not any(abs(t["ts"] - k["ts"]) < 0.5 for k in kept)]
        if new:
            _write_json(LOG_TRADES_FILE, {"trades": sorted(kept + new, key=lambda t: t["ts"])[-LOG_TRADES_MAX:]})
    return new


def _same_trades(trades, logged):
    """{place in AlecaFrame's trades: place in the log's} for the ones that are in both. trades: oldest first."""
    import bisect
    times, both, used = [t["ts"] for t in trades], {}, set()
    plat = lambda t: (t["plat_in"], t["plat_out"])

    def pair(within, same):
        close = []
        for j, new in enumerate(logged):
            if j not in used:
                for i in range(bisect.bisect_left(times, new["ts"] - within), bisect.bisect_right(times, new["ts"] + within)):
                    if i not in both and plat(trades[i]) == plat(new) and same(trades[i], new):
                        close.append((abs(times[i] - new["ts"]), i, j))
        for _d, i, j in sorted(close):
            if i not in both and j not in used:
                both[i] = j
                used.add(j)

    pair(LOG_NEAR, lambda a, b: True)
    # the PC's clock was put right, or it slept: the same deal with the same player, and neither has another half
    amount = lambda t: [sum(n for _p, n in t[side]) for side in ("gave", "got")]
    pair(DAY, lambda a, b: any(plat(a)) and a.get("user") == b.get("user") and amount(a) == amount(b))
    return both


def with_log_trades(trades, logged):
    """
    AlecaFrame's trades and the log's as one list, oldest first, each trade once. One that's in both has the log's time
    and the ranks AlecaFrame leaves out. The log has every account's trades, AlecaFrame's token is for one: once some
    are in both, only trades of that account are added.
    """
    if not logged:
        return trades
    trades = sorted(trades, key=lambda t: t["ts"])
    both = _same_trades(trades, logged)
    mine, theirs = {logged[j].get("account") for j in both.values()}, set(both.values())
    out = [t for j, t in enumerate(logged) if j not in theirs and (not mine or t.get("account") in mine)]
    for i, t in enumerate(trades):
        if i in both:
            new = logged[both[i]]
            t = {**t, "ts": new["ts"], "user": t.get("user") or new["user"]}
            for side in ("gave", "got"):
                ranks = list(t.get(f"{side}_ranks") or [None] * len(t[side]))
                for k, (path, n) in enumerate(t[side]):
                    said = [r for (p, m), r in zip(new[side], new[f"{side}_ranks"]) if p == path]
                    if ranks[k] is None and len(set(said)) == 1:
                        ranks[k] = said[0]
                t[f"{side}_ranks"] = ranks
        out.append(t)
    return sorted(out, key=lambda t: t["ts"])


def log_missed(log):
    """How many trades AlecaFrame saw during this log that aren't read from it: over 0, the game writes them another way
    now. The newest minutes don't count, the game may not have written those yet."""
    if not log.began or not log.until:
        return 0
    trades, both = _saved_stats().get("trades") or [], {}
    if logged := load_log_trades():
        trades = sorted(trades, key=lambda t: t["ts"])
        both = _same_trades(trades, logged)
    return sum(1 for i, t in enumerate(trades) if i not in both and log.began < t["ts"] < log.until - 60)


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


def relic_pay(r):
    """max_pay for a relic (relic_report's row). What's in it that Varzia sells next counts VARZIA_BUY less."""
    return max_pay(*r.get("buy") or (r["price"], r["ev_intact"], r["ev_radiant"]))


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
            raise RuntimeError("AlecaFrame didn't take the token for stats. Make a new public link in AlecaFrame (Stats > Create Public Link) with "
                               "the stats boxes ticked.")
        raise RuntimeError(f"Couldn't get your stats from AlecaFrame: HTTP {e.code}")
    stats = parse_stats(json.loads(raw))
    stats["fetched"] = time.time()
    with _file_lock:
        before = _saved_stats(sure=True)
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
    return {**stats, "trades": with_log_trades(stats["trades"], load_log_trades()), "kuva": load_kuva()}


def _saved_stats(sure=False):
    """AlecaFrame's stats as they were last downloaded."""
    return _read_json(STATS_FILE, {"points": [], "trades": [], "own_points": [], "last_update": None,
                                   "fetched": None}, sure)


def load_stats():
    """AlecaFrame's stats history, with the trades from Warframe's log among its trades, and your Kuva (load_kuva)."""
    stats = _saved_stats()
    return {**stats, "trades": with_log_trades(stats.get("trades") or [], load_log_trades()), "kuva": load_kuva()}


def stat_now(stats, key):
    """The newest number there is for something you have, such as "vitus". None: not known."""
    got = [(p["ts"], p[key]) for p in [*(stats.get("points") or [])[-30:], *(stats.get("own_points") or [])[-30:]] if p.get(key) is not None]
    return max(got)[1] if got else None


def merged_points(stats):
    """AlecaFrame's daily points plus Reliquary's own snapshots, in time order (near-duplicates dropped), and your Kuva, which
    has points of its own."""
    af = stats.get("points") or []
    af_ts = [p["ts"] for p in af]
    extra = [p for p in stats.get("own_points") or [] if all(abs(p["ts"] - t) > 120 for t in af_ts)]
    return sorted(af + extra + (stats.get("kuva") or []), key=lambda p: p["ts"])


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
    used = max(days.get(today, 0), sum(1 for t in stats.get("trades") or [] if t["ts"] // STAT_DAY == today))     # (the log can be first)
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
                        else f"You have {'it' if len(other) == 1 else 'some'} at r{other[-1]}" if other else "You're out of these")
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


# ---------- Stats, Worth: everything you could sell ----------
WORTH_FILE = os.path.join(HERE, "reliquary_my_worth.json")          # what it was worth each day; it can't be made again
WORTH_KINDS = ["Relics", "Prime parts", "Mods", "Arcanes", "Rivens", "Misc"]
WORTH_FRESH = 4 * DAY            # prices older than that aren't noted as today's
WORTH_WEEKS = 4                  # at most as many copies of a thing count as people buy in that time (12,000 Revenge aren't worth 160,000p)


def worth_now(items, relics, rivens, cache):
    """
    What everything you have goes for at saved prices: {"total", "kinds": [{"kind", "plat"}] most first, "top": [{"kind", "name", "slug", "n" (how
    many count), "each", "plat"}] most first, "priced": when its prices are from}. Copies in a build don't count, nor more than people buy in
    WORTH_WEEKS, and a set counts as its parts. A relic: what cracking it brings on average, as it's refined. A riven: its weapon's trash price,
    whatever it rolled. items: load_my_items', relics: relic_report's with "detail" {refinement: how many} where it's known, rivens:
    rivens_you_have's.
    """
    top, stamps = [], []
    for r in (items or {}).values():
        e = cache.get(r["slug"]) or {}
        if r["tab"] == "Sets" or not r["have"]:
            continue
        kind, free = "Prime parts" if r["tab"] == "Misc" and r["prime"] else r["tab"], free_copies(r)
        maxed, low, high = r.get("max_rank"), item_price(e), item_price(e, "max")
        up = sum(q for rank, q in free.items() if rank >= maxed) if maxed and high is not None else 0
        sold = lambda x: WORTH_WEEKS * ((x or {}).get("n_steady") or 0)
        few, many = min(up, sold(e.get("max"))), min((sum(free.values()) if maxed else r["have"]) - up, sold(e))
        plat, n = few * (high or 0) + many * (low or 0), few + many
        if plat:
            top.append({"kind": kind, "name": r["name"], "slug": r["slug"], "n": n, "each": plat / n, "plat": plat})
            stamps.append(entry_ts(e, "steady") or 0)
    for r in relics or []:
        by, n = r.get("ev_by") or {}, r["qty"]
        detail = {k: q for k, q in (r.get("detail") or {}).items() if q}
        plat = sum((by.get(k) if by.get(k) is not None else r["ev_intact"] or 0) * q for k, q in detail.items()) if sum(detail.values()) == n else \
            (r["ev_intact"] or 0) * n
        if plat:
            top.append({"kind": "Relics", "name": f"{r['relic']} Relic", "slug": None, "relic": r["relic"], "n": n, "each": plat / n, "plat": plat})
            stamps += [time.time() - p["age_min"] * 60 for p in r.get("parts") or [] if p.get("age_min") is not None]
    by_weapon = {}
    for r in rivens or []:
        price = (r.get("low") or {}).get("low")
        if price and not r.get("equipped"):
            by_weapon.setdefault(r["weapon"], []).append(price)
    top += [{"kind": "Rivens", "name": f"{w} riven", "slug": None, "n": len(p), "each": p[0], "plat": sum(p)} for w, p in by_weapon.items()]
    kinds = {}
    for x in top:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + x["plat"]
    return {"total": round(sum(kinds.values())), "priced": statistics.median(stamps) if stamps else None,
            "kinds": sorted(({"kind": k, "plat": round(v)} for k, v in kinds.items() if round(v)), key=lambda k: -k["plat"]),
            "top": sorted(top, key=lambda x: (-x["plat"], x["name"]))}


def load_worth():
    """[{"ts", "total", "plat", "kinds": {kind: plat}}], a day each, oldest first."""
    points = _read_json(WORTH_FILE, {}).get("points")
    return points if isinstance(points, list) else []


def note_worth(got, plat=None, now=None):
    """Remember worth_now for the graph: a point a day, the day's last one stays. Not when its prices are old. True if it was."""
    now = now or time.time()
    if not got["total"] or got["priced"] is None or now - got["priced"] > WORTH_FRESH:
        return False
    with _file_lock:
        if os.path.exists(WORTH_FILE) and not load_worth():      # (it can't be read right now: don't write over it)
            return False
        points = [p for p in load_worth() if p["ts"] // STAT_DAY != now // STAT_DAY]
        points.append({"ts": now, "total": got["total"], "plat": plat, "kinds": {k["kind"]: k["plat"] for k in got["kinds"]}})
        _write_json(WORTH_FILE, {"points": sorted(points, key=lambda p: p["ts"])})
    return True


def plat_goal(points, goal, now=None, days=30):
    """When you'll have `goal` plat at the pace of the last `days`: {"have", "per_day", "day" (epoch, None: not at this pace), "done"}. None without
    any plat known. points: merged_points."""
    now = now or time.time()
    series = stat_series(points, "plat")
    if not series:
        return None
    have = series[-1][1]
    old = [x for x in series if x[0] <= now - days * STAT_DAY] or series[:1]
    first, then = old[-1]
    gone = max((now - first) / STAT_DAY, 1)
    pace = (have - then) / gone if now - first >= 3 * STAT_DAY else 0
    left = goal - have
    return {"have": have, "per_day": pace, "done": left <= 0, "day": now + left / pace * STAT_DAY if left > 0 and pace > 0 and left / pace < 1000 else None}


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
    average plat per crack (expected value) at Intact and Radiant. Its "parts": rare ones first.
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
    soon = varzia_next()

    def entry(name):
        slug = slug_by_norm.get(norm(name))
        return slug, (cache.get(slug) if slug else None)

    def price_of(name):
        e = entry(name)[1]
        return e.get(by) if e else None

    def coming(name):                                                # does Varzia sell it next, and is it in nothing that drops?
        slug = slug_by_norm.get(norm(name))
        return bool(soon and slug and prime_key(slug) in soon["primes"] and norm(name) not in farmable)
    to_buyer = lambda name: (price_of(name) or 0) * (1 - VARZIA_BUY * coming(name))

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
                "outlook": outlook(e, RESURGENCE if norm(item_name) in in_varzia else None,
                                   soon if coming(item_name) else None),
            })
        parts.sort(key=lambda p: (p["price"] is not None, p["price"] or 0), reverse=True)
        best = parts[0] if parts and parts[0]["price"] is not None else None
        parts.sort(key=lambda p: RARITIES.index(p["rarity"]))            # as shown: gold at the top (d, Dec 24), each by price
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
            "buy": (max(to_buyer(p["name"]) for p in parts) if best else None,                  # (relic_pay)
                    expected_value(intact, to_buyer), expected_value(radiant, to_buyer) if radiant else None),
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


# ---------- relic runs from Recruiting chat on screen (Relic Runs > In chat) ----------
_RUN_NAME = re.compile(r"(?<![A-Za-z])(?:(lith|meso|neo|axi|requiem)[\s_-]*)?([a-z]\d{1,2}|(?<=requiem )(?:i{1,3}|iv))(?![A-Za-z0-9/])", re.I)
_RUN_ERA = re.compile(r"(?<![A-Za-z])(lith|meso|neo|axi)(?![A-Za-z]|[\s_-]*[A-Za-z]\d)", re.I)
_RUN_HOSTS = re.compile(r"(?<![a-z])(?:h|hosts?|hosting|lfm|lf\s?\d\s?m?|lf\s?m(?:ore|embers?)|\d\s?more(?!\s*(?:times?|runs?))|need\s?\d|radshare|squad|join\s+me|with\s+me|[dp]m\s+(?:me\s+)?for\s+inv(?:ite)?)(?![a-z/])", re.I)
_RUN_LOOKS = re.compile(r"(?<![a-z])(?:lf|lfg|lfh|looking\s+for|look\s+for|wtj|join(?:ing)?|any(?:one|1|body)?\s+(?:is\s+)?host\w*|need\s+(?:a\s+)?(?:host|help|\[)|"
                        r"can\s+(?:some|any)(?:one|1|body)|(?:some|any)(?:one|1|body)\s+(?:doing|farming|running|want\s+to\s+help))", re.I)
_RUN_EITHER = re.compile(r"(?<![a-z])(?:lf[gm]?\s*/\s*h(?:ost(?:ing)?)?|h(?:ost(?:ing)?)?\s*/\s*lf[gm]?)(?![a-z])", re.I)          # 'lf/h': joins or hosts
# selling, buying and questions: no group, even with a relic in it
_NO_GROUP = re.compile(r"(?<![a-z])(?:wt[bst]|buying|selling|trad(?:e|ing)|how\s+(?:do|to|can|much)|where|what|which|wth|worth|price|clan)(?![a-z])", re.I)
_GROUP_SPOTS = re.compile(r"(?<![\d/])([0-8])\s*/\s*([2-8])(?![\d/])")
_GROUP_NEEDS = re.compile(r"(?<![a-z\d])(?:need(?:s|ing)?|lf|looking\s+for|\+)\s*([1-7])(?!\d|\s*(?:p\b|/|b\d|x\b|runs?\b|cycles?\b))|"
                          r"(?<![\d/])([1-7])\s*(?:more(?!\s*(?:times?|runs?))|spots?|slots?|open)(?![a-z])|(?<![a-z])(last)\s+(?:one|spot|slot)", re.I)
_GROUP_FULL = re.compile(r"\W*(?:(?:now\s+|ty\s+|thx\s+)?(?:full|closed|filled)(?:\s+(?:ty|thx|thanks|now))?)\W*$", re.I)


def look_at_recruiting(reader, area):
    """One look at Recruiting chat: [(time, who, text)] top to bottom, or None when chat is on another tab, or can't be seen (reader.tab)."""
    if hasattr(reader, "read_tab"):
        _other_tab(reader, area)
        if getattr(reader, "box_seen", False):
            return messages_in_chat(reader.read_chat(*area)) if reader.tab == "recruit" else None
        if getattr(reader, "exact", False) and _no_slow_try(reader):
            return None
    lines = reader.read(*area, passes=CHAT_PASSES)        # chat of another size than the letters are known at: Windows' reader
    _other_tab_in(reader, lines)
    if getattr(reader, "tab", "") != "recruit":
        return None
    reader.exact = False                                  # it's here, only another size: every look from now on
    passes = {}
    for x in lines:
        passes.setdefault(0 if isinstance(x, str) else x.get("pass", 0), []).append(x)
    return [(when, who, max(texts, key=lambda t: len(_RUN_RELIC.findall(t)))) for when, who, texts in
            chat_buy_messages([_chat_rows(passes[n]) for n in sorted(passes)]) if texts]


def group_message(text, known):
    """
    A message in Recruiting chat: {"kind": "host" | "looks" | "either", "runs": [...], "slots": "2/4" or None, "full": bool, "text"}, None if it's
    not about a group (someone talking, selling, asking). runs: a run like parse_runs' for each relic of known (or linked) in it, empty for any other
    group (Icebind, a bounty). "H axi rad 2/4", without a code, is a run with "traces": any relic of that era.
    A squad size the message doesn't say is None. kind None: only "full" or a new squad size ("3/6"), for the last thing they posted.
    """
    text = re.sub(r"(?<=\d)\s?\\\s?(?=\d)", "/", " ".join(text.split()))          # '3\6'
    text = re.sub(r"(?<![A-Za-z])r+a+d+(?=s?(?![A-Za-z]))", "rad", text, flags=re.I)                  # 'raad'
    text = re.sub(r"(?<![a-z])(int(?:act)?|exc(?:eptional)?|flaw(?:less)?)[\s-]*share(?![a-z])", r"\1 share", text, flags=re.I)          # 'intshare'
    bare = _GROUP_SPOTS.fullmatch(text)
    if bare or _GROUP_FULL.match(text):
        return {"kind": None, "runs": [], "slots": text if bare else None, "full": not bare or bare[1] == bare[2], "text": text}
    if _NO_GROUP.search(text) or not re.search(r"\w{2}", _RUN_HOSTS.sub(" ", _RUN_LOOKS.sub(" ", text))):
        return None
    names, era = [], None                                  # [(relic, where its name starts and ends)]
    for m in _RUN_NAME.finditer(text):
        # 'axi a1 a2': the second is an Axi too. Only while nothing else comes between them
        if not m[1] and not (era and re.fullmatch(r"[\s,&+/]*(?:relic\]?)?[\s,&+/]*(?:and\s+|or\s+)?", text[names[-1][2]:m.start()], re.I)):
            continue
        name = f"{(m[1] or era).capitalize()} {m[2].upper()}"
        if name in known or m[1] and re.match(r"\s*relic\]", text[m.end():], re.I):          # (a link: one the drop tables don't have yet)
            era = m[1] or era
            names.append((name, m.start(), m.end()))
    line, spots, needs = _run_info(text), _GROUP_SPOTS.search(text), _GROUP_NEEDS.search(text)
    needs = needs and int(needs[1] or needs[2] or 1)
    size = int(spots[2]) if spots else 4
    slots = f"{spots[1]}/{size}" if spots and int(spots[1]) <= size else f"{size - needs}/4" if needs and needs < 4 else None
    looks, hosts = _RUN_LOOKS.search(text), _RUN_HOSTS.search(text)
    # 'lf [Axi A1 Relic]' looks for a group. With a squad size, or 'lf 2 more', they have one
    if _RUN_EITHER.search(text) and not slots:
        kind = "either"
    elif slots or hosts and (not looks or hosts.start() <= looks.start()):
        kind = "host"
    elif looks:
        kind = "looks"
    elif names or re.search(r"(?<![a-z])(?:any(?:one|1|body)|who)\s+(?:wants?|wanna|up|down|for)", text, re.I):
        kind = "host"
    else:
        return None
    full = bool(spots) and int(spots[1]) >= size
    base = {"line": text, "full": full, "slots": slots, "prime": None, "traces": None}
    runs, after = [], line
    for n in range(len(names) - 1, -1, -1):                # '[A] rad, [B] int': each its own; '[A] [B] rad' is for both
        said = text[names[n][2]:names[n + 1][1] if n + 1 < len(names) else len(text)]
        its = _run_info(said)
        if n + 1 == len(names) or its["refinement"] or re.search(r"\w", re.sub(r"relic", "", said, flags=re.I)):
            after = {k: its[k] if its[k] is not None else line[k] for k in line if k != "slots"}
        if names[n][0] not in [name for name, *_ in names[:n]]:
            runs.insert(0, {**base, **after, "relic": names[n][0]})
    era = _RUN_ERA.search(text)
    if not names and era and (line["refinement"] or re.search(r"relic|fissure|void|trace|crack|any\s+" + era[1], text, re.I)):
        runs.append({**base, **{k: v for k, v in line.items() if k != "slots"}, "relic": None, "traces": era[1].capitalize()})
    return {"kind": kind, "runs": runs, "slots": slots, "full": full, "text": text}


class RunLog:
    """
    Which relics people have been running in Recruiting chat, for Relic Runs > Lately. Kept for RUN_LOG_DAYS in RUN_LOG_FILE, by the hour:
    {"2026-12-24T13": {"Axi K14|Radiant": [hosts, looking, joined, minutes]}}. No player names in it: who posted is only remembered while the
    app is open, so that someone who posts the same run five times counts once.
    joined: how many spots filled between a host's messages ("1/4", then "3/4" = 2), minutes: how long that took.
    """

    def __init__(self):
        got = _read_json(RUN_LOG_FILE, {})
        got = got if isinstance(got, dict) else {}
        hours = got.get("hours") if isinstance(got.get("hours"), dict) else {}
        self.hours = {h: r for h, r in hours.items() if isinstance(r, dict)}
        self.last = got.get("last") if isinstance(got.get("last"), (int, float)) else 0      # up to here it's all counted (the last time the app was open)
        self.seen, self.squads, self.changed = {}, {}, False

    def see(self, who, post, posted):
        """A message by who (group_message, with what they said before filled in), posted then. The same one again doesn't count."""
        if posted <= self.last:
            return
        hour = time.strftime("%Y-%m-%dT%H", time.localtime(posted))
        for run in post["runs"]:
            if not run["relic"]:
                continue
            key = f"{run['relic']}|{run['refinement'] or ''}"
            row = lambda: self.hours.setdefault(hour, {}).setdefault(key, [0, 0, 0, 0])
            for at, kinds in ((0, ("host", "either")), (1, ("looks", "either"))):
                if post["kind"] in kinds:
                    before = self.seen.get((who, key, at))
                    if before is None or posted - before > RUN_LOG_AGAIN:
                        row()[at] += 1
                        self.changed = True
                    self.seen[who, key, at] = max(posted, before or 0)
            if post["kind"] != "looks" and (post["full"] or post["slots"]):
                now = 4 if post["full"] else int(post["slots"].split("/")[0])
                n, then = self.squads.get((who, key), (now, posted))
                if posted >= then:
                    if now >= n and 0 < posted - then <= RUN_LOG_GAP:
                        row()[2] += now - n
                        row()[3] += (posted - then) / 60
                        self.changed = True
                    self.squads[who, key] = max(now, n) if posted == then else now, posted

    def save(self):
        if not self.changed:
            return
        old = time.strftime("%Y-%m-%dT%H", time.localtime(time.time() - RUN_LOG_DAYS * DAY))
        self.hours, self.changed = {h: r for h, r in self.hours.items() if h >= old}, False
        _write_json(RUN_LOG_FILE, {"last": max(self.seen.values(), default=self.last), "hours": self.hours})

    def recent(self, hours):
        """[{"relic", "refs", "hosts", "looks", "joined", "wait" (minutes for a spot to fill, None: not known)}] of the last hours, a row per
        relic, what's wanted most first: people looking for it, and spots that filled. refs: {refinement: how many posted that}, most
        first, "" (they didn't say) at the end."""
        since, all_, said = time.strftime("%Y-%m-%dT%H", time.localtime(time.time() - hours * 3600)), {}, {}
        for hour, rows in self.hours.items():
            for key, counts in rows.items() if hour > since else ():
                relic, ref = key.split("|")
                all_[relic] = [a + b for a, b in zip(all_.get(relic, [0, 0, 0, 0]), counts)]
                refs = said.setdefault(relic, {})
                refs[ref] = refs.get(ref, 0) + counts[0] + counts[1]
        best = lambda refs: sorted(refs, key=lambda r: (r == "", -refs[r], r in RUN_REFINEMENTS and -RUN_REFINEMENTS.index(r)))
        rows = [{"relic": relic, "refs": {ref: said[relic][ref] for ref in best(said[relic])}, "hosts": h, "looks": n, "joined": j, "wait": m / j if j else None}
                for relic, (h, n, j, m) in all_.items()]
        return sorted(rows, key=lambda r: (-r["looks"] - r["joined"], -r["hosts"], r["relic"]))


RUN_LOG_FILE = os.path.join(HERE, "reliquary_run_history.json")
RUN_LOG_DAYS = 7
RUN_LOG_AGAIN = 3600      # someone who posts the same run again this long after their last message counts once more
RUN_LOG_GAP = 900         # a host who was quiet for longer than this may have done a run in between


def run_message(message, run=None, slots=""):
    """What you say about a run: {relic} is its link with the refinement ("[Axi A1 Relic] rad"), {squad} how full yours is."""
    what = ""
    if run:
        refs = {"Intact": "int", "Exceptional": "exc", "Flawless": "flaw", "Radiant": "rad"}
        what = (f"[{run['relic']} Relic]" if run["relic"] else run["traces"].lower()) + (f" {refs[run['refinement']]}" if run["refinement"] else "")
    return " ".join(message.replace("{relic}", what).replace("{squad}", slots).split())


def has_word(text, words):
    """Does it have one of these words ('icebind, orb vallis')? Spaces and capitals don't matter: 'ice bind' is Icebind. No words: yes."""
    squeeze = lambda t: re.sub(r"[\W_]+", "", t.lower())
    words = [w for w in map(squeeze, words.split(",")) if w]
    return not words or any(w in squeeze(text) for w in words)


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
    count = lambda n: f"{n} relic{'s' * (n != 1)}"
    ok = run.get("refinements") or ([ref] if ref else [])   # 2b2f/r: Flawless or Radiant both count
    if ref is None:                                   # no refinement in the message: anything you have
        at = sum(have.values())
        out = {"at": at, "refine": 0, "traces": 0}
        return {**out, "status": "ready" if at >= need else "short" if at else "none",
                "text": (f"Ready: {count(at)}" if at >= need else
                         f"Not enough: {count(at)} for {run['cycles']} cycles" if at else "Don't own")}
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
        return {**out, "status": "ready", "text": f"Ready: {at} {label}"}
    if at + refine < need and (at or refine):         # can't do every cycle: you wouldn't run it
        return {**out, "status": "short", "text": f"Not enough: {count(at + refine)} for {cyc} cycles"
                + (f" ({at} {label} + {refine} to refine)" if refine and at else "")}
    if refine:
        lead = f"{at} {label} + " if at else ""
        return {**out, "status": "refine", "text": f"{lead}refine {refine} to {ref}: {traces} traces"}
    if higher:
        return {**out, "status": "higher", "text": f"Only higher refinements ({higher})"}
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


def everything(catalogue, contents):
    """What Search everything looks through: [(name, the page it's on, its slug or for a relic None)], every relic and everything warframe.market trades."""
    out = [(relic, "Relics", None) for relic in contents]
    for it in catalogue:
        if "relic" not in (it.get("tags") or []):
            out.append((name_of(it), "Prime Parts" if is_prime_part(it, False) else _tab_of(it), it["slug"]))
    return out


@lru_cache(maxsize=1 << 14)
def _find_words(text):
    """"Ki'Teer's set" -> ("kiteers", "set"), the words a search goes by."""
    return tuple(re.findall(r"[a-z0-9]+", text.lower().replace("'", "")))


def find_everything(query, things, have=(), limit=60):
    """The ones (everything's) with every word of a search in their name, best first: "wisp neuro", "axi c6", "gauss set". have: the slugs and relics you
    own, those go before the same kind of match you don't have."""
    words = _find_words(query)
    if not words:
        return []
    whole, kinds, out = " ".join(words), {"Sets": 0, "Prime Parts": 1, "Relics": 1}, []
    for thing in things:
        name, page, slug = thing
        parts = _find_words(name)
        text = " ".join(parts)
        if all(w in text for w in words):
            starts = all(any(p.startswith(w) for p in parts) for w in words)
            out.append(((text != whole, not starts, not text.startswith(whole), (slug or name) not in have, kinds.get(page, 2), len(name), natural_key(name)), thing))
    return [thing for _rank, thing in sorted(out, key=lambda x: x[0])[:limit]]


# Words that aren't a name but mean a whole group of things: what Varzia sells, what Baro has, what's vaulted. {group: what people call it}
FIND_GROUPS = {"varzia": ("varzia", "resurgence", "prime resurgence", "aya", "regal aya"), "baro": ("baro", "baro kiteer", "kiteer", "void trader"),
               "ducats": ("ducats", "ducat", "ducanator"), "vosfor": ("vosfor", "loid"), "unvaulted": ("unvaulted", "not vaulted", "farmable"), "vaulted": ("vaulted",)}
# What you can put next to one: the kind of thing ("vaulted sets"), when Varzia sells it, only yours. And words that don't change anything ("what does varzia sell")
_FIND_KINDS = {"relic": "Relics", "set": "Sets", "part": "Prime Parts", "mod": "Mods", "arcane": "Arcanes"}
_FIND_WHEN = {"now": "now", "current": "now", "currently": "now", "next": "next", "soon": "next", "upcoming": "next"}
_FIND_SKIP = {"what", "whats", "does", "is", "has", "have", "the", "sell", "sells", "selling", "stuff", "item", "items", "things"}


def find_group(query):
    """
    What a search asks for besides a name: {"group", "said" (the words for that), "kinds" (pages), "when" ("now", "next" or ""), "mine", "words" (the rest, they have
    to be in a name)}, None when there's no such word in it. "varzia axi" -> Varzia's, with "axi" in it. A word counts from its 4th letter on.
    """
    words = _find_words(query)
    for group, names in FIND_GROUPS.items():
        for name in sorted(map(_find_words, names), key=len, reverse=True):              # (the longest first: "regal aya" isn't something regal)
            for i in range(len(words) - len(name) + 1):
                said = words[i:i + len(name)]
                if said[:-1] != name[:-1] or said[-1] != name[-1] and not (len(said[-1]) >= 4 and name[-1].startswith(said[-1])):
                    continue
                out = {"group": group, "said": said, "kinds": set(), "when": "", "mine": False, "words": []}
                for w in words[:i] + words[i + len(name):]:
                    kind = _FIND_KINDS.get(w.removesuffix("s"))
                    if kind:
                        out["kinds"].add(kind)
                    elif w in _FIND_WHEN and group == "varzia":
                        out["when"] = _FIND_WHEN[w]
                    elif w in ("my", "mine"):
                        out["mine"] = True
                    elif w not in _FIND_SKIP:
                        out["words"].append(w)
                return out
    return None


def varzia_things(things, vaulted, stock=()):
    """What Varzia sells, for Search everything: [{"thing" (everything's), "why", "when"}]. Now: her relics (in stock's order), what's in them after that,
    then what she sells next. vaulted: relic_vaulted_map's and inv_vaulted's together."""
    until, soon, at = resurgence_until_text(), varzia_next(), {relic: n for n, relic in enumerate(stock)}
    kinds, out = {"Relics": 0, "Sets": 1}, []
    for thing in things:
        name, page, slug = thing
        state = vaulted.get(slug or name.lower())
        if state == RESURGENCE:
            out.append({"thing": thing, "why": f"Varzia has it until {until}", "when": "now"})
        elif soon and state is True and slug and prime_key(slug) in soon["primes"]:      # (varzia_soon, without working out what's next each time)
            out.append({"thing": thing, "why": f"Varzia sells it from {short_day(soon['from'])}", "when": "next"})
    return sorted(out, key=lambda t: (t["when"] == "next", kinds.get(t["thing"][1], 2), at.get(t["thing"][0], len(at)), natural_key(t["thing"][0])))


def vaulted_things(things, vaulted, want, have=()):
    """The same for what's vaulted (want True, what Varzia sells is too) or still drops (False), yours first."""
    kinds, varzia = {"Sets": 0, "Relics": 1}, {t["thing"]: t["why"] for t in varzia_things(things, vaulted)} if want else {}
    out = [t for t in things if (state := vaulted.get(t[2] or t[0].lower())) is not None and bool(state) == want]
    out.sort(key=lambda t: ((t[2] or t[0]) not in have, kinds.get(t[1], 2), relic_sort_key(t[0]) if t[1] == "Relics" else (0, t[0], 0)))
    return [{"thing": t, "why": varzia.get(t, ""), "when": ""} for t in out]


def in_group(asked, rows, contents, have=()):
    """The ones of a group (varzia_things and the like) a search (find_group's) wants: [(row, the parts in that relic it asked for)]. Parts only show when you ask
    for more than the group: "varzia" is her relics and sets, "varzia sevagoth" the parts too."""
    words, out = asked["words"], []
    parts = relic_item_matches(" ".join(words), contents) if words else {}
    few = not words and not asked["kinds"] and any(r["thing"][1] != "Prime Parts" for r in rows)
    for r in rows:
        name, page, slug = r["thing"]
        text = " ".join(_find_words(name))
        inside = parts.get(name, []) if page == "Relics" else []
        if (asked["kinds"] and page not in asked["kinds"] or few and page == "Prime Parts" or asked["when"] and r["when"] != asked["when"]
                or asked["mine"] and (slug or name) not in have or not inside and not all(w in text for w in words)):
            continue
        out.append((r, inside))
    return out


def relics_with(query, contents, have=()):
    """The relics with a part a search finds, for Search everything: [(relic, [its parts that match])], the ones you have first. "kullervo set" is every
    relic with a part of it."""
    hits = relic_item_matches(re.sub(r"\bsets?\b", " ", query, flags=re.I), contents)
    return sorted(hits.items(), key=lambda x: (x[0] not in have, relic_sort_key(x[0])))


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
    whole = [n for n in known if n.lower() == q.lower()]
    if whole:                       # ("Requiem II" has no code like C6)
        return whole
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


# ---------- the weekly backup ----------
# d picked it on Dec 25: a zip a week of what can't be made again, next to the app or in a folder of your own. Prices, pictures and what you own come back by
# themselves, so they aren't in it. Nor is anything secret: of the settings only "gui", never the AlecaFrame token.
BACKUP_DIR = os.path.join(HERE, "reliquary_backups")
RESTORE_FILE = os.path.join(HERE, "reliquary_restore.json")      # which backup to put back the next time Reliquary starts
BACKUP_EVERY = 7 * DAY
BACKUP_KEEP = 8                  # the newest ones, and of the older ones the last of each month, for a year
BACKUP_MONTHS = 12
BACKUP_MOST = 200 * 1024 * 1024  # a file in a backup that's bigger than this isn't ours
_BACKUP_NAME = re.compile(r"reliquary-backup-(\d{4}-\d{2}-\d{2})(-before)?\.zip")
_BACKUP_GUI = "gui.json"


def backup_files():
    """The files that go in a backup."""
    return [WORTH_FILE, PROJECTIONS_FILE, KUVA_FILE, STATS_FILE, LOG_TRADES_FILE, HISTORY_FILE, INVENTORY_FILE, RIVEN_MY_ROLLS_FILE, RIVEN_MY_NEGS_FILE, RIVEN_BUILDS_FILE, PRIME_DATES_FILE,
            RUN_LOG_FILE, CHAT_FONT_FILE, WANTED_FILE, RIVENS_GONE_FILE]


def backups(folder=None):
    """The backups in a folder, newest first: [{"path", "ts": the day it's from, "before": was it made right before another one was put back, "size"}]"""
    folder, out = folder or BACKUP_DIR, []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        m = _BACKUP_NAME.fullmatch(name)
        try:
            if m:
                path = os.path.join(folder, name)
                out.append({"path": path, "ts": time.mktime(time.strptime(m[1], "%Y-%m-%d")), "before": bool(m[2]), "size": os.path.getsize(path)})
        except (OSError, ValueError, OverflowError):
            continue
    return sorted(out, key=lambda b: (b["ts"], b["before"]), reverse=True)


def backup_due(folder=None, now=None):
    """Is it a week since the last one? One made before putting another back doesn't count."""
    last = next((b["ts"] for b in backups(folder) if not b["before"]), 0)
    return time.time() - last >= BACKUP_EVERY if now is None else now - last >= BACKUP_EVERY


def make_backup(folder=None, now=None, before=False):
    """
    Save what can't be made again as reliquary-backup-<day>.zip in a folder, and clear out the old ones -> (its path, the files that are in it). One of the same day is
    replaced. A file that can't be read is left out, so a broken one never looks like a good backup. Raises OSError when the folder can't be written to.
    """
    now, folder, got = now or time.time(), folder or BACKUP_DIR, {}
    for path in backup_files():
        try:
            with _file_lock, open(path, "rb") as f:
                data = f.read()
            if path.endswith(".json"):
                json.loads(data)
            got[os.path.basename(path)] = data
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            logger.warning("backup: %s left out (%s)", os.path.basename(path), type(e).__name__)
    gui = load_settings().get("gui")
    if gui:
        got[_BACKUP_GUI] = json.dumps(gui).encode()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"reliquary-backup-{time.strftime('%Y-%m-%d', time.localtime(now))}{'-before' if before else ''}.zip")
    try:
        with zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in got.items():
                z.writestr(name, data)
        os.replace(path + ".tmp", path)
    except BaseException:
        try:
            os.remove(path + ".tmp")
        except OSError:
            pass
        raise
    logger.info("backup: %d files", len(got))
    _thin_backups(folder)
    return path, list(got)


def _thin_backups(folder):
    """Only the last BACKUP_KEEP stay, and the last one of each month before that."""
    all_of_them = backups(folder)
    weekly = [b for b in all_of_them if not b["before"]]
    months = {}
    for b in weekly[BACKUP_KEEP:]:
        months.setdefault(time.localtime(b["ts"])[:2], b)
    keep = weekly[:BACKUP_KEEP] + list(months.values())[:BACKUP_MONTHS] + [b for b in all_of_them if b["before"]][:2]
    for b in all_of_them:
        if b not in keep:
            try:
                os.remove(b["path"])
            except OSError as e:
                logger.info("old backup stays: %s", type(e).__name__)


def read_backup(path):
    """What's in a backup: {file name: its bytes}, only names that belong there. Raises OSError or ValueError when it isn't one."""
    names, out = {os.path.basename(p) for p in backup_files()} | {_BACKUP_GUI}, {}
    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.filename in names and info.file_size <= BACKUP_MOST:
                    data = z.read(info)                  # (checks that it's whole)
                    if info.filename.endswith(".json"):
                        json.loads(data)
                    out[info.filename] = data
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as e:
        raise ValueError(f"not a backup that can be read ({e})") from e
    if not out:
        raise ValueError("there's nothing of Reliquary in it")
    return out


def restore_later(path):
    """Put this backup back when Reliquary starts the next time: while it's open, it would save its own over it. Checks that it can be read first."""
    read_backup(path)
    _write_json(RESTORE_FILE, {"path": path})


def finish_restore():
    """What restore_later asked for, before anything else is read -> None, or what to tell: (did it work?, the backup's day)."""
    asked = _read_json(RESTORE_FILE, {}).get("path")
    if not asked:
        return None
    try:
        os.remove(RESTORE_FILE)                          # (first: one that goes wrong isn't tried at every start)
    except OSError:
        return None
    m = _BACKUP_NAME.fullmatch(os.path.basename(asked))
    day = m[1] if m else os.path.basename(asked)
    try:
        got = read_backup(asked)
        make_backup(os.path.dirname(asked), before=True)
        for path in backup_files():
            data = got.get(os.path.basename(path))
            if data is not None:
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
        gui = json.loads(got[_BACKUP_GUI]) if _BACKUP_GUI in got else None
        if isinstance(gui, dict):
            save_settings(gui=gui)
    except (OSError, ValueError) as e:
        logger.warning("putting a backup back: %s", e)
        return False, day
    logger.info("put the backup of %s back", day)
    return True, day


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
    req = urllib.request.Request(info["exe_url"], headers={"User-Agent": user_agent(info["exe_url"])})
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
        raise ValueError(f"the download didn't finish ({done:,} of {total:,} bytes), try again")
    want = info.get("exe_sha256")
    if want and sha.hexdigest() != want:
        os.remove(part)
        raise ValueError("the download doesn't match the release's checksum, try again")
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
