"""
The relic reward screen: when it opens (the line under the rewards, or Warframe's log), where the names on it are, and which reward to take.

Warframe's log only says that the screen opened, not what's on it, so the names are read off the screen after that (ScreenReader.read_names).
Prices are the ones Reliquary has already: there are 15 seconds to pick, too few to ask anyone. Nothing here goes online or touches the window.
"""
import logging
import re
import time

import reliquary_core as core

logger = logging.getLogger("reliquary")

PICK_SECS = 15                                           # that's how long the game lets you pick
STALE = 13                                               # the log can be late: with less time left than that it isn't worth it anymore
_OPENED, _CLOSED = b"ProjectionRewardChoice.lua: Got rewards", b"Relic reward screen shut down"
_HEAD = 1 << 16                                          # the log says what time it is in its first lines


class RewardLog:
    """Notices in Warframe's log that the reward screen opened. It only ever reads, and only what's new since the last look."""

    def __init__(self, path=None):
        self.path = path or core.GAME_LOG
        self.at, self.head, self.began, self.rest = None, b"", None, b""      # how far it's read, how the file starts, when the game started, a line not whole yet
        self.late = 0.0                                  # seconds the log was behind, the last time it said the screen opened

    def look(self, now=None):
        """"open" (the reward screen came up, `late` seconds ago), "closed", or None for nothing new. OSError when there's no log."""
        now = now or time.time()
        with core._open_shared(self.path) as f:
            head = f.read(256)
            size = f.seek(0, 2)
            if self.at is None or size < self.at or not head.startswith(self.head):
                self._start(f, head, 0 if self.at is not None else size)         # (what happened before Reliquary looked is over)
            if size == self.at:
                return None
            f.seek(self.at)
            data = f.read(size - self.at)
        self.at += len(data)
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()
        said, opened, last = None, None, None
        for line in lines:
            m = core._LOG_LINE.match(line)
            if not m:
                continue
            last = float(m[1])
            if self.began is None and b"Current time:" in line:
                self.began = core.log_began(line)
            if _OPENED in line:
                said, opened = "open", last
            elif _CLOSED in line:
                said = "closed"
        if said == "open":
            self.late = self._behind(now, opened, last)
            if self.late > STALE:
                logger.info("relic rewards: the log was %.0f s late, too late to pick", self.late)
                return None
        return said

    def _start(self, f, head, at):
        self.head, self.at, self.rest, self.began = head, at, b"", None
        if at:
            f.seek(0)
            self.began = next(filter(None, map(core.log_began, f.read(_HEAD).split(b"\n"))), None)

    def _behind(self, now, then, last):
        """How many seconds ago the log's `then` was. last: the newest line there is, written just now. The PC's clock is only believed when it fits that."""
        off = now - (self.began + last) if self.began is not None else 0
        return max(0.0, last - then + (off if 0 <= off < 60 else 0))


# ---------- where the names are ----------

def names_area(x, y, w, h):
    """The part of the game's picture with the rewards' names, as (x, y, w, h). The game draws its menus as big as fits in 16:9, in the middle."""
    u = min(w / 1920, h / 1080)
    return round(x + w / 2 - 560 * u), round(y + h / 2 - 240 * u), round(1120 * u), round(250 * u)


LINE = 50                                                # from how much of it on (ScreenReader.glance) the line under the rewards is there


def line_area(x, y, w, h):
    """Where the line under the rewards is, in the middle of the screen: that's a reward's, or the ends of two. Seen there first, before any name is read."""
    u = min(w / 1920, h / 1080)
    return round(x + w / 2 - 170 * u), round(y + h / 2 - 70 * u), round(340 * u), round(40 * u)


CARD_WIDE, CARD_GAP, CARD_DOWN = 212, 218.4, 90          # a reward's card at 1920x1080, from one to the next, and from its name down to under two players' names


def card_places(area, found):
    """Where our card goes under each reward: [(x of its middle, y of its top)], in found's order. The players who pick it are right under the name."""
    u = area[2] / 1120
    return [(f["name_box"][0] + f["name_box"][2] / 2, f["name_box"][1] + f["name_box"][3] + CARD_DOWN * u) for f in found]


# ---------- which one to take ----------

