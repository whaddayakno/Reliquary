"""
Makes the lists in reliquary_world.py again: where every mission is, the arbitration schedule and the arbitration tiers. Run it when Warframe adds
places, or when arbitrations stop matching the game:

  python tools/make_world.py

The schedule (one arbitration an hour, known years ahead) and the tiers come from browse.wf's repository (MIT license), whose tiers are the
Arbitration Goons' (arbi.guide); the places from the same people's copy of Warframe's public export. Where the pictures are comes from Warframe's own
export (their address changes when the picture does, then the app shows the name instead: run this again).
"""
import base64, json, os, re, sys, time, urllib.request, zlib

SITE = "https://raw.githubusercontent.com/calamity-inc/browse.wf/senpai/"
EXPORT = "https://raw.githubusercontent.com/calamity-inc/warframe-public-export-plus/senpai/"
FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reliquary_world.py")
sys.path.insert(0, os.path.dirname(FILE))
ICONS = "/Lotus/Interface/Icons/"
PEOPLE = {"baro": "Player/BaroKiteerAvatar.png", "enemy:grineer": "Player/FactionGrineer.png", "enemy:corpus": "Player/FactionCorpus.png",
          "enemy:infested": "Player/FactionInfested.png", "enemy:corrupted": "Player/FactionOrokin.png", "enemy:murmur": "Player/FactionMurmur.png",
          "enemy:scaldra": "Player/FactionScaldra.png", "enemy:techrot": "Player/FactionTechrot.png",
          **{f"relic:{era.lower()}": f"Relics/Relic{era}D.png" for era in ("Lith", "Meso", "Neo", "Axi")}, "relic:requiem": "Relics/RelicImmortalD.png",
          "relic:omnia": "StoreIcons/Currency/Luminous.png",        # (Void Traces: there's no Omnia relic)
          **{f"shard:{who.lower()}": f"/Lotus/Interface/Graphics/Helminth/ArchonShards/ArchonShard{who}.png" for who in ("Amar", "Boreal", "Nira")},
          # what the weekly vendors sell (reliquary_world.ITEM_ART)
          "riven": "/Lotus/Interface/Cards/Images/OmegaMod.png", "endo": "StoreIcons/Currency/EndoIconRenderLarge.png",
          "transmuter": "StoreIcons/Objects/Eidolon/SentientSecretItem.png", "creditbooster": "StoreIcons/Boosters/CreditBoosterBronze.png"}
START, END = "# --- made by tools/make_world.py, don't edit ---\n", "# --- end ---\n"
ENEMIES = {"FC_GRINEER": "Grineer", "FC_CORPUS": "Corpus", "FC_INFESTATION": "Infested", "FC_OROKIN": "Corrupted", "FC_MITW": "Murmur",
           "FC_SCALDRA": "Scaldra", "FC_TECHROT": "Techrot", "FC_SENTIENT": "Sentient"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "reliquary-tools"}), timeout=60) as r:
        return r.read().decode("utf-8")


def text_lines(name, text, wide=140):
    """name = one long string over many lines"""
    parts = [text[i:i + wide] for i in range(0, len(text), wide)]
    return f"{name} = (\n" + "\n".join(f"    {json.dumps(p, ensure_ascii=False)}" for p in parts) + ")\n"


