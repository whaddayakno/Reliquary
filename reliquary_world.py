"""
What's going on in Warframe right now, for the strip at the bottom of the window: day and night in the open worlds, arbitrations, Baro, Varzia, the
sortie, the Circuit, alerts and invasions.

Day and night, Duviri's moods, the resets and the arbitrations are worked out from the clock. The rest is in Warframe's own world state, a file the
game reads too: read() makes it simple. Nothing here goes online or touches the window.
"""
import base64
import re
import time
import zlib

HOUR, DAY, WEEK = 3600, 86400, 7 * 86400


# ---------- day and night ----------
CETUS = 8998.8748                                        # seconds: 100 min day, 50 min night. The bounties change at the end of the night
CETUS_NIGHT = 3000
CETUS_FROM = 1655182800                                  # an end of the night, with Corpus on the Zariman after it
VALLIS_FROM, VALLIS, VALLIS_WARM = 1541837628, 1600, 400
MOODS = ("Sorrow", "Fear", "Joy", "Anger", "Envy")       # Duviri's, two hours each


def cycles(now, bounty=None):
    """
    [{"id", "name", "state", "until" (epoch), "next", "warm" (does it get the warm colour)}] for the open worlds, the Zariman and Duviri.
    bounty: read()'s, when the bounties change. Without it the ones that go with Cetus can be a minute off.
    """
    turn = round(((bounty or CETUS_FROM) - CETUS_FROM) / CETUS)
    left = (now - (bounty or CETUS_FROM)) // CETUS + 1   # how many more nights end until now
    end, turn = (bounty or CETUS_FROM) + left * CETUS, turn + int(left)
    day = end - now > CETUS_NIGHT
    sun, sun_until = ("Day", "Night") if day else ("Night", "Day"), end - CETUS_NIGHT if day else end
    corpus = turn % 2 == 1                               # (the turn that ends then)
    since = (now - VALLIS_FROM) % VALLIS
    warm = since < VALLIS_WARM
    mood = int(now // (2 * HOUR))
    row = lambda who, name, state, until, then, hot: {"id": who, "name": name, "state": state, "until": until, "next": then, "warm": hot}
    return [row("cetus", "Cetus", sun[0], sun_until, sun[1], day),
            row("vallis", "Orb Vallis", "Warm" if warm else "Cold", now - since + (VALLIS_WARM if warm else VALLIS), "Cold" if warm else "Warm", warm),
            row("cambion", "Cambion Drift", "Fass" if day else "Vome", sun_until, "Vome" if day else "Fass", day),
            row("zariman", "Zariman", "Corpus" if corpus else "Grineer", end, "Grineer" if corpus else "Corpus", not corpus),
            row("duviri", "Duviri", MOODS[mood % 5], (mood + 1) * 2 * HOUR, MOODS[(mood + 1) % 5], MOODS[mood % 5] in ("Joy", "Anger"))]


def resets(now):
    """When the day and the week start over: (epoch, epoch). The week does on Monday, 0:00 UTC."""
    return (now // DAY + 1) * DAY, ((now - 4 * DAY) // WEEK + 1) * WEEK + 4 * DAY


def left_text(secs):
    """'13d 19h', '1h 1m', '11m 23s', '46s'"""
    s = max(0, int(secs))
    return f"{s // DAY}d {s % DAY // HOUR}h" if s >= DAY else f"{s // HOUR}h {s % HOUR // 60}m" if s >= HOUR else f"{s // 60}m {s % 60}s" if s >= 60 else f"{s}s"


# ---------- places ----------
_places = {}


def places():
    """{"SolNode1": {"name", "planet", "mission", "enemy", "bonus" (dark sector, %)}}"""
    if not _places:
        for line in PLACES.splitlines():
            node, name, planet, mission, enemy, bonus = line.split("|")
            _places[node] = {"name": name, "planet": planet, "mission": mission, "enemy": enemy, "bonus": int(bonus or 0)}
    return _places


def where(node):
    """'Titan (Saturn)'; for a place that's too new to know, only what its id says: 'Tau'."""
    p = places().get(node)
    return re.sub(r"(Hub|HUB|Node)?\d*$", "", str(node or "")) if not p else f"{p['name']} ({p['planet']})" if p["planet"] else p["name"]


# ---------- arbitrations ----------
TIERS = ("SP", "S", "A", "B", "C", "D", "F")             # the best first
GOOD_TIERS = ("SP", "S", "A")
# Every one of these is SP, whatever the list says: "Can yield S tier rates, but takes more skill and teamwork"
SP_MISSIONS = ("Survival", "Disruption")
OWN_TIERS = {"ClanNode15": "D"}                          # where it differs from the list: Sangeru
_arbies = {}


def tier(node):
    if not _arbies:
        _load_arbies()
    mission = (places().get(node) or {}).get("mission", "")
    return "SP" if mission.endswith(SP_MISSIONS) else OWN_TIERS.get(node) or _arbies["tiers"].get(node, "F")


def _load_arbies():
    nodes = ARBY_NODES.split()
    _arbies.update(tiers=dict(t.split(":") for t in ARBY_TIERS.split()), nodes=nodes, hours=zlib.decompress(base64.b85decode(ARBY_HOURS)))


def arbitrations(now, hours=24, tiers=None, find=""):
    """
    The arbitration that's on and the ones after it, for so many hours: [{"start" (epoch, it's an hour long), "node", "name", "planet", "mission",
    "enemy", "bonus", "tier"}]. tiers: only these; find: only with these words in the place, the mission or the enemy. [] once the schedule runs out.
    """
    if not _arbies:
        _load_arbies()
    first, out, words = int((now - ARBY_FROM) // HOUR), [], find.lower().split()
    for i in range(max(0, first), min(len(_arbies["hours"]), first + hours)):
        node = _arbies["nodes"][_arbies["hours"][i]]
        p, t = places()[node], tier(node)
        if (not tiers or t in tiers) and all(w in f"{p['name']} {p['planet']} {p['mission']} {p['enemy']}".lower() for w in words):
            out.append({"start": ARBY_FROM + i * HOUR, "node": node, "tier": t, **p})
    return out


def last_arbitration():
    """When the schedule in here runs out."""
    if not _arbies:
        _load_arbies()
    return ARBY_FROM + len(_arbies["hours"]) * HOUR


# ---------- pictures ----------
ART_FROM = "/Lotus/Interface/Icons/"
_art = {}


def art_key(name):
    """'Nami Solo' and '/Lotus/Types/.../NamiSolo' -> 'namisolo'"""
    return re.sub(r"[^a-z0-9]", "", str(name or "").rsplit("/", 1)[-1].lower())


def art(key):
    """Where the picture of an art_key, 'baro' or 'enemy:grineer' is, for reliquary_core.card_art. '' when it isn't known."""
    if not _art:
        _art.update(line.split("|") for line in ART.splitlines())
    where = _art.get(key, "")
    return where if where.startswith("/") else where and ART_FROM + where


# ---------- your week ----------
# What you can only do once a week, all of it starts over on Monday, 0:00 UTC (resets). The first ones are in the list until you change it.
WEEKLY = ("Archon Hunt", "The Circuit", "Steel Path Circuit", "Netracells", "Deep Archimedea", "Temporal Archimedea", "The Descendia", "Kahl's mission",
          "Maroo's Ayatan hunt", "1999 calendar", "Nightwave weeklies")
WEEKLY_FIRST = WEEKLY[:6]                                # (up to 2.57 that was all of it)


# ---------- Tenet and Coda weapons ----------
# Ergo Glast (Tenet, 40 Corrupted Holokeys each) and Eleanor (Coda, 10 Live Heartcells each) have new ones every four days at 0:00 UTC. Which ones comes
# from the clock: the Coda weapons take turns, the Tenet ones are always the same five. Their element and bonus are random, that's in the vendors' file
# (core.vendor_stock), from what players report.
ROTATION = 4 * DAY
ELEMENTS = ("Impact", "Heat", "Cold", "Electricity", "Toxin", "Magnetic", "Radiation")
BONUS = 25, 60                                           # %: the least and the most it can be
WEAPONS = {
    "coda": {"name": "Coda", "from": 1742256000, "who": "Eleanor", "where": "Höllvania", "price": "10 Live Heartcells",
             "batches": (("Coda Hema", "Coda Sporothrix", "Coda Catabolyst", "Coda Pox", "Dual Coda Torxica", "Coda Mire", "Coda Motovore"),
                         ("Coda Bassocyst", "Coda Bubonico", "Coda Synapse", "Coda Tysis", "Coda Caustacyst", "Coda Hirudo", "Coda Pathocyst"))},
    "tenet": {"name": "Tenet", "from": 1744934400, "who": "Ergo Glast", "where": "Any relay", "price": "40 Corrupted Holokeys",
              "batches": (("Tenet Ferrox", "Tenet Grigori", "Tenet Livia", "Tenet Exec", "Tenet Agendus"),)}}


def weapons(kind, now, stock=None):
    """
    What's in the rotation of WEAPONS[kind]: {"from", "until", "weapons": [{"name", "element", "bonus" (%)}], "next": the names after that, () when they
    stay the same}. element and bonus are None while nobody reported them. stock: core.vendor_stock's.
    """
    w = WEAPONS[kind]
    turn = int((now - w["from"]) // ROTATION)
    start, batches = w["from"] + turn * ROTATION, w["batches"]
    said = (stock or {}).get(kind) or {}
    known = said.get("weapons") or {} if said.get("from") == start else {}
    rows = [dict(zip(("name", "element", "bonus"), (name, *known.get(name, (None, None))))) for name in batches[turn % len(batches)]]
    return {"from": start, "until": start + ROTATION, "weapons": rows, "next": batches[(turn + 1) % len(batches)] if len(batches) > 1 else ()}


def stock_missing(stock, now):
    """Is there something the vendors' file could say that isn't known yet?"""
    week = resets(now)[1] - WEEK
    return any(w["element"] is None for kind in WEAPONS for w in weapons(kind, now, stock)["weapons"]) or \
        any((stock.get(who) or {}).get("from") != week for who in ("acrithis", "natahgasa"))


def short_weapon(name):
    """'Coda Bubonico' -> 'Bubonico', 'Dual Coda Torxica' -> 'Dual Torxica'"""
    return re.sub(r"\b(Coda|Tenet) ", "", name)


def wants(rule, weapon):
    """Is that one of weapons()'s what this rule is after: {"weapon", "element", "bonus": at least so many %}, all of them can be left out."""
    if rule.get("weapon") and rule["weapon"] != weapon["name"]:
        return False
    if not rule.get("element") and not rule.get("bonus"):
        return True                                      # (any bonus: also while nobody reported it)
    return weapon["element"] is not None and rule.get("element") in (None, "", weapon["element"]) and weapon["bonus"] >= (rule.get("bonus") or 0)


# ---------- weekly vendors ----------
# What they have changes on Monday, 0:00 UTC (resets). Teshin's and Bird 3's go around, so those are from the clock, and some always have the same. Acrithis'
# and Natahgasa's are random: from the vendors' file, like the bonuses.
WEEKS_FROM = 1798416000                                  # Monday, 2026-12-28: the first one of TESHIN and SHARD_ORDER
TESHIN = (("Shotgun Riven Mod", 75), ("Umbra Forma", 150), ("50,000 Kuva", 55), ("Kitgun Riven Mod", 75), ("3 Forma", 75), ("Zaw Riven Mod", 75),
          ("30,000 Endo", 150), ("Rifle Riven Mod", 75))         # Steel Essence
SHARD_ORDER = ("Crimson", "Azure", "Amber")
VENDORS = {"teshin": ("Teshin", "Any relay"), "bird3": ("Bird 3", "Sanctum Anatomica, Deimos"), "acrithis": ("Acrithis", "Dormizone, Duviri"),
           "natahgasa": ("Natahgasa", "Fornax, Tau"), "palladino": ("Palladino", "Iron Wake, Earth"), "yonta": ("Yonta", "Chrysalith, Zariman"),
           "catulast": ("Catulast", "Perita, Tau")}
VISITS = {who: "Teshin's weekly item" if who == "teshin" else name for who, (name, _where) in VENDORS.items()}         # what they're called on your list for the week
WEEKLY_USUAL = (*WEEKLY_FIRST, *VISITS.values())
# What Acrithis picks five of
ACRITHIS_CAN = ("10,000 Kuva", "Forma", "Riven Mods", "Arcane Adapters", "Exilus Adapters", "Orokin Catalyst or Reactor")
# {a word in what they sell: its art_key}, the first one that fits
ITEM_ART = {"riven mod": "riven", "riven cipher": "rivenidentifier", "riven splicer": "rivensplicer", "riven transmuter": "transmuter", "kuva": "kuva",
            "endo": "endo", "umbra forma": "formaumbra", "omni forma": "formaaura", "forma": "forma", "crimson": "shard:amar", "azure": "shard:boreal",
            "amber": "shard:nira", "primary arcane": "weaponprimaryarcaneunlocker", "secondary arcane": "weaponsecondaryarcaneunlocker",
            "melee arcane": "weaponmeleearcaneunlocker", "exilus warframe": "utilityunlocker", "exilus weapon": "weaponutilityunlocker",
            "catalyst": "orokincatalyst", "reactor": "orokinreactor", "vosfor": "distillpoints", "aya": "schismkey", "booster": "creditbooster",
            "requiem": "relic:requiem"}


def item_art(name):
    """The art_key for something a vendor sells, '' when there's no picture for it."""
    low = name.lower()
    return next((key for word, key in ITEM_ART.items() if re.search(rf"\b{word}", low)), "")


def vendors(now, stock=None):
    """
    Who has something for you this week: [{"id" (VENDORS'), "name", "where", "items": [(what, its price or "")], "each": a price for all of them, "same": do
    they always have that, "next": what comes after it, "maybe": what it can be while nobody reported it}].
    """
    week = int((now - WEEKS_FROM) // WEEK)
    out = []

    def add(who, items, each="", same=False, then="", maybe=()):
        name, where = VENDORS[who]
        out.append({"id": who, "name": name, "where": where, "items": list(items), "each": each, "same": same, "next": then, "maybe": tuple(maybe)})
    (has, price), (then, _price) = TESHIN[week % len(TESHIN)], TESHIN[(week + 1) % len(TESHIN)]
    add("teshin", [(has, "")], f"{price} Steel Essence", then=then)
    add("bird3", [(f"{SHARD_ORDER[week % 3]} Archon Shard", "")], "30,000 Cavia standing", then=SHARD_ORDER[(week + 1) % 3])
    for who, each, maybe in (("acrithis", "10 Pathos Clamps each", ACRITHIS_CAN), ("natahgasa", "", ())):
        said = (stock or {}).get(who) or {}
        items = said.get("items") if said.get("from") == WEEKS_FROM + week * WEEK else None
        add(who, items or [], each if items else "", maybe=() if items else maybe)
    add("palladino", [("2 Riven Mods", ""), ("3 Riven Transmuters", ""), ("Veiled Riven Cipher", ""), ("35,000 Kuva", ""), ("6,000 Endo", "")], "10 Riven Slivers each", True)
    add("yonta", [("35,000 Kuva", "")], "5 Voidplume Pinions", True)
    add("catulast", [("30 Aya", "")], "450 Distilled Lashali", True)
    return out


# ---------- what you still need from the Circuit ----------
# What it has goes around, a row a week from WEEKS_FROM on. Only for what comes later: what's in it now is in the world state.
CIRCUIT_WEEKS = {
    "frames": ("Nekros Valkyr Oberon", "Hydroid Mirage Limbo", "Mesa Chroma Atlas", "Ivara Inaros Titania", "Nidus Octavia Harrow", "Gara Khora Revenant",
               "Garuda Baruuk Hildryn", "Excalibur Trinity Ember", "Loki Mag Rhino", "Ash Frost Nyx", "Saryn Vauban Nova"),
    "weapons": ("Vectis Stug Ballistica Destreza Obex", "Braton Lato Skana Paris Kunai", "Boar Gammacor Angstrum Gorgon Anku", "Bo Latron Furis Furax Strun",
                "Lex Magistar Boltor Bronco CeramicDagger", "Torid DualToxocyst DualIchor Miter Atomos", "AckAndBrunt Soma Vasto NamiSolo Burston",
                "Zylok Sibear Dread Despair Hate", "Dera Sybaris Cestra Sicarus Okina")}
CIRCUITS = {"The Circuit": "frames", "Steel Path Circuit": "weapons"}                     # on your list for the week: which of the circuit's choices it is


def circuit_needed(circuit, mine):
    """
    What this week's Circuit has that you didn't subsume yet, and the incarnons you don't have: {"frames": [...], "weapons": [...]}. One that isn't known is
    left out. circuit: read()'s, mine: core.load_circuit's.
    """
    plain = lambda name: re.sub(r"[^a-z0-9]+", " ", str(name).lower().replace("&", " and ")).strip()
    mine, out = mine or {}, {}
    frames, weapons = (None if mine.get(k) is None else [plain(n) for n in mine[k]] for k in ("subsumed", "incarnons"))
    if circuit and circuit.get("frames") and frames is not None:
        out["frames"] = [f for f in circuit["frames"] if plain(f) not in frames]
    if circuit and circuit.get("weapons") and weapons is not None:       # (the one for the Braton can be on a Braton Prime)
        out["weapons"] = [w for w in circuit["weapons"] if not any(re.search(rf"\b(?:ak?)?{plain(w)}\b", n) for n in weapons)]
    return out


def circuit_later(circuit, mine, now):
    """What circuit_needed would say about the weeks after this one, the soonest first: {"frames": [(name, when that week starts)], "weapons": [...]}. {} for
    one that doesn't go around like CIRCUIT_WEEKS anymore."""
    week, out = int((now - WEEKS_FROM) // WEEK), {}
    for kind, weeks in CIRCUIT_WEEKS.items():
        has = lambda i: [_words(n) for n in weeks[i % len(weeks)].split()]
        if circuit and sorted(circuit.get(kind) or ()) == sorted(has(week)):
            later = [(n, WEEKS_FROM + i * WEEK) for i in range(week + 1, week + len(weeks)) for n in circuit_needed({kind: has(i)}, mine).get(kind) or ()]
            out.update({kind: later} if later else {})
    return out


# ---------- the world state ----------
SORTIE_BOSSES = {"HYENA": "Hyena Pack", "KELA": "Kela De Thaym", "VOR": "Captain Vor", "RUK": "Sargas Ruk", "HEK": "Vay Hek", "KRIL": "Lech Kril",
                 "TYL": "Tyl Regor", "JACKAL": "Jackal", "ALAD": "Alad V", "AMBULAS": "Ambulas", "NEF": "Nef Anyo", "RAPTOR": "Raptors",
                 "PHORID": "Phorid", "LEPHANTIS": "Lephantis", "INFALAD": "Mutalist Alad V", "CORRUPTED_VOR": "Corrupted Vor",
                 "AMAR": "Amar", "BOREAL": "Boreal", "NIRA": "Nira"}
SHARDS = {"Amar": "Crimson", "Boreal": "Azure", "Nira": "Amber"}       # the Archon Shard each one drops
MISSIONS = {"MT_ARTIFACT": "Disruption", "MT_TERRITORY": "Interception", "MT_EXCAVATE": "Excavation", "MT_INTEL": "Spy", "MT_EVACUATION": "Defection",
            "MT_EXTERMINATION": "Exterminate", "MT_RETRIEVAL": "Hijack", "MT_PURIFY": "Infested Salvage", "MT_ASSASSINATION": "Assassination"}
SORTIE_RULES = {"LOW_ENERGY": "Low energy", "EXIMUS": "Eximus Stronghold", "ARMOR": "More enemy armor", "SHIELDS": "More enemy shields",
                "SECONDARY_ONLY": "Pistols only", "SHOTGUN_ONLY": "Shotguns only", "SNIPER_ONLY": "Snipers only", "RIFLE_ONLY": "Rifles only",
                "MELEE_ONLY": "Melee only", "BOW_ONLY": "Bows only", "HAZARD_RADIATION": "Radiation hazard", "HAZARD_MAGNETIC": "Magnetic hazard",
                "HAZARD_FOG": "Dense fog", "HAZARD_FIRE": "Fire", "HAZARD_ICE": "Ice", "HAZARD_COLD": "Extreme cold", "EXPLOSION": "More blast damage",
                "FIRE": "More heat damage", "FREEZE": "More cold damage", "POISON": "More toxin damage"}
REWARDS = {"EnergyComponent": "Fieldron", "ChemComponent": "Detonite Injector", "BioComponent": "Mutagen Mass", "FormaUmbra": "Umbra Forma",
           "InfestedAladCoordinate": "Mutalist Alad V Nav Coordinate", "Alertium": "Nitain Extract", "Eventium": "Synthula", "FormaAura": "Omni Forma",
           "FormaStance": "Stance Forma", "UtilityUnlocker": "Exilus Warframe Adapter", "WeaponUtilityUnlocker": "Exilus Weapon Adapter",
           "WeaponPrimaryArcaneUnlocker": "Primary Arcane Adapter", "WeaponSecondaryArcaneUnlocker": "Secondary Arcane Adapter",
           "WeaponMeleeArcaneUnlocker": "Melee Arcane Adapter", "WeaponAmpArcaneUnlocker": "Amp Arcane Adapter", "RivenIdentifier": "Veiled Riven Cipher",
           "GrineerCombatKnifeSortieBlueprint": "Sheev Blueprint", "GrineerCombatKnifeBlade": "Sheev Blade", "GrineerCombatKnifeHilt": "Sheev Hilt",
           "GrineerCombatKnifeHeatsink": "Sheev Heatsink", "PrimeBucks": "Orokin Ducats", "VoidTearDrop": "Void Traces"}
PLAIN_REWARDS = ("Fieldron", "Detonite Injector", "Mutagen Mass", "Mutalist Alad V Nav Coordinate")     # invasions nearly always have these


def _words(text):
    """'NamiSolo' -> 'Nami Solo'"""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)


def _time(value):
    """The world state's {"$date": {"$numberLong": "1798153308000"}} as an epoch, 0 when it isn't one."""
    try:
        return int(value["$date"]["$numberLong"]) / 1000
    except (KeyError, TypeError, ValueError):
        return 0


def _mission(m, node):
    kind = m or ""
    return MISSIONS.get(kind) or (kind.replace("MT_", "").replace("_", " ").title() if kind else (places().get(node) or {}).get("mission", ""))


def _rewards(reward):
    """['3x Fieldron'], from a mission's reward. The world state has [] for none."""
    if not isinstance(reward, dict):
        return []
    things = [(i.get("ItemType"), i.get("ItemCount") or 1) for i in reward.get("countedItems") or [] if isinstance(i, dict)]
    things += [(i, 1) for i in reward.get("items") or []]
    names = [(REWARDS.get(last) or _words(last), n) for last, n in ((str(path or "").rsplit("/", 1)[-1], n) for path, n in things) if last]
    return [f"{n:,}x {name}" if n > 1 else name for name, n in names]


def _reward_art(reward):
    """The art_key of everything in a mission's reward that has a picture."""
    reward = reward if isinstance(reward, dict) else {}
    paths = [i.get("ItemType") for i in reward.get("countedItems") or [] if isinstance(i, dict)] + list(reward.get("items") or [])
    return [key for key in map(art_key, paths) if art(key)]


def _open(rows, now):
    """The one of these that's on right now."""
    return next((r for r in rows or [] if isinstance(r, dict) and _time(r.get("Activation")) <= now < _time(r.get("Expiry"))), None)


def _boss(name):
    key = str(name or "").replace("SORTIE_BOSS_", "")
    return SORTIE_BOSSES.get(key) or key.replace("_", " ").title()


def _rule(name):
    key = str(name or "").replace("SORTIE_MODIFIER_", "")
    return SORTIE_RULES.get(key) or (f"More {key.replace('_', ' ').lower()} damage" if key else "")


def read(data, now=None):
    """
    What the strip shows of Warframe's world state (the whole file, as a dict): {
      "bounty": when Cetus' bounties change (epoch, None: not in it),
      "sortie", "archon": {"until", "boss", "missions": [{"mission", "where", "rule"}]} or None,
      "baro": {"from", "until", "where"} or None, "varzia": {"until", "art": [her Warframes' art_key]} or None,
      "circuit": {"until", "frames": [...], "weapons": [...]} or None,
      "alerts": [{"until", "mission", "where", "rewards": [...], "art": [...]}],
      "invasions": [{"where", "done" (%), "rewards": [...], "good": is it more than the usual stuff}], the good ones first}
    A part that's missing or looks different than expected is left out, the rest still works.
    """
    now, data = now or time.time(), data if isinstance(data, dict) else {}
    parts = {"bounty": _read_bounty, "sortie": _read_sortie, "archon": _read_archon, "baro": _read_baro, "varzia": _read_varzia, "circuit": _read_circuit,
             "alerts": _read_alerts, "invasions": _read_invasions}
    out = {}
    for name, fn in parts.items():
        try:
            out[name] = fn(data, now)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, ZeroDivisionError):
            out[name] = [] if name in ("alerts", "invasions") else None
    return out


def _read_bounty(data, now):
    return next((_time(s.get("Expiry")) for s in data.get("SyndicateMissions") or [] if s.get("Tag") == "CetusSyndicate"), 0) or None


def _read_sortie(data, now):
    s = _open(data.get("Sorties"), now)
    return s and {"until": _time(s["Expiry"]), "boss": _boss(s.get("Boss")), "missions": [
        {"mission": _mission(m.get("missionType"), m.get("node")), "where": where(m.get("node")), "rule": _rule(m.get("modifierType"))} for m in s.get("Variants") or []]}


def _read_archon(data, now):
    s = _open(data.get("LiteSorties"), now)
    return s and {"until": _time(s["Expiry"]), "boss": _boss(s.get("Boss")), "missions": [
        {"mission": _mission(m.get("missionType"), m.get("node")), "where": where(m.get("node")), "rule": ""} for m in s.get("Missions") or []]}


def _read_baro(data, now):
    visits = sorted(((_time(b.get("Activation")), _time(b.get("Expiry")), b.get("Node")) for b in data.get("VoidTraders") or []), key=lambda v: v[0])
    return next(({"from": a, "until": b, "where": RELAYS.get(node) or where(node)} for a, b, node in visits if b > now), None)


def _read_varzia(data, now):
    v = next(iter(data.get("PrimeVaultTraders") or []), {})
    ends = [_time(v.get("Expiry"))] + [_time(s.get("Expiry")) for s in v.get("ScheduleInfo") or []]
    coming = [t for t in ends if t > now]                # (her schedule has the end of every round, the one she's on too)
    frames = [path for path in (str(i.get("ItemType") or "") for i in v.get("Manifest") or []) if "/Powersuits/" in path and path.endswith("Prime")]
    return {"until": min(coming), "art": [key for key in map(art_key, frames) if art(key)]} if coming else None


def _read_circuit(data, now):
    c = _open(data.get("EndlessXpSchedule"), now)
    got = {k.get("Category"): [_words(n) for n in k.get("Choices") or []] for k in (c or {}).get("CategoryChoices") or []}
    return c and {"until": _time(c["Expiry"]), "frames": got.get("EXC_NORMAL") or [], "weapons": got.get("EXC_HARD") or []}


def _read_alerts(data, now):
    out = []
    for a in data.get("Alerts") or []:
        m = a.get("MissionInfo") or {}
        if _time(a.get("Activation")) <= now < _time(a.get("Expiry")):
            out.append({"until": _time(a["Expiry"]), "mission": _mission(m.get("missionType"), m.get("location")), "where": where(m.get("location")),
                        "rewards": _rewards(m.get("missionReward")), "art": _reward_art(m.get("missionReward"))})
    return sorted(out, key=lambda a: a["until"])


def _read_invasions(data, now):
    out = []
    for i in data.get("Invasions") or []:
        if i.get("Completed"):
            continue
        rewards = [*_rewards(i.get("AttackerReward")), *_rewards(i.get("DefenderReward"))]
        out.append({"where": where(i.get("Node")), "done": min(99, round(100 * abs(i.get("Count") or 0) / i["Goal"])), "rewards": rewards,
                    "good": any(re.sub(r"^[\d,]+x ", "", r) not in PLAIN_REWARDS for r in rewards)})
    return sorted(out, key=lambda i: (not i["good"], -i["done"]))


RELAYS = {"MercuryHUB": "Larunda Relay (Mercury)", "EarthHUB": "Strata Relay (Earth)", "SaturnHUB": "Kronia Relay (Saturn)", "PlutoHUB": "Orcus Relay (Pluto)",
          "VenusHUB": "Vesper Relay (Venus)", "EuropaHUB": "Leonov Relay (Europa)", "ErisHUB": "Kuiper Relay (Eris)"}


def next_change(world, now):
    """When something in read()'s answer is over or starts, so there's something new to get (epoch, None: nothing known)."""
    w = world or {}
    ends = [w[k].get("until") for k in ("sortie", "archon", "baro", "varzia", "circuit") if w.get(k)] + [(w.get("baro") or {}).get("from")]
    ends += [a["until"] for a in w.get("alerts") or []]
    return min((t for t in ends if t and t > now), default=None)


# --- made by tools/make_world.py, don't edit ---
# node|name|planet|mission|enemy|dark sector bonus in %
PLACES = """\
SolNode94|Apollodorus|Mercury|Survival|Infested|
SolNode130|Lares|Mercury|Defense|Infested|
SolNode119|Caloris|Mercury|Rescue|Grineer|
SolNode12|Elion|Mercury|Capture|Grineer|
SolNode103|M Prime|Mercury|Exterminate|Infested|
SolNode28|Terminus|Mercury|Sabotage|Infested|
SolNode108|Tolstoj|Mercury|Assassination|Grineer|
SolNode223|Boethius|Mercury|Mobile Defense|Infested|
SolNode224|Odin|Mercury|Interception|Grineer|
SolNode225|Suisei|Mercury|Spy|Grineer|
SolNode226|Pantheon|Mercury|Exterminate|Grineer|
SolNode129|Orb Vallis|Venus|Free Roam|Corpus|
SolNode123|V Prime|Venus|Survival|Corpus|
SolNode61|Ishtar|Venus|Sabotage|Corpus|
SolNode2|Aphrodite|Venus|Mobile Defense|Corpus|
SolNode23|Cytherean|Venus|Interception|Corpus|
SolNode128|E Gate|Venus|Exterminate|Corpus|
SolNode109|Linea|Venus|Rescue|Corpus|
SolNode104|Fossa|Venus|Assassination|Corpus|
SolNode66|Unda|Venus|Spy|Corpus|
ClanNode1|Malva|Venus|Survival|Infested|10
SolNode107|Venera|Venus|Capture|Corpus|
SolNode22|Tessera|Venus|Defense|Corpus|
SolNode101|Kiliken|Venus|Excavation|Corpus|
ClanNode0|Romula|Venus|Defense|Infested|10
SolNode239|Vesper Relay|Venus|Follie's Hunt||
SolNode902|Montes|Venus|Exterminate|Corpus|
SolNode63|Mantle|Earth|Capture|Grineer|
SolNode27|E Prime|Earth|Exterminate|Grineer|
SolNode79|Cambria|Earth|Spy|Grineer|
SolNode39|Everest|Earth|Excavation|Grineer|
SolNode15|Pacific|Earth|Rescue|Grineer|
SolNode26|Lith|Earth|Defense|Grineer|
SolNode89|Mariana|Earth|Exterminate|Grineer|
SolNode85|Gaia|Earth|Interception|Grineer|
SolNode59|Eurasia|Earth|Mobile Defense|Grineer|
SolNode75|Cervantes|Earth|Sabotage|Grineer|
SolNode24|Oro|Earth|Assassination|Grineer|
ClanNode2|Coba|Earth|Defense|Infested|15
SolNode903|Erpo|Earth|Mobile Defense|Grineer|
ClanNode3|Tikal|Earth|Excavation|Infested|15
SolNode228|Plains of Eidolon|Earth|Free Roam|Grineer|
SolNode451|Saya's Visions|Earth|Shrine Defense|Infested|
SolNode30|Olympus|Mars|Disruption|Grineer|
SolNode113|Ares|Mars|Sabotage|Grineer|
SolNode46|Spear|Mars|Defense|Grineer|
SolNode68|Vallis|Mars|Mobile Defense|Grineer|
SolNode58|Hellas|Mars|Exterminate|Grineer|
SolNode106|Alator|Mars|Interception|Grineer|
SolNode41|Arval|Mars|Spy|Grineer|
SolNode14|Ultor|Mars|Exterminate|Corpus|
SolNode16|Augustus|Mars|Excavation|Grineer|
SolNode45|Ara|Mars|Capture|Grineer|
SolNode36|Martialis|Mars|Rescue|Grineer|
ClanNode8|Kadesh|Mars|Defense|Infested|20
SolNode99|War|Mars|Assassination|Grineer|
SolNode65|Gradivus|Mars|Sabotage|Corpus|
ClanNode9|Wahiba|Mars|Survival|Infested|20
SolNode11|Tharsis|Mars|Mobile Defense|Grineer|
SolNode904|Syrtis|Mars|Exterminate|Grineer|
SolNode450|Tyana Pass|Mars|Mirror Defense|Corpus|
SolNode87|Ganymede|Jupiter|Disruption|Corpus|
SolNode88|Adrastea|Jupiter|Sabotage|Corpus|
SolNode97|Amalthea|Jupiter|Spy|Corpus|
SolNode126|Metis|Jupiter|Rescue|Corpus|
SolNode125|Io|Jupiter|Defense|Corpus|
SolNode100|Elara|Jupiter|Survival|Corpus|
SolNode10|Thebe|Jupiter|Sabotage|Corpus|
SolNode25|Callisto|Jupiter|Interception|Corpus|
SolNode121|Carpo|Jupiter|Exterminate|Corpus|
SolNode53|Themisto|Jupiter|Assassination|Corpus|
SolNode74|Carme|Jupiter|Mobile Defense|Corpus|
SolNode740|The Ropalolyst|Jupiter|Assassination|Sentient|
ClanNode4|Sinai|Jupiter|Defense|Infested|20
SolNode73|Ananke|Jupiter|Capture|Corpus|
SolNode905|Galilea|Jupiter|Sabotage|Corpus|
ClanNode5|Cameria|Jupiter|Survival|Infested|20
SolNode42|Helene|Saturn|Defense|Grineer|
SolNode19|Enceladus|Saturn|Sabotage|Grineer|
SolNode96|Titan|Saturn|Survival|Grineer|
SolNode67|Dione|Saturn|Spy|Grineer|
SolNode93|Keeler|Saturn|Mobile Defense|Grineer|
SolNode32|Tethys|Saturn|Assassination|Grineer|
SolNode18|Rhea|Saturn|Interception|Grineer|
SolNode20|Telesto|Saturn|Exterminate|Grineer|
SolNode70|Cassini|Saturn|Capture|Grineer|
SolNode31|Anthe|Saturn|Rescue|Grineer|
SolNode50|Numa|Saturn|Rescue|Grineer|
SolNode82|Calypso|Saturn|Sabotage|Grineer|
SolNode906|Pandora|Saturn|Pursuit|Grineer|
ClanNode13|Piscinas|Saturn|Survival|Infested|20
ClanNode12|Caracol|Saturn|Defection|Infested|20
SolNode33|Ariel|Uranus|Capture|Grineer|
SolNode105|Titania|Uranus|Assassination|Grineer|
SolNode64|Umbriel|Uranus|Interception|Grineer|
SolNode69|Ophelia|Uranus|Survival|Grineer|
SolNode83|Cressida|Uranus|Mobile Defense|Grineer|
SolNode98|Desdemona|Uranus|Sabotage|Grineer|
SolNode9|Rosalind|Uranus|Spy|Grineer|
SolNode60|Caliban|Uranus|Rescue|Grineer|
SolNode114|Puck|Uranus|Exterminate|Grineer|
ClanNode16|Ur|Uranus|Disruption|Infested|25
SolNode34|Sycorax|Uranus|Exterminate|Grineer|
SolNode122|Stephano|Uranus|Defense|Grineer|
SolNode907|Caelus|Uranus|Interception|Grineer|
ClanNode17|Assur|Uranus|Survival|Infested|25
SolNode49|Larissa|Neptune|Mobile Defense|Corpus|
SolNode1|Galatea|Neptune|Capture|Corpus|
SolNode17|Proteus|Neptune|Defense|Corpus|
SolNode78|Triton|Neptune|Rescue|Corpus|
SolNode6|Despina|Neptune|Excavation|Corpus|
SolNode57|Sao|Neptune|Sabotage|Corpus|
SolNode62|Neso|Neptune|Exterminate|Corpus|
SolNode908|Salacia|Neptune|Mobile Defense|Corpus|
SolNode127|Psamathe|Neptune|Assassination|Corpus|
SolNode118|Laomedeia|Neptune|Disruption|Corpus|
SolNode84|Nereid|Neptune|Spy|Corpus|
ClanNode20|Yursa|Neptune|Defection|Infested|30
ClanNode21|Kelashin|Neptune|Survival|Infested|30
SolNode4|Acheron|Pluto|Exterminate|Corpus|
SolNode72|Outer Terminus|Pluto|Defense|Corpus|
SolNode48|Regna|Pluto|Rescue|Corpus|
SolNode21|Narcissus|Pluto|Exterminate|Corpus|
SolNode76|Hydra|Pluto|Capture|Corpus|
SolNode51|Hades|Pluto|Assassination|Corpus|
SolNode38|Minthe|Pluto|Mobile Defense|Corpus|
SolNode56|Cypress|Pluto|Sabotage|Corpus|
SolNode43|Cerberus|Pluto|Interception|Corpus|
SolNode81|Palus|Pluto|Survival|Corpus|
ClanNode24|Sechura|Pluto|Defense|Infested|35
SolNode102|Oceanum|Pluto|Spy|Corpus|
ClanNode25|Hieracon|Pluto|Excavation|Infested|35
SolNode131|Pallas|Ceres|Exterminate|Grineer|
SolNode135|Thon|Ceres|Sabotage|Grineer|
SolNode132|Bode|Ceres|Spy|Grineer|
SolNode139|Lex|Ceres|Capture|Grineer|
SolNode141|Ker|Ceres|Sabotage|Grineer|
SolNode137|Nuovo|Ceres|Rescue|Grineer|
SolNode140|Kiste|Ceres|Mobile Defense|Grineer|
SolNode138|Ludi|Ceres|Hijack|Grineer|
SolNode144|Exta|Ceres|Assassination|Grineer|
SolNode149|Casta|Ceres|Defense|Grineer|
SolNode147|Cinxia|Ceres|Interception|Grineer|
SolNode146|Draco|Ceres|Survival|Grineer|
ClanNode23|Gabii|Ceres|Survival|Infested|35
ClanNode22|Seimeni|Ceres|Defense|Infested|35
SolNode153|Brugia|Eris|Rescue|Infested|
SolNode164|Kala-azar|Eris|Defense|Infested|
SolNode162|Isos|Eris|Capture|Infested|
SolNode171|Saxis|Eris|Exterminate|Infested|
SolNode167|Oestrus|Eris|Infested Salvage|Infested|
SolNode166|Nimus|Eris|Survival|Infested|
SolNode173|Solium|Eris|Mobile Defense|Infested|
ClanNode18|Akkad|Eris|Defense|Infested|30
SolNode172|Xini|Eris|Interception|Infested|
ClanNode19|Zabala|Eris|Survival|Infested|30
SolNode175|Naeglar|Eris|Hive|Infested|
SolNode177|Kappa|Sedna|Disruption|Grineer|
SolNode184|Rusalka|Sedna|Sabotage|Grineer|
SolNode181|Adaro|Sedna|Exterminate|Grineer|
SolNode183|Vodyanoi|Sedna|Arena|Grineer|
SolNode190|Nakki|Sedna|Arena|Grineer|
SolNode185|Berehynia|Sedna|Interception|Grineer|
SolNode187|Selkie|Sedna|Survival|Grineer|
SolNode191|Marid|Sedna|Hijack|Grineer|
SolNode188|Kelpie|Sedna|Spy|Grineer|
SolNode189|Naga|Sedna|Rescue|Grineer|
SolNode199|Yam|Sedna|Arena|Grineer|
SolNode193|Merrow|Sedna|Assassination|Grineer|
SolNode196|Charybdis|Sedna|Mobile Defense|Grineer|
SolNode195|Hydron|Sedna|Defense|Grineer|
ClanNode14|Amarna|Sedna|Survival|Infested|25
ClanNode15|Sangeru|Sedna|Defense|Infested|25
SolNode203|Abaddon|Europa|Capture|Corpus|
SolNode204|Armaros|Europa|Exterminate|Infested|
SolNode209|Morax|Europa|Mobile Defense|Corpus|
SolNode210|Naamah|Europa|Assassination|Corpus|
SolNode205|Baal|Europa|Exterminate|Corpus|
SolNode216|Valefor|Europa|Excavation|Corpus|
SolNode214|Sorath|Europa|Hijack|Corpus|
SolNode211|Ose|Europa|Interception|Corpus|
SolNode215|Valac|Europa|Spy|Infested|
SolNode212|Paimon|Europa|Defense|Corpus|
SolNode217|Orias|Europa|Rescue|Corpus|
ClanNode6|Larzac|Europa|Defense|Infested|25
SolNode220|Kokabiel|Europa|Sabotage|Corpus|
ClanNode7|Cholistan|Europa|Excavation|Infested|25
SolNode400|Teshub|Void|Exterminate|Corrupted|
SolNode401|Hepit|Void|Capture|Corrupted|
SolNode402|Taranis|Void|Defense|Corrupted|
SolNode403|Tiwaz|Void|Mobile Defense|Corrupted|
SolNode404|Stribog|Void|Sabotage|Corrupted|
SolNode405|Ani|Void|Survival|Corrupted|
SolNode406|Ukko|Void|Capture|Corrupted|
SolNode407|Oxomoco|Void|Exterminate|Corrupted|
SolNode408|Belenus|Void|Defense|Corrupted|
SolNode409|Mot|Void|Survival|Corrupted|
SolNode410|Aten|Void|Mobile Defense|Corrupted|
SolNode411|Marduk|Void|Sabotage|Corrupted|
SolNode412|Mithra|Void|Interception|Corrupted|
SettlementNode1|Roche|Phobos|Exterminate|Corpus|
SettlementNode3|Stickney|Phobos|Survival|Corpus|
SettlementNode2|Skyresh|Phobos|Capture|Corpus|
SettlementNode12|Monolith|Phobos|Rescue|Corpus|
SettlementNode10|Kepler|Phobos|Rush|Corpus|
SettlementNode15|Sharpless|Phobos|Mobile Defense|Corpus|
SettlementNode11|Gulliver|Phobos|Defense|Corpus|
SettlementNode14|Shklovsky|Phobos|Spy|Corpus|
ClanNode10|Memphis|Phobos|Defection|Infested|25
SettlementNode20|Iliad|Phobos|Assassination|Corpus|
ClanNode11|Zeugma|Phobos|Survival|Infested|25
SolNode706|Horend|Deimos|Capture|Infested|
SolNode707|Hyf|Deimos|Defense|Infested|
SolNode708|Phlegyas|Deimos|Exterminate|Infested|
SolNode709|Dirus|Deimos|Mobile Defense|Infested|
SolNode710|Formido|Deimos|Sabotage|Infested|
SolNode711|Terrorem|Deimos|Survival|Infested|
SolNode712|Magnacidium|Deimos|Assassination|Infested|
SolNode713|Exequias|Deimos|Assassination|Infested|
SolNode229|Cambion Drift|Deimos|Free Roam|Infested|
SolNode715|Effervo|Deimos|Assassination|Murmur|
SolNode716|Nex|Deimos|Exterminate|Murmur|
SolNode717|Persto|Deimos|Survival|Murmur|
SolNode718|Cambire|Deimos|Alchemy|Murmur|
SolNode719|Munio|Deimos|Mirror Defense|Murmur|
SolNode721|Armatus|Deimos|Disruption|Murmur|
SolNode300|Plato|Lua|Exterminate|Grineer|
SolNode306|Pavlov|Lua|Spy|Corpus|
SolNode302|Tycho|Lua|Survival|Corpus|
SolNode305|Stöfler|Lua|Defense|Grineer|
SolNode304|Copernicus|Lua|Capture|Corpus|
SolNode301|Grimaldi|Lua|Mobile Defense|Grineer|
SolNode307|Zeipel|Lua|Rescue|Corpus|
SolNode308|Apollo|Lua|Disruption|Corpus|
SolNode309|Yuvarium|Lua|Conjunction Survival|Corrupted|
SolNode310|Circulus|Lua|Conjunction Survival|Corrupted|
SolNode741|Koro|Kuva Fortress|Assault|Grineer|
SolNode742|Nabuk|Kuva Fortress|Defense|Grineer|
SolNode743|Rotuma|Kuva Fortress|Mobile Defense|Grineer|
SolNode744|Taveuni|Kuva Fortress|Survival|Grineer|
SolNode745|Tamu|Kuva Fortress|Disruption|Grineer|
SolNode746|Dakata|Kuva Fortress|Exterminate|Grineer|
SolNode747|Pago|Kuva Fortress|Spy|Grineer|
SolNode748|Garus|Kuva Fortress|Rescue|Grineer|
SolNode230|Everview Arc|Zariman|Void Flood|Grineer|
SolNode231|Halako Perimeter|Zariman|Exterminate|Grineer|
SolNode232|Tuvul Commons|Zariman|Void Cascade|Grineer|
SolNode233|Oro Works|Zariman|Void Armageddon|Grineer|
SolNode235|The Greenway|Zariman|Mobile Defense|Grineer|
SolNode236|The Duviri Experience|Duviri|Free Roam||
SolNode237|The Lone Story|Duviri|Free Roam||
SolNode238|The Circuit|Duviri|The Circuit|Corrupted|
SolNode850|Legacyte Harvest|Höllvania|Legacyte Harvest|Techrot|
SolNode851|Hell-Scrub: Scaldra|Höllvania|Survival|Scaldra|
SolNode852|Hell-Scrub: Techrot|Höllvania|Survival|Techrot|
SolNode853|Exterminate: Scaldra|Höllvania|Exterminate|Scaldra|
SolNode854|Exterminate: Techrot|Höllvania|Exterminate|Techrot|
SolNode855|Faceoff: Squad VS Squad|Höllvania|Faceoff|Scaldra|
SolNode856|Assassinate: H-09 Tank|Höllvania|Assassination|Scaldra|
SolNode857|Faceoff: Single Squad|Höllvania|Faceoff|Scaldra|
SolNode858|Solstice Square|Höllvania|Defense|Scaldra|
SolNode250|Recall: Hunhullus|Dark Refractory, Deimos|The Perita Rebellion|Corrupted|
SolNode251|Recall: Dactolyst|Dark Refractory, Deimos|The Perita Rebellion|Corrupted|
SolNode252|Recall: Vanguard|Dark Refractory, Deimos|The Perita Rebellion|Corrupted|
SolNode253|Descend|Dark Refractory, Deimos|The Descendia|Corrupted|
SolNode254|Descend from Marie's Sanctuary|Dark Refractory, Deimos|The Descendia|Corrupted|
SolNode255|Descend from Lyon's Sanctuary|Dark Refractory, Deimos|The Descendia|Corrupted|
SolNode256|Roathe's Oblivion|Dark Refractory, Deimos|The Descendia|Corrupted|
SolNode257|The Guilty|Dark Refractory, Deimos|The Perita Rebellion|Corrupted|
SolNode801|Sanctuary Onslaught|Sanctuary|Sanctuary Onslaught||
SolNode802|Elite Sanctuary Onslaught|Sanctuary|Sanctuary Onslaught||
PvpNode0|Cephalon Capture|Saturn|Conclave||
PvpNode9|Team Annihilation|Saturn|Conclave||
PvpNode10|Annihilation|Saturn|Conclave||
MercuryHUB|Larunda Relay|Mercury|Conclave||
SolarisUnitedHub1|Fortuna|Venus|Conclave||
NokkoColony|Deepmines|Venus|Free Roam|Corpus|
VenusToMercuryJunction|Mercury Junction|Venus|Solar Rail Junction||
CetusHub4|Cetus|Earth|Conclave||
EarthToVenusJunction|Venus Junction|Earth|Solar Rail Junction||
EarthToMarsJunction|Mars Junction|Earth|Solar Rail Junction||
EarthHUB|Strata Relay|Earth|Conclave||
IronwakeHUB3|Iron Wake|Earth|Conclave||
TradeHUB1|Maroo's Bazaar|Mars|Conclave||
MarsToCeresJunction|Ceres Junction|Mars|Solar Rail Junction||
MarsToPhobosJunction|Phobos Junction|Mars|Solar Rail Junction||
DeimosHub|Necralisk|Deimos|Conclave||
EntratiLabHub|Sanctum Anatomica|Deimos|Conclave||
SolNode720|Testudo|Deimos|Netracell||
CeresToJupiterJunction|Jupiter Junction|Deimos|Solar Rail Junction||
JupiterToEuropaJunction|Europa Junction|Jupiter|Solar Rail Junction||
JupiterToSaturnJunction|Saturn Junction|Jupiter|Solar Rail Junction||
SaturnToUranusJunction|Uranus Junction|Saturn|Solar Rail Junction||
SaturnHUB|Kronia Relay|Saturn|Conclave||
SolNode723|Brutus|Uranus|Ascension|Corpus|
UranusToNeptuneJunction|Neptune Junction|Uranus|Solar Rail Junction||
SolNode761|The Index: Endurance (Low Risk)|Neptune|Arena|Corpus|
SolNode762|The Index: Endurance (Medium Risk)|Neptune|Arena|Corpus|
SolNode763|The Index: Endurance (High Risk)|Neptune|Arena|Corpus|
EventNode763|The Index: Endurance|Neptune|Arena|Corpus|
NeptuneToPlutoJunction|Pluto Junction|Neptune|Solar Rail Junction||
PlutoToErisJunction|Eris Junction|Pluto|Solar Rail Junction||
PlutoHUB|Orcus Relay|Pluto|Conclave||
SolNode701|Jordas Golem Assassinate|Eris|Assassination|Infested|
SolNode705|Mutalist Alad V Assassinate|Eris|Assassination|Infested|
ErisToSednaJunction|Sedna Junction|Eris|Solar Rail Junction||
ZarimanHub|Chrysalith|Zariman|Conclave||
SolNode234|Dormizone|Zariman|Conclave||
1999Hub|Höllvania Central Mall|Höllvania|Conclave||
CrewBattleNode559|Technocyte Coda Concert|Earth Proxima|Assassination||
CrewBattleNode556|Free Flight|Earth Proxima|Skirmish|Grineer|
CrewBattleNode502|Sover Strait|Earth Proxima|Skirmish|Grineer|
CrewBattleNode509|Iota Temple|Earth Proxima|Skirmish|Grineer|
CrewBattleNode518|Ogal Cluster|Earth Proxima|Skirmish|Grineer|
CrewBattleNode519|Korm's Belt|Earth Proxima|Skirmish|Grineer|
CrewBattleNode522|Bendar Cluster|Earth Proxima|Skirmish|Grineer|
CrewBattleNode511|Beacon Shield Ring|Venus Proxima|Volatile|Corpus|
CrewBattleNode513|Vesper Strait|Venus Proxima|Orphix|Corpus|
CrewBattleNode515|Luckless Expanse|Venus Proxima|Survival|Corpus|
CrewBattleNode514|Falling Glory|Venus Proxima|Defense|Corpus|
CrewBattleNode503|Bifrost Echo|Venus Proxima|Exterminate|Corpus|
CrewBattleNode512|Orvin-Haarc|Venus Proxima|Spy|Corpus|
CrewBattleNode557|Kuva Lich Confrontation|Saturn Proxima|Assassination|Grineer|
CrewBattleNode501|Mordo Cluster|Saturn Proxima|Skirmish|Grineer|
CrewBattleNode534|Lupal Pass|Saturn Proxima|Skirmish|Grineer|
CrewBattleNode533|Nodo Gap|Saturn Proxima|Skirmish|Grineer|
CrewBattleNode535|Vand Cluster|Saturn Proxima|Skirmish|Grineer|
CrewBattleNode530|Kasio's Rest|Saturn Proxima|Skirmish|Grineer|
CrewBattleNode558|Sister of Parvos Confrontation|Neptune Proxima|Assassination|Corpus|
CrewBattleNode504|Arva Vector|Neptune Proxima|Defense|Corpus|
CrewBattleNode516|Nu-gua Mines|Neptune Proxima|Exterminate|Corpus|
CrewBattleNode523|Mammon's Prospect|Neptune Proxima|Orphix|Corpus|
CrewBattleNode525|Brom Cluster|Neptune Proxima|Spy|Corpus|
CrewBattleNode521|Enkidu Ice Drifts|Neptune Proxima|Survival|Corpus|
CrewBattleNode524|Sovereign Grasp|Neptune Proxima|Volatile|Corpus|
CrewBattleNode526|Khufu Envoy|Pluto Proxima|Orphix|Corpus|
CrewBattleNode527|Seven Sirens|Pluto Proxima|Exterminate|Corpus|
CrewBattleNode528|Obol Crossing|Pluto Proxima|Defense|Corpus|
CrewBattleNode531|Fenton's Field|Pluto Proxima|Survival|Corpus|
CrewBattleNode529|Profit Margin|Pluto Proxima|Volatile|Corpus|
CrewBattleNode536|Peregrine Axis|Pluto Proxima|Spy|Corpus|
CrewBattleNode550|Nsu Grid|Veil Proxima|Skirmish|Grineer|
CrewBattleNode555|R-9 Cloud|Veil Proxima|Skirmish|Grineer|
CrewBattleNode554|H-2 Cloud|Veil Proxima|Skirmish|Grineer|
CrewBattleNode553|Flexa|Veil Proxima|Skirmish|Grineer|
CrewBattleNode538|Calabash|Veil Proxima|Exterminate|Corpus|
CrewBattleNode539|Numina|Veil Proxima|Volatile|Corpus|
CrewBattleNode540|Arc Silver|Veil Proxima|Defense|Corpus|
CrewBattleNode541|Erato|Veil Proxima|Orphix|Corpus|
CrewBattleNode542|Lu-yan|Veil Proxima|Survival|Corpus|
CrewBattleNode543|Sabmir Cloud|Veil Proxima|Spy|Corpus|
JadeShadows2HUB|Pontis Tower|Uranus Proxima|Conclave||
CrewBattleNode561|Scoria's Angel|Uranus Proxima|Skirmish + Assassinate|Corpus|
CrewBattleNode560|The Kuva Wytch|Uranus Proxima|Skirmish + Assassinate|Corpus|"""
# Arbitration Goons' tiers (arbi.guide), what isn't in here is an F
ARBY_TIERS = (
    "ClanNode22:A ClanNode4:A SolNode147:A SolNode149:A ClanNode18:B ClanNode2:B ClanNode24:B ClanNode6:B ClanNode8:B SolNode164:B SolNode167:B S"
    "olNode26:B SolNode402:B SolNode408:B SolNode46:B SolNode707:B ClanNode0:C SettlementNode11:C SolNode122:C SolNode125:C SolNode17:C SolNode19"
    "5:C SolNode211:C SolNode212:C SolNode22:C SolNode224:C SolNode412:C SolNode42:C SolNode72:C SolNode130:D SolNode305:D SolNode43:D SolNode64:"
    "D SolNode85:D SolNode106:S SolNode172:S SolNode23:S SolNode25:S SolNode450:S SolNode719:S")
ARBY_FROM = 1798070400      # the first hour; one letter an hour from there: which of ARBY_NODES
ARBY_NODES = (
    "ClanNode0 ClanNode1 ClanNode10 ClanNode11 ClanNode12 ClanNode13 ClanNode14 ClanNode15 ClanNode16 ClanNode17 ClanNode18 ClanNode19 ClanNode2 "
    "ClanNode20 ClanNode21 ClanNode22 ClanNode23 ClanNode24 ClanNode25 ClanNode3 ClanNode4 ClanNode5 ClanNode6 ClanNode7 ClanNode8 ClanNode9 Sett"
    "lementNode11 SettlementNode3 SolNode100 SolNode101 SolNode106 SolNode118 SolNode122 SolNode123 SolNode125 SolNode130 SolNode146 SolNode147 S"
    "olNode149 SolNode16 SolNode164 SolNode166 SolNode167 SolNode17 SolNode172 SolNode177 SolNode18 SolNode185 SolNode187 SolNode195 SolNode211 S"
    "olNode212 SolNode216 SolNode22 SolNode224 SolNode23 SolNode230 SolNode232 SolNode233 SolNode25 SolNode26 SolNode30 SolNode302 SolNode305 Sol"
    "Node308 SolNode309 SolNode39 SolNode402 SolNode405 SolNode408 SolNode409 SolNode412 SolNode42 SolNode43 SolNode450 SolNode46 SolNode6 SolNod"
    "e64 SolNode707 SolNode711 SolNode718 SolNode719 SolNode72 SolNode81 SolNode85 SolNode87 SolNode94 SolNode96")
ARBY_HOURS = (
    "c-j=3dAo946o<=D6s1wopwOg|(mAKXAycvUb11(5H+g&img{QUYyH-J8zdx9&S++oeKC9fHA-p>pW&O%%MxfJO|w!<C+Nk$Pf9{N=7>zF@ZVJcu19Ow=@tu3eI^+uEF7ElO{u}P=g-&c"
    "-45aSr=YaXlkFxY_5|x`ObUv|ZY&d_jQFp{9olRi7QdFQ0$yR>9iSL#vzZ-Jri^)NT?>P!T#!P#Ua3>xyBi@wdA2brf<AW3Jn*Tp6dbSmMzHrGH&azn{()5ljJC6@Y(<mSwF3&1=`5sz"
    "%pZ5i;IiNAqiO$N2ObBZG1<9GP%HzA3q`Z}a>RSGEeEUN#ppLP{ok@G#kHBxnHVBwFq?JUN%Xui!7sUaly<e=3t82^0SAIC9_|w7j!hAm)BriZv5^RQ(kmKHv^WXUH_|ccCQ1m)QyBDb"
    "1#At75L6zm64q{>2`S&;*YtPXa<I9C0uoC_E5@jnVr<5za(`3S?44j^<ZN{OcNjS%5z+wPMX7Nk2#+kiY!9W<mjcSIEyES>@LzSOX9Ea;JN1;geR|BP(DrrH=<4JWTZ;&>)knX3o(~lZ"
    "Ta(XCA!NjCQn0GWrfBNtLcH%TLtl<o-=tvS{G`6uvm)SM=b~;Dh=%SMGNq>@7r6Uo|M4}p)!BJCE)fR}9j?7>)@;<TUbDn6@#1a<9E~#yKL={kY8~Q%umpG1sJDXd!j7cTwM2*8L>}7^"
    "mf$zwp}y^X{`u>unSGgr*2HNn6RM(!(<9p`B2eIe>CWXSy!9<bMbkP2?-&1O&7dtH#JeVzVW8H%>u*QBO8OQ(-8Cs5%~x;QG$5>R7bMyNbJ7$aWuE<aF*=p@rY4v(KdZNQZ+S2&uaPsl"
    "ve^F8$`<jK2fxRNHqcf#QZf@)vd(1(7dlSl6u{prYDKtMGoSvJy|;NS6wGb|o;Q!C;K3Tay+A<hr|WpF82RZ1{vBHO39JOXw9cy@Y`-H&K1MbpQ3Am&0P$ko>-jhJ+xMQs)-ALF?tF86"
    "P#(roDm9FSuDtALH95|Y-&Q;DMMQ$fE37|f)U~!~0GP=|iMOnn(-}h)o?kFnu4X;%Fs_iLp`q(1--tz~A&~Nnk46s+@7(C0t<@!<k)Gm6f~1I7i@Mgn7!qzG*|iohJ<x0=zg)w7u@Qg*"
    "IO+Licw1sxTr&e>pc92xjTy4u3w$ez+`SmHZd;Bo=h<}&xNFcWa#VR^m5;-F8(DJ6pE&4_l3jPyWLY^*$Qxz^_8CJgTC94K2r_=(X#b6JLc^#;zb=D;MX7*>FhfWpB;A(N9e~tpocmw8"
    "dwuJ=upI!t&0FZ|kj<!;^uF{7YwK$u!2(PCCEHAp5)If3)aGiDlAKw5W=M`mZpbLL+Dxid3SaNNBdLe@ROYwM^F+i7hW_rx(^yAtftV}#wI^@>HptKqXY6@hpETfYc+A}wc$lG4feXVc"
    "*jK2@<QM3^<Z&_fC-S6&&9_^(3$MPtwJR@SxYJ3^;;iPk<`I)j$KBhtY(B^KH9GX@A*IJeejMwyZnk*vjqmJXi*5TV3^W$0$t}!RxFtX#t6F-soRZ)oM8t2at;A`I9|bDz=b%y5?SZvm"
    "+>JR%S4b@c<qMeoJa3ck{Bh@EU2mVVJ>+?#(<Y{Ex)#Xuk=DcS$mM&SAR;XpnaRDSL+RdL@=r|f7$YIm>z>^Jr+IJo4Z1W|y3U6hVa|(iU}+?2u=N6WEwhou=9HbyoG&zi=BQ?Da(Zy^"
    "8e@oF@7i!Vjq<neFVCMVI7j+lf~jN103NH!;?k~7Z#@=N3H-&yCB$QE<=bZ|$j?@7F>$ud0Ss1DKMm|kgM49PUYO}RDksZkW1Rk2xw<kt2l=7xR|}R<QnVO_<xDz>T;iy4&$4U%AEVK="
    "*j;&R)+11)^@BbEBupw9f1fw65IR-`+x&{MHs-w)x^RbDzFz7DqC8T-5;XftvFM^aj!-{LI(vsHQ`!}{mOfXgJ2uLxHCeEQU722&!I1MO-=n!R7(cpP;1V{VUQV|OT(S^ZwB|Ebags5J"
    "YW#{zlzai6c!MF)pYw9p)(^2Rz>bb*ThKt#Q6B$e?2=laA<ALXlz1Y^>Lf~LWxz{r0;4u;iJ~z2^<Asbxy3K-K4WB9H-|7wO}NBzzLNp`LR;gA{*vpGzQRh}+8ZCip|BRk)othR2R$A6"
    "L}&lxqCMm9y>s8lpq36--TP^X1BVO~w4KnLb+{bpdS_N2ZhxG$?Ce}Rm|x52s&#*0^qWURdu0IjT1LtTk1y<gjbf}!qgOg;^zd5@ouyxD+>Pd)n}N7cj&G-_tA3SX<XU`nd4F|L;NmT_"
    "%f>I-$@ubMw(hLNt$WD-j5>A8YYyesH+kTnlWZl<KqdlIA)4eRQ||7f_G8QPNTulgrYz^5&BDZ0^{xw%WnOxZ1W?KNHZuQZymwxr1+|;46K{cUdEJf=vFhK9ha?e7#f-W87m5}WQA;-h"
    "aW_6qeKU4FzcFg8y;X{B@Ll}`^7Je1S80Qj)X~$R;QVz2d-6aRh>9>NuG1qZA4a|6KiNIv8z{`}8ZwkDpQSE?^+_T4Mh;o?R$ZL>sPc8_RJJyZLHc^{HhEhTm+Ca8y*?5?npq~2iLTRs"
    "E<)tyEe2GSjXP(jgRJ3dvJ>NR({GBcHs@Cd%6G&UGI|F6QmlAByKb0zcPHF~?N&b!C%4%%=n?!kO(GE#H1ync1Zi!B3e!Y49`;5cEiI4v`I5%RpJjF))~Ca=8c$`5)43hxZje>Ln+??1"
    "kf(i?d!^sv*o3p&hNkDEYejhv=__%n?vhj3jfTVK<=o!${<pP`j^o3EYi-BaY&PGn?tsk*co+wVyY9L--Qpj=-D@iJO!5kjaOfHt1%b96iB^C6+@Z5>CEjeD+8_3cZ!H(I)D|J=vb@x+"
    "&IqQDN7nXD@vbbxOTYWWg=K}yMPl65i-@juETp|vQ909!X1OCwV#9#L9|8>Y3UI8F;Wn88sEM^2e_C$O8n{&bn%;fSX!+j>je9$7(0Uxn#Ek<ghXjvdJdJKoQjKbW%I!4y>&tQfYIg=;"
    "jMil;L5hwf2ybim8kZCgp?9;P+W2Wu#&tSdt<ZgB@DLv`oT&!5J3=jEf(m+7s1p2d?k@=2B&DDpb}K53O;$i?vp8mJj*hsH?ML+MpJDrTTDaPn1r-(In&K>&mmy&Hm41iH{4tT9%D?MQ"
    "%j$PTFVrEbpJofc_t16uxp5Jo3QzMe?8@iAx+Bx@&f+S+hmqOXjL0jpDVTzhg8MNBUaXF@?*=+FtT}M%X5T0|$k5#z#iEdEkhFwi-@Jhn+WpgBdEK^Bv%(+Ii3O#uTqDxM(W~qLD+yIt"
    "r(V>LPn9TqjvdVlg8Hb85^U07t)mVfy)C-BvzFHtzTKvO;UbUN@oilM{wR=VA6P-<HN#l@^&#l`+Vscf@RZ??wL70h6?NK{Sh1Q_9wjlZqCOW4`{c0s6)ywUAi-${NHrV7%V=*@C$PO-"
    "J#wx+K%v}jQ$IySTxsX^enkvsFZ$iVi{_yWF>Cw6s&%SXBKdydr`&bIa3@Qnx9KRXqQyxC5>r$$g`we^lX-K%UH_>2bUiq#_~Y6+x3&mXK`g#vqMA~p89bduN1&Jgdd72YvBKPu@d^<S"
    "#OxC0UKv`e_jJsO1_OI#_-6_9^*xqbJG#=kJJ}P8(DgyC$I(jE_H&F0U$uWsx<xlDIU|?=80I0<b+eaEk5l0GifVA%O(ePb$1ox;(X}J^fKLA~xVpEwb7tA*o#b+|q%wLPDgLgFvN?hu"
    "8-vDE6f}5J^YWJ3nnU!`Jf-MN2>a4M=1H(+Emn~8mSf!T8q`&CnxBlj2yyILHk$hu^OI!+-rASUv3;r84Nb7f_(1L-KB$Va`)r{))gFI$aKRW?J597fyp-lVxLr2m{rYI8AhVsd*+TL<"
    "{{=nJZ0FOc#af$2*wr~cnThzcQfgfHz#zJd?Hl~K^2=M%XK13{@C-%&kfm*Y1ju5$KJS#q$AQ&o|5igT^=GDRXufGZMq<V4MDRA<Rsk$*W3H4wMD^#r?I)Zyfc+_aG&&ThT6SCm=c-eb"
    "yvHfos7?X>3s*5pF@sLiv-lPV*QSH0V`sTE*|%}Oz<uu~Bmd^(AiNqJ1Q;%gg_z7M+bl-Ip5Ex0cVO4SYXSbj`Q#-k85{3IJHiB$S?Xh<$r2%dIfO`;xgD>!-&ci?GKCiX;?u-*<q06d"
    "m#q#<J{HAog+xs^Lx1Jnc$(Cjs5OWyR0ENE2KU$;&QfzR!5N}*2O-@4iQ7#B#*f}1Gau?)KGhUT0dP;M1u^r{IbrNE^xuAyHb(>ri8a#5SLU<*KJi!dAZQ9nD&-F#U+v=;fbMH^waaG|"
    "uke~B3f<fuHwMiojqurS-=fl4{@p2p#t2rD-RAY0#jpq74S<;yjyKfn!AhxVYBB%76ShP6W?yuENV##vy=*-(xy0JqvV&dovkxNtV})xiv&=9|vyG<<m!%kF*rhKIPPabNo$T@xdjA52"
    "phR+x1lM;K;kpMB(=Lq>J#;SlI$}UTiu(2^FvXy+gZuLVsDsdh*5;s3VZkE~XJmRG7POLZ|60sfz3b~(;81cy0i*({84^sx!Gu#x5?fGm|0)0Vt`(_x&R2$8>>9$1V&fC^Zgf1Cj!F~X"
    "2=?a(-*YU845bOi2X=Au*A@xH2yAI4N65EZu)_nwl0PE8!o)YG>#O~S9D^&Jay}3~Gxv6>Q71w>$fEe`B0F^IN8Kkuz6o*+73LyIG&W;;gcJqSp{O&Le{Tz~0l9Agb>nVDCz`n1^;z&6"
    "@1stQoz={etxt~cA|u1^W#jA&%x8yti*J|UD*H);2J4Ty8HPmszN>AfunC5fX{&*~S)qz>^=OQLP`R!puO`^Gy0<@Rm?}t)FUDjs`at1imZhbk4@e&oR@y~;Xj7*0#a>Gqulbk`l@jQ7"
    ";`Ly^%!CU(*7tV*d3)hc#rn9EQ3~(cn_x&m$U?z4GBJAh$(2o$?#4dm!@}@exfHvL+ffviZ7Egp9uBG3@E8@g1YZrXy6CdA{O=4h_yA;Q>Ai0=QU>eO1R%}fhQCkN?7fISx)Aw0M*Fh%"
    "G3xpQ7pxY?7xXrf6r1|gdlG1IN0?f4`H5(ohmLUt@wRNA=rnVVf_8iI&)gsyX39M58}@sLtts41x3fC*7SoY+N7=DQ0o`G(akcA*wm~g_1(!ob)_Cj8_83i*CpcoC?5bNt8_=E0jZNrq"
    "`;UT1TYGM2aB&b939q7dmFO531v6PLE8Wk4b{~JM4p9uoc@+gpIn-z6<9nwmJ6FWtLDU&z3~B7P-_S60)8#XG+f_?A^vNXO_yc`;PP0Q?6-tG&v-sx4+SoACn=2sK({>BTq2%DQnO=?z"
    "*kVF6$c*Q|Ry9hf1F^eeO2MG@G>|ytuq~7FJ_F51xT>2>>#t}>L90*{qYud&pwkrVfl(nOe+f<SdR|wQ1++ic5IqasuX<>rdL?lsltgm7c33Ul1?Z+}5c>B0?bP6QCo_OfK_BY5r-Gw("
    "r`xA}8O>}6(nw*&ulBSnGD`qLZdIEvC-q#0Z!X>q5w$sNW;~iZmCnDm98?9AJXcrl$!NAeGsRJx$8PkFAh66XSMEmFKRvdntGnwEW7-t8+9}2d#;rF(XV7Js?OqKp&Bk9?YXP%xFe)sw"
    ";CbMzoe8G}tEw&q4vHAu0-Dxug>Jto&wIUlYHh2Q;Jj<?))uj_%S>;p?5Y~_^8ZmUn6E~6QJ<f5`DHgaV16o<U9K&7C=6V~=Cb|QjXs{XL39an1q|9_e;@E1jx95J_sTjAb)&6J=g)9m"
    "JzMZJ#uNwr%2{3x2B`CPy{*$ng-PlZ2r&MFpiyy9^tFw9QTJ4kXG0mnw~~l`XWRHx1po4ve}~q@lb-4Fe65&~ac!Opo7&{wM?YLb*ujc73rO-^UI~u1JH6=2@&8s5jOv4|ws`-FFzQBz"
    "OEtgTzo0NM_U?gb-$W4~0Z@A_gezqd*!Ifu)26r1?CDRM8Rnih9;Ugs5>IT!_r6_F5cKlS#6dR$;(*P59`{^#DN3LA<l35Vl89{cq8Ohzv3abC4au!C;F|#0|2Le4!a<F_`~ikT1XnA0"
    "djy(htih{}?%Zz;Ww{P$7WSLL_<ap(gO@LRu$D8+m(_3kM9SQef2ZMe-r2q?!xBXc<Zw4Hp5q&vw{1qatrG<`Q=<K~-i)bhv%Cjm@s!u99o#r-Tsd2rTO(Ml>P8Y&vL8g)>9D`CGSAiT"
    ";a2j9E8@-{OX{&&v<${f_ABeVp`&4duyxpm*@O0XS1tuNNQ&aQS|t`zxVig_KT+grSrBfsY)@Og5l%cCXe=Up^{h+XrOqV{q45tG>|2PIhe}*!_=y9-hu5>Ze<GcIC)k8a$qRySb)F8Z"
    "*XXpTKxCDWB|$&L!AD}LhXsy{I*-Yy^y{3?FT>p*xsI=@ps=E!Bxm@mC3M2mO!c&D(N4Y=*%s9An)3wDX0M{|w>^l7jI-3p1&NmnpTO3QpUmt({daHf!r2BAIyK|jU2E`IcFYCNcFdy$"
    "j??epf$Ei~UCvD}o4zkl#SXKq4Bhf96NYysd6YNAU#ycc3OyMkz<fISRK|XgT^RDso=;Ot_uknUx&JI0WuBXzRkR#|?i)Fw7tza8eIpDTFR!6BcIAEk6_=Z!U4~SvzG!g8S(gVEd<SG_"
    "MRIkE1#V+2pMMw<H>>uwRM<(U;xM_4=VE(SWe92Tj$hnfn!y71BU;5)zSs#Ej7SbQ(a)M|EESe2br=t+plVM9;s<3Hehf>SWL&2S9%v;>rLmK2m38}r?qs(cWc)wTL16=V9i{T9nfCjL"
    "f7E4SS>Z1GjCT{J4ss^`jTl^52xbW(&eeCCSY4!Ilyqcx5upl<?zZ^`!k0CR%-Xm`vkRC3OV3F9=BAfwb2%bS@#AiL87Y2`hlsWYg9#c=SH01bhmD)X`DD39T=7C|+2?|__~T-EZ{yoh"
    "Sn5R$$$DYW{Hg8tW~sFmJRVB5MP~dew|g&^;jZo`2gib9(!6!=`}Fal(u!z8V!xpIuWWxfT32KY5Wk}bZ;PwBO%x$k&VcbiP3Pm`0eoNB6~wEFUgx1P<CbN#Q33U{vm-VLsmo4^i$~+<"
    "6U#@kHaOEwQ?1npg?%|VoMF~DMPfFu!D^-*x<4CQVu?7h824-l2NF%E1+bgN_ltyh&-E6jN7(v`aQ$x3jp3vqn`E&Gcti2c?sjRb-s^>&?}&k~e_Mpbmj_YUeH0vdo3VYn1(JDq_D>#n"
    "Eh;de7u&C5Khqz_MMz#v7<sjDpG=;h*E-f}uj5`fjWHM}|1y!eChs<-ObruA&}d5eqW!L*<05y@NS?kt)9K$maREOZlJ8QnfC^5%Sv~ki)an%J!R;hY-^w`J|E2u9aLOy?VJM13Q02y*"
    "4=6xpke5Md*V{E6w~qh7s8EYhL~CrpDg@eOGFMNaWH})WI`!dmGyogpt3kHxwG<@qz;fM5(F84acDY`FrCEZa%GBWlKHpN)t4u0ez&Uo*+Kv?qNwKs&t&UpYDoq%wER&~i1+AxBJx*X_"
    "0Ttwa>}*Tgm9!hcTb5@XjC2X{@B=(upLc{MfrTW0t?d!>n8{)#X0yD%K`l(pvggk@dxH6Mgh%D5AXJxS6)eOw(Zi*W0&mo>jGH+6otP#sYuziHoUnkZ7F0bs=Uu&bLo5AJ8-&HC@%-b*"
    "#*iJp-mAq<PcNed?4g2f5D`;w3t=y5j*<Q3i@gxV4gRj&p7X)%`hs}k^xS33C``yi4n#nlRQ-?NHs^B)X==2V>QKS`!Hcko_p7cSo%iu@hXmk$u#Q1}20^n2cg=hy(a6C1aP*=suI&%n"
    "bM0xCo4=S}hq_S4Yk0chkm09autsU6_vd^g)S7ABM|tHpPF-ULqOsT1l@Hx*2b;6_DNI6KJQsI;Jg77~<A2se<}&R*E#<~SIPzz+MC!DVDEv$(kHZ1q@3fsCV&VHS;2?e44|C@}eO(A7"
    "6kgo09xTt5R*{A;?R#i0E4y)NDm<3gp2X?z$9;UIk`)EcujK(-c?ZY*9n=^CY2P5adJ(3V1EkbSyi6<=IS^9sieVjY_&*3Tl)O?|ugmAgt90WtEXGB^EJgN4-1Xp^3HR><(&4D*EtC%t"
    "4dkvK5`k`YNzABWq)x#>$QswL=PEfut=P>1v#{4sLt!WGE%NrnLG7Z(pIL&?$S-#mYv_azjUl4z2C=A{q`LCyhoMh~QjYr@4h?^BslKs5k3IJL8W1_qyS3C?(6S3-Me9t2ZQc-G-~QZ<"
    "pOfKX^SmAMZ0B8V*aWk#Fx7eZsa~qD80gPa5To1}M=)Op@7C&;^Rf=E0+qEk)6QZvYWkA>BNDAvMnp=fOg3{utXy~RmVNKU*oSH3p(yM=xbfAQe!!T22sP$3&5y6loR*P=o=+^uzvMt~"
    "a`<!g?=b6XoE3ur?2GBy$<LF6zU=9|P8$piE+d3!pZ_v^7%Iba*&6#rZie3C&1SS_$x7QIhe@Hn7y`ij(yceM9gc{diukW%nA`K3l{0)v+Z6H*r508V0Ka+{aySw%^R!}yti6Gz8X2c^"
    "U8PD?1Do<ksFusWj~8$1+tzz!A)_0E5K3-BfH*3zXJDgdqx(W>{0XvQw;*&4r__7_S+5II8jOzwfYG9z+jzEl!tV!lKEJ1L!E_6QMF?15?ZVR$8)$X0-6vzSyk50`+@cOPzLu?<D#8y*"
    "6D?Yp$ZHz75=axL3gtN1{M6<ByM5~+ML#Q=Fv+wB(&_+|dk>3CPc~BY6O`Z22`Ar6hT)UFiw(QGOD85~FSlS_%V}eowC<dgeF^z)L!r5ubmab78_c7Fzolky3$SFAx${OpCCq<S%OyoY"
    "?rbgAxn7$sBdK-xg=p44nmK*LEb*q`4*>}YC>Pvz)L6)jE1Pu)F)~If@cLj+@T{lx{^I268C<pl=PZ#w5Wt$^R_`)M#z7)XFlH2O;-77unV1ng$I-zU&vY}j_Da8YnOj!C48b*>AZ6;e"
    "u>KSlD3?Cze7`<;s(I&{t~wm6HV$_PGC9$1^WOtRot3q6M%rd^<HAzGuZ-`-540Bth7%60>IenjV_QHE2-H<{c;~Eb?OiV*FLN9Ex*Xm%SZ8#N+rI)}M0z8%HwkuFlIYTs8+bN560p;A"
    "c-4KGAN~8sO>@|5v+Y>Y5iYyX$hNI;2auI#BI%RWPN;B?e-hN7n-9f1#n+mX^DUFPo|dWY8Lu%8?IaQ~R$l|ipXmkQo9Cu;!n{|TIPNzX0802i$`|}3SjF@^+YZb9%*83&*b1?7D>CS`"
    "M#b;yN2*TePl^<C?O&(x=~UKJAsMfZs+D|DVoupepy@;*eB$(M0Mjp2AE{-iTLHx~yhdDkcS#;jHG+kTbQ|?dO_JE(P-+1skkbcJ4y?$2Ws3^{diMP2Dh9jz)Y-_R9}2G(cw5x#hKOC~"
    "oahxGxj_*{-?!%Ju|UMP9sJ6S(@FH1@eH`r35Q?$hkFmikoOCtS{)h?W%vBwhpeplJh(;geaGnWIp;hXDk1{ed<~T(R|=Zg_^z@XV|dyU%Hzdyd8bW}tbtQ=3RqQc?F$#DG<1F)ZCCS%"
    "<MidN7~{31FIi_iZNblskSz0AzZK?!{%iYc>Ge8x)y}w72{tLmuiA3=`CNBa4=927dgrY_=|=L;2zrwE0XFT;a_i=%SXqd)^`T&TJ>tv(^KE?$ETS67V77m9Svb@5w!ajej-r<<1~+#F"
    "@+o{vV`jp^Y&@ydjIJpj*qn=Wlr(4M0cw6qf3Gi3zb(CxAn(9m>MFPyI`*`Md^+h}CrzC{-D|B^A*%kO)w<dr8EwR1#+B;q$$ok*r3DCp*;4DM$+?Td-<{fOOVfxYc(vuvA>2sIN50na"
    "hPO=bbzVnZWqw}(&PVJHG#LRjYn^Mu<8P#8uKN`|u9r*dOX)FR!m>BF$8bThq6JKZ(cLDlY^YaE+ti&Iht0l^{Vp&JX6DLqb=a9Ub;}YqTjnEX=b_elPgK<*(e)qKsno3ENk`5T@J^VK"
    "EiO)-L5mspQ4{RhfH$q`H*6nv*6ofNDIU>I`(@%Fxp%EjbNY5|P&hWL&griQmVF44;3_ySAO>%rN~iShcpXnRPv&$(#ly_`w{kD#UR3k7Nzl64X=@$fo?ayvC2?S!BKjT4rTIUnXHw`K"
    "AV4Cz4L4gTmV%bp>3zJph}i>*;oM&SmE9I?MK8|P{V^h`d+jspVV137Cd}Jl){hY^`wQ;6qM5Y#F;X!`-p4xW-gVQQxU_q=dZ$KKGEQImqK3(OwpoLGbQ59aR<8H0^W0<dM#V=HFB07B"
    "51(|(3wL8UzR<Z@#bT8wcs`*b)K#6rBW3W?PX1os{pev;cVmf$g+dI6N%P%2dx*XW`Yr(X12w;WFNs;{d9Vx!;x-2u+0SbI<hF6FXR=(=LFVkk=D+Jv>og5>Rl^Jc``CB1Vf(`BI)geE"
    "qDgOs*S+K)sV65|)Mp;I+l+R!Jh9=1ynO68bU|L|T78*;KZ3<xgka5&w_qz|8@d51(k|+4i;V|Aee-&)DR2HxO$eCcK`#?!_tk#5{5h^QhwpYyOgB?HOy@Ob@(=8!igT^q-tcj610sj3"
    "_2;^3t4X&{XK>v~4h-|}k$ggwIN4VxmRk$q<Z$Gnahu7L)p){0zJXpG=C2;B3X|hD1$EL_LUDkV4v{2{MUz=b3(96w4gcy<Y%5cF^%M3HoK@jLL~Z~O<Q`+n3N<2%cO(B{hM8t+vy5x>"
    "rHa|-Q)b?eS-Vx64^QQ%SRXb@(!VS|Dq-di-j#K!Z!HZX+}xJZbUo{qk&MJd^V|gA@%bpWl7|W;<8fn48;v*RLP>(d5;?5%+lRU~dtW>$R=OI$Jr_zqauJEZ4pWl>ZdvBjbktCZ7ghR!"
    "D=wx04Ec}U$<VwI$FbV`<YubXE4{homg&3n#ZTi=rKpXQ77HSm4x#g$JGyZMAccHAv0ROO{0$7Tn;g3>`@v2_YoN~uxtr}wqA>_^p?Qw`omS^>Opax)d*)V=WMl^O9%T^*>my5j*Wgk>"
    "@4y$$KdYcO3qU-8T#CDgV>gDD;^bg9RnDwoEtvvtoxh^vr&B$ByQ`uDp=-WMry4&zIkUTjL{3pvrcD$45PNmHse;y>O3ycvjw)LflUI_D@5|le9yT6q3;%8zvB%<1vzQ1RIFLqM4Eb@q"
    "iPr4)Nurb;Ezj=1TQhWB7PEJ+ixp>i;_9(k5t58T(Z|e!#s)d<|GhMEmVHJbGcht@l#c3ha+GwfDD<8MZ|vK7T(5uQAE|wd0d5TI`LU^&A|JkY@T4AL9WhlzLP(|Xt(&ttB7n*)TlX-~"
    "Ux$6;R20pV!_=zNwx||TZu!N)S6n9ID`fHk2&KR~H9*w}Pa1|`szosK);0R!smA?O@pENMG7M2`oeC|mk2$NE7b|YCx9GMJ{|*XgGe63WDucZ48}qC$SCdLWxR+Ou$k;6&><#3vL^UbH"
    "7N>69t*gf6uFYC9KJH{9todaK@^o-zzTf&Gth=74&{-XV<DKIV<>kO-Ub}@^ZE+&EWb{APpJmCdFiy;8kZt>0r_Uw*TTzi4)^^|3Co@q!|I;cmQhw>T|8EJd@LS(2zI5aS34-UMy@4U("
    "xTgGED@K{R5@1PU^j%q3jOuj{*d9~7&9YAQWwTE({vMspR{;ixMbV=OtXr=}!#*0F34Hr(2Hqp?S<3LY^?EfgI6E<SS%shpy=skjREr_`8<cO9WKS!E_isf;K}O+#KR)M4>e@(T?>y15"
    "w6|5U?t<QYi|p42ag`>7GE!}h={d31-@KE*q(!`DULsjdE_6NrtE=f~5t^7De73gDF3#OYICdD-)DB0fY_55JDE=Oo*2-8nV{X|6fh7!f=Ay&^?$o*H!y-i0X}Yt%R0BJL*0LQ?*OCx1"
    "cH^|<HbIGK6rqj6O}f9Bh2OE79@h4xF0A3q^wVKj0!G<v#ZIKaUhq-{n*qPCS9{;owvdwRH2_BqII3D1ANKVMZ}wZ3g*;>I=b&Tt3{x+Ht}gmU-G}@E#nPU&W+`G`yf>BB)%sTz=$c-J"
    "BDzj$<MPMhx}YU(ALnkETKqDjK_N4KNiiEiA<UjkwKqKX>yCyZSbiLf0&mnzt&D{#_(59{vIJ3Zy($y7iUM>KDb3nKe5X4vIBrOLb<=+zC)puo&t6*r=0mhIm``I9-+urwX1f$jw&m90"
    "i-%#|$(*yAB%*tvA4xPVsSlvn_uZ7It|WKm*&ir$DRJBCJ@M_F#W$6p-t{TYQi)6N(z(pDmL!h9?d$3-3F35&2x5x3I=_0=WvuOON1T%kZ2a26pMOUf0;ucjM>XpR0M>@EKWe{mQ7af5"
    "c-l+E*|B~&%Sj^Prj06tQ;R>7dj_#~T|<UaX0fHm9eEtA??pwN`wF<y$7fyf+0P6a$5XPgT%WLEUEMuf0fgUFWpk<rrPFZ@U;-M2`mtOn@ME&^IJ#aJ)F<Z``M0QGKIMb!j8OX>BZ0YY"
    "xc>2K1J3VWxBW(AosmB;8(Uq(2hZt^TjLHIsS;lISL4yA7G<qu)KG?szauRnGG>iuKK~*EU=m9x4a55a5ax>Rh<X#X;GY{GXzECdbAB^gOwJ3e47b^&G07@cMDLBwM+V@(v3baoh%B5#"
    "a2_7T`x*GVc4usGnBFNNt3ZDwjXx#`ec+LEc`{K=cMvy5(b=6RWdUo*i*d6KIZgYClgI^O>uB8ZbW4W9*(!F$E!QG8l-5S>lWhgJehm9ywPa*1Bu3~$U^(n80BS6sOHcU)*&~E6>6bES"
    "bbhdcaO2%8JJ8MEjOUL?f8>^J>_EgXF?syc-SRZbeQJ=cW!S=&8o13(ynD%t(TqKx8iLgH{xWjl`#je(xzta+eTz{Cg(@cA(@-b)yTw=fi19ndNqC~UxpL}1ic$9^V(0ROu(TwG6Ul4H"
    "w6Glg5s||!mW5%>pckjIJuHsKz1q=i&BoU_x{rK>S)sqeiSNEn*K2Hg@&4v_=kwj3uq6V@QeoVJMwyf=e?+OY9|oos55kICGg<=j(h_UZ!(8iAvw^^nXZy={-B1Lz)a#&DmJ`+2bg=fe"
    "=`>&K$l%h=j3+1kKqR;z!a&r~sRuUbd=OkPae*S4NxeI74_cPN|L6eFJEdH9mg`}aq4U|r2X%uJ%|r?1#XZ9#bMrf%?l?=jugLP4rr<6I%JAgHr680_ouq&L;0Wn`A!Ju>Rt_-54r-Cq"
    "teRye)6TwCZvuIh9K80`UH#5Hm6wP*EHsW=`C=V{43<a#Kh!I~u1X6v`15-DH!Qo!xSdokmqUp6nSeI!qgvHolyg;E+f0$my8rL3*GICcT&^=On@KxQ_{74zWsB^K|Ma!+!P{l`Z++ij"
    "8Kj@&q1Gy+$cdn<MW6Vnt=H@tbBk>N^!~La+U=9HU1D@()%V-LDmc+5xNLMSp7LU_m=oyptI}t!Vq-Rh)g^f<=~hvCc!K~g*ijd3xL%7xBJPJOqUqf|6V|0cDx>KpY`|QxuhkKCP~_IE"
    "e12Kjcby|&+vM>uV0U?Htm<Jfx;sh>e1sR!oymmIW&FFcZKxz<?(J+_MVhOMzo#zkiVM7}-o1Xte0r4XKc@C+3A&Pfh}rqLB7{~6_XO%?rbHYy7P6xw&mR_dC|-}8o&2Qlv+bguzysL&"
    "L2hwkgPTmvG;IHhj{97OxKn$AWvH-`V3=NjDIf1Z^V$up4o}Pe>8!)*vD5B^1Rs^Rr`yFVj4us%q-a{=_EG!vnk{}wq2Ntw5EMHWN7K#z$P>7()e^LIMWBkt?7bh_|9okyEZO(Lik&>G"
    "bZ%7So7Q!~sOVlZV$lkzhX4D>bY{pwaFwJgN#VOn3lQsWE4OScN6G%tber!VU0vDg@)c*tCz~4mI?L!Sxir?hy<9)XoYH-n?Z0Hn*3|7nEhmL#skNx-2OrhN%VjHyT+lJSO_r&@XnQcJ"
    "40>vSXIUcDoCXv{vdC7z7N%lP0rytH`eF*p&vJ^>mR)f=(Xd<U5JErkPzg|0aq(gprThLyb1p|0QeQ%v$2lu(ugTKfj^oCDYSG|kPpfc4|I1OOo{MpQ+>6qdqH?5m6Kaicj!_q5XSUvl"
    "Bv$^mK~3DXRw1ZqpgK=0o65aW5?!0hOm{`>;1fl_*9H+FmM)1+r(Y4^bMS`Jlr8cZy)uZq*dAcf;_<EHZ!OqdIUzk(NIg5yUA#clOQn1VDo;z-6Jt34Lf2}z<=G6qqnV$WrViP2My`d5"
    "E$}pYFotF3_^;AMkix>J@0lK+W<4&Dulq`f=dY$hrAB(R7Y6ZX!-<%zS4m!X1cH9x$7>iM(s2^j)^igDH9v;&Z*eFk<a<18*>8DUx{~uIO24lyd~b({zN6baotu9p@Jb;c^(XZiBe6_S"
    "zLObeh&3pQI@bWgKnSA0C+!iYR3PitwUX3U?aVqI$-}H)f}L$5h&Q9hncpS3Hf(yM=kTbD>|m_R);7btvPY)zQI9WHWEC3U!U*!LV`!y8liQfYe*F;5xBe13Vb?gFwJI!KuD|=v#ij{U"
    "4<^y7udUfDhNd_V$Cp7=lD#^KzRJa~O13)D)3@*EQ}W$WVCs+|un*k^wO!<AmhE~y=Uc2!dGx{)E9}<qr*>H9Az@oEp+bD|yrE)^;ECVnI9*aD3|I#72=BJhp6s#@vlJU~5b{9>fg1$*"
    "l?J8gv6|RMC>CK=4A;d><k#EXA`0|vUA?$h{`p0tY(MZ!59f{|wp*Nay*$%<eWV{ltcUmlY_R)Ze|`1VJN+o1N*ZT<qMLobgQqi98|PQj3JtsEeGJGsSBZPacc0p1YrLxXYh5qN`}+2D"
    "eHY*z6z*l}%Q!b4g}B{{Ik<32OzX%1VP`1SNFVSQz4QS6KKSRDc`psiwr7~HsUl3%?M#=oz2-OsJi57ch#S-|Oz)!le(|@b+Ch|8d#O8UYv6G=5<?563}}jreB<HsX4M{Od%8T>>e<^2"
    "4UrVi#G*8KU>=^%%ZJM^ack2dF!3S@k$4U!P;8LXMkMy00}Mx|VX3(W|7LMr0Ba?x(`Br!Y5}M8Zn<+Fz^m(kIXSE-*X2KmgO#CmFu~~Hh};(XeV&2)QcynQ>2<~sS6eWD$$RlEDze8="
    "FxbGon>%q~a`dYIs~UT=%BN2mednfFhDvljUh9NP1q<y^&v9`|E~DmCGAw@VME2KoFp`_M9ix;utaTEBu@EhGuZl)}uqwX@q!aejAJVTqj^??d-500@3Q=(E;8Mo{ccjFHqo^aC<jYqv"
    "qia<u(l2ePA~Qo88}*X+=tyfy@&0k6$x}Ti-~WGW2<I_@Xgy}R65-`e2^+$3%pzh<KE$qA)!M(nmv2(BNTbNObiKr|wUE#ICg@lQs0^ua=ej}Zx9~A@uKKE^vm2B=220^f_|$ScwEJsU"
    "7LH93r~laSe#|Ps+0PxwNuS^;30tZZJkLwff!9cQzp};m%o-6<q^Pa#bwdv|#jkUd44R;tRJM$z-yZQ^`m#pN3YsSTFcZ5%CejPKCXRdc>=DtH0^=%I>`s2C^$Mk*P9jv0<P-BV+3fe~"
    "2kVo-CMd$A9Jw#*8;`d|)zp2Wkh{0%-0zMMXqQXqrhY!6K2y9qyY<&NItaW?%DDI9;A7LAAT|z`raj3y`phPKQDO5R)wP;2G(i1S#Lz{_%-Kqt%}&)4p7r*}0kBt>`VSE3gYvlBY%8Ys"
    "%orBzb=Kg|uKcVH2BeT@PT2UqC#$H}D-Ratc!Cl;9vctluC=NzBT4Ht*me2LRKGEEygXjQ<-%oVZS;%?M#$}SMQh-NdNL9^N~X8}Brq}8n6G@u_0tZ`7*jR@c3|P;V<cj2H*THy_V4CA"
    "`Q%OvT-8LH2Q|OUHM&VDgVf%fhp&clTyLD8f)~=jsBa_Qcrxw%c!peI3jnoL^SMRVe_K=k`o#x5PmG~`RiIm&-zT+!2aATTuE8FU2`i&zd;DwPX#;?!ys~YR=8TQ0Zv#>6Z!%Vd#|%<W"
    "XLkLHZ*}%+WKC8y(ph1No;1ho??5=6-(Y;-)}Qf2{q@ctk73S8nk_=@py4C^RmuPVJP}m=#hJ1Ve~Eq9fGFObx}27@n0rd?k0C}ccdwG&`cS-1BEV$BUxwp33x{M0d`KwWDRshr4U74#"
    "P8YV!V0J^>Bj%UvZyFREUa3~I2%_XDUxt-Su$^K4!+bdX!gD<}zArGo#w*|t%zai0McJz7^ULUIb@JLv*ZI~#gvei`PrnwoaKX9GIOfSG&<C4Ss2exLBfGY^nhiqd`^-w>Yv5O=i<=dn"
    "wCXrpy|c7|sa&Og@%j+()6Q4ko=TPoisN<3LIPi8F53-$FAr{hW%D{p$GEea{AJ0Rbs7s)Yza?39T~y>Dz#rTenYI0bEVmIPR8cP@r{_4nH87gHK}ugm^P-Ym1~*DI2yMr1vFdrzcryI"
    "Sa+6?<Af+YS*37_|9{SWsBT3>0gn$7zLviLqhf1lfKj))NM<cw7_S{!hi+fgZEv&G5H7g=6CP7LCq<nORw#Tzq#dsugPU7RCsb~IV*i|Bg&)6a6n%CgFL-3oY=*t@y&LwMx_rPMGk${Z"
    "IK@+cw=3WBTwLm(=M6Od|3xBLjF6q$?vd`+tpT`dNdFYoa>@EuSOl*pexKR7Lr?~gRSRv~YCd40Fe&}gj}mq5JW=~qh-YupYqQ35s?|%JoE8g~<qZ!n`KyIf_tMdr$Hn+z(%{f~?bD-$"
    "^`-1q1V)SUta|M)?{&fvp5rBz7aDs{g*zjjAF@wvNSRn2f6l(#eh7pYd8y_5a$U!=1M$fyH;c^VlJ(5X)4K*%r}I<RptocVezvwU184Hj=Iye0FnUbMGSV!vj(*a<SH)sM6L)pO;CtqA"
    "7Mgu)cml9mPJKEkT#x5TAbiyesn`eCy<by=YZ>pN;Lf2IZK*BgUaWUdb$N9A2`F{-Y8{GTc_Sx*&o>O5gYt?rP4bz=qcoMc<e%nS#}Oz_801I*8|*WcUqM~`SgLhpVoQ7yPxp(G=>)K!"
    "&NS=jY){~Ne{KqVO%>O3y9Bhc(eB1yGt<O{27NIz=BaR<iRxXHN38E{F1NN*11m{v{L40s%f&1lIMC$va6HOdcx8Oq%gnP6@9WlpZ*Ie{xCvk>)!}om`R~xEdBxM?88kKf9y(<VAA;-@"
    "{dIfgwydR6T*D>5CCu0|IY^9_G@*OWo%bPNF3s<GMSG{y_P`yVTRHv0UNh(35CLek{q`P|F751o`*-d8cMoX$&AW{i%uL;+PY<rdnGx<pU9r)%gCjq;`m6~lGm9CkleuvlWKYl2GB+1T"
    "R%mKy!t2sEfiFcPkP_=rV;avgV$OO?!8EOYgKRvIVa-Z6#ou*SjD-71fi-b-1DrgZKj|Wq;ALNlPG-trxjg>6cUEemJ<H2Jt|M6S)XL#RYIwdUwo=8BY3{!Y&V*e(CJw`8DJl`IR215@"
    "2<e=Eh0|iG%$yVP{lCfE`wf_De$R8?*BH0g@XzDYz-2lf1hKggj`*5!UoDJMA5aH=!*eWsc=`cpzO(97nj*+N6K~8YnweCUr&pCyN<UkKk^1`Id1;WhL&z9N0LQD6Ib<Kh$ZXf_OAYYV"
    "rdw`J^Ix>mA%y>Lb}ruPUFp0}yjNGwB2O{b=_v;fL39s)hmWkbL`KDIzYlFtb=&hNCNM(tq=3t;FS>-*{x`~OV01EjEUEYj-w*vJS`pp>-sYSjP&!Bq2Fj0q5SOb=H$K@iVLXj`x}-DG"
    "(k$Wca|KN(G-R5;!{PS&?u$}=jBC!Wc!|PzfHd*`ya7pbE8X*cE&bgeYYNv<i9(0H<qXg_7=Uj|RghJe%hoPH&MN;$Unp663CFrjoR*a>)^5v;n4ww?tVOH>8w?>VzBVg(d#BHA_Xc(n"
    "_6QfG<9eS=@#j{bc}X5_7uzqhLm7NVAAmjX9>>i@D)vl>JgTZ*lGQyGFXIyWufrCbvby!MlXg!nKTjMm7*XqeaanJ=Fu&}K@#)K`d7U1Xi-tqG9rjK3q2wfc&(vKQ+;7!;m3tsxjMmvv"
    "QbD?IH$u`koX-pdJ5}$vqx=SjWd}_;?PmcP?OffSS!*Kkp)=n=lUD7SpJMR1zEZ`*<L-X-v$!T!Dim!l?Z)()l(!V40=#}J!a%BV1%sSif7h;OQ&(4<+5Kad^}KhMSy$3JqNjTu-7+*@"
    "DY-wM$Mdja8%ejN%5Ej-ja!c%L+nL>u4Hw+A5{_RUwD%=^aAdvyqQ_+QmI(au!WFvMILxeG|wWw7yZHMMz3{1_w2Bvv{JY{Yq2TKaud_(#)9)7!ULK8?u^tZxba4D%bgHtTXw+MN{a^Q"
    "COxmEVQ1Z_z&}*NYDX4XysFPaoMkKlne~|r&K%w_^?34lr=tCb!Gx(wZIZc(Z}}4;rSb8o`D>Ps&PV*6uQ_5x{{DaKA0uR}lbKo%v1R{d++B$WhOT8wr(kD>Fa7gx*T5dCCpXg;2M`Ym"
    "<EP@tjpQ1}^xSKr7uU<anclJ8ZD)L^Fue2O0wEkyF5z0(!ADXrh;CX$ZNA^<5k7ugS%xB`18_#|y;5DzhMmLCa#N39wx0vy7kB)_S+LF=3znI*7_cC^J9T(;;T9#UAJ%nei+^ULx_(6r"
    "fwL5O&}c7Kt@-tiR=gItcJHna0jT}6shNj3$Xor84Og~%ALioBZCCQ+;i>M1Yjhy$e+WBUc<|GL$s?a^@4cR*aZztlESC|wOdyDVnZRFCEcKiWox(R*FoWlP?lK;3J?&3i39|FP&zWTX"
    "dsa_C+~6a4+tC_(^R@t#uNjH&%g(0s5USg$8~qiE_;FMuuzk>~y$kacx>iqXK0cwo5pwb*#c6>2bC1QNO~D3Y+u*G-_|{2kh(t80p*JDi4>JU<?C(&V!2ETa>hrtqGt1*zHa%IcS?fcq"
    "pJ)?;ooq_K;N#D}=7^Ikug#dH+9^lK$<Ik4Xv%K9#$-$y{-~1$%o@{$W#g7lUY=Vpg{J*#QJo68-n#67kC~t4in%t1b}8uG(75$}WOJjeMTH{i?0DtfFE`6z{o|oPEMPIZyCFu=X)at?"
    "L(9@6@Z24IQNw=xIF)`JdOol0M((xd4D?q!qLRFD;7g66C95y9e3qOu|Al+_<r1*#xyH_j)~PY+YzW&hhaM1XZa1<pg7SVeRV~>{UlYX6a58(QoE<ig%BHK;rYFgOid>r;Uv6(k+I`If"
    "pS_Tkgfm+m6onAkxw^w}3LnyOV*Zp3JGjRdq#YOT5xsj|dzt;(vlnS}DKW9|?!)Kz<>4-`Lu&*APn_7~V6<^J1pgrG)vR${2gs@0_5Qg#F!4rXHZ6Xb#%nCEA}UD`P^5b+Lzn3f!lV0@"
    "IQ4v=-qgMs9f)2J04OnhaD3TE&}hsid2c`z|E}bSo7d3(f~Q6QHXJV4j!>H{l*7{rc&}$THKXyJw%^hT%5rmz5kP3(I%9mfUiD89OQG+axz9pPzDpJWA8-sUc4n@+kCu}(9v0ecB~VeX"
    "8=)eq(Ehu&ul8gJ5;zhp2+TsMRJKfLtqbC-kgw_8iMQ#mHkA7w6yDcSl8nHjJ#gdx8~tz$TKDF!DG{^Q>z}U_z&${O6kK4gy&LFr3+o~`d-fQvb81{9kT$-Hkf_ZZ0qh2nO&6BNa2b%t"
    "<^8zT_JiK(>c;KP`A?3qa__0MSj)?2+7VAz$zcT6C%hI>!v7~fQQ!P42dtST?W@?tKF;hAi>RU$n-G*T<yC&R8;!T%ep$p~vSeqxz$}^{jyu3Kl$~+`v9&$+!s_)FLwEimxvSHjR)1L6"
    "oJQisK~G!aVP-fY|H2AjVps3jPk-5ePxphX$@eGP80?(~psB@bqd^I@uB+>osx*Fbqg((C{)|H`Rn}d^@X9lQqEKp9vHopDSH@53?+KK5Iw1yF^%MRr6X;|}j%|AH6m(|$3YIvx4ZnkG"
    "mM`8d{~d7ldR1|=egf%P?Yx?9oP$<VIVhul?GM(R<~eR=%ha2O(__ssAV$v}zoTyMjG|#P@0b5zSsYJe>RQ`XL-+X3Mt)Jx1`)uD4;{5nT|4{XFK=;Mo=!_5Czm8kp1?q7q;et@Bs^Ke"
    "OPHP7-w&(fay}`@PdFH~Ni(FTjq&?jt2)`HY;g`)cjE8*?s*1-TgW(Q9*1LN4NI=^Tn|a^T0}k?kmzagUm>vz9qGh$PQ&S*CvWughzKQ|V^V3{Z13NReJ=hqKzB{GPT_J~L!C@bgW+rP"
    "ew2#~01(ie*QbwV@?(<v<~FR$qBBF@eElw=!P2%{WJY+<dh<;ERj0mRimF#+D|+6jc`2{Pi`))SLdol)lXVJ<taM?(Z?;E=RS(QGtwnlUW-ykmT?9d-1v5pJY^iQ4$#3hZwA!y1xASMg"
    "YR~G9<{H@IId7P~&9M?F_}0U}@Du~3i4k08JS;o?E`~y6wK2nBPVp#n$*)eLesy4DygM}P(B*|386IklS~@w;IrxcQbnzLL^ECLmuP*vjmfu^13~}i`m9&pj@M)$V>)DM4&&6eb|D(h%"
    "!h1)TF_JB*j|zLRNJmc>pu(rwZ@T@$v-S5iY|_;_vq{)-H!IB`aP}n`u0mTLi&dx+)*HOOkeN<H1Kl80yxWa6*nCgD_6{9SsnRpttccok-}$#MP<C)2Xs^w_iM5~fPg{I_6sAwdxt79O"
    "A&^SVKhHlpasBi-?3Qi;9HZof35ak80$h$tS!_bi*S<}W)a>zYU$W1gEdscYYZtx7om_>IjouvOsnhT8VUfic5@s3FFJIoJ9#5Y?<FBR7@m}!Yvm8HP*Pk1BqJZj@ni|gb=hy6rF*H>g"
    "+DHMp*ewYs6|eavQ;7FTl`-0{`bv8cW_5bEzvQKcY|l0;-kw*<*}qw1m^hzcwa|2lIF8Va13sr{vYHQr;~FnKE_3Od+q@cAq6o}s73{D{$lqs`O_?x>+imhJ?hVczI6tL*(;)}D$IUp*"
    "tw!2NUN497=G94FCTg5pbT%3GJ1A97wBpN4RSFE)jfnUYST*2UrL#QGc0(2d?>pz_pGtYA%Dpq+Z^t*61g)eEH1AQh=S^}3xTF2;kdx04s9P5i>;6{A8fE@!OO+Am7xR@y+=o?V_=_yo"
    "750Ji1A9C0n$(FM`xJ=@ls&yjdMEBXvx5601jhJ=9a`6#wtwqhAtbZP)~yjGoq$?FrS;;<`%?&zhf#BS8=dYu=u*|z0pLjDQ5qO4ZRLFVi2k33#WYH}F}*t1UAURjE(K~Wi#y_TQ9_TM"
    "XV=RAoQa@`YQ5UV;SiKvUa8h=Y65D{6`CJzv_lJa<;ztYO}M^rx-)%h=9aN)W@&rYGI<NKaK1iBGw<<dp?upZS;zUXFp$BuNc$e?NV0;>>}9XqS=>*r<-Y}dTyh}MnP9*S@NRoooKYoD"
    "vfaRXR~WHaC*q&-agP)-Kn`pOn*g4=><cgHyskxnOpC?iyi$;UVUe7nMEy=`K$JYqH-g4UC<oldIipwCGT`lK|Kj<u7k7`U=n%}Yv18rFxg-SY2jAnO<VmOD35I{k`7s+S=^`9D6=~6N"
    "fDVoR_$j-pmvpHYE)7lV8<CP3$?FqcsLX7vPa2=1^@wSV+c7(IW&9DT@=pr8!v4NG%;vULe+zw2;9s2`)aT7uj^F)Aa|_{@yWjL%^;yAJ5g~9^{AI{7p+|z#+;fr{zG;CK_jSdp$c4>^"
    ">K-Mb^v>MqART0U;-N3(EIvD<l-qsXv_jFnH<8hEM#I@Lat=4{dbGGUT42aJWu@DD_+t(FC8rCCTc)efk<Q+<P_5dQuhaH1%;Xb<7x~}Bgteo1UaBdWZO+%^V(3`Lm1HTr`?0Lnqp}-)"
    "iC}g1N_(Jq>eX3gRP~b*#1KZ|Shgp;2bw3s`#0FAt@((Tg+OpL=oK?5rrRvc56$S_$jxx!U67y9o=u9(X7H*`Ki~vFb$PL)l|wcRf1AQriQTTjpWR>1Z~S<0xxjl2C)S;>?W@2r1_>`!"
    "*=7wXmyjP~5j?NJ@ezEwm6i(+!$#2o+b`>Knyk;%&=Ga)j}Q2p<6S#i)ZE9AY`}tGqFcJ7P~M?}R1T#yn*Yw7nT&<)9?>kH0p@y2OFEw0nKsQQIb*N0v0IJ5;*)!LD^(bBTd$+pg02<W"
    "wgD~(e_o&tK~Ku<&36O2&R^Jk*9tPHC~6~Z;@%wKt`-Tm;1LL|T=l*&3S=c$*)~RdbM<iw`Sl>)s-i`#r|RH9?i<wZcc*RQ&J`{0o$)hAQuVT|DGKk!3n4t#>PhHJCh?CV+c(!ePotVY"
    "=O?2A*;9)nZncT#N49`gvrnNR-y$JsFE8*0;hEGH9012jR>o@r;ekRXGQJ@-k)Oli$`F{6$M>u@*5ylR$hT=QQ9Dx(>uf@g?(T+P5*Mw;5q-NNW5@`r=9ALm@xi&D+ja3qVBzOsOMm5P"
    "L-BfM-wvM=I6SRc=kD{T*lsBc@<Y<$RyO&6ywo2&L(H(uIgSV}^x$%icw%!@F(%t<%p3t+{xg^l&stu(`hRmbTZ@&u_jm?HkmRf!Yr+$Wv*`~OojupD&+qP#-#ZK4JFk};6m8TYdy)C-"
    "HS~${UvpZL>zAb;4!K${wdO|)lg_eizHFIE>XV2Px7fd<*z+n}!y&4%V;46$J&rvoGx~AXdAQY_efzWdw^?a?lr}<kixS~!mwA)A)*HjyYdI|qlQYPj&;I+#$bs9T99ymjjyya08GVPX"
    "8T9DQB;L(#S}{5<f8B=O9t8KW-+QIkN5rAIu3X#?*9L{)Ro#o3hz-7a;%<IEvXyrGRF9V>M@fAsAg*87sn~$6PGq8g`jWzfJzKloskM4)Ti351t}xEfYp*VqvF8Kf_;>!N**RF(`rz4B"
    "gcg;du;yg=X=*Ok@z_rJ*v@9)UjuKQ@(597>d0g=C|%zE`u?haJbS%Byyk1iDdJaIQmd6@b2WyCW@{kWu=lWyi}>cveE@oGDakVTpMDrItEN4|Az^5?*PH@bE&=qhkEOE;>GxIKbN@ne"
    ")WvoMBk3Ikt*M~nGtuH}N5(tyJdz`GpxwJ)gH?wJ9BF;I%`3WLC6GNg*89~WyTaK!eCJnBKm9(hTNbC_4AeH~208(IxQT0|XD<<qj40VVb93=8ZQpz0MOS4uMe(^e-&p?x2Uf|l#O+;H"
    "G(K@ge^X%&3$8zxu+B|w*?5_t<Zy1-;&J(?Zbb?qiNTLuqhR)8&4k&6xs5$a?)5ZnH^@OrDmb2?wr95RRlI{OJ<hOq>vq7H&%(@DLfaOI_xUoHf$6-}4fgjuxx0|Ao72=*yGh!hh*}wr"
    "tV4CrC@c_8(*o{(6FL$q!=Mo%ViIYMIY|^M3m-M^dikS!+n3i4tUm(Z2KCl#ytam3(&zAYZ7oM#aIN>AZ1%y-*skUOUhH$N0zes=mg?pD?KGYxo{rW{aiz89NN-dK>2Gp_I1%!)o#oUE"
    "ifHJY@E~Mj4G!P+`we?N7kKbx8{&u}>`#^JqXWArwc(m6RoC}ap>WSzTk>At|DL3gZ%+cB0{mnvqi^u(r#4@Sce;mH0PyA|efSrtuW*R>kB=8Hceuqr+1riV?N$hN8{hlb=$>7#f8qz+"
    "i1T3A5ZMih*5R$hQO?WOch?d*MJ}j+HYb1G+NJjx@z^CgE|Lrcz)7YwBppl+t*1MNTr8Y^3Vb7xUUX%h_`>$F;P3N~S3(zLP9qKo?@9<c{I#_bEz9D2Vt@{o`Onnyjk|5URHH6bi+Ou<"
    "UGv|&4YcDi0B~1&b?zq<J<%~1BS4IIb7F0lU4el=%6rBF(vF|`c>!A>2n(*4h!(2y)mv>ZVeKjl|8OvM=zP5LMZE-H>Sznbhv*qV=>fgb;=UDHRpghj7OlAG_<8HqNY8V4-W^R($6X`i"
    "I|!;LvX4CfP8f1d7j3WgPKhupDc#1!rlpUg^9DmU-ou_)>wNP^*A({2bA762D<24&T)x<{`&4@M*ZVr*YK%?&y(GI%<C!?F+Lak0+gpIhUKP>;4?EkPwa@rn@fXc`S(N6RI?S(%lR7)W"
    "^x#>&S_zpVLWYCg&HbiTxPG)R<g{x(tX)w`M${2Mcjk@NE>zqsXWU2UAC(SQpTNQiP91Hy7Z^cc!o{QhD6ltHwU&|ccz>}BU@%bSIyWbbVPi>9U>c(G{jo;zj%=@MA@%-~UecRudRf?("
    "KjQIuuO4t)-5AOdc{m}pNaSaYAD=8>3#GciTHDLw{mExpPJ52MJtoaub%yJS@N~X{fix=>9~sD9OCrhsC1hs)RM?SG_H6P|k*qXFzi=F@p3TGN#<SP4hK@{PG9|DvU!S#<QDx*_1@OmN"
    "0*?ywu_1Ya!{y0<I<gC{><@0uo_jg0(dMP~>*4RSGy>;#vsz)|ZM0s_we1u)%j3MG+mU$!B>xRjb<v>9x3X+Az?ZYG;WZV%G1KF>tP{=|DQ|~gl_%wx0(Y^&itl`UvCP5`mV(snvs_TW"
    "BkP!zf26wf$y!AgPnjBmB#VQX%`76HI?1KyTpDs?ApYa+-ClvZ@JYcbA{dYT10{?JoNf_i@=~>%J*T~&@tEPeHv|p4P7P~Q=rIrL)k;A;>#~?D-M+Wpc7A}s1D{G8`!hl)y8Sjhq}}Xq"
    ")ZUJE>UA1{xbFQZMS|rf!ftZpsWauZ$J4NRU&56I<ub%V0<LK0E2?*6qb?;IJ)fYihcfgu3B0@m)?AH@->mxp=C|tNKyzmZ&j8oo++b~PQ)zA8-}hnHc+IvBdF=l+&I?)I6(^exDcI#@"
    "&9v9sUha-f=Mr^jWLE`o{}+>=#l}Up0}}X^yH8bxrYT`nXS`aBa9K59W?uQVJBtXV(c!UXvc|nex^dMKfWQvWR%cQyhs1Du`93XgD;GjC-R)yvDILYtwP22u=t&XFQ~Rog`MLWy<YSC9"
    "@r%dZQs@Ex{}YMm`d(x>chvHz#FF5{1sv3BxkkqA3gBNL9Ewcsm<4UldI*3Hx<^tL|7u)hmqpKxEF8B`qS>k;Ygy0=N!%D&d=luYwEaTaD`N{;2OOZjk?WI!KaPR{fD;|s_F++d&PTKF"
    ">OgT^y&+`_h(7!sIFSPbVe<A2t+a?Lt_g*={13zZ4_MUQ2H!jt%jhRbFY}JO^B`cm^4l5GwO;<~nn<B{NW958Y64U0^w|qr)GEPz^Z%c;IW9(x-XBrKiIf+v0jo5g|9`VB)4N6ec+R#{"
    "$XPGr!bj&nV|^x#21{<|&$R=`b~$ZFTQ;&D(Y(vYlShIZ)-Ss=Z!bP3$!vC!Gx|X)E38RA(zY5h^+etx&`Ew3C$wGChSXHE{WcWn^9U6KrUdINw+f0Vtw8V3{?rK11wrq&#p<VayAZVf"
    "!E<8nCv77ebZBRK2VYMw3iv@|^`Kr30QmJ|#03))v;CUtPvWRe9XS50gQCkpboA8vO<flvX#hoj>eP>IGRIMAIZC58|7$_qoYdJBySzu+oAat(YZEWf`dzxjUzU!5rWXJGYUNtBPQZFk"
    "N+vw*NomN<2yiTGoQGBw(pfbYU$OiSw~!*l$}L)Uv#pSitzDBb>{SbBO%Ha0)BaxzI(6*9f2@9u5YJrvbTdm;Ve^HKwZgMcBk>FV_$mZW>(<{DTfr{j&uS-Gl0MmG<m*7{U8+v0cKy3l"
    "1=MMRYu`$ne5~#D_Nk9(!q_a<m}o;&NY~5%*!P(@iqv@f63&<W;zoq!FFEhtl_#f<h;dM)$zMNq*O5}M`%24e<&zjpMe>59oi4%NsdEZS?`ZYY2p7h}5=*|i__#Uv5Bg-X(E")
# art_key|where its picture is on Warframe's site, after ART_FROM
ART = """\
1999conquestbucks|StoreIcons/Resources/1999Wf/PixChip.png!00_UYvuQTNXcEDF8WYbZssq6Q
1999fixedstickerspack|StoreIcons/Resources/1999Wf/StickerPack.png!00_yr-SDeegjkKpmMlOq7+IHw
1999freestickerspack|StoreIcons/Resources/1999Wf/StickerPack.png!00_yr-SDeegjkKpmMlOq7+IHw
ackbrunt|StoreIcons/Weapons/MeleeWeapons/Weapons/AckAndBrunt.png!00_-n9C8MFNQgAeqTzNR3yGYg
alchemist|StoreIcons/Warframes/Lavos.png!00_xdi6ETM1MD1S61AXK0HlcA
alertium|StoreIcons/Resources/CraftingComponents/Alertium.png!00_EPjM9JaB0XrL5bN1tEpPHw
alloyplate|StoreIcons/Resources/CraftingComponents/AlloyPlate.png!00_EHeG-Fu9GIuZZ154fe15GA
alphacorruptorresource|StoreIcons/Resources/CraftingComponents/CorruptorYellow.png!00_q4-djH952dddcXyKMorjhA
angstrum|StoreIcons/Weapons/SecondaryWeapons/Weapons/Angstrum.png!00_KvY1RwLZumh9TgK9rD3Kng
anku|StoreIcons/Weapons/MeleeWeapons/Weapons/Anku.png!00_F87U85Gb9pONnzoFW9MvJw
antiseruminjector|StoreIcons/Resources/CraftingComponents/AntiSerumInjector.png!00_K747gfcvMZnlKSaVIzLZ6g
anti|StoreIcons/Warframes/Nova.png!00_5wi+1lIJLVkGnt8AZutijw
apartmentpenthousekey|StoreIcons/LevelKeys/DojoKey.png!00_sYxWVgwPlxoXb29eRqKOHw
archwingnavcode|StoreIcons/Pickups/NavCodeIcon.png!00_KCBpZ8xd9fviHhqifEzGuA
argoncrystal|StoreIcons/Resources/CraftingComponents/ArgonCrystal.png!00_se0cgRFlo90W8INxR3nTQA
ashprime|StoreIcons/Primes/AshPrime.png!00_jy1ev7ijK8d8nQ3WuE7NYQ
ash|StoreIcons/Warframes/Ash.png!00_cSA7QDlPciC88gEa2uhekQ
atlasprime|StoreIcons/Primes/AtlasPrime.png!00_Inx7E8wYqxmegxxTnWmM3g
atlas|StoreIcons/Warframes/Atlas.png!00_Nj7Et1j3wLsXoMfj1Iy3kg
atomos|StoreIcons/Weapons/SecondaryWeapons/Weapons/Atomos.png!00_zc-bgD-Oj6nINEZiJLRcbA
ballistica|StoreIcons/Weapons/SecondaryWeapons/Weapons/Ballistica.png!00_50WJ-yWK933EnSphX3DSVA
bansheeprime|StoreIcons/Primes/BansheePrime.png!00_5b4oq1tfQPHE-ElkZ31n6w
banshee|StoreIcons/Warframes/Banshee.png!00_sV1lVQHM-vI699vTXgvY8A
bard|StoreIcons/Warframes/Octavia.png!00_fAUTEhyM+ICMmYqVNadvpw
baro|Player/BaroKiteerAvatar.png!00_8RoX+EEsi+DO0i4lMx2PRQ
baruukprime|StoreIcons/Primes/BaruukPrime.png!00_5RAw8otcVx3b+nrPYAhCag
baruuk|StoreIcons/Warframes/Pacifist.png!00_GrZBtcYbzR3D1ves4OqfYQ
beacon|StoreIcons/Pickups/NavCodeIcon.png!00_KCBpZ8xd9fviHhqifEzGuA
berserker|StoreIcons/Warframes/Valkyr.png!00_ATEsw2Va6suN12ximV0gbw
betacorruptorresource|StoreIcons/Resources/CraftingComponents/CorruptorRed.png!00_vc3OO+NJukcHPaYECbqGaw
biocomponentblueprint|StoreIcons/Resources/CraftingComponents/InfestedComponent.png!00_2CPRtZVWE6vY8lsYFtPhnA
biocomponent|StoreIcons/Resources/CraftingComponents/InfestedComponent.png!00_2CPRtZVWE6vY8lsYFtPhnA
biofragment|StoreIcons/Resources/CraftingComponents/InfestedFragment.png!00_HIGLnTTCx9v8NoTlovIQRg
boar|StoreIcons/Weapons/PrimaryWeapons/Weapons/Boar.png!00_t3hFrTf7-8DUpwKi97B7Yg
boltor|StoreIcons/Weapons/PrimaryWeapons/Weapons/Boltor.png!00_jCy1OqKN5rv8ctp8dvVGNQ
bo|StoreIcons/Weapons/MeleeWeapons/Weapons/Bo.png!00_R2JauEQP8wX+a+wNTUyDuA
braton|StoreIcons/Weapons/PrimaryWeapons/Weapons/Braton.png!00_aLP996vHJrrQMBUOfWV4dA
brawler|StoreIcons/Warframes/Atlas.png!00_Nj7Et1j3wLsXoMfj1Iy3kg
brokenframe|StoreIcons/Warframes/BrokenFrame.png!00_FqwcoYz5PuvfDjkFRLff8A
bronco|StoreIcons/Weapons/SecondaryWeapons/Weapons/Bronco.png!00_UbZvUXiacPof5QGstNAX2g
burston|StoreIcons/Weapons/PrimaryWeapons/Weapons/Burston.png!00_wSynFrbN+DS+RQh+n9-WJg
calibanprime|StoreIcons/Primes/CalibanPrime.png!00_TLmauWvaMvGscreD-wcjOw
caliban|StoreIcons/Warframes/Caliban.png!00_ijJ0vkmagmyRpo+fEiE6Mg
capturekeyblueprint|StoreIcons/LevelKeys/CorpusVoidKey.png!00_YPXWLhSAcKS2Pq3WtaLkcA
ceramicdagger|StoreIcons/Weapons/MeleeWeapons/Weapons/CeramicDagger.png!00_s2+UrWOA0Vajd2OtBjmjxg
cestra|StoreIcons/Weapons/SecondaryWeapons/Weapons/Cestra.png!00_Lt3IBydOhTaLyxJuNqlStA
chemcomponentblueprint|StoreIcons/Resources/CraftingComponents/GrineerComponent.png!00_LxlYjQK+itJCDWbQKPfamA
chemcomponent|StoreIcons/Resources/CraftingComponents/GrineerComponent.png!00_LxlYjQK+itJCDWbQKPfamA
chemfragment|StoreIcons/Resources/CraftingComponents/GrineerFragment.png!00_gXAx-q1LYXlJJUFvZYquwQ
choir|StoreIcons/Warframes/Jade.png!00_wVqsFXwhLYkBZ2qEBMy3Lg
chromaprime|StoreIcons/Primes/ChromaPrime.png!00_3Qus9vbvLgb7Pi0E2MIEVg
chroma|StoreIcons/Warframes/Chroma.png!00_0zqVAyI8G0Pz6AAVSkoDSA
cipherplus|StoreIcons/Resources/CraftingComponents/CorpusSuperCipher.png!00_zgT5-WzXQj-L-FJOXY+oyQ
circuits|StoreIcons/Resources/CraftingComponents/ComponentCircuits.png!00_+aP9ablE073RRT9yo1MHNw
citrineprime|StoreIcons/Primes/CitrinePrime.png!00_zSO43XppfS93hrNWWoorbA
citrine|StoreIcons/Warframes/Citrine.png!00_xzmBPA-+F8fG5ocAKQzb8w
codabassocyst|StoreIcons/Weapons/PrimaryWeapons/Weapons/1999InfShotgunWeapon.png!00_aiAfVT3wbyf26HIY6qSgfg
codabubonico|StoreIcons/Weapons/PrimaryWeapons/Weapons/CodaBubonico.png!00_JMr5nMoNQjnVRUrIbIV-9Q
codacatabolyst|StoreIcons/Weapons/SecondaryWeapons/Weapons/CodaCatabolyst.png!00_BZf-WQGmjB9DDKhMWiEeIA
codacaustacyst|StoreIcons/Weapons/MeleeWeapons/Weapons/CodaCaustacyst.png!00_tUWU1TvrXkH9ksDNiiFlqA
codahema|StoreIcons/Weapons/PrimaryWeapons/Weapons/CodaHema.png!00_KH8imA8271ZExycv8cjFYQ
codahirudo|StoreIcons/Weapons/MeleeWeapons/Weapons/CodaHirudo.png!00_iuB+qxEmbTeGGG2ftRpO3Q
codamire|StoreIcons/Weapons/MeleeWeapons/Weapons/CodaMire.png!00_rW6gpM8u+mBbJJdvFvwv0w
codamotovore|StoreIcons/Weapons/MeleeWeapons/Weapons/InfLichHammerWeapon.png!00_u-qaiCWXsR9ajve2y5NwDQ
codapathocyst|StoreIcons/Weapons/MeleeWeapons/Weapons/CodaPathocyst.png!00_GW4LOLrQkWIcwOYtXnswfw
codapox|StoreIcons/Weapons/SecondaryWeapons/Weapons/CodaPox.png!00_BDsVM7LxIRe-1M6tOepz-Q
codasporothrix|StoreIcons/Weapons/PrimaryWeapons/Weapons/CodaSporothrix.png!00_jEcreHTy0Y7LbpDs-AE1Nw
codasynapse|StoreIcons/Weapons/PrimaryWeapons/Weapons/CodaSynapse.png!00_1UOby+sg4CMyC4R0E6QLEQ
codatysis|StoreIcons/Weapons/SecondaryWeapons/Weapons/CodaTysis.png!00_Rn55v2ygM7KCCAO5fWmpug
codaweaponbucks|StoreIcons/Resources/1999Wf/LiveHeartcell.png!00_gKU3m3KNBNHoERMvIaC-wg
concentratedgas|StoreIcons/Resources/CraftingComponents/ComponentConcentratedGas.png!00_CqUWaUlogXWQ49OnNJvEag
concreteframe|StoreIcons/Warframes/Qorvex.png!00_HeSSFekitoiroKhvNuL4rQ
controlmodule|StoreIcons/Resources/CraftingComponents/ControlModule.png!00_EFUWE+nv71VHhiR7XywDyw
cowgirl|StoreIcons/Warframes/Mesa.png!00_1joZeE-z65hzxA+TDAO2wg
creditbooster|StoreIcons/Boosters/CreditBoosterBronze.png!00_3sDZMYx-Wbg9+dLfDW1i1w
cryotic|StoreIcons/Resources/CraftingComponents/ComponentCryotic.png!00_zXW5CS9ssNRib00dQ44Oqw
customizationslotunlocker|StoreIcons/MiscItems/AppearanceSlot.png!00_DZHVR1-sJrl2ffXu6GpJHQ
cyte09|StoreIcons/Warframes/Frumentarius.png!00_Lt-OWCJmlmOI45Nr0MJ3IA
dagathabyssitem|StoreIcons/Resources/Dagath/DagathAbyssItem.png!00_53v1lVsWkf2D9V+pOB8nqg
dagath|StoreIcons/Warframes/Dagath.png!00_ahMYHdAn-d7zDKPliKq6AQ
dangerroomkey|StoreIcons/MiscItems/Simulacrum.png!00_hVF5jVWbaFFYANU35kub5w
dante|StoreIcons/Warframes/Pagemaster.png!00_+SgCVDwtSMQQAOfY70xvKg
datafragment|StoreIcons/Resources/CraftingComponents/GrineerDataFragment.png!00_81UOTY4+q4HDmFEs2vYwAA
datamassplus|StoreIcons/Resources/CraftingComponents/CorpusSuperDatamass.png!00_aof0-5wCJRAKLrqpmDhEJw
demonframe|StoreIcons/Warframes/Demonframe.png!00_1rhtV8kTK6reVF4dbQTSHw
dera|StoreIcons/Weapons/PrimaryWeapons/Weapons/Dera.png!00_trv0gZrFrvf2fta10F18Iw
despair|StoreIcons/Weapons/SecondaryWeapons/Weapons/Despair.png!00_A7uxAb-TAkH6mQdmRestZA
destreza|StoreIcons/Weapons/MeleeWeapons/Weapons/Destreza.png!00_zeLct+yNATynhRfAPZKpag
devourer|StoreIcons/Warframes/Grendel.png!00_Hp-EPePTWkLNeAIrUZxs4g
distillpoints|StoreIcons/MiscItems/DistillPoints.png!00_H06g3MjHffl9uZ8WPqFGAw
dragon|StoreIcons/Warframes/Chroma.png!00_0zqVAyI8G0Pz6AAVSkoDSA
dread|StoreIcons/Weapons/PrimaryWeapons/Weapons/Dread.png!00_0uh7sZnF8FDwDwGFKlbkDg
dualcodatorxica|StoreIcons/Weapons/SecondaryWeapons/Weapons/1999InfSporePistolWeapon.png!00_GS5KcKutpfC5SWvIVFEoOw
dualichor|StoreIcons/Weapons/MeleeWeapons/Weapons/DualIchor.png!00_jlwFErC9oAr-MW-jajONaA
dualtoxocyst|StoreIcons/Weapons/SecondaryWeapons/Weapons/DualToxocyst.png!00_vkHR0a5ksuW5vr+7IZ+5EA
duelist|StoreIcons/Warframes/Narin.png!00_VgbHfTbUXTP2KiDkzvlqlQ
duviriguidinghandpuzzleupgrade|StoreIcons/MiscItems/DuviriGuidingHandPuzzleUpgrade.png!00_ZAQB8ot2RlH1DCpkBBsO+g
eidolonium|StoreIcons/Resources/CraftingComponents/Eidolonium.png!00_nDJNd43-66iBPzVFmtN6Tg
elitium|StoreIcons/Resources/CraftingComponents/Elitium.png!00_-zKoez2niHV4X+rYe+ZDNQ
emberprime|StoreIcons/Primes/EmberPrime.png!00_q6G8l1lZPrleOHcWrIRoDQ
ember|StoreIcons/Warframes/Ember.png!00_af6TVvBndMK+16wcN64jxg
endo|StoreIcons/Currency/EndoIconRenderLarge.png!00_0Pe5xT9UxQ-aGRdJU2BZtg
enemy:corpus|Player/FactionCorpus.png!00_1x7iPmQPZxSUhh5gg31gjw
enemy:corrupted|Player/FactionOrokin.png!00_Q81zRsCwP0XGsx+1VzWKcg
enemy:grineer|Player/FactionGrineer.png!00_8c-Hv8+UHgLGe1f4SJW4IA
enemy:infested|Player/FactionInfested.png!00_2lwBgadU-asn8S8WNdfI1g
enemy:murmur|Player/FactionMurmur.png!00_13WfGbJWevmh7C8ie05ubw
enemy:scaldra|Player/FactionScaldra.png!00_jWR7EeYt7CTA4wLiKt57kA
enemy:techrot|Player/FactionTechrot.png!00_v-RUlMb4gQ-k9Lyl9lnDPA
energycomponentblueprint|StoreIcons/Resources/CraftingComponents/CorpusComponent.png!00_HZaiPQrTVAlAL4alZO4Xuw
energycomponent|StoreIcons/Resources/CraftingComponents/CorpusComponent.png!00_HZaiPQrTVAlAL4alZO4Xuw
energyfragment|StoreIcons/Resources/CraftingComponents/CorpusFragment.png!00_CaDS1S+VRSyijHjailylPA
equinoxprime|StoreIcons/Primes/EquinoxPrime.png!00_ibpP6HkUe3U7E2S-ho50wQ
equinox|StoreIcons/Warframes/Equinox.png!00_vXyvjpXSy-+Uv2SFhlBFVA
eventium|StoreIcons/Resources/CraftingComponents/Eventium.png!00_y1ZWZqwwJL4aHHZWbz7huw
excaliburprime|StoreIcons/Primes/ExcaliburPrime.png!00_x5wIf3kV8WY+xNs0dwhnVg
excaliburumbra|StoreIcons/Cosmetics/WarframeSkins/ExcaliburUmbra.png!00_HGjat70AxEIKAeY1OSsnRw
excalibur|StoreIcons/Warframes/Excalibur.png!00_rogoG1Uk9x46s7X-HwTx1A
fairy|StoreIcons/Warframes/Titania.png!00_zkJT1q2bgvS1S+AZNZUKLA
ferrite|StoreIcons/Resources/CraftingComponents/ComponentFerrite.png!00_Th0WmFPZOIN9QATVDnZkDA
fissureum|Objects/Venus/Theme/Fissureum.png!00_moMDjjXIsn4A8V8Pgj4wsg
focuslensgreater|StoreIcons/Operator/FocusLenses/FocusLens2Rank.png!00_O95iLO3erl0GSrtbX5ne3w
focuslenslua|StoreIcons/Operator/FocusLenses/FocusLens4Rank.png!00_HGw9ia4LpnjrfeCBYDNxWA
focuslensostron|StoreIcons/Operator/FocusLenses/FocusLens3Rank.png!00_lyUzZgWkkbtPRSn-CHahXQ
foilmodunlocker|StoreIcons/MiscItems/FoilModUnlocker.png!00_WYF+pczhK7qFx6zKcP-XOg
follie|StoreIcons/Warframes/Inkblot.png!00_0Psior+TV9gETyP5V6eBoQ
formaaura|StoreIcons/Resources/CraftingComponents/OmegaForma.png!00_KwvU98hTz5xJiogWwh+2Bg
formaomega|StoreIcons/Resources/CraftingComponents/OmegaForma.png!00_KwvU98hTz5xJiogWwh+2Bg
formastance|StoreIcons/Resources/CraftingComponents/StanceForma.png!00_XsBk8CFIzUSTmLQJjTnoPQ
formaumbra|StoreIcons/Resources/CraftingComponents/FormaUmbra.png!00_+7ohcsI6CzBh5mhzc5yxCA
forma|StoreIcons/Resources/CraftingComponents/GenericComponent.png!00_2raNWKFSGfAXDSvamhl7Ag
frostprime|StoreIcons/Primes/FrostPrime.png!00_vsG04q4bhwQzBeTbcCMr-g
frost|StoreIcons/Warframes/Frost.png!00_PrBX6XKzMB45xQGYbdLTYw
frumentarius|StoreIcons/Warframes/Frumentarius.png!00_Lt-OWCJmlmOI45Nr0MJ3IA
furax|StoreIcons/Weapons/MeleeWeapons/Weapons/Furax.png!00_cFEY2FfimpWZXd6qvKsU8g
furis|StoreIcons/Weapons/SecondaryWeapons/Weapons/Furis.png!00_arVhDhLUywqC4l-h-ulJHQ
gallium|StoreIcons/Resources/CraftingComponents/ComponentGallium.png!00_6iHPEAQb3uQGJ6c7wbhNrQ
gammacor|StoreIcons/Weapons/SecondaryWeapons/Weapons/Gammacor.png!00_y8DSvPaJXaG4YTEE3c-PFg
garaprime|StoreIcons/Primes/GaraPrime.png!00_3kwI3ev1INLL2WPkVYEhPA
gara|StoreIcons/Warframes/Gara.png!00_zeGHUukANpO8YiJC8DQ1cA
garudaprime|StoreIcons/Primes/GarudaPrime.png!00_r3P52maqnhq1tKAXKECJlg
garuda|StoreIcons/Warframes/Garuda.png!00_-rEK8422w08R8O0HCU0ccg
gaussprime|StoreIcons/Primes/GaussPrime.png!00_51PbkIanEAhtGLBUd9HlSw
gauss|StoreIcons/Warframes/Gauss.png!00_-c2p4CkQ1H4i7RMiGBxX5w
geode|StoreIcons/Warframes/Citrine.png!00_xzmBPA-+F8fG5ocAKQzb8w
glass|StoreIcons/Warframes/Gara.png!00_zeGHUukANpO8YiJC8DQ1cA
gorgon|StoreIcons/Weapons/PrimaryWeapons/Weapons/Gorgon.png!00_p6g0B-7vk79kawTU92BfIg
granumbucks|StoreIcons/Currency/CrewCurrency.png!00_T8fAzr2PBUcjEx+jYG4JUg
grendelprime|StoreIcons/Primes/GrendelPrime.png!00_ZrVRLfJFt2LsebKFwlfMAw
grendel|StoreIcons/Warframes/Grendel.png!00_Hp-EPePTWkLNeAIrUZxs4g
grnflamespearpart|StoreIcons/Resources/CraftingComponents/JavlokCapacitor.png!00_LDxS8xp0LAiugJnF51qXUA
gyreprime|StoreIcons/Primes/GyrePrime.png!00_YogrDT2DOxec2Vjr0J+suA
gyre|StoreIcons/Warframes/Gyre.png!00_qX6OoqF+qkbI9n8Tu0ZWfw
harlequin|StoreIcons/Warframes/Mirage.png!00_Q++JHeT3JpPq1xrO97yTzw
harrowprime|StoreIcons/Primes/HarrowPrime.png!00_19GMPb2+AmxxsVGXDZNGwQ
harrow|StoreIcons/Warframes/Harrow.png!00_ErIAW5misvCmr9a27RCAqA
hate|StoreIcons/Weapons/MeleeWeapons/Weapons/Hate.png!00_A4ia+89Y-KcPkBiBzzBizw
heavyweaponcatalyst|StoreIcons/Resources/CraftingComponents/HeavyWeaponCatalyst.png!00_zYpyyV3wmf6uBpNnfs6HuA
heknavcode|StoreIcons/Pickups/NavCodeIcon.png!00_KCBpZ8xd9fviHhqifEzGuA
hildrynprime|StoreIcons/Primes/HildrynPrime.png!00_zdCjV+lwcvI-mTdjGML8iQ
hildryn|StoreIcons/Warframes/IronFrame.png!00_gS2SPZ5ZPj01BmO0pH8u0Q
hoplite|StoreIcons/Warframes/Styanax.png!00_5uud8jd1-B8kPxm7AD8dTw
hydroidprime|StoreIcons/Primes/HydroidPrime.png!00_59kcd3V+fZEkKy149ACGyw
hydroid|StoreIcons/Warframes/Hydroid.png!00_Qy6Uw38gSkyHOL0-g0lF3Q
inarosprime|StoreIcons/Primes/InarosPrime.png!00_BObI1BDmzs3J+ckmqPj7ew
inaros|StoreIcons/Warframes/Inaros.png!00_saYdrUEL1X-MtlfENJBlCw
infestationprime|StoreIcons/Primes/NidusPrime.png!00_qrdYuWnNPPlmVPx7Fcq23A
infestation|StoreIcons/Warframes/Nidus.png!00_b-8eMNT9a+s0o7cgFVsDyg
infestedaladcoordinate|StoreIcons/Pickups/MutalistNavCoord.png!00_V-xaEtvgSJA5PakAGUtM2w
inkblot|StoreIcons/Warframes/Inkblot.png!00_0Psior+TV9gETyP5V6eBoQ
instantsalvagerepairitem|StoreIcons/PlayerShip/InstantSalvageRepairItem.png!00_m9fGuURcaTj-iw3cH+Q3dA
ironframeprime|StoreIcons/Primes/HildrynPrime.png!00_zdCjV+lwcvI-mTdjGML8iQ
ironframe|StoreIcons/Warframes/IronFrame.png!00_gS2SPZ5ZPj01BmO0pH8u0Q
ivaraprime|StoreIcons/Primes/IvaraPrime.png!00_iDinbsvRWFimGbFNhg3GCg
ivara|StoreIcons/Warframes/Ivara.png!00_N33ft6QQh5IH4NGEAsJ38g
jade|StoreIcons/Warframes/Jade.png!00_wVqsFXwhLYkBZ2qEBMy3Lg
juggernautparta|StoreIcons/Resources/CraftingComponents/JuggernautTubercles.png!00_26+aqD60lDU4sHv0dLIttA
juggernautpartb|StoreIcons/Resources/CraftingComponents/JuggernautPalpators.png!00_HRloDOCfLYkV5Wx8Qgezdw
juggernautpartc|StoreIcons/Resources/CraftingComponents/JuggernautChitinousHusk.png!00_w1jNJG-ehN4Sv5draNqISg
juggernautpartd|StoreIcons/Resources/CraftingComponents/JuggernautBileSac.png!00_hGZCYeA1T0a1hmXxlZjD2Q
kahlcreds|StoreIcons/Currency/KahlCurrency.png!00_axGGNYgn2BOFqOQOvyQ9jw
kelaarenatoken|StoreIcons/Emblems/KelaEventBadge.png!00_P13DSyZhsTiAjBbyvtF0Ow
khoraprime|StoreIcons/Primes/KhoraPrime.png!00_T4r3aedAVDEbgx8Zjz1YKg
khora|StoreIcons/Warframes/Khora.png!00_+mABK7VMNIbOt6Q9+Sg5Xw
koumei|StoreIcons/Warframes/Koumei.png!00_-NDjFdEA7ztzYkdGe0ws8A
kullervo|StoreIcons/Warframes/PaxDuviricus.png!00_ul-L1Z-Qq-Vp9vIV12yA7A
kunai|StoreIcons/Weapons/SecondaryWeapons/Weapons/Kunai.png!00_GNWwK7HWnW3AYckq6UnnTw
kuva|StoreIcons/Currency/Kuva.png!00_+tm8OBY1+U8YkTnmB-k9fg
lato|StoreIcons/Weapons/SecondaryWeapons/Weapons/Lato.png!00_Klh0iT5bMhtA5785r1FM6w
latron|StoreIcons/Weapons/PrimaryWeapons/Weapons/Latron.png!00_PHl+se+OHMXMGPJoPDTVMQ
lavosprime|StoreIcons/Primes/LavosPrime.png!00_KVj3X11yKZfeddkWwhWoLg
lavos|StoreIcons/Warframes/Lavos.png!00_xdi6ETM1MD1S61AXK0HlcA
lex|StoreIcons/Weapons/SecondaryWeapons/Weapons/Lex.png!00_l7uQLoXyqpwGe3Wg8CbN5g
libraryscannerdoublescanupgrade|StoreIcons/Scanner/CollectorScannerDoubleScanChance.png!00_zr3m3VIUwuosDnMO9Be-5Q
libraryscannerenemyweaknessupgrade|StoreIcons/Scanner/CollectorScannerUpgradeEnemyWeaknesses.png!00_YbaByqdG37QPzqSl3ewaFQ
libraryscannerrechargeupgrade|StoreIcons/Scanner/CollectorScannerInfiniteScharges.png!00_sKc+Lpip6Aj0njSPBaXd5w
libraryscannerscanspeedupgrade|StoreIcons/Scanner/CollectorScannerFasterScanning.png!00_8oz4g3K0H195UJhknFE+Nw
libraryscannerupgrade|StoreIcons/Resources/CraftingComponents/GenericComponent.png!00_2raNWKFSGfAXDSvamhl7Ag
limboprime|StoreIcons/Primes/LimboPrime.png!00_JR2y-n5XGF8IOwCi8J+oqw
limbo|StoreIcons/Warframes/Limbo.png!00_ldjRG0Ztj8YNe79v5OU-0A
lokiprime|StoreIcons/Primes/LokiPrime.png!00_3exIjh7cUn2+p0fFdRpCGw
loki|StoreIcons/Warframes/Loki.png!00_mBp7Nt-4YHYyiXJWXUg1yQ
magician|StoreIcons/Warframes/Limbo.png!00_ldjRG0Ztj8YNe79v5OU-0A
magistar|StoreIcons/Weapons/MeleeWeapons/Weapons/Magistar.png!00_LFOp522oe5gxgqn+UnnUuQ
magprime|StoreIcons/Primes/MagPrime.png!00_3WY6M6ThqvAZbVzpwWDc8g
mag|StoreIcons/Warframes/Mag.png!00_FHYuEBaKGBmvlcXoL3q0Rg
mechsurvivaleventcreds|StoreIcons/Currency/MechModeEventCurrency.png!00_FGdqzBvIt7Mrha+KBRWm3A
memorycryptofragment|StoreIcons/Pickups/MemoryCryptoFragment.png!00_TwZWnitMChPfQYjsS4u7RQ
mesaprime|StoreIcons/Primes/MesaPrime.png!00_ofCA2+rMQYFxf0phelYUiQ
mesa|StoreIcons/Warframes/Mesa.png!00_1joZeE-z65hzxA+TDAO2wg
miragecode|StoreIcons/Gear/OrokinCipher.png!00_wxT1DSt5lrzdwCH-UoyiOQ
mirageprime|StoreIcons/Primes/MiragePrime.png!00_jiF1rpNa9bkKqt0wnKlutA
mirage|StoreIcons/Warframes/Mirage.png!00_Q++JHeT3JpPq1xrO97yTzw
miter|StoreIcons/Weapons/PrimaryWeapons/Weapons/Miter.png!00_Pe3jPNAHMNfgzVFbm03yEA
modslotunlocker|StoreIcons/MiscItems/AppearanceSlot.png!00_DZHVR1-sJrl2ffXu6GpJHQ
monkeyking|StoreIcons/Warframes/Wukong.png!00_93YwaNREDt0yT6HMtyvYow
morphic|StoreIcons/Resources/CraftingComponents/ComponentMorphic.png!00_QqF1+Fh3Z7nxyswDgxrlEg
mushroomfood|StoreIcons/Resources/Nokko/NokkoResourceFergolyte.png!00_KCdepcnpU4CEpTBViXo2aQ
namisolo|StoreIcons/Weapons/MeleeWeapons/Weapons/NamiSolo.png!00_KdF254LOBDYkxVtZtD9Rlg
nanospores|StoreIcons/Resources/CraftingComponents/ComponentNanospores.png!00_hMMWh-pxPwRW5-sKc2rcJQ
narin|StoreIcons/Warframes/Narin.png!00_VgbHfTbUXTP2KiDkzvlqlQ
narmerbountyresource|StoreIcons/Resources/Railjack/RailjackComponentProgens.png!00_zGEd-RDJKsE5l1GzOmtIcg
navcode|StoreIcons/Pickups/NavCodeIcon.png!00_KCBpZ8xd9fviHhqifEzGuA
necro|StoreIcons/Warframes/Nekros.png!00_U73NVhyEiKegTN2zwbxwHw
nekrosprime|StoreIcons/Primes/NekrosPrime.png!00_aanXnqkwY-Ii+wbNemAIbw
nekros|StoreIcons/Warframes/Nekros.png!00_U73NVhyEiKegTN2zwbxwHw
neuralsensor|StoreIcons/Resources/CraftingComponents/NeuralSensor.png!00_dyGvLObH8SSdmy4Q8TUKYQ
neurode|StoreIcons/Resources/CraftingComponents/ComponentNeurode.png!00_aIo0B2Jtk790+PfOpd7mag
nezhaprime|StoreIcons/Primes/NezhaPrime.png!00_sykL6v1w9ZOYG+xrm1HzhQ
nezha|StoreIcons/Warframes/Nezha.png!00_7TVcGOlnC8itqIAsAXwG+Q
nidusprime|StoreIcons/Primes/NidusPrime.png!00_qrdYuWnNPPlmVPx7Fcq23A
nidus|StoreIcons/Warframes/Nidus.png!00_b-8eMNT9a+s0o7cgFVsDyg
ninja|StoreIcons/Warframes/Ash.png!00_cSA7QDlPciC88gEa2uhekQ
nokko|StoreIcons/Warframes/Nokko.png!00_c01urp2Lr2AfbFsAezY7hQ
norainfestedcreds|StoreIcons/Currency/InfestedCredIcon.png!00_dPTlyYDtETkw7GrCRFrAgA
noraintermissioneightcreds|StoreIcons/Currency/GenericCreditIcon8.png!00_zvIGQz8yCL3DASfCcdYPSQ
noraintermissionelevencreds|StoreIcons/Currency/GenericCreditIcon11.png!00_LWDEcLOgOxsWzonOKGVjVQ
noraintermissionfifteencreds|StoreIcons/Currency/GenericCreditIcon15.png!00_72DuULgDP15kYLBT1EsKyQ
noraintermissionfivecreds|StoreIcons/Currency/GenericCreditIcon5.png!00_d9MqXtzfJav6CzW-Ye9Msw
noraintermissionfourcreds|StoreIcons/Currency/GenericCreditIcon4.png!00_nwZ8w7R0ghepvloF74Y7hQ
noraintermissionfourteencreds|StoreIcons/Currency/GenericCreditIcon14.png!00_9cAKhNdNN49GqPz7taPkXg
noraintermissionninecreds|StoreIcons/Currency/GenericCreditIcon9.png!00_SUKKRNqqy1Gj0hS2GNVFBw
noraintermissionsevencreds|StoreIcons/Currency/GenericCreditIcon6.png!00_QDAZTxeyu0uM8wSmRLULvA
noraintermissionsixcreds|StoreIcons/Currency/GenericCreditIcon6.png!00_QDAZTxeyu0uM8wSmRLULvA
noraintermissionsixteencreds|StoreIcons/Currency/GenericCreditIcon16.png!00_nqxmQ4H9Nihr9THciYiVwg
noraintermissiontencreds|StoreIcons/Currency/GenericCreditIcon10.png!00_55zO6jYBZ5BvAPV1PQjztw
noraintermissionthirteencreds|StoreIcons/Currency/GenericCreditIcon13.png!00_mgpc0IXJH2xUxgfC-zlARA
noraintermissionthreecreds|StoreIcons/Currency/GenericCreditIcon3.png!00_CNiq85Bx8Wt2Ioa3O6i6Bg
noraintermissiontwelvecreds|StoreIcons/Currency/GenericCreditIcon12.png!00_ttLllY0QDtagwNmHK6-c+A
noraintermissiontwocreds|StoreIcons/Currency/GenericCreditIcon2.png!00_P4feTM67KZWiAPQSedgSQg
noraseasonthreecreds|StoreIcons/Currency/CephalonCredits.png!00_sxowZ-48Qu-XNXr41Jh3tw
norawolfcreds|StoreIcons/Currency/WolfCreditIcon.png!00_bRXFudO9NtxA6SMJ7PHvGg
norawolftwocreds|StoreIcons/Currency/GenericCreditIcon.png!00_+fae3sQWPNIsGWg9kC1hmw
novaprime|StoreIcons/Primes/NovaPrime.png!00_a+NPjSMFV7xpjBsNRgMCVA
nova|StoreIcons/Warframes/Nova.png!00_5wi+1lIJLVkGnt8AZutijw
nyxprime|StoreIcons/Primes/NyxPrime.png!00_HmvuTzWknFEcocDjMNVZfQ
nyx|StoreIcons/Warframes/Nyx.png!00_SUoMwFYrxmCuZ8BBe2ml4Q
oberonprime|StoreIcons/Primes/OberonPrime.png!00_jDXdkRGX-jD3e45SnnLK2g
oberon|StoreIcons/Warframes/Oberon.png!00_JjbFtOx3xeQYOLzcIiRzTA
obex|StoreIcons/Weapons/MeleeWeapons/Weapons/Obex.png!00_yX6CjneptXbBUxRfBsEXlA
octaviaprime|StoreIcons/Primes/OctaviaPrime.png!00_8eCWTWgPeE-2hMgNpcNbqg
octavia|StoreIcons/Warframes/Octavia.png!00_fAUTEhyM+ICMmYqVNadvpw
odalisk|StoreIcons/Warframes/Odalisk.png!00_+yG0BMQX81K5tkQ66lHabg
okina|StoreIcons/Weapons/MeleeWeapons/Weapons/Okina.png!00_6O+eFpz9yPukm2UrfV6bHA
omegaisotope|StoreIcons/Pickups/OmegaIsotope.png!00_7WrlyhxdMBR4WaLMkmJKRA
oraxia|StoreIcons/Warframes/Oraxia.png!00_PzJf4P5fC+-qQBN--wG1oQ
orokincatalyst|StoreIcons/Resources/CraftingComponents/ComponentCatalyst.png!00_ys9bLNC2M9mbOVD5GPzygQ
orokincell|StoreIcons/Resources/CraftingComponents/ComponentCell.png!00_b0me4XyftVtrCAXI7ovnqA
orokinreactor|StoreIcons/Resources/CraftingComponents/ComponentReactor.png!00_AS7nvgQQXldPl6qTW5I4-w
oxiumalloy|StoreIcons/Resources/CraftingComponents/ComponentOxium.png!00_6LtEJiqA9aQ0EKmKbCjjKw
pacifist|StoreIcons/Warframes/Pacifist.png!00_GrZBtcYbzR3D1ves4OqfYQ
pagemaster|StoreIcons/Warframes/Pagemaster.png!00_+SgCVDwtSMQQAOfY70xvKg
paladinprime|StoreIcons/Primes/OberonPrime.png!00_jDXdkRGX-jD3e45SnnLK2g
paladin|StoreIcons/Warframes/Oberon.png!00_JjbFtOx3xeQYOLzcIiRzTA
paris|StoreIcons/Weapons/PrimaryWeapons/Weapons/Paris.png!00_9x595KCF3q2PSFC6l1HsAA
paxduviricus|StoreIcons/Warframes/PaxDuviricus.png!00_ul-L1Z-Qq-Vp9vIV12yA7A
pirate|StoreIcons/Warframes/Hydroid.png!00_Qy6Uw38gSkyHOL0-g0lF3Q
plastids|StoreIcons/Resources/CraftingComponents/ComponentPlastids.png!00_n2xbIv7acH92UaWUs+fH2Q
polymerbundle240tutorialquest|StoreIcons/MarketBundles/GearAndResources/PolymerBundle.png!00_7OR4L1t7tAhKO-CKNFtexg
polymerbundleraidtutorial|StoreIcons/MarketBundles/GearAndResources/PolymerBundle.png!00_7OR4L1t7tAhKO-CKNFtexg
polymerbundle|StoreIcons/MarketBundles/GearAndResources/PolymerBundle.png!00_7OR4L1t7tAhKO-CKNFtexg
priest|StoreIcons/Warframes/Harrow.png!00_ErIAW5misvCmr9a27RCAqA
primebucks|StoreIcons/Currency/Ducat.png!00_-49OhiZUiif4NhKrOS8EpA
proteaprime|StoreIcons/Primes/ProteaPrime.png!00_FCch3cJXj5HVenUx3WkpaA
protea|StoreIcons/Warframes/Odalisk.png!00_+yG0BMQX81K5tkQ66lHabg
qorvex|StoreIcons/Warframes/Qorvex.png!00_HeSSFekitoiroKhvNuL4rQ
ranger|StoreIcons/Warframes/Ivara.png!00_N33ft6QQh5IH4NGEAsJ38g
razorbackcipherpart|StoreIcons/Resources/CraftingComponents/RazorbackCipherPart.png!00_qNA3WzqcTIHoNlqIfySPug
relic:axi|Relics/RelicAxiD.png!00_MixAiiuR7ZljFEBE7U29Xg
relic:lith|Relics/RelicLithD.png!00_8ZBCTzznu7TW1miPPYOauA
relic:meso|Relics/RelicMesoD.png!00_YnW-MWrqd3JE32EROH2M1g
relic:neo|Relics/RelicNeoD.png!00_sTQTN2sGavfbGBesYc0N2w
relic:omnia|StoreIcons/Currency/Luminous.png!00_PfT+Jag9EM1cS5nMw5VEeg
relic:requiem|Relics/RelicImmortalD.png!00_2CWBpNZlqM3Qc59yeIuJkw
revenantprime|StoreIcons/Primes/RevenantPrime.png!00_EDrJYy3O-Al9mX388Eq9ig
revenant|StoreIcons/Warframes/Revenant.png!00_z1m8G4HXZsdUhDm2Gn-aYQ
rhinoprime|StoreIcons/Primes/RhinoPrime.png!00_uex4imjfULgsR3CD-pl6LQ
rhino|StoreIcons/Warframes/Rhino.png!00_fUgJNigwzECHlEI-h9bWLg
rivenfragment|StoreIcons/Consumables/RivenFragment.png!00_eRRMcWZURkoRHAuTkGm6iw
rivenidentifier|StoreIcons/Gear/RivenCipher.png!00_EZkOI6rJOd1Xia3tcX2QlA
rivensplicer|StoreIcons/Resources/RivenSplicer.png!00_pRkATMbpPrJ52sJEbjXE0Q
riven|/Lotus/Interface/Cards/Images/OmegaMod.png!00_ruOfTkt9sdkVr+7q0FwRig
rubedo|StoreIcons/Resources/CraftingComponents/ComponentRubedo.png!00_IOql-IQcrgKmHNCqFdgz2A
runner|StoreIcons/Warframes/Gauss.png!00_-c2p4CkQ1H4i7RMiGBxX5w
salvage1000junctionreward|StoreIcons/Resources/CraftingComponents/ComponentSalvage.png!00_exAVWZ0l1e3Y50TNjZnt8w
salvage450tutorialquest|StoreIcons/Resources/CraftingComponents/ComponentSalvage.png!00_exAVWZ0l1e3Y50TNjZnt8w
salvage500junctionreward|StoreIcons/Resources/CraftingComponents/ComponentSalvage.png!00_exAVWZ0l1e3Y50TNjZnt8w
salvageraidtutorial|StoreIcons/Resources/CraftingComponents/ComponentSalvage.png!00_exAVWZ0l1e3Y50TNjZnt8w
salvage|StoreIcons/Resources/CraftingComponents/ComponentSalvage.png!00_exAVWZ0l1e3Y50TNjZnt8w
sandman|StoreIcons/Warframes/Inaros.png!00_saYdrUEL1X-MtlfENJBlCw
sarynprime|StoreIcons/Primes/SarynPrime.png!00_QXnqa3gQvabT2MtGumQ3Sg
saryn|StoreIcons/Warframes/Saryn.png!00_aTUW4RQGey5JEhUVrvRRQQ
schismkey|StoreIcons/Currency/Aya.png!00_g2EgEhh1p-TqSO9xMU-LgQ
sentientfragmentlootitem|StoreIcons/Currency/AnomalyShard.png!00_4V331h9pBKPQgIXUfPB0GA
sentient|StoreIcons/Warframes/Caliban.png!00_ijJ0vkmagmyRpo+fEiE6Mg
sevagothprime|StoreIcons/Primes/SevagothPrime.png!00_5f98ZXLZiHd3RDPEngdvsw
sevagoth|StoreIcons/Warframes/Wraith.png!00_-vYyR1+V9OnAKNj2Jz8YNA
shard:amar|/Lotus/Interface/Graphics/Helminth/ArchonShards/ArchonShardAmar.png!00_rSQSghtWz+j0RYah4EmfVg
shard:boreal|/Lotus/Interface/Graphics/Helminth/ArchonShards/ArchonShardBoreal.png!00_ghf9Qbj2Tca5VYRXNfLoxA
shard:nira|/Lotus/Interface/Graphics/Helminth/ArchonShards/ArchonShardNira.png!00_dn6QF0OanOjP8TYAHbXG5w
shrinefragment|StoreIcons/Resources/Quests/StrandsOfFate.png!00_e+ZFdz56knsYlqalAsQmgw
sibear|StoreIcons/Weapons/MeleeWeapons/Weapons/Sibear.png!00_hhXvJ+XHZjHZgQdTUAC1UQ
sicarus|StoreIcons/Weapons/SecondaryWeapons/Weapons/Sicarus.png!00_VtTZ3q0w7CjKPVEP4szwuw
siriusorion|StoreIcons/Warframes/SiriusOrion.png!00_S4VsjTFSUvuZLTyxcTjx1Q
siriussuit|StoreIcons/Warframes/SiriusOrion.png!00_S4VsjTFSUvuZLTyxcTjx1Q
skana|StoreIcons/Weapons/MeleeWeapons/Weapons/Skana.png!00_bmOTwJx1ub-wL0Y+L9JzqA
solarisminingtoolrangeupgrade|MiningToolRangeUpgradeIcon.png!00_5dz6DSTUlMLufj54L5czqA
solarisminingtoolsilenceupgrade|MiningToolSilenceUpgradeIcon.png!00_tS7orYras-6bW8W4R-+pPA
solarisminingtoolupgrade|StoreIcons/Resources/CraftingComponents/GenericComponent.png!00_2raNWKFSGfAXDSvamhl7Ag
soma|StoreIcons/Weapons/PrimaryWeapons/Weapons/Soma.png!00_TYNB2k8PGrfGP5C94hodyg
specterparticleresidue|StoreIcons/Resources/SpecterParticleResidue.png!00_MMl9QMJF1fhKawW25Twheg
stablecorruptorresource|StoreIcons/Resources/CraftingComponents/CorruptorCombined.png!00_vqhzOpcu9kWzS8oFVPt-WA
steelessence20pack|StoreIcons/Currency/SteelEssence.png!00_ehXlFLKC2gnxQ7P70Mzb6w
steelessence|StoreIcons/Currency/SteelEssence.png!00_ehXlFLKC2gnxQ7P70Mzb6w
strun|StoreIcons/Weapons/PrimaryWeapons/Weapons/Strun.png!00_0zv-a0rIXChjEjYqiO8nkw
stug|StoreIcons/Weapons/SecondaryWeapons/Weapons/Stug.png!00_vRT4duuvT26kByHnC2ZKgw
styanaxprime|StoreIcons/Primes/StyanaxPrime.png!00_xw2TjMcyryG--Rv8ngZecQ
styanax|StoreIcons/Warframes/Styanax.png!00_5uud8jd1-B8kPxm7AD8dTw
sybaris|StoreIcons/Weapons/PrimaryWeapons/Weapons/Sybaris.png!00_pSeWfMVg8T6xCOONuNf0gw
syringecomponent|StoreIcons/Resources/CraftingComponents/Actuator.png!00_YsOCOAdd5Ly9ne-xhWr0Yg
taufornaxdogtagace|StoreIcons/Resources/TauFornax/TauFornaxDogTagAce.png!00_Vv0jzLwv2qcYZdpUQw5gsA
taufornaxdogtagbase|StoreIcons/Resources/CraftingComponents/GenericComponent.png!00_2raNWKFSGfAXDSvamhl7Ag
taufornaxdogtagjack|StoreIcons/Resources/TauFornax/TauFornaxDogTagJack.png!00_Urb9hdgc0XMw8GOcjcaNqw
taufornaxdogtagjoker|StoreIcons/Resources/TauFornax/TauFornaxDogTagJoker.png!00_szI5uvEpWkyA3CYahJGfzQ
taufornaxdogtagking|StoreIcons/Resources/TauFornax/TauFornaxDogTagKing.png!00_fNNseQMH4SzhKuk-okisLQ
taufornaxdogtagqueen|StoreIcons/Resources/TauFornax/TauFornaxDogTagQueen.png!00_KnUkDZHJG2LJrBDsV-yqXA
taufornaxresourcechimericdistillate|StoreIcons/Resources/TauFornax/TauFornaxResourceChimericDistillate.png!00_gv+i2tcMGSDod96LC3zp5A
taufornaxresourcechips|StoreIcons/Resources/TauFornax/TauFornaxChips.png!00_AdScbG0yD+CNkuYMpdEaJA
taufornaxresourcehivedrownedcore|StoreIcons/Resources/TauFornax/TauFornaxResourceHiveDrownedCore.png!00_bI6ZMJUxiCzJ1vmiO9kVuA
taufornaxresourcehydraulysticfluid|StoreIcons/Resources/TauFornax/TauFornaxResourceHydraulysticFluid.png!00_t4pO0SaM7F5jXMCO1O5sJQ
taufornaxresourcelastbloomsignet|StoreIcons/Resources/TauFornax/TauFornaxResourceLastbloomSignet.png!00_0JR3BRHVJQbLnYJQaEiWBQ
taufornaxresourcesentientvitalizer|StoreIcons/Resources/TauFornax/TauFornaxResourceSentientVitalizer.png!00_Vczd-nQCNSLWsJE1uJGbsg
taufornaxresourceuniversalamniotika|StoreIcons/Resources/TauFornax/TauFornaxResourceUniversalAmniotika.png!00_E1MICMdvlx4sRNM96ItcHw
tellurium|StoreIcons/Resources/CraftingComponents/Tellurium.png!00_-VvLOdYCaVTOq4vkSc-e0g
temple|StoreIcons/Warframes/Temple.png!00_u7OaI4+y2l2MSzLqaORcpg
tenetagendus|StoreIcons/Weapons/MeleeWeapons/Weapons/CrpHammerShield.png!00_pWq497fdbpZky2rsFlvK3g
tenetexec|StoreIcons/Weapons/MeleeWeapons/Weapons/CrpBigSlash.png!00_oNWg5mktO5T0-I-tYBSX-A
tenetferrox|StoreIcons/Weapons/PrimaryWeapons/Weapons/TenetFerrox.png!00_6kgLdocOEOhDV5NYO+G9YQ
tenetgrigori|StoreIcons/Weapons/MeleeWeapons/Weapons/CrpBriefcaseScythe.png!00_iSotI19vKPIUy1qhOWcULA
tenetlivia|StoreIcons/Weapons/MeleeWeapons/Weapons/CrpBriefcase2HKatana.png!00_mHssncC4cVN1iN8lEOaUIQ
tengu|StoreIcons/Warframes/Zephyr.png!00_rjNAK4-rth0kgak8s6Pbig
titaniaprime|StoreIcons/Primes/TitaniaPrime.png!00_33P4mPvvsMDNsjU3Yi2K2w
titania|StoreIcons/Warframes/Titania.png!00_zkJT1q2bgvS1S+AZNZUKLA
tnwarchonitemamar|StoreIcons/MiscItems/NewWar/TNWArchonItemAmar.png!00_+1KiCwNWnpYwgX2aCGg-Og
tnwarchonitembase|StoreIcons/MiscItems/NewWar/TNWArchonItemBase.png!00_XAQ+OE1EzBM9SPEBsZqwRg
tnwarchonitemboreal|StoreIcons/MiscItems/NewWar/TNWArchonItemBoreal.png!00_MOUm0S3RYIpzTLHvxSQIIQ
tnwarchonitemnira|StoreIcons/MiscItems/NewWar/TNWArchonItemNira.png!00_yjod22dezyI5uhYWtjDQjA
torid|StoreIcons/Weapons/PrimaryWeapons/Weapons/Torid.png!00_gU076-1G9miDgJJuPslshQ
transmuter|StoreIcons/Objects/Eidolon/SentientSecretItem.png!00_2r47be5Gm66e-CvyAbchOw
trapperprime|StoreIcons/Primes/VaubanPrime.png!00_vLH9K4tlkiwRzFFSx2fLog
trapper|StoreIcons/Warframes/Vauban.png!00_x0Lfyaf1+i2h6XaWJXxumQ
trinityprime|StoreIcons/Primes/TrinityPrime.png!00_7FMwlwgkrzP+2Rteni7EZQ
trinity|StoreIcons/Warframes/Trinity.png!00_c2te8APgKgtbKTgZdiFiOg
umbraechoes|StoreIcons/Consumables/UmbraEchoes.png!00_FuZTd5lJeMF-ntiPEjM-aQ
uriel|StoreIcons/Warframes/Demonframe.png!00_1rhtV8kTK6reVF4dbQTSHw
utilityunlocker|StoreIcons/Resources/CraftingComponents/UtilityModule.png!00_xfgdhU0BlNS7GOZZCqbK7g
valenceadapter|StoreIcons/MiscItems/ValenceAdapterClosed.png!00_JJEfIZbNOPY23VVzAp4smw
valkyrprime|StoreIcons/Primes/ValkyrPrime.png!00_ARG3TxJCTQyXJh8X1kNXOA
valkyr|StoreIcons/Warframes/Valkyr.png!00_ATEsw2Va6suN12ximV0gbw
vasto|StoreIcons/Weapons/SecondaryWeapons/Weapons/Vasto.png!00_bV2jjMykR5Glpd2OaMdfjQ
vaubanprime|StoreIcons/Primes/VaubanPrime.png!00_vLH9K4tlkiwRzFFSx2fLog
vauban|StoreIcons/Warframes/Vauban.png!00_x0Lfyaf1+i2h6XaWJXxumQ
vayhekcoordinatefragmenta|StoreIcons/Pickups/NavCodeVayHekA.png!00_uY9PR3QHcMZBY8jfQ84Wag
vayhekcoordinatefragmentb|StoreIcons/Pickups/NavCodeVayHekB.png!00_V036YtJThby052TTSjpoJg
vayhekcoordinatefragmentc|StoreIcons/Pickups/NavCodeVayHekC.png!00_lE0EnmEPsN1j45Tv0Qxtvg
vayhekcoordinatefragmentd|StoreIcons/Pickups/NavCodeVayHekD.png!00_1Sc1He-WT1Nh82lfGZdUww
vectis|StoreIcons/Weapons/PrimaryWeapons/Weapons/Vectis.png!00_t45kxz2b7RnyCJ9Aj07DZg
voidteardrop|StoreIcons/Currency/Luminous.png!00_PfT+Jag9EM1cS5nMw5VEeg
voltprime|StoreIcons/Primes/VoltPrime.png!00_U0V4Brwd9imOOD++a885hA
volt|StoreIcons/Warframes/Volt.png!00_NFbM6393XHXjHpCIDm0Qyw
vorunaprime|StoreIcons/Primes/VorunaPrime.png!00_WsGxyDMqPIsvRVrZ935fHA
voruna|StoreIcons/Warframes/Voruna.png!00_D2I-EQ4Za6HwugMUtb4tww
waterfightbucks|StoreIcons/Event/WaterFight/WaterFightBucks.png!00_HFpkzvglrdj7m-k+Mcnqyg
weaponamparcaneunlocker|StoreIcons/MiscItems/WeaponsArcaneSlotAdapter.png!00_RC0Om4KrhmWD0KQFkxgReA
weaponarchgunarcaneunlocker|StoreIcons/MiscItems/WeaponsArcaneArchgun.png!00_bYZB-5ZT6ChQ4ABPxroa5Q
weaponmeleearcaneunlocker|StoreIcons/MiscItems/WeaponsArcaneMelee.png!00_eBt2Gf9s2UjC0Wg8uIWhIQ
weaponprimaryarcaneunlocker|StoreIcons/MiscItems/WeaponsArcanePrimary.png!00_RSv+8CIHwAPfmJ0GRmY2pQ
weaponsecondaryarcaneunlocker|StoreIcons/MiscItems/WeaponsArcaneSecondary.png!00_nCnp1p3PvtWip8nSTkRY3w
weaponutilityunlocker|StoreIcons/Resources/CraftingComponents/UtilityWeaponModule.png!00_CGyH6s18H6aEHCoOsxwa+Q
werewolf|StoreIcons/Warframes/Voruna.png!00_D2I-EQ4Za6HwugMUtb4tww
wispprime|StoreIcons/Primes/WispPrime.png!00_PGmk8eC6lpyjh0Ds9SWbFw
wisp|StoreIcons/Warframes/Wisp.png!00_SAJh+LA4ecYoKGZ1Jw8nVQ
wraith|StoreIcons/Warframes/Wraith.png!00_-vYyR1+V9OnAKNj2Jz8YNA
wukongprime|StoreIcons/Primes/WukongPrime.png!00_gxkXZnvTVarRxSMW0KpDNA
wukong|StoreIcons/Warframes/Wukong.png!00_93YwaNREDt0yT6HMtyvYow
xakuprime|StoreIcons/Primes/XakuPrime.png!00_eVKJD9fuAql+all9vH83Vw
xaku|StoreIcons/Warframes/BrokenFrame.png!00_FqwcoYz5PuvfDjkFRLff8A
yareliprime|StoreIcons/Primes/YareliPrime.png!00_1VO6bAbX4Msr0IOPN+kjRQ
yareli|StoreIcons/Warframes/Yareli.png!00_o6-JmG+yzO2kNVvbfqaK-Q
yinyang|StoreIcons/Warframes/Equinox.png!00_vXyvjpXSy-+Uv2SFhlBFVA
zephyrprime|StoreIcons/Primes/ZephyrPrime.png!00_lSqYM+0qZFLFnot7V-yUaQ
zephyr|StoreIcons/Warframes/Zephyr.png!00_rjNAK4-rth0kgak8s6Pbig
zylok|StoreIcons/Weapons/SecondaryWeapons/Weapons/ConclaveLeverPistol.png!00_0xKPsw2Ghs16Dqfyrnz8rw"""
# --- end ---