DUCAT_PLAT = 0.10            # what a ducat counts for: 100 of them like 10 plat (d, Dec 26: "Make it 10p"). Decides between cheap parts, never against a good one
LATER = 1 / 3                # how much of a projected rise counts: it's months away, and not sure
THIN = 0.8                   # a price from a sale or two
NEEDED = 1.15                # it's the first one you get for a set you haven't mastered
SLOW = 10                    # fewer sales a week than this: it takes a while to sell
PAST_LEAST = 4               # plat: what's cheaper goes up and down for no reason, so nothing is said about its past or its trend
FORMA = "forma"              # its "slug" here: it has no price, only how many you have
CLOSE = 0.1                  # within 10% of the best is about the same


class Knows:
    """What there is to say about prime parts, from what's saved on this PC. Made on a thread while the game runs, so that nothing has to load once the screen is up."""

    def __init__(self, catalogue, relic_data, platform="pc", dates=None):
        self.platform, self.dates = platform, dates
        self.items = {it["slug"]: it for it in catalogue}
        self.names = {**core.part_names(catalogue), core.FORMA: FORMA}               # {name: slug}, what the reader looks for
        self.index = core.build_relic_index(relic_data, catalogue)
        self.sets = core.set_parts(catalogue)
        self.set_of = {p["slug"]: s for s, parts in self.sets.items() for p in parts}
        self.cache = core.load_cache(platform)
        self.have, self.forma = core.load_my_items(catalogue)[0], core.load_forma()

    def rows(self, slugs):
        """A row for each of those parts, as `choose` wants them."""
        got = {}
        for slug in dict.fromkeys(slugs):
            if slug == FORMA and self.forma:
                got[slug] = {"slug": slug, "name": core.FORMA, "price": None, "thin": False, "sales": None, "ducats": 0, "outlook": ("", "", ""), "set": None,
                             "later": None, "past": None, "forma": self.forma}
            it, e = self.items.get(slug), self.cache.get(slug) or {}
            if not it:
                continue
            price, vaulted = core.item_price(e), core.part_vaulted(self.index.get(core.norm(core.name_of(it)), []), it)
            got[slug] = {"slug": slug, "name": core.name_of(it), "price": price, "thin": core.is_thin(e, "steady"), "sales": e.get("n_steady"),
                         "ducats": it.get("ducats") or 0, "outlook": core.outlook(e, vaulted, core.varzia_soon(slug, vaulted)),
                         "set": self._set(slug), "later": self._later(slug, price, vaulted), "past": None}
        wanted = [(s, self.items[s], 0, r["price"], 1) for s, r in got.items() if r["price"]]
        for slug, sig in core.sell_signals(self.platform, wanted, PAST_LEAST).items():
            got[slug]["past"] = sig
        return [dict(got[s]) if s in got else None for s in slugs]

    def _later(self, slug, price, vaulted):
        """What it's projected to go up to: {"price", "when"}, or None."""
        if self.platform != "pc" or not price or self.dates is None:
            return None
        return core.rises_to(core.long_term(slug, price, vaulted, self.dates), price)

    def _set(self, slug):
        """What one more of it does for its set: {"name", "price", "done" (it finishes one), "left" (parts still missing after it, for your first),
        "need" (you have none, and it's a set you haven't mastered), "extra" (what the set goes for over its parts), "parts": [{"name", "have", "need",
        "this"}], none when it isn't known what you have, "built", "mastered" (None: not known either)}."""
        its = self.set_of.get(slug)
        if not its:
            return None
        row, price = self.have.get(its) or {}, core.item_price(self.cache.get(its))
        parts = row.get("parts") or [{"slug": p["slug"], "need": 1, "have": (self.have.get(p["slug"]) or {}).get("have", 0)} for p in self.sets[its]]
        with_it = [(p["have"] + (p["slug"] == slug)) // p["need"] for p in parts]
        done = min(with_it) > min(p["have"] // p["need"] for p in parts)
        prices = [(core.item_price(self.cache.get(p["slug"])), p["need"]) for p in parts]
        extra = price - sum(p * n for p, n in prices) if price and all(p is not None for p, _n in prices) else 0
        mine = next(p for p in parts if p["slug"] == slug)
        shown = [{"name": core.name_of(self.items[p["slug"]]), "have": p["have"], "need": p["need"], "this": p is mine} for p in parts if p["slug"] in self.items]
        return {"name": core.name_of(self.items[its]).removesuffix(" Set"), "price": price, "parts": shown if self.have else [], "built": bool(row.get("built")) if self.have else None,
                "mastered": bool(row.get("mastered")) if self.have else None, "done": done, "left": sum(not n for n in with_it),
                "need": mine["have"] < mine["need"] and not row.get("mastered"), "extra": max(0, extra)}


def plat_worth(r):
    """How much plat a reward counts for when they're compared: today's price, a bit more or less for what else is known."""
    now = r["price"] or 0
    if r["thin"]:
        now *= THIN
    if r["outlook"][2] in ("soon", "new"):               # it's about to get a lot cheaper, and yours sells in a few days at best
        now *= 1 - core.VARZIA_BUY
    elif r["later"]:
        now += (r["later"]["price"] - r["price"]) * LATER
    if r["set"] and r["set"]["done"]:
        now += r["set"]["extra"]
    elif r["set"] and r["set"]["need"]:
        now *= NEEDED
    return now


def choose(rows):
    """
    Which of the rewards to take: (its place in rows or None, why in a few words). rows: Knows.rows', None for what isn't a prime part.
    The one worth the most, by plat_worth or by its ducats when those are worth more. Of two that are about the same: the one that finishes a set,
    then the one that sells for more today.
    """
    worth = [max(plat_worth(r), r["ducats"] * DUCAT_PLAT) if r else 0 for r in rows]
    if not any(worth):
        return None, ""
    best = max(worth)
    close = [i for i, w in enumerate(worth) if w >= best * (1 - CLOSE) and w > 0]
    done = lambda r: bool(r["set"] and r["set"]["done"])
    n = max(close, key=lambda i: (done(rows[i]), rows[i]["price"] or 0, rows[i]["ducats"], -i))
    r, others = rows[n], [o for i, o in enumerate(rows) if o and i != n and o["slug"] != rows[n]["slug"]]
    top = all((r["price"] or 0) >= (o["price"] or 0) for o in others)
    if done(r):
        return n, "finishes a set"
    if not others:
        return n, ""
    # d, Dec 26: it "shouldn't say anything about being better for ducats than plat. The ducats are only useful for choosing between rewards there"
    if plat_worth(r) < r["ducats"] * DUCAT_PLAT and all(r["ducats"] > o["ducats"] for o in others):
        return n, "most ducats"
    if not top:
        if r["later"]:
            return n, "going up"
        if r["set"] and r["set"]["need"]:
            return n, "you need it"
        return n, "safer price"
    second = max((worth[i] for i, o in enumerate(rows) if o and o["slug"] != r["slug"]), default=0)
    return n, "a bit more" if second >= worth[n] * (1 - CLOSE) else "most plat"


def says(r):
    """What else is worth knowing about a reward, the most useful first: [(text, kind)]. kind: "up", "down" or "" (it only says)."""
    out, (text, _why, kind) = [], r["outlook"]
    if kind in ("soon", "new"):
        out.append((re.sub(r"^↓ ", "", text), "down"))
    elif r["later"]:
        out.append((f"about {r['later']['price']}p by {r['later']['when']}", "up"))
    past, kind = r["past"], kind if (r["price"] or 0) >= PAST_LEAST else ""
    if past and past["kind"] == "high":
        out.append((past["why"], "up"))
    elif kind in ("drop", "falling", "jump", "high") and (m := re.search(r"(\d+)%\)?(.*)", text)):
        up = kind in ("jump", "high")                    # ('▼20% Dec 12', '↓ falling (-12%)')
        out.append((f"{'up' if up else 'down'} {m[1]}% {f'since{m[2]}' if m[2] else 'lately'}", "up" if up else "down"))
    if r["price"] and r["sales"] is not None and r["sales"] < SLOW:
        out.append((f"{r['sales']} sold a week", ""))
    if past and past["kind"] != "high" and past.get("usual") and round(past["usual"]) != round(r["price"]):
        out.append((f"usually {past['usual']:.0f}p", ""))
    return out


def made_up(relics, contents, names, many=4):
    """The parts of a made-up reward screen: what `many` Radiant ones out of those relics could give. names: Knows.names."""
    import random
    out = []
    for _ in range(200):
        states = contents[random.choice(relics)]
        chances = states.get("Radiant") or states.get("Intact") or {}
        name = random.choices(list(chances), [c or 0.01 for c in chances.values()])[0] if chances else ""
        slug = names.get(name) or names.get(f"{name} Blueprint")
        if slug:
            out.append(slug)
        if len(out) == many:
            break
    return out
