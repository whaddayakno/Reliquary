"""
Make the small file with what the game's vendors have that nothing else says, for the app to download (World state strip, Vendors): the element and bonus of the
Tenet and Coda weapons that are in, and what Acrithis and Natahgasa sell this week.

  python tools/vendor_stock.py game-vendors.json

Those are random and not in Warframe's world state. Players report them on the Warframe Wiki (wiki.warframe.com, CC BY-NC-SA), usually minutes after they
change: this reads three of its pages. Run a few times a day by .github/workflows/vendors.yml. Exit code 0 = written, 3 = nothing new, 1 = it didn't work,
nothing was changed.
"""
import calendar
import html
import json
import os
import re
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_world as world  # noqa: E402

WIKI = "https://wiki.warframe.com/w/"
PAGES = {"weapons": "Reset", "acrithis": "Acrithis/Current_Offerings", "natahgasa": "Natahgasa"}
# Without the bonuses of the rotation before, nobody can tell if the wiki still has the old ones: then this long after a new rotation they count as new
SURE = 12 * 3600
USUAL = ("Veiled Riven Cipher", "Kuva", "Vosfor")        # Natahgasa always has these: after the others
MONTHS = {name: n for n, name in enumerate(calendar.month_name) if name}


def get(page):
    with urllib.request.urlopen(urllib.request.Request(WIKI + page, headers={"User-Agent": "reliquary-tools"}), timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def plain(text):
    """The words of a piece of a page."""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", text)).split())


def read_bonuses(page):
    """{"Coda Hema": ["Heat", 49.4]} of every row like that on the page."""
    known, out = {name for about in world.WEAPONS.values() for batch in about["batches"] for name in batch}, {}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.S):
        cells = [plain(c) for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)]
        bonus = re.fullmatch(r"(\d+(?:\.\d+)?) ?%", cells[2]) if len(cells) == 3 else None
        if bonus and cells[0] in known and cells[1] in world.ELEMENTS and world.BONUS[0] <= float(bonus[1]) <= world.BONUS[1]:
            out[cells[0]] = [cells[1], float(bonus[1])]
    return out


def day(month, number, year, now):
    """That day as an epoch. year None: the one that's closest to now. None when it isn't a day."""
    try:
        days = [calendar.timegm(time.strptime(f"{y}-{MONTHS[month]}-{int(number)}", "%Y-%m-%d")) for y in ([int(year)] if year else [time.gmtime(now).tm_year + d for d in (-1, 0, 1)])]
    except (KeyError, ValueError):
        return None
    return min(days, key=lambda t: abs(t - now))


def thousands(text):
    return re.sub(r"\b\d{4,}\b", lambda m: f"{int(m[0]):,}", text)


def read_acrithis(page, now):
    """(the day it was reported, [[what, ""]])"""
    m = re.search(r"Currently reported \(as of (\w+) (\d+), (\d{4})\):(.*?)</p>", page, re.S)
    items = [what for what in plain(m[4]).split(", ") if what] if m else []
    return (day(m[1], m[2], m[3], now), [[thousands(what), ""] for what in items]) if 3 <= len(items) <= 8 else (None, [])


def read_natahgasa(page, now):
    """(the day it was reported, [[what, its price]])"""
    m = re.search(r"Weekly Rotation[^<]*?Updated (\w+),? (\d+)(.*?)(?=<h[23]\b|Previously|$)", page, re.S)
    out = []
    for box in m[3].split('class="offeringsBox"')[1:] if m else ():
        name = re.search(r'class="offeringsBoxName">(.*?)</span>', box, re.S)
        prices = [(re.search(r'data-param-name="([^"]+)"', p), re.search(r">(.*?)</div>", p, re.S)) for p in box.split('class="offeringsBoxPrice"')[1:]]
        if name:
            what = re.sub(r"^(\d+) ?[Xx] ", r"\1x ", plain(name[1]))
            out.append([thousands(what), ", ".join(thousands(f"{plain(n[1])} {html.unescape(of[1])}") for of, n in prices if of and n)])
    out.sort(key=lambda i: any(word in i[0] for word in USUAL))
    return (day(m[1], m[2], None, now), out) if 3 <= len(out) <= 20 else (None, [])


def add_bonuses(new, old, found, now):
    """What found (read_bonuses') says about the rotations that are on, in new. A bonus that's the same as in the rotation before hasn't been reported yet."""
    new["before"] = {name: two for name, two in (old.get("before") or {}).items()}
    for kind, about in world.WEAPONS.items():
        start, was = world.weapons(kind, now)["from"], old.get(kind) or {}
        if was and was["from"] != start:
            new["before"].update(was["weapons"])
        gap = not was or was["from"] < start - world.ROTATION or was["from"] == start and "unsure" in was
        got = dict(was["weapons"]) if was and was["from"] == start else {}
        for name in (w["name"] for w in world.weapons(kind, now)["weapons"]):
            two = found.get(name)
            if two and two != new["before"].get(name) and not (gap and now - start < SURE):
                got[name] = two
        new[kind] = {"from": start, "weapons": got, **({"unsure": True} if gap and now - start < SURE else {})}


def add_week(new, old, who, at, items, now):
    """What a vendor has this week, in new. at: the day somebody reported it."""
    week, was = world.resets(now)[1] - world.WEEK, old.get(who) or {}
    late = at is not None and at == week - world.DAY and items != was.get("items")        # (it was still Sunday where they live)
    if items and at is not None and (at >= week or late):
        new[who] = {"from": week, "items": items}
    elif was:
        new[who] = was


def main(argv=None, now=None):
    args, now = sys.argv[1:] if argv is None else argv, now or time.time()
    if len(args) != 1:
        sys.exit(__doc__)
    try:
        with open(args[0], encoding="utf-8") as f:
            old = json.load(f)
    except FileNotFoundError:
        old = {}
    pages, new = {}, {}
    for what, page in PAGES.items():
        try:
            pages[what] = get(page)
        except OSError as e:
            print(f"{page}: {e}")
    if not pages:
        return 1
    found = read_bonuses(pages.get("weapons", ""))
    add_bonuses(new, old, found, now)
    for who, read in (("acrithis", read_acrithis), ("natahgasa", read_natahgasa)):
        at, items = read(pages.get(who, ""), now)
        if who in pages and not items:
            print(f"Can't read {PAGES[who]} anymore")
        add_week(new, old, who, at, items, now)
    if "weapons" in pages and not found:
        print(f"Can't read {PAGES['weapons']} anymore")
    if new == {k: v for k, v in old.items() if k not in ("made", "about")}:
        print("Nothing new.")
        return 3
    with open(args[0] + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"made": int(now), "about": "Reported by players on the Warframe Wiki (wiki.warframe.com, CC BY-NC-SA)", **new}, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(args[0] + ".tmp", args[0])
    for kind in world.WEAPONS:
        print(f"{kind}: {len(new[kind]['weapons'])} of {len(world.weapons(kind, now)['weapons'])}")
    print(", ".join(f"{who}: {len(new[who]['items'])} this week" for who in ("acrithis", "natahgasa") if (new.get(who) or {}).get("from") == world.resets(now)[1] - world.WEEK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
