import time
"""Shared fixtures: an isolated data folder and fake versions of every web API the app talks to."""
import atexit
import base64
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import urllib.error

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import reliquary_core as core  # noqa: E402

# Every data file the app would write next to itself goes to a throwaway folder for the whole run. data_dir gives a test a
# folder of its own, but a thread still busy when its test ends used to save into the real reliquary_price_cache.json.
_SCRATCH = tempfile.mkdtemp(prefix="reliquary-tests-")
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
for _name, _path in list(vars(core).items()):
    if isinstance(_path, str) and os.path.dirname(_path) == core.HERE and os.path.basename(_path).startswith(
            ("reliquary_", "Reliquary.log")) and not _path.endswith(".py"):
        setattr(core, _name, os.path.join(_SCRATCH, os.path.basename(_path)))
core.GAME_LOG = os.path.join(_SCRATCH, "EE.log")                      # nor the real game's log


OPEN_HERE = core._open_here
CREDENTIALS = core.credential_save, core.credential_load, core.credential_delete


def mk_item(slug, name, tags, **extra):
    return {"slug": slug, "tags": tags, "i18n": {"en": {"name": name}}, **extra}


CATALOGUE = [
    mk_item("ash_prime_set", "Ash Prime Set", ["prime", "set", "warframe"], setRoot=True, id="id-ash-set"),
    mk_item("ash_prime_systems_blueprint", "Ash Prime Systems Blueprint", ["prime", "warframe", "blueprint"],
            ducats=100, vaulted=True, id="id-ash-sys"),
    mk_item("soma_prime_barrel", "Soma Prime Barrel", ["prime", "weapon", "component"], ducats=15, id="id-soma"),
    mk_item("akstiletto_prime_barrel", "Akstiletto Prime Barrel", ["prime", "weapon", "component"], ducats=45,
            gameRef="/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", id="id-akst"),
    mk_item("orphan_prime_stock", "Orphan Prime Stock", ["prime", "weapon", "component"]),  # in no relic
    mk_item("primed_continuity", "Primed Continuity", ["mod", "legendary"], id="id-primed-cont"),
    mk_item("axi_a1_relic", "Axi A1 Relic", ["relic"], vaulted=True,
            gameRef="/Lotus/Types/Game/Projections/T4VoidProjectionE"),
    mk_item("lith_g1_relic", "Lith G1 Relic", ["relic"], vaulted=False),
]

DROP_TABLES = {"relics": [
    {"tier": "Axi", "relicName": "A1", "state": "Intact", "rewards": [
        {"itemName": "Akstiletto Prime Barrel", "chance": 11},
        {"itemName": "Ash Prime Systems Blueprint", "chance": 2},
        {"itemName": "Forma Blueprint", "chance": 25.33}]},
    {"tier": "Axi", "relicName": "A1", "state": "Radiant", "rewards": [
        {"itemName": "Akstiletto Prime Barrel", "chance": 20},
        {"itemName": "Ash Prime Systems Blueprint", "chance": 10},
        {"itemName": "Forma Blueprint", "chance": 16.67}]},
    {"tier": "Lith", "relicName": "G1", "state": "Intact", "rewards": [
        {"itemName": "Soma Prime Barrel", "chance": 25.33},
        {"itemName": "Akstiletto Prime Barrel", "chance": 11}]},
    {"tier": None, "relicName": "X", "state": "Intact", "rewards": []},  # broken upstream record
]}

def _point(day, plat, endo, vitus, opened, trades):
    return {"ts": f"2026-11-{day:02d}T18:13:05.1362345Z", "plat": plat, "credits": 1_000_000 * day,
            "endo": endo, "ducats": 100, "aya": 50, "vitus": vitus, "relicOpened": opened, "trades": trades,
            "mr": 20, "percentageCompletion": 60}