def pictures(words):
    """["saryn|StoreIcons/Warframes/Saryn.png!00_..."]: every Warframe, the Circuit's weapons, the Tenet and Coda ones, what an alert or a vendor can give, the factions and Baro."""
    import reliquary_core as core
    import reliquary_world as world
    where = {r["uniqueName"]: r["textureLocation"] for r in core._de_export("ExportManifest")["Manifest"]}
    named = {t.split("!")[0]: t for t in where.values()}
    word = lambda thing: re.sub(r"<\w+>", "", words.get(thing.get("name") or "", ""))
    out = {key: named.get(path if path.startswith("/") else ICONS + path) for key, path in PEOPLE.items()}
    for path, r in json.loads(get(EXPORT + "ExportWarframes.json")).items():
        if r.get("productCategory", "Suits") == "Suits":
            out[world.art_key(word(r))] = out[world.art_key(path)] = where.get(path)      # (the game calls Vauban Prime TrapperPrime)
    things = json.loads(get(EXPORT + "ExportResources.json"))
    circuit = {word(r).removesuffix(" Incarnon Genesis") for r in things.values() if word(r).endswith(" Incarnon Genesis")}
    vendors = {world.art_key(name) for about in world.WEAPONS.values() for batch in about["batches"] for name in batch}
    for path, r in json.loads(get(EXPORT + "ExportWeapons.json")).items():
        if word(r) in circuit or world.art_key(word(r)) in vendors:
            out[world.art_key(word(r))] = where.get(path)
    for path, icon in where.items():
        if re.match(r"/Lotus/Types/(Items/(MiscItems|Research)|Gameplay/TauFornax/Resources)/(?!Photobooth)\w+$", path):
            out.setdefault(world.art_key(path), icon)
    return [f"{key}|{path.removeprefix(ICONS)}" for key, path in sorted(out.items()) if path and ".png!" in path and (path.startswith(ICONS) or key in PEOPLE)]


def main():
    hours = sorted((int(a), b.strip()) for a, b in (line.split(",") for line in get(SITE + "arbys.txt").splitlines() if line.count(",") == 1))
    tiers = dict(re.findall(r"^\s*([A-Za-z]+\d+)\s*:\s*\"(\w+)\"", get(SITE + "supplemental-data/arbyTiers.js"), re.M))
    regions, words = json.loads(get(EXPORT + "ExportRegions.json")), json.loads(get(EXPORT + "dict.en.json"))
    first = int(time.time()) // 86400 * 86400
    hours = [h for h in hours if h[0] >= first]
    if len(hours) < 24 * 30 or any(b[0] - a[0] != 3600 for a, b in zip(hours, hours[1:])) or len(tiers) < 30:
        sys.exit("The schedule or the tiers look wrong, nothing changed")
    title = lambda s: s.title().replace("'S", "'s") if s.isupper() else s
    used, places = sorted({node for _t, node in hours}), []
    for node, r in regions.items():
        name, planet = words.get(r["name"], ""), words.get(r["systemName"], "")
        if name:
            bonus = round((r.get("darkSectorData") or {}).get("resourceBonus", 0) * 100)
            places.append("|".join([node, title(name), title(planet), title(words.get(r.get("missionName") or "", "")),
                                    ENEMIES.get(r.get("faction"), ""), str(bonus or "")]))
    missing = set(used) - {p.split("|")[0] for p in places}
    if missing:
        sys.exit(f"No name for {sorted(missing)}, nothing changed")
    art = pictures(words)
    if len(art) < 200:
        sys.exit("Hardly any pictures, nothing changed")
    packed = base64.b85encode(zlib.compress(bytes(used.index(node) for _t, node in hours), 9)).decode()
    made = "# node|name|planet|mission|enemy|dark sector bonus in %\n" + "PLACES = \"\"\"\\\n" + "\n".join(places) + "\"\"\"\n" + \
        "# Arbitration Goons' tiers (arbi.guide), what isn't in here is an F\n" + \
        text_lines("ARBY_TIERS", " ".join(f"{k}:{v}" for k, v in sorted(tiers.items(), key=lambda t: (t[1], t[0])))) + \
        f"ARBY_FROM = {hours[0][0]}      # the first hour; one letter an hour from there: which of ARBY_NODES\n" + \
        text_lines("ARBY_NODES", " ".join(used)) + text_lines("ARBY_HOURS", packed) + \
        "# art_key|where its picture is on Warframe's site, after ART_FROM\nART = \"\"\"\\\n" + "\n".join(art) + "\"\"\"\n"
    with open(FILE, encoding="utf-8") as f:
        code = f.read()
    before, rest = code.split(START)
    with open(FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(before + START + made + END + rest.split(END)[1])
    print(f"{len(places)} places, {len(hours):,} arbitrations until {time.strftime('%Y-%m-%d', time.gmtime(hours[-1][0]))}, {len(tiers)} tiers, {len(art)} pictures")


if __name__ == "__main__":
    main()