# Same shape as AlecaFrame's real /api/stats/public reply (Dec 2026), shortened
STATS_REPLY = {
    "generalDataPoints": [_point(1, 2400, 900_000, None, 0, 0), _point(10, 5000, 950_000, 900, 12, 3),
                          _point(20, 4000, 940_000, 1100, 40, 5), _point(29, 4200, 1_200_000, 1000, 74, 25)],
    "trades": [  # same shape as the real thing: tx = you gave, rx = you got
        {"ts": "2026-11-20T10:23:47.555319Z", "user": "x", "type": 0, "totalPlat": None,
         "tx": [{"name": "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", "displayName": None,
                 "cnt": 1, "rank": -1},
                {"name": "/Lotus/Types/Recipes/Weapons/PanderoPrimeBlueprint", "displayName": None, "cnt": 1,
                 "rank": -1}],
         "rx": [{"name": "/AF_Special/Platinum", "displayName": None, "cnt": 40, "rank": -1}]},
        {"ts": "2026-11-20T12:00:00Z", "user": "y", "type": 0, "totalPlat": None,
         "tx": [{"name": "/AF_Special/Platinum", "displayName": None, "cnt": 300, "rank": -1}],
         "rx": [{"name": "/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", "displayName": None, "cnt": 30,
                 "rank": -1}]},
        {"ts": "2026-11-21T09:00:00Z", "user": "z", "type": 0, "totalPlat": None,
         "tx": [{"name": "/Lotus/Upgrades/Mods/Rifle/PrimedFastHandsMod", "displayName": None, "cnt": 1, "rank": 10}],
         "rx": [{"name": "/Lotus/Types/Recipes/Weapons/WeaponParts/SomaPrimeBarrel", "displayName": None,
                 "cnt": 2, "rank": -1}]},
    ],
    "lastUpdate": "2026-11-29T18:13:04.0164114Z", "userHash": "hidden", "publicParts": 511,
}

PRICES = {"ash_prime_systems_blueprint": 50, "soma_prime_barrel": 5, "akstiletto_prime_barrel": 42,
          "orphan_prime_stock": 60}


def aleca_record(tier, ref, name, qty):
    return struct.pack("<BB3sI", tier, ref, name.rjust(3).encode(), qty)


def aleca_body(records, header_count=None):
    """What AlecaFrame really sends: a JSON string holding base64 of the binary."""
    data = struct.pack("<I", len(records) if header_count is None else header_count) + b"".join(records)
    return json.dumps(base64.b64encode(data).decode()).encode()


@pytest.fixture(autouse=True)
def no_reroll_tool(monkeypatch, tmp_path):
    """Not the real one, if it's on this PC."""
    monkeypatch.setattr(core, "REROLL_TOOL_FILE", str(tmp_path / "reliquary_reroll_tool.txt"))
    monkeypatch.setattr(core, "REROLL_TOOL_PLACES", (str(tmp_path / "tools"),))


@pytest.fixture(autouse=True)
def nothing_starts_for_real(monkeypatch):
    """No test may open files, programs or web pages on the real PC: os.startfile (auto-post's AutoHotkey
    script, My tools) and webbrowser.open only record what they were asked to open. Tests that check what
    was opened monkeypatch them again with their own list."""
    import webbrowser
    opened = []
    monkeypatch.setattr(os, "startfile", lambda *a, **k: opened.append(a), raising=False)
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: opened.append(a))
    monkeypatch.setattr(webbrowser, "open_new_tab", lambda *a, **k: opened.append(a))

    def no_programs(*a, **k):
        raise AssertionError(f"a test tried to start a real program: {a[:1]}")
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", no_programs)   # the updater's restart, Trade watch's OCR helper
    # never the real Credential Manager, nor a real warframe.market account
    kept = core.__dict__.setdefault("_test_credentials", {})
    kept.clear()
    monkeypatch.setattr(core, "credential_save", lambda name, user, secret: kept.__setitem__(name, (user, secret)))
    monkeypatch.setattr(core, "credential_load", kept.get)
    monkeypatch.setattr(core, "credential_delete", lambda name: kept.pop(name, None))

    def no_account(*a, **k):
        raise AssertionError("a test tried to reach a real account")
    monkeypatch.setattr(core, "_open_here", no_account)
    monkeypatch.setattr(core, "_Socket", no_account)
    monkeypatch.setattr(core, "game_running", lambda: False)
    monkeypatch.setattr(core, "_helper", core._Helper())     # the reading program is shared: none left over from another test
    monkeypatch.setattr(core, "DAILY_URL", "")
    monkeypatch.setattr(core, "DAILY_BACKUP", "")
    monkeypatch.setattr(core, "RIVEN_URL", "")
    monkeypatch.setattr(core, "RIVEN_SALES_URL", "")
    monkeypatch.setattr(core, "RIVEN_ROLLED_URL", "")
    monkeypatch.setattr(core, "SELLERS_URL", "")
    monkeypatch.setattr(core, "VENDORS_URL", "")
    monkeypatch.setattr(core, "_vendors_tried", {"ts": 0.0, "looked": None})
    monkeypatch.setattr(core, "HOURS_URL", "")
    monkeypatch.setattr(core, "_hours_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_sellers_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_riven_sales_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_riven_rolled_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_riven_sales_read", {"key": None, "got": (None, {})})
    monkeypatch.setattr(core, "_riven_day_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_riven_unfiled", {})
    monkeypatch.setattr(core, "_daily_newest", {"day": None, "ts": 0.0})
    monkeypatch.setattr(core, "_riven_read", {"key": None, "got": (None, {})})
    monkeypatch.setattr(core, "DAILY_FILL", 0)              # no test downloads relics.run's file, unless it brings its own
    monkeypatch.setattr(core, "_daily_failed", {"ts": 0.0})
    monkeypatch.setattr(core, "_riven_asked", {"ts": None})
    return opened


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point every file the app writes at a temp folder."""
    for const, name in [("CACHE_FILE", "reliquary_price_cache.json"), ("RELIC_CACHE_FILE", "reliquary_drop_tables.json"),
                        ("LOG_FILE", "Reliquary.log"), ("FREEZE_FILE", "reliquary_freeze.log"), ("INVENTORY_FILE", "reliquary_my_relics.txt"),
                        ("SETTINGS_FILE", "reliquary_settings.json"),
                        ("HISTORY_FILE", "reliquary_relic_history.json"),
                        ("STATS_FILE", "reliquary_stats.json"), ("POPULARITY_FILE", "reliquary_popularity.json"), ("HOURS_FILE", "reliquary_busy_hours.json"),
                        ("RIVENS_FILE", "reliquary_my_rivens.json"), ("CHAT_FILE", "reliquary_chat_messages.txt"),
                        ("AUTOPOST_FILE", "reliquary_autopost.ahk"),
                        ("AUTOPOST_OWNER_FILE", "reliquary_autopost_owner.txt"),
                        ("AUTOPOST_LAST_FILE", "reliquary_autopost_last.txt"),
                        ("WHISPER_FILE", "reliquary_whispers.txt"), ("CHAT_BOX_FILE", "reliquary_chat_box.txt"), ("CHAT_ASK_FILE", "reliquary_chat_ask.txt"),
                        ("CHAT_TAB_FILE", "reliquary_chat_tab.txt"), ("RUN_WHISPER_FILE", "reliquary_run_whispers.txt"), ("RUN_LOG_FILE", "reliquary_run_history.json"),
                        ("WHISPER_SENT_FILE", "reliquary_whispers_sent.txt"),
                        ("RESURGENCE_FILE", "reliquary_resurgence.json"), ("PRIME_DATES_FILE", "reliquary_prime_dates.json"),
                        ("PROJECTIONS_FILE", "reliquary_projections.json"),
                        ("WORTH_FILE", "reliquary_my_worth.json"), ("RIVEN_KINDS_FILE", "reliquary_riven_weapons.json"),
                        ("CHAT_LINES_FILE", "reliquary_chat_lines.json"), ("CHAT_FONT_FILE", "reliquary_chat_font.json"),
                        ("RELIC_DROPS_FILE", "reliquary_relic_drops.json"),
                        ("MY_PARTS_FILE", "reliquary_my_parts.json"), ("KUVA_FILE", "reliquary_my_kuva.json"), ("FISSURE_NODES_FILE", "reliquary_fissure_nodes.json"), ("DE_RELICS_FILE", "reliquary_de_relics.json"),
                        ("MY_ITEMS_FILE", "reliquary_my_items.json"), ("LISTINGS_FILE", "reliquary_my_listings.json"),
                        ("LISTING_SELLERS_FILE", "reliquary_listing_sellers.json"), ("BARO_FILE", "reliquary_baro.json"), ("RIVEN_LOWS_FILE", "reliquary_riven_prices.json"),
                        ("RIVEN_DAY_FILE", "reliquary_riven_history.json.gz"),
                        ("RIVEN_SALES_FILE", "reliquary_riven_sales.json.gz"),
                        ("RIVEN_ROLLED_FILE", "reliquary_riven_rolled.json.gz"), ("RIVEN_COSTS_FILE", "reliquary_riven_costs.json"),
                        ("RIVEN_SHEET_FILE", "reliquary_riven_sheet.json"), ("RIVEN_MY_ROLLS_FILE", "reliquary_my_riven_rolls.json"), ("RIVEN_BUILDS_FILE", "reliquary_riven_builds.json"), ("RIVENS_GONE_FILE", "reliquary_my_gone_rivens.json"),
                        ("RIVEN_MY_NEGS_FILE", "reliquary_my_riven_negs.json"),
                        ("DE_ITEMS_FILE", "reliquary_de_items.json"), ("EFFECTS_FILE", "reliquary_item_effects.json"), ("LISTING_ON_FILE", "reliquary_listing_on.txt"), ("SENDS_AS_FILE", "reliquary_sends_as.txt"),
                        ("PRICE_HISTORY_DB", "reliquary_price_history.db"), ("DAILY_DB", "reliquary_daily_prices.db"),
                        ("PRICE_WEEKS_DB", "reliquary_price_weeks.db"),
                        ("IMAGE_DIR", "reliquary_images"),
                        ("_OLD_HISTORY_JSON", "reliquary_price_history.json"),
                        ("HISTORY_ARCHIVE_DIR", "reliquary_history_archive"),
                        ("WORLD_FILE", "reliquary_world_now.json"),
                        ("LOG_TRADES_FILE", "reliquary_log_trades.json"), ("WANTED_FILE", "reliquary_wanted.json"),
                        ("BACKUP_DIR", "reliquary_backups"), ("RESTORE_FILE", "reliquary_restore.json"),
                        ("GAME_LOG", "Warframe/EE.log"),              # never the real game's log
                        ("ALECA_DAT_FILE", "AlecaFrame/lastData.dat")]:   # never the real AlecaFrame file
        monkeypatch.setattr(core, const, str(tmp_path / name))
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": None})
    monkeypatch.setattr(core, "_relic_drops", {"names": None, "tried": 0})
    monkeypatch.setattr(core, "_fissure_nodes", {"tried": 0})
    monkeypatch.setattr(core, "_world", {"data": None, "at": 0})
    monkeypatch.setattr(core, "_art", {"index": None})
    monkeypatch.setattr(core, "DELAY", 0)
    monkeypatch.setattr(core, "GITHUB_REPO", "")                # never ask the real GitHub for releases
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    return tmp_path


@pytest.fixture
def in_use(monkeypatch):
    """in_use(path, times): the next times it's opened, Windows says another program has the file open. None: always."""
    left = {}

    def opened(path, *a, **k):
        n = left.get(str(path), 0)
        if n is None or n > 0:
            left[str(path)] = n and n - 1
            raise PermissionError(13, "Permission denied", str(path))
        return open(path, *a, **k)
    monkeypatch.setattr(core, "open", opened, raising=False)
    return lambda path, times=None: left.__setitem__(str(path), times)


def riven_auction(weapon, name, buyout=None, start=None, **extra):
    return {"visible": True, "closed": False, "buyout_price": buyout, "starting_price": start, "owner": "uid-tenno",
            "item": {"type": "riven", "weapon_url_name": weapon, "name": name}, **extra}


RIVEN_AUCTIONS = {"payload": {"auctions": [
    riven_auction("sobek", "cronican", buyout=200),
    riven_auction("lato", "acri-tox", buyout=90),
    riven_auction("kuva_bramma", "vexi-critacan", start=500),               # auction: starting price
    riven_auction("lanka", "satiata", buyout=300, closed=True),             # sold: left out
    riven_auction("sobek", "hidden", buyout=99, visible=False),             # hidden listing: left out
    {"visible": True, "closed": False, "buyout_price": 50, "item": {"type": "lich", "weapon_url_name": "kuva_ogris"}},
]}}


# your other sell orders: the current API knows 'tenno.' only as 'tenno-1234'
MY_ORDERS = {"data": [
    {"type": "sell", "platinum": 75, "quantity": 1, "visible": True, "itemId": "id-ash-set"},
    {"type": "sell", "platinum": 34, "quantity": 2, "visible": True, "itemId": "id-ash-sys"},
    {"type": "sell", "platinum": 65, "quantity": 8, "rank": 10, "visible": True, "itemId": "id-primed-cont"},
    {"type": "sell", "platinum": 9, "quantity": 1, "visible": False, "itemId": "id-soma"},        # hidden: skipped
    {"type": "buy", "platinum": 20, "quantity": 1, "visible": True, "itemId": "id-akst"},         # buying: skipped
    {"type": "sell", "platinum": 5, "quantity": 1, "visible": True, "itemId": "id-not-in-list"},  # unknown item
]}


def world_fissure(tier, node, mission, start, end, hard=False):
    """A fissure the way Warframe's own server has it, open from start to end (epoch). tier: 1 (Lith) to 6 (Omnia). mission None: a Railjack one."""
    at = lambda t: {"$date": {"$numberLong": str(int(t * 1000))}}
    f = {"Node": node, "Activation": at(start), "Expiry": at(end)}
    return {**f, "ActiveMissionTier": f"VoidT{tier}"} if mission is None else {**f, "MissionType": mission, "Modifier": f"VoidT{tier}", **({"Hard": True} if hard else {})}


def world_state(fissures):
    storms = [f for f in fissures if isinstance(f, dict) and "ActiveMissionTier" in f]
    return json.dumps({"Time": 1, "ActiveMissions": [f for f in fissures if f not in storms], "VoidStorms": storms}).encode()


class FakeWeb:
    """Stands in for warframe.market, the drop tables and AlecaFrame. Records every URL requested."""

    def __init__(self):
        self.calls = []
        self.prices = dict(PRICES)
        self.steady = dict(PRICES)  # slug -> 7-day average of sales
        self.steady_then = {"akstiletto_prime_barrel": 35, "orphan_prime_stock": 75}   # Trend: +20%, -20%
        self.sellers = {"axi_a1_relic": (4, 1), "lith_g1_relic": (25, 9)}  # slug -> (sell orders, online)
        self.trades = {"axi_a1_relic": 300, "lith_g1_relic": 40}            # relic slug -> sales in 90 days
        self.aleca = aleca_body([aleca_record(3, 0, "A1", 4), aleca_record(0, 3, "G1", 2)])
        self.stats = STATS_REPLY
        self.varzia = []     # Prime Resurgence: game paths of the relics Varzia sells (none by default)
        self.varzia_until = time.time() + 20 * 86400
        self.baro = None     # his visit, as the site has it (None: it's down)
        self.fissures = []   # the ones that are open: world_fissure's (None: Warframe's server is down)
        self.status = None   # how others see 'tenno.' (None: not found out)
        self.tops = {}       # 'serration?rank=10' -> who sells it right now: [(plat, how many, name)]

    def http_json(self, url, headers=None, retries=5, timeout=30):
        self.calls.append(url)
        if url == core.RELICS_URL:
            return DROP_TABLES
        if url == core.RESURGENCE_URL:
            return {"expiry": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.varzia_until)),
                    "inventory": [{"uniqueName": p.replace("/Lotus/Types/", "/Lotus/StoreItems/Types/") + "Bronze",
                                   "item": "relic"} for p in self.varzia]
                    + [{"uniqueName": "/Lotus/StoreItems/Powersuits/Pirate/HydroidPrime", "item": "Hydroid Prime"}]}
        if url == core.BARO_URL:
            if self.baro is None:
                raise OSError("the site is down")
            return self.baro
        if "/top?" in url or url.endswith("/top") and url.split("/")[-2] in self.tops:
            asked = url.split("/orders/item/")[1].replace("/top", "")
            return {"data": {"buy": [], "sell": [{"platinum": p, "quantity": n, "user": {"ingameName": who, "slug": who.lower()}}
                                                 for p, n, who in self.tops.get(asked, [])]}}
        if url.endswith("/items"):
            return {"data": CATALOGUE}
        if "/v1/items/" in url and url.endswith("/statistics"):   # price history: steady price = base price
            slug = url.split("/")[-2]
            if slug in self.trades:
                return {"payload": {"statistics_closed": {"90days": [{"datetime": "2026-12-01T00:00:00.000+00:00",
                                                                       "volume": self.trades[slug], "median": 5}]}}}
            if slug not in self.steady:
                return {"payload": {"statistics_closed": {"90days": []}}}
            day = lambda n: time.strftime("%Y-%m-%dT00:00:00.000+00:00", time.gmtime(time.time() - n * 86400))
            then = self.steady_then.get(slug, self.steady[slug])           # two weeks earlier (Trend)
            return {"payload": {"statistics_closed": {"90days": [
                {"datetime": day(15), "volume": 4, "median": then, "moving_avg": then},
                {"datetime": day(1), "volume": 6, "median": self.steady[slug], "moving_avg": self.steady[slug]}]}}}
        if url.endswith("/v2/user/tenno-1234") and self.status:
            return {"data": {"slug": "tenno-1234", "ingameName": "tenno.", "status": self.status}}
        if "/v2/user/" in url:
            return None                                             # 404: 'tenno.' isn't a slug; unknown users
        if url.endswith("/v2/userId/uid-tenno"):
            return {"data": {"slug": "tenno-1234", "ingameName": "tenno."}}
        if url.endswith("/v2/orders/user/tenno-1234"):
            return MY_ORDERS
        if "/v1/profile/" in url and url.endswith("/auctions"):
            return RIVEN_AUCTIONS if url.split("/")[-2] == "tenno." else None   # unknown user: 404
        if url.endswith("/riven/weapons"):
            return {"data": [{"slug": "sobek", "rivenType": "shotgun", "i18n": {"en": {"name": "Sobek"}}},
                             {"slug": "kuva_bramma", "rivenType": "rifle", "i18n": {"en": {"name": "Kuva Bramma"}}},
                             {"slug": "lato", "rivenType": "pistol", "i18n": {"en": {"name": "Lato"}}}]}
        if "/orders/item/" in url and not url.endswith("/top"):   # every order: used to count sellers
            n, online = self.sellers.get(url.split("/")[-1], (0, 0))
            return {"data": [{"type": "sell", "platinum": 3, "visible": True,
                              "user": {"status": "ingame" if i < online else "offline"}} for i in range(n)]
                    + [{"type": "buy", "platinum": 1, "visible": True, "user": {"status": "online"}}]}
        if "/orders/item/" in url:
            p = self.prices[url.split("/")[-2]]
            return {"data": {"sell": [{"platinum": p}, {"platinum": p + 2}, {"platinum": p + 4}],
                             "buy": [{"platinum": p - 3}]}}
        raise AssertionError(f"unexpected URL {url}")

    def http_bytes(self, url, timeout=30, packed=False):
        self.calls.append(url)
        if url.startswith(core.ALECA_DEFAULT_ENDPOINT.split("{")[0]):
            return self.aleca
        if url.startswith(core.ALECA_STATS_URL.split("{")[0]):
            return json.dumps(self.stats).encode()
        if url == core.WORLD_URL and self.fissures is not None:
            return world_state(self.fissures)
        raise OSError("no swagger in tests")

    def price_calls(self):
        """Steady price requests (price history), by slug."""
        return [u.split("/")[-2] for u in self.calls if "/v1/items/" in u and u.endswith("/statistics")]

    def order_calls(self):
        return [u.split("/")[-2] for u in self.calls if "/orders/item/" in u and u.endswith("/top")]


@pytest.fixture
def web(monkeypatch, tmp_path):
    w = FakeWeb()
    monkeypatch.setattr(core, "RESURGENCE_FILE", str(tmp_path / "reliquary_resurgence.json"))   # never the real one
    monkeypatch.setattr(core, "RELIC_DROPS_FILE", str(tmp_path / "reliquary_relic_drops.json"))
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": None})
    monkeypatch.setattr(core, "_relic_drops", {"names": None, "tried": 0})
    monkeypatch.setattr(core, "http_json", w.http_json)
    monkeypatch.setattr(core, "http_bytes", w.http_bytes)
    return w


class FakeMarket:
    """warframe.market with one made-up account: signing in, orders (v2) and rivens (v1). Stands in for core._open_here, so it sees
    every request as it would be sent."""
    EMAIL, PASSWORD, TOKEN = "tenno@example.com", "made-up password", "made.up-token_" + "x" * 40

    def __init__(self):
        self.asked, self.orders, self.auctions, self.ended, self.fail, self.direct = [], [], [], False, {}, True
        self.says_slug = self.hides = True               # (hides: does "private" do anything)

    def bodies(self, method, path):
        return [b for m, p, b in self.asked if (m, p) == (method, path)]

    def __call__(self, req, timeout, context=None):
        path = req.full_url.removeprefix("https://api.warframe.market")
        assert path != req.full_url and context is None
        body = json.loads(req.data) if req.data else None
        method, auth = req.get_method(), req.get_header("Authorization")
        self.asked.append((method, path, body))
        problem = self.fail.pop((method, path), None)
        if isinstance(problem, Exception):
            raise problem
        if path == "/v1/auth/signin":
            if (body["email"], body["password"]) != (self.EMAIL, self.PASSWORD):
                return self.no(req, 400, {"error": {"password": ["app.account.password_invalid"]}})
            return self.yes({"payload": {"user": {"ingame_name": "tenno."}}}, {"Authorization": "JWT " + self.TOKEN})
        if auth is None and path == "/v1/profile/tenno-1234/auctions":                 # what anybody sees
            return self.yes({"payload": {"auctions": [a for a in self.auctions if a.get("visible", True)]}})
        if self.ended or auth != ("JWT " if path.startswith("/v1") else "Bearer ") + self.TOKEN:
            return self.no(req, 401, {"error": {"request": ["app.errors.unauthorized"]}})
        reply = self.answer(req, method, path, body)
        if problem == "lost":                            # it did it, but the answer never came
            raise TimeoutError("timed out")
        return reply

    def answer(self, req, method, path, body):
        if path == "/v2/auth/signout":
            self.ended = True
            return self.yes(None)
        if path == "/v2/orders/my":
            return self.yes({"data": self.orders})
        if (method, path) == ("POST", "/v2/order"):
            self.orders.append({**body, "id": f"o{len(self.orders)}"})
            return self.yes({"data": self.orders[-1]})
        if method == "POST" and path.startswith("/v2/order/") and path.endswith("/close"):       # sold
            order = next(o for o in self.orders if o["id"] == path.split("/")[-2])
            assert list(body) == ["quantity"] and 1 <= body["quantity"] <= order["quantity"]
            order["quantity"] -= body["quantity"]
            if not order["quantity"]:
                self.orders.remove(order)
            return self.yes({"data": {"id": "t1", "type": "sell", "quantity": body["quantity"]}})
        if path.startswith("/v2/order/"):
            order = next(o for o in self.orders if o["id"] == path.split("/")[-1])
            if method == "DELETE":
                self.orders.remove(order)
            else:
                order.update(body)
            return self.yes({"data": order})
        if path == "/v2/me":
            return self.yes({"data": {"ingameName": "tenno.", **({"slug": "tenno-1234"} if self.says_slug else {})}})
        if path == "/v1/profile/tenno-1234/auctions":
            return self.yes({"payload": {"auctions": self.auctions}})
        if path == "/v1/profile/tenno./auctions":       # with the name, the real one sends you to the address above
            return self.no(req, 301, {}, {"Location": "https://api.warframe.market/v1/profile/tenno-1234/auctions"})
        if (method, path) == ("POST", "/v1/auctions/create"):
            self.auctions.append({**body, "id": f"a{len(self.auctions)}", "visible": True, "closed": False, "is_direct_sell": self.direct})
            return self.yes({"payload": {"auction": self.auctions[-1]}})
        if (method, path) == ("GET", "/v1/profile/auctions"):                          # yours, the hidden ones and the closed ones too
            return self.yes({"payload": {"auctions": self.auctions}})
        if method == "PUT" and path.startswith("/v1/auctions/entry/"):
            auction = next(a for a in self.auctions if a["id"] == path.split("/")[4])
            if path.endswith("/close"):
                auction["closed"] = True
                return self.yes({"payload": {"auction_id": auction["id"]}})
            auction.update(body, visible=not (body["private"] and self.hides))
            return self.yes({"payload": {"auction": auction}})
        raise AssertionError(f"unexpected request {method} {path}")

    @staticmethod
    def yes(reply, headers=None):
        r = io.BytesIO(b"" if reply is None else json.dumps(reply).encode())
        r.headers = headers or {}
        return r

    @staticmethod
    def no(req, code, reply, headers=None):
        raise urllib.error.HTTPError(req.full_url, code, "no", headers or {}, io.BytesIO(json.dumps(reply).encode()))


@pytest.fixture
def market(monkeypatch, data_dir):
    m = FakeMarket()
    monkeypatch.setattr(core, "_open_here", m)
    return m
