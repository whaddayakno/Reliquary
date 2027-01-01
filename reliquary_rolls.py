"""
Rivens on the screen while you reroll them in Warframe: which screen it is, the riven on it or the old and the new one, and what the chances of a good roll are.

The words come from Windows' own text reader (core.ScreenReader); what they mean is worked out here, and which numbers a riven can have in core
(riven_in_picture). Nothing here goes online, touches a window or knows about the game beyond what's on the screen.
"""
import collections
import hashlib
import itertools
import logging
import math
import re
import statistics

import reliquary_core as core

logger = logging.getLogger("reliquary")

LOOK = "1m"                                              # ScreenReader's passes: a quick look, to see if there's a riven and where...
CLOSER = ((31, "m"), (36, "i")), ((46, "m"), (34, "i")), ((50, "x"), (30, "g"))           # ...and closer ones at one card, until it all fits: how high a line gets, and how it's made
SAME = 2                                                 # a riven whose name can't be read counts once it reads the same this many times in a row
WARN_SECS, WARN_LOOKS = 1.5, 3                           # the new roll can't be read for this long and this often: say so
ALONE_SECS, BETWEEN_SECS = 0.6, 3                        # a riven without a button counts as one from somewhere else (a chat link) once it's there for this long, and the reroll screen for this long isn't
GONE_SECS = 1.2                                          # the reroll screen isn't there anymore, and not just missed in a look
KUVA = (900, 1000, 1200, 1400, 1700, 2000, 2350, 2750, 3150)              # what the first rolls cost, then:
KUVA_MOST, LOCKED = 3500, 2                              # a locked stat doubles it (Update 44)


# ---------- what's on the screen

_STAT = re.compile(r"^\W*(?:[O0QD]\W{0,2})?\s*(?:[xX×]\s?\d|[+\-~\u2212\u2013\u2014]\s?\d|\d{1,3}\s?[.,]\s?\d|\d[\d ]{1,4}%)")        # (a locked stat's padlock reads as an O)
_CYCLE = re.compile(r"\bCYCLE\s*FOR\b", re.I)
_CONFIRM = re.compile(r"^\W*CONFIRM\W*$", re.I)


def boxed(lines):
    """ScreenReader's lines with where they are: [{"text", "x", "y", "w", "h", "mid", "pass"}]."""
    out = []
    for line in lines:
        if not line.get("words"):
            continue
        x, y = min(w[1] for w in line["words"]), min(w[2] for w in line["words"])
        right, low = max(w[1] + w[3] for w in line["words"]), max(w[2] + w[4] for w in line["words"])
        out.append({"text": line["text"], "x": x, "y": y, "w": right - x, "h": low - y, "mid": (x + right) / 2, "pass": line.get("pass", 0)})
    return out


def which_screen(rows):
    """("one", its button) before a reroll, ("two", button) while you pick between the old and the new one, ("wait", None) while the game asks if you're
    sure, ("", None) for anything else."""
    said = {re.sub(r"\W", "", r["text"]).upper() for r in rows}
    if {"YES", "NO"} <= said:
        return "wait", None
    for screen, words in (("one", _CYCLE), ("two", _CONFIRM)):
        hit = next((r for r in rows if words.search(r["text"])), None)
        if hit:
            return screen, hit
    return "", None


def cards_on(rows, least=2):
    """
    The riven cards among those lines, left to right: [{"mid": the middle of it, "top", "low", "h": how high its letters are, "last": where its last stat is, "step": from one line to the next,
    "lines": as riven_in_picture takes them}]. A card's words are all centered on it, so lines with a number that share a middle are one card's stats; its name is above and MR below.
    least: with fewer numbers than that it isn't a card.
    """
    cards = []
    for r in sorted((r for r in rows if _STAT.match(r["text"])), key=lambda r: r["y"]):
        near = [c for c in cards if abs(c["mid"] - r["mid"]) < 4 * r["h"] and r["y"] - c["low"] < 5 * r["h"]]
        if near:
            card = min(near, key=lambda c: abs(c["mid"] - r["mid"]))
            card["stats"].append(r)
            card["low"] = max(card["low"], r["y"] + r["h"])
        else:
            cards.append({"stats": [r], "mid": r["mid"], "low": r["y"] + r["h"]})
    out = []
    for c in cards:
        if len(c["stats"]) < least:
            continue
        h = sorted(r["h"] for r in c["stats"])[len(c["stats"]) // 2]
        mid, first = sorted(r["mid"] for r in c["stats"])[len(c["stats"]) // 2], min(r["y"] for r in c["stats"])
        lines, step, last = [], [], c["low"] - h
        for look in sorted({r["pass"] for r in rows}):
            seen = sorted((r for r in rows if r["pass"] == look), key=lambda r: r["y"])
            on, low = [], c["low"]
            for r in seen:                               # (down to the last line of the last stat, but not to MR and the rerolls)
                if abs(r["mid"] - mid) < 5 * h and first - 0.5 * h < r["y"] < low + 0.6 * h and not re.match(r"\W*M\s?[RA]\s?\d", r["text"]):
                    on.append(r)
                    low = max(low, r["y"] + r["h"])
            if len(on) > 1:                              # (from line to line: that tells how big the card is better than the letters do)
                step.append((on[-1]["y"] - on[0]["y"]) / (len(on) - 1))
                last = on[-1]["y"]
            name, top = [], first
            for r in reversed([r for r in seen if r["y"] < first - 0.5 * h and abs(r["mid"] - mid) < 5 * h]):
                if top - (r["y"] + r["h"]) > 2 * h or len(name) == 3:
                    break
                name.insert(0, r)
                top = r["y"]
            foot = [r for r in seen if c["low"] - 0.5 * h < r["y"] < low + 5 * h and abs(r["mid"] - mid) < 14 * h and r not in on]
            mr = next((m for r in foot if (m := re.match(r"\W*M\s?[RA]\s*([\dlIO]{1,2})", r["text"]))), None)
            # (the arrow in front of the rerolls reads as a 0, C or O)
            again = next((m for r in foot if r["mid"] > mid + h and (m := re.match(r"^\D{0,3}([\d ,.]{1,7})\D{0,2}$", r["text"]))), None)
            times = re.sub(r"\D", "", again[1]) if again else ""
            times = times[1:] if len(times) > 1 and times[0] == "0" else times
            texts = [r["text"] for r in name + on]
            if mr or times:
                texts.append(f"MR {(mr[1] if mr else '0').translate(core._AS_NUMBER)}" + (f"   {times[:3]}" if times else ""))
            lines += [{"text": t, "pass": look} for t in texts]
        out.append({"mid": mid, "top": min([first, *(r["y"] for r in rows if abs(r["mid"] - mid) < 5 * h and first - 7 * h < r["y"] < first)]), "low": c["low"], "h": h,
                    "last": last, "step": max(step, default=1.35 * h), "lines": lines})
    return sorted(out, key=lambda c: c["mid"])


ASIDE = 322                                              # at 1080p: from the riven in the middle of the reroll screen to the other one


def _spot(card, area):
    """Which of the reroll screen's places that card is in: 0 the middle, -1 / 1 beside it, None: another one."""
    x, _y, w, h = area
    off = (card["mid"] - x - w / 2) * 1080 / h
    return next((at for at in (0, -1, 1) if abs(off - at * ASIDE) < 40), None)


def _two_there(cards, area):
    """Two rivens where the reroll screen has them while you pick? That's enough to know it, also without its button."""
    spots = sorted((_spot(c, area) for c in cards), key=str) if len(cards) == 2 else []
    return 0 in spots and spots in ([-1, 0], [0, 1])


def look_at(reader, area, kinds, near=None, whole=True, known=()):
    """
    One look at the game's picture, area: (x, y, w, h) on the screen. -> (screen, cards, near): which_screen's word, the rivens on it, left to right, as riven_in_picture
    gives them with where they are on the screen (as cards_on has it) and "side" (-1 / 0 / 1: left of, over or right of the button; None without one), and where they
    were, for the next look: only that part gets read then. Without near it looks where the button is, and only with whole at all of the screen (a riven from a chat link).
    known: the rivens it read before, those don't need a closer look.
    """
    rows, below = None, None
    if near is None:
        below = rows = boxed(reader.read(*_button_part(area), LOOK))
        if which_screen(rows)[1] is not None:
            near, rows = _around(rows, [], area), None
        elif not whole:
            return "", [], None
        else:
            rows = boxed(reader.read(*area, LOOK))
            near = _around(rows, cards_on(rows), area)
            if near is None:
                return which_screen(rows)[0], [], None
    if rows is None:
        rows = boxed(reader.read(*near, LOOK))
    if below is None and not which_screen(rows)[0]:      # (the riven comes before its button: d, Dec 26, "it doesn't show the new roll". It kept looking at only that riven)
        found = which_screen(boxed(reader.read(*_button_part(area), LOOK)))[1]
        if found is not None:
            around = _around([found], [], area)
            rows, near = (rows if around == near else boxed(reader.read(*around, LOOK))), around
            rows += [] if which_screen(rows)[0] else [found]
    screen, button = which_screen(rows)
    cards = cards_on(rows, 1 if screen else 2)
    pick = {"text": "", "mid": area[0] + area[2] / 2, "y": area[1] + area[3] * 0.84, "h": area[3] * 0.014}          # (where CONFIRM is)
    if not screen and len(cards) == 1 and _spot(cards[0], area) is not None and (around := _around_button(pick, area)) != near:
        wide = boxed(reader.read(*around, LOOK))         # (is the other one beside it? it may be outside the part that's read)
        if _two_there(more := cards_on(wide), area):
            rows, cards, near = wide, more, around
            screen, button = which_screen(rows)
    if screen in ("", "one") and _two_there(cards, area):          # (d, Dec 28: "it only shows the left riven", CONFIRM wasn't seen)
        logger.info("riven rolls: two rivens, but no CONFIRM. Under them: %s", " / ".join(r["text"] for r in rows if r["y"] > area[1] + area[3] * 0.8) or "nothing")
        screen, button = "two", pick
    many = 2 if screen == "two" else 1
    if screen != "wait" and len(cards) < many and (screen or not cards):          # (one of them wasn't seen: a bigger picture helps)
        again = boxed(reader.read(*near, "2" + LOOK[1:]))
        more = cards_on(again, 1 if screen else 2)
        if len(more) > len(cards):
            cards = more
            screen, button = which_screen(again) if button is None else (screen, button)
    found, weapon = [], next((r["weapon"] for r in known if r), None) if screen else None
    for card in sorted(cards, key=lambda c: -c["h"]) if screen != "wait" else ():              # (the bigger one first: it says what weapon it is if the other one can't)
        got = _read_card(reader, card, kinds, known, weapon)
        weapon = (weapon or got["weapon"] or None) if got and screen else weapon
        if got and (got["fits"] or screen):
            side = None if button is None else 0 if abs(card["mid"] - button["mid"]) < 6 * card["h"] else 1 if card["mid"] > button["mid"] else -1
            found.append({**got, **{k: card[k] for k in ("mid", "top", "low", "h", "last", "step")}, "side": side})
    if len(found) > many and screen:                     # (a line with a number somewhere else)
        found = sorted(found, key=lambda c: (not c["fits"], -len(c["pos"])))[:many]
    return screen, sorted(found, key=lambda c: c["mid"]), near if screen or found else None


def _read_card(reader, card, kinds, known=(), weapon=None):
    """What's on one of cards_on's cards (core.riven_in_picture's): from the look that found it, and closer ones at only that card until two agree on numbers that fit, and
    its name says the same. The small pictures in front of some stats (Gas, Slash) throw the reader off, another size or color of the same card gets them.
    weapon: what it's for if that can't be read."""
    lines, step = list(card["lines"]), card["step"]
    got = core.riven_in_picture(lines, kinds, weapon)
    if got and got["fits"] and any(same_riven(got, r) for r in known):
        return got
    part = [int(card["mid"] - 6.2 * step), int(min(card["top"], card["last"] - 7 * step) - 0.3 * step), int(12.4 * step)]
    part.append(int(card["last"] + 3.6 * step - part[1]))
    for passes in CLOSER:
        rows = boxed(reader.read(*part, ",".join(f"{high / step:.2f}{how}" for high, how in passes)))
        same = min(cards_on(rows, 1), key=lambda c: abs(c["mid"] - card["mid"]), default=None)
        if same:
            first = 1 + max((x["pass"] for x in lines), default=0)
            lines += [{**x, "pass": x["pass"] + first} for x in same["lines"]]
            got = core.riven_in_picture(lines, kinds, weapon) or got
        if got and got["fits"] and got["named"] and got["looks"] > 1:
            break
    if got and not got["fits"]:
        got["said"] = [x["text"] for x in lines]         # (for the log)
    return got


def top_of(card):
    """How high up the whole card goes, its picture too (y on the screen): its last stat is always at the same place on it."""
    return card["last"] - 14.5 * card["step"]


def _button_part(area):
    """Where the reroll screen's button is: in the middle, near the bottom."""
    x, y, w, h = area
    wide = min(w, int(h * 0.9))
    return int(x + (w - wide) / 2), int(y + h * 0.74), wide, int(h * 0.22)


def _around(rows, cards, area):
    """The part of the screen that has the cards and the button, with room for a second card on both sides. None when there's nothing to go by."""
    x, y, w, h = area
    _screen, button = which_screen(rows)
    if button is not None:
        return _around_button(button, area)
    if cards:
        size = cards[0]["h"]
        mid, wide, top, low = (cards[0]["mid"] + cards[-1]["mid"]) / 2, max(16 * size, (cards[-1]["mid"] - cards[0]["mid"]) / 2 + 14 * size), \
            min(c["top"] for c in cards) - 3 * size, max(c["low"] for c in cards) + 8 * size
    else:
        return None
    return _inside(mid, wide, top, low, area)


def _around_button(button, area):
    _x, y, _w, h = area
    return _inside(button["mid"], h * 0.56, y + h * 0.48, button["y"] + 3 * button["h"], area)


def _inside(mid, wide, top, low, area):
    x, y, w, h = area
    left, right, top, low = max(x, mid - wide), min(x + w, mid + wide), max(y, top), min(y + h, low)
    return (int(left), int(top), int(right - left), int(low - top)) if right - left > 50 and low - top > 50 else None


# ---------- your Kuva, at the top right of that screen

# Windows' reader gets none of it: thin numbers, as blue as your theme, on a see-through bar. So they're read by their shape here: the font and its size are always the same.
# Each digit as _letter gives it, the average of d's three screenshots in five sizes each (0 = not the text's color, 9 = all of it).
KUVA_DIGITS = "1367641275457346211655511156551115655111565511156462116527545731367741136773113558311113731111373111137311113731111373111137311113731111373114777513753474551115521111641111361111362111363111363111276333258777751477751375347445101551111264113675111245621111165451016537534731477741111265111158511136751126565114626512631651574477367778861222651111155126777732764442273111137665213866762242148312112743611273376466214776311367751276443147211115622211574466156212645611155472126527646731367741677777534445741111551111462111264111137211115611111651111175111116411114777402764672373037327424721477741166566246112755510165375457314777411477741275467255101655500155461116427756740244364000127413446721677630"
_WIDE, _HIGH = 7, 10                                     # (in so many parts)


def kuva_part(area):
    """Where your credits, platinum, Kuva and Endo are."""
    x, y, w, h = area
    return x + w - int(h * 0.62), y + int(h * 0.035), int(h * 0.57), int(h * 0.045)


def _letters(w, h, px, color):
    """What's written in that color, left to right: (how much each pixel has of it, [(left, top, right, bottom)]). px: 4 bytes a pixel, blue first."""
    b, g, r = color
    ink = [max(0, 200 - abs(x - b) - abs(y - g) - abs(z - r)) for x, y, z in zip(px[::4], px[1::4], px[2::4])]
    left, found = {i for i, v in enumerate(ink) if v >= 100}, []
    while left:
        todo = [left.pop()]
        x0, y0, x1, y1 = w, h, 0, 0
        while todo:
            at = todo.pop()
            y, x = divmod(at, w)
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x + 1), max(y1, y + 1)
            for to in (at - w, at + w, *((at - 1, at - w - 1, at + w - 1) if x else ()), *((at + 1, at - w + 1, at + w + 1) if x < w - 1 else ())):
                if to in left:
                    left.remove(to)
                    todo.append(to)
        found.append((x0, y0, x1, y1))
    return ink, sorted(found)


def _letter(ink, w, box):
    """One of them in _WIDE x _HIGH parts, as wide as a digit gets (so a 1 stays thin)."""
    x0, y0, x1, y1 = box
    wide, high = 0.7 * (y1 - y0) / _WIDE, (y1 - y0) / _HIGH
    x0, out = (x0 + x1) / 2 - wide * _WIDE / 2, []
    for row in range(_HIGH):
        for col in range(_WIDE):
            total = 0
            for y in range(int(y0 + row * high), math.ceil(y0 + (row + 1) * high - 1e-6)):
                down = min(y + 1, y0 + (row + 1) * high) - max(y, y0 + row * high)
                for x in range(max(0, int(x0 + col * wide)), min(w, math.ceil(x0 + (col + 1) * wide - 1e-6))):
                    total += down * (min(x + 1, x0 + (col + 1) * wide) - max(x, x0 + col * wide)) * ink[y * w + x]
            out.append(total / wide / high)
    return out


def _as_unit(values):
    middle = sum(values) / len(values)
    size = math.sqrt(sum((v - middle) ** 2 for v in values)) or 1
    return [(v - middle) / size for v in values]


_SHAPES = [_as_unit([int(c) for c in KUVA_DIGITS[n * _WIDE * _HIGH:(n + 1) * _WIDE * _HIGH]]) for n in range(10)]


def _digit(ink, w, box):
    """Which digit that is, None when it isn't clearly one."""
    is_it = _as_unit(_letter(ink, w, box))
    (best, n), (second, _n) = sorted(((sum(a * b for a, b in zip(is_it, shape)), n) for n, shape in enumerate(_SHAPES)), reverse=True)[:2]
    return n if best >= 0.7 and best - second >= 0.04 else None


def _kuva_by(w, h, px, color):
    ink, found = _letters(w, h, px, color)
    tall = [b for b in found if 11 <= b[3] - b[1] <= 17 and 4 <= b[2] - b[0] <= 13]
    if len(tall) < 4:
        return None
    line = statistics.median(b[3] for b in tall)         # (they're all on one line)
    groups = []
    for b in tall:
        if abs(b[3] - line) <= 2:
            if groups and b[0] - groups[-1][-1][2] < 14:
                groups[-1].append(b)
            else:
                groups.append([b])
    if len(groups) < 4 or not all(25 <= b[0][0] - a[-1][2] <= 50 for a, b in zip(groups[-3:], groups[-2:])):          # (a small picture in between)
        return None
    numbers = []
    for group in groups[-3:]:
        digits = [_digit(ink, w, b) for b in group]
        # the commas have to be where they belong, or a digit is missing
        commas = [any(a[2] - 2 <= c[0] and c[2] <= b[0] + 2 and c[2] - c[0] <= 5 and line - 6 <= c[1] < line < c[3] for c in found) for a, b in zip(group, group[1:])]
        if None in digits or commas != [(len(digits) - k) % 3 == 0 for k in range(1, len(digits))]:
            return None
        numbers.append(int("".join(map(str, digits))))
    return numbers[1]


def kuva_in(w, h, px, known=None):
    """(how much Kuva you have, the color it's written in), from the picture of kuva_part, made as big as it is at 1080p. None when it can't be read. known: the color the last time.
    That color is the one of your theme, so it tries what there's the most of."""
    if known:
        got = _kuva_by(w, h, px, known)
        if got is not None:
            return got, known
    shades, tried = collections.Counter(zip([v >> 3 for v in px[::4]], [v >> 3 for v in px[1::4]], [v >> 3 for v in px[2::4]])), []
    for shade, _many in shades.most_common(200):
        if all(max(abs(a - b) for a, b in zip(shade, other)) > 3 for other in tried):
            tried.append(shade)
            color = tuple(8 * v + 4 for v in shade)
            got = _kuva_by(w, h, px, color)
            if got is not None:
                return got, color
            if len(tried) == 10:
                break
    return None


class Wallet:
    """
    What your rerolls cost, by how much Kuva you have left on the screen (d, Jan 1: "can this use the actual on screen kuva count? that way it works for the first 10 rolls too").
    roll() and see() say how much more you spent than was counted so far. A roll counts for what it should cost (kuva_of) until the number goes down, then for what it really was:
    so it still counts when the number can't be read.
    """

    def __init__(self):
        self._clear(None)

    def _clear(self, kuva):
        self.kuva, self.guess, self.rolls = kuva, 0, 0   # what you had, and the rolls since then that only have a guess
        self.before, self.odd = None, None               # what you had before the last time it went down, a number that couldn't be right
        self.early = False                               # it went down before the new roll could be read

    def _could(self, spent):
        return spent % 10 == 0 and KUVA[0] <= spent <= LOCKED * KUVA_MOST * (max(1, self.rolls) + 2)          # (+ 2: some go too fast to be read)

    def roll(self, kuva):
        """A new roll, kuva: what it should cost."""
        if self.early:
            self.early = False
            return 0
        self.guess, self.rolls = self.guess + kuva, self.rolls + 1
        return kuva

    def see(self, kuva, again=False):
        """That much is on the screen now. again: you just got there, what happened before that wasn't a reroll."""
        if again or self.kuva is None:
            self._clear(kuva)
            return 0
        if kuva == self.kuva:
            return 0
        was = self.kuva if self._could(self.kuva - kuva) else self.odd if self.odd is not None and self._could(self.odd - kuva) else None
        if was is not None:
            more, early = was - kuva - self.guess, not self.rolls
            self._clear(kuva)
            self.before, self.early = was, early
            return more
        if self.before is not None and self.kuva < kuva <= self.before and (kuva == self.before or self._could(self.before - kuva)):
            more, self.kuva = self.kuva - kuva, kuva     # (it can't go up there: the last one was read wrong)
            return more
        self.odd = kuva
        return 0


# ---------- from look to look: which one is the old roll and which the new one

def same_riven(a, b):
    """Are those two readings the same riven?"""
    return bool(a and b) and key_of(a) == key_of(b)


def key_of(r):
    return r["weapon"], tuple(sorted(r["pos"])), tuple(sorted(r["neg"]))


def alike(a, b):
    """The same stats, whatever the numbers: most likely the same riven with a digit read wrong."""
    return bool(a and b) and [[s for s, _n in part] for part in key_of(a)[1:]] == [[s for s, _n in part] for part in key_of(b)[1:]] and a["weapon"] == b["weapon"]


class Follow:
    """
    Follows a riven through its rerolls. see() after each look; then .old and .new are the rivens you're picking between (new None: only one there), .screen which
    screen it is, .warn which of the two can't be read ("old", "new"), .rolls every new roll since the start, the newest first. A riven counts once its numbers fit and its
    name says the same, or when it read the same twice.
    """

    def __init__(self):
        self.old, self.new, self.screen, self.warn = None, None, "", ()
        self.rolls = []
        self.seen_at = None                              # when it was on screen
        self._button_at, self._alone_at = None, None     # when the button was there, and since when there's a riven without one
        self._bad = {}                                   # {"old" / "new": (in how many looks it couldn't be read, since when)}
        self._maybe = {}                                 # {"old" / "new": (key, how often in a row)}

    def _settle(self, slot, card):
        """The riven read in that place. True once it's sure."""
        if card is None or not card["fits"]:
            self._maybe.pop(slot, None)
            return False
        key, (was, times), have = key_of(card), self._maybe.get(slot, (None, 0)), getattr(self, slot)
        times = times + 1 if key == was else 1
        self._maybe[slot] = key, times
        sure = times >= SAME or card.get("named") and not alike(card, have)
        if not sure and not any(same_riven(card, r) for r in (self.old, self.new)):
            return False
        if not same_riven(card, have):
            setattr(self, slot, card)
        else:                                            # (what this look missed, an earlier one had)
            setattr(self, slot, {**card, **{k: card[k] if card[k] is not None else have[k] for k in ("mr", "rolls")}})
        return True

    def _count(self):
        """The new roll goes on the list, once."""
        if self.new and not (self.rolls and same_riven(self.rolls[0], self.new)):
            self.rolls.insert(0, self.new)

    def _drop(self):
        """That new roll isn't there anymore."""
        self._count()
        self.new = None

    def _unread(self, slot, now):
        """That one couldn't be read."""
        looks, since = self._bad.get(slot, (0, now))
        self._bad[slot] = looks + 1, since
        if looks + 1 >= WARN_LOOKS and now - since >= WARN_SECS and slot not in self.warn:
            self.warn = *self.warn, slot

    def _read(self, *slots):
        for slot in slots:
            self._bad.pop(slot, None)
        self.warn = tuple(s for s in self.warn if s not in slots)

    def see(self, screen, cards, now):
        """screen, cards: look_at's. now: in seconds. -> did anything change?"""
        key = lambda: (self.screen, self.old and key_of(self.old), self.new and key_of(self.new), self.warn)
        before = key()
        if screen:
            self._button_at, self._alone_at = now, None
        elif not cards:
            self._alone_at = None
        elif self._button_at is not None and now - self._button_at < BETWEEN_SECS:
            screen = "wait"                              # (the rivens are moving, the button is on its way)
        else:
            self._alone_at = now if self._alone_at is None else self._alone_at
            if now - self._alone_at < ALONE_SECS:
                return False                             # (or it's the reroll screen, and its button isn't there yet)
        if screen == "two":
            self._two(cards, now)
        elif screen != "wait":
            one = min(cards, key=lambda c: abs(c["side"] or 0)) if cards else None
            self._read("new", *(() if one and not one["fits"] else ("old",)))
            settled = one and self._settle("old", one)
            if screen == "one" or settled:               # (only one there: the last new roll is gone, also when this one can't be read)
                self._drop()
                self._maybe.pop("new", None)
            if one and not one["fits"]:
                self._unread("old", now)
        if screen or cards:
            self.seen_at = now
            self.screen = screen if screen != "wait" else self.screen
        elif self.seen_at is not None and now - self.seen_at > GONE_SECS:
            self._count()
            self.screen = ""
            self._read("old", "new")
            self._maybe.clear()
        return before != key()

    def _two(self, cards, now):
        """Both on screen: the old one is always on the left. The one you clicked is in the middle, over the button, and bigger."""
        old = new = None
        if len(cards) == 2:
            old, new = cards
        elif len(cards) == 1:
            card, = cards
            if card["side"]:
                old, new = (card, None) if card["side"] < 0 else (None, card)
            elif self.old and same_riven(card, self.old):
                old = card
            else:
                new = card
        if old:
            was = self.old
            if self._settle("old", old):
                self._read("old")
                if not same_riven(was, self.old) and same_riven(self.old, self.new):
                    self._drop()                         # (you took the new one and rolled again, faster than it looks)
            elif not old["fits"]:
                if self.old and {s for s, _n in old["pos"] + old["neg"]} - {s for s, _n in self.old["pos"] + self.old["neg"]}:
                    self.old = None                      # (another one, whatever it is)
                if self.old is None:
                    self._unread("old", now)
        if new and self._settle("new", new):
            self._read("new")
            if self._maybe["new"][1] >= SAME:
                self._count()
            return
        if new is None:
            self._maybe.pop("new", None)
        elif self.new and not alike(new, self.new) and new["fits"]:
            self._drop()                                 # another one is there already: the one before it is no use anymore
        self._unread("new", now)


def better(old, new):
    """Which of two rolls is better: ("new" / "old" / "" for no difference, why). old, new: rows of core.check_riven with "rate" (rate_riven's) and "past"
    (riven_past's). The rating first, then what the same roll or a similar one sold for."""
    rank = lambda r: core.RIVEN_RANKS.index(r["rate"]) if r.get("rate") in core.RIVEN_RANKS else None
    top = lambda r: max(r.get("past") or (), key=lambda x: (x["price"], x["same"]), default={"price": 0})
    sold = lambda r: top(r)["price"]
    a, b = rank(old), rank(new)
    if a is not None and b is not None and a != b:
        return ("new" if b < a else "old"), f"{(new if b < a else old)['rate']} instead of {(old if b < a else new)['rate']}"
    if sold(old) != sold(new):
        best = max(top(old), top(new), key=lambda x: x["price"])
        return ("new" if sold(new) > sold(old) else "old"), f"{'the same' if best['same'] else 'a similar'} roll sold for {best['price']:,}p"
    return "", ""


def on_target(want, r, least):
    """How much of the roll you want a riven is: 2 all of it, 1 its stats, but one is under the grade you'd lock it from, 0 not that roll (or you want a rating, not a roll)."""
    if not isinstance(want, Wish) or not want.fit([x["stat"] for x in r["pos"]], next((x["stat"] for x in r["neg"]), None)):
        return 0
    return 1 if {s for s, _good in too_low(r, least)} & {x["stat"] for x in want.wanted(r)} else 2


NEARER = 0.95                                            # so much less Kuva to go counts as closer


def better_for(want, least, old, new, goals):
    """better, but the roll you want goes before the rating (d, Dec 26: "Target stats should override everything"): the one that is it, then the one with the better grades on it,
    and when neither is, a Good or better one, else the one with less Kuva to go (c). None while that's being worked out. goals: the Goal of the old and of the new one, None without one yet."""
    a, b = on_target(want, old, least), on_target(want, new, least)
    if a != b:
        return ("new" if b > a else "old"), "better grades on your target stats" if a and b else "it matches your target roll"
    if a:
        good = [sum(map(how_good, stats)) / max(1, len(stats)) for stats in (want.wanted(old), want.wanted(new))]
        if abs(good[0] - good[1]) > 0.01:
            return ("new" if good[1] > good[0] else "old"), "better grades on your target stats"
    elif isinstance(want, Wish) and (old["rate"] == new["rate"] or not {old["rate"], new["rate"]} & set(core.RIVEN_RANKS[:3])):
        if None in goals:
            return None
        left = [here["kuva"] or 0 if here else math.inf for here in (goal.on(r) for goal, r in zip(goals, (old, new)))]
        if min(left) < NEARER * max(left):
            return ("new" if left[1] < left[0] else "old"), "less Kuva to go to your target roll"
    return better(old, new)


# ---------- the odds
# 36,000 unrolled rivens that likely sold (Nov 12 to Dec 23, 2026) had each of the four shapes about as often, and each stat too: 2 or 3 different positives, then a
# negative out of what's left. DE doesn't say so anywhere.

SHAPES = ((2, 0), (2, 1), (3, 0), (3, 1))
_ELEMENTS = ("Heat", "Cold", "Electricity", "Toxin")
_ALWAYS = {                                              # what every riven of that kind can have, as core names stats
    "gun": ("Damage", "Multishot", "Crit Chance", "Crit Damage", "Status Chance", "Status Duration", "Fire Rate", "Reload Speed", "Magazine", "Ammo Max", "Recoil", "Zoom",
            "Punch Through", "Corpus", "Grineer", "Infested", "Impact", "Puncture", "Slash", "Projectile Speed", *_ELEMENTS),
    "melee": ("Damage", "Crit Chance", "Crit Damage", "Status Chance", "Status Duration", "Attack Speed", "Range", "Corpus", "Grineer", "Infested", "Impact", "Puncture",
              "Slash", "Heavy Attack Efficiency", "Initial Combo", "Extra Combo Chance", "Combo Duration", "Slide Crit Chance", "Finisher Damage", *_ELEMENTS)}
_NEVER_BAD = {"gun": {"Punch Through", *_ELEMENTS}, "melee": {"Damage", "Initial Combo", "Extra Combo Chance", *_ELEMENTS}}
_ONLY_BAD = {"gun": (), "melee": ("Chance to Gain Combo",)}
_MISSING = 4                                             # a stat should have shown up this often among a weapon's sales and never did: the weapon can't have it


def pool(weapon, kind):
    """(the positives, the negatives) a riven for this weapon can roll. Not every weapon can have all of its kind's (no zoom on one, no slash on another): the ones that
    never show up in its past sales are left out, if there are enough of those to tell."""
    side = "melee" if kind in ("Melee", "Zaw") else "gun"
    seen, positives = set(), 0
    for _day, _plat, rolls, pos, neg in core._sales_of(weapon):
        seen.update("Attack Speed" if side == "melee" and s == "Fire Rate" else s for s in (*pos, *neg))
        positives += 0 if rolls else len(pos)            # (among rolled ones the good stats are far more common)
    every = _ALWAYS[side]
    enough = positives / len(every) >= _MISSING
    good = [s for s in every if s in seen or not enough]
    return good, [s for s in good if s not in _NEVER_BAD[side]] + list(_ONLY_BAD[side])


def never_on(weapon, kind):
    """The stats its kind of riven has, but this weapon doesn't (pool)."""
    good = pool(weapon, kind)[0]
    return [s for s in _ALWAYS["melee" if kind in ("Melee", "Zaw") else "gun"] if s not in good]


# Splices: a Riven Splicer makes two of a riven's stats into one that never rolls (Update 44.1; the wiki's Riven Mods page). The new one is always a positive and as good as the
# better one of the two, and a random stat takes the other's place, a negative if one of the two was one. One a riven. Rerolls leave it alone: that's no lock, so the Kuva
# stays the same and one more stat can be locked, and like with a lock the riven keeps its shape.
_SPLICES = {
    "all": {"Blast": (("Heat", "Cold"),), "Corrosive": (("Electricity", "Toxin"),), "Gas": (("Heat", "Toxin"),), "Magnetic": (("Cold", "Electricity"),),
            "Radiation": (("Heat", "Electricity"),), "Viral": (("Cold", "Toxin"),), "Orokin": (("Corpus", "Grineer"),), "Techrot": (("Corpus", "Infested"),),
            "Scaldra": (("Grineer", "Infested"),), "Status Damage": (("Damage", "Status Chance"),)},
    "gun": {"Weak Point Damage": (("Damage", "Zoom"), ("Damage", "Multishot")), "Weak Point Crit Chance": (("Crit Chance", "Zoom"), ("Crit Chance", "Multishot")),
            "Ammo Efficiency": (("Magazine", "Reload Speed"), ("Recoil", "Ammo Max")), "Holstered Reload/s": (("Ammo Max", "Reload Speed"), ("Ammo Max", "Magazine"))},
    "melee": {"Heavy Attack Damage": (("Heavy Attack Efficiency", "Extra Combo Chance"),), "Heavy Wind Up Speed": (("Heavy Attack Efficiency", "Combo Duration"),),
              "Parry Angle": (("Attack Speed", "Range"),), "Slam Damage": (("Damage", "Attack Speed"),)}}
SPLICED = frozenset(stat for table in _SPLICES.values() for stat in table)


def splices(kind):
    """{a spliced stat a riven of that kind can have: the pairs of stats that make it}"""
    return {**_SPLICES["all"], **_SPLICES["melee" if kind in ("Melee", "Zaw") else "gun"]}


class Wish:
    """A roll you want. pos: for each of up to 3 positives the stats that are fine there ([] = any). neg: the same for the negative ([] = whatever, also none at all), with
    HARMLESS and NO_NEG among them. harmless: the stats HARMLESS stands for (core.riven_harmless). shape: the only one of SHAPES that's fine, None = any."""
    HARMLESS, NO_NEG = "Any harmless one", "No negative"

    def __init__(self, pos, neg=(), harmless=(), shape=None):
        self.shape, self.slots = shape, tuple(frozenset(slot) for slot in pos if slot)
        self.neg, self.harmless = frozenset(neg), frozenset(harmless) if self.HARMLESS in neg else frozenset()
        self.splice = next((s for slot in self.slots if len(slot) == 1 for s in slot if s in SPLICED), "")      # the stat of it that has to be spliced, if any

    def key(self):
        return tuple(sorted(tuple(sorted(slot)) for slot in self.slots)), tuple(sorted(self.neg)), tuple(sorted(self.harmless)), self.shape or ()

    def __eq__(self, other):
        return isinstance(other, Wish) and self.key() == other.key()

    def __hash__(self):
        return hash(self.key())

    def pos_fit(self, pos):
        """Is there another one of these positives for every slot?"""
        return len(pos) >= len(self.slots) and any(all(s in slot for s, slot in zip(order, self.slots)) for order in itertools.permutations(pos, len(self.slots)))

    def neg_fit(self, neg):
        """neg: a stat, None without a negative."""
        return not self.neg or (self.NO_NEG in self.neg if neg is None else neg in self.neg or neg in self.harmless or "Anything" in self.harmless)

    def fit(self, pos, neg):
        return self.shape in (None, (len(pos), int(neg is not None))) and self.neg_fit(neg) and self.pos_fit(pos)

    def can_be(self, shape):
        """Is there a riven of that shape with all of it?"""
        return shape[0] >= len(self.slots) and (self.neg != {self.NO_NEG} if shape[1] else self.neg_fit(None))

    def wanted(self, r):
        """The positives of a riven that are what you want there, one for every slot (not the ones that can be anything), the best ones if there's a choice. [] when it doesn't fit."""
        ways = [order for order in itertools.permutations(r["pos"], len(self.slots)) if all(x["stat"] in slot for x, slot in zip(order, self.slots))]
        return list(max(ways, key=lambda order: sorted(map(how_good, order)), default=()))


class Rated(str):
    """A rating you want (one of core.RIVEN_RANKS), on a riven of that shape."""
    shape = None

    def __new__(cls, rating, shape):
        self = super().__new__(cls, rating)
        self.shape = shape
        return self


def god_roll(weapon, kind, sheet):
    """The very best roll for a weapon: (the best stats for each of its 3 spots, does it take a splice), or None without one. That's what traders call a god roll, and less than
    core.RIVEN_RANKS' God, which any roll of the sheet can be. d, Dec 31: "the likely sold prices look like good rolls, not god rolls". So: the first roll of the sheet with 3 spots, only
    the first stats of each spot. Those that take a splice are left out of a spot that has others."""
    best = lambda slot: next((some for step in slot if (some := [s for s, _ in step if s not in ("Nothing", "Anything")])), [])
    rolls = [[best(slot) for slot in r["pos"][:3]] for r in core.sheet_rolls(weapon, kind, sheet or {})]
    slots = next((r for r in rolls if len(r) == 3 and all(r)), None)
    if slots is None:
        return None
    good = set(pool(weapon, kind)[0])
    can = [[s for s in slot if s in good] for slot in slots]
    return (can, False) if all(can) else (slots, True)


COSTS = 1                 # another number: all of them are worked out again


def costs_key(weapon, kind, sheet):
    """Changes with everything roll_costs goes by."""
    builds = [[r["pos"], r["gain"]] for b in core.riven_builds(weapon, (), sheet) if b.get("general") for r in b["rolls"]]
    spliced = (god_roll(weapon, kind, sheet) or (None, False))[1]                # (counted since Jan 1: only those are worked out again)
    return hashlib.md5(repr((COSTS + spliced, kind, core.sheet_rolls(weapon, kind, sheet or {}), core.my_rolls(weapon, sheet), sorted(core.my_negs(weapon, sheet)), builds, pool(weapon, kind))).encode()).hexdigest()


def one_splice(slots):
    """The ways to get a roll with one spliced stat, as there's only one on a riven: the stats for each spot, once for each splice that will do. d, Jan 1: "for spliced rivens, the
    spliced stat is auto locked, and you can lock 1 more stat"."""
    plain = [[s for s in slot if s not in SPLICED] for slot in slots]
    return [[*plain[:i], [s], *plain[i + 1:]] for i, slot in enumerate(slots) for s in slot if s in SPLICED and all(plain[:i] + plain[i + 1:])]


def roll_costs(weapon, kind, sheet):
    """What it takes to roll one of a weapon's rivens: {"kuva": for one rated Good or better, on average with the cheapest locks, "rolls", "god_roll": the best stats for each spot (None: not
    known), "splice": does that take one, "god_kuva", "god_rolls": with the splice on the way, if it takes one (Plan)}. Takes a moment."""
    odds = Odds(weapon, kind, sheet)
    out = {"kuva": None, "rolls": None, "god_roll": None, "splice": False, "god_kuva": None, "god_rolls": None}

    def way(want):
        if odds.chance(want) <= 0:
            return None, None
        free = next(x for x in odds.locks(want) if not x["lock"])
        return (round(free["way"]), round(free["way_rolls"])) if free["way"] else (None, None)
    out["kuva"], out["rolls"] = way(Rated("Good", None))
    if god := god_roll(weapon, kind, sheet):
        out["god_roll"], out["splice"] = god
        wish = lambda slots: Wish(slots, [Wish.HARMLESS], core.riven_harmless(weapon, kind, sheet), (3, 1))
        if not out["splice"]:
            out["god_kuva"], out["god_rolls"] = way(wish(god[0]))
        else:
            plans = [plan for slots in one_splice(god[0]) if (plan := Plan(odds, wish(slots))).all]
            if best := min(plans, key=lambda plan: plan.all, default=None):
                out["god_kuva"], out["god_rolls"] = round(best.all), round(sum(best.rolls.values()))
    return out


def only_shape(want):
    """The one shape what you want can have, None when there are more."""
    can = [shape for shape in SHAPES if want.can_be(shape)] if isinstance(want, Wish) else ()
    return getattr(want, "shape", None) or (can[0] if len(can) == 1 else None)


_WISH_NEG = {**dict.fromkeys(("any harmless one", "any harmless", "harmless one", "harmless neg", "harmless"), Wish.HARMLESS),
             **dict.fromkeys(("no negative", "no neg", "nothing", "none"), Wish.NO_NEG)}
_WISH_ANY = ("anything", "any", "x", "?")
_WISH_ALSO = {"corro": "Corrosive", "rad": "Radiation", "rs": "Reload Speed", "ps": "Projectile Speed", "eff": "Heavy Attack Efficiency", "mag": "Magazine",       # (beside what people write in chat)
              **{word: stat for stat, words in {
                  "Crit Damage": ("crit dmg", "critdmg", "cdmg", "critd"), "Crit Chance": ("cchance", "critc"), "Status Chance": ("schance",), "Status Duration": ("status dur", "sdur"),
                  "Status Damage": ("status dmg",), "Fire Rate": ("rof",), "Attack Speed": ("attack spd", "atk speed", "atk spd", "atkspd", "aspd"), "Reload Speed": ("reload spd",),
                  "Magazine": ("mag cap", "mag size", "mag capacity"), "Ammo Max": ("max ammo",), "Ammo Efficiency": ("ammo eff",), "Projectile Speed": ("proj speed", "proj"),
                  "Punch Through": ("punch thru",), "Damage": ("base damage", "base dmg"), "Corrosive": ("corr",), "Toxin": ("toxic",), "Infested": ("infest", "dmg to infested"),
                  "Corpus": ("dmg to corpus",), "Grineer": ("dmg to grineer",), "Weak Point Crit Chance": ("wpcc", "wp cc", "wp crit", "weak point crit", "weakpoint crit"),
                  "Weak Point Damage": ("wp dmg", "wp damage", "weakpoint dmg", "weak point dmg"), "Heavy Attack Efficiency": ("heavy eff", "heavy attack eff", "hae"),
                  "Heavy Attack Damage": ("heavy dmg", "heavy damage", "heavy attack dmg"), "Finisher Damage": ("finisher dmg", "fin dmg"), "Slam Damage": ("slam dmg",),
                  "Slide Crit Chance": ("slide crit", "slide cc"), "Combo Duration": ("combo dur",), "Initial Combo": ("init combo",)}.items() for word in words}}
_WISH_H = ("h", "harm")                                  # harmless, but only behind a minus: "h" alone could be heat. d, Jan 1: "-h = -harmless"


def read_pick(text, weapon, kind):
    """The roll a build's makers highlight, typed the way people write it: 'ms, elec, sdmg, -ammo' -> ({"pos": [stats for a spot], "neg": stats}, ""), (None, "") for nothing, or
    (None, what's wrong with it)."""
    if not text.strip():
        return None, ""
    wish, wrong = read_wish(text, weapon, kind, unsaid=())
    pos = [slot for slot in wish["pos"] if slot] if wish else []
    if wrong or len(pos) < 2:
        return None, wrong or "A roll has 2 or 3 positives."
    return {"pos": pos, "neg": [s for s in wish["neg"] if s not in (Wish.HARMLESS, Wish.NO_NEG)]}, ""


def wish_text(wish):
    """A roll you picked, {"pos": [stats, ...], "neg": stats}, on one line: 'ms, fr, sc/sd/cd, -harmless'. read_wish takes it back."""
    short = lambda s: {Wish.HARMLESS: "harmless", Wish.NO_NEG: "none"}.get(s) or core.riven_short(s).lower()
    pos = ["/".join(map(short, slot)) for slot in wish["pos"] if slot]
    return ", ".join(pos + ["-" + ("/".join(map(short, wish["neg"])) or "any")] * bool(pos or wish["neg"]))


def can_splice(weapon, kind):
    """The spliced stats a riven for that weapon can get: the ones it can roll both halves of."""
    good, bad = pool(weapon, kind)
    return [stat for stat, pairs in splices(kind).items() if any(a in good and b in (*good, *bad) or b in good and a in bad for a, b in pairs)]


def read_wish(text, weapon, kind, unsaid=(Wish.HARMLESS,)):
    """
    The roll you typed, the way people write it in chat: 'ms, fr, sc/sd/cd, -harmless'. / or > = any of these, x = anything, what's after a minus is the negative. -> (the roll as
    wish_text takes it, ""), or (None, what's wrong with it). One of the positives can be a spliced stat, like gas.
    unsaid: the negative when there are only positives. d, Dec 26: "If someone only types positives you can assume harmless neg. Nobody uses rivens without neg".
    """
    (good, bad), spliced = pool(weapon, kind), can_splice(weapon, kind)
    names = core._riven_said_names(kind)
    names = {**names, **{k: v for k, v in _WISH_ALSO.items() if v in (*good, *bad, *spliced)}, **{core.riven_short(s).lower(): s for s in (*good, *bad, *spliced)}, **{s.lower(): s for s in spliced}}
    words = "|".join(re.escape(w) for w in sorted({*names, *_WISH_NEG, *_WISH_ANY}, key=len, reverse=True))
    slots, neg, down, same = [], [], False, False
    for m in re.finditer(rf"(?P<word>(?<![a-z])(?:{words})(?![a-z]))|(?P<same>[/>|]|\bor\b)|(?P<down>-|\bwithout\b|\bw/o\b)|(?P<gap>[\s,+&]+|\band\b)|(?P<what>[^\s,/>+-]+)",
                         text.lower().replace("\u2212", "-").replace("\u2013", "-")):
        word = m["word"] or ("harmless" if down and m["what"] in _WISH_H else None)
        if m["what"] and not word:
            return None, f"Don't know \u201c{m['what']}\u201d."
        if m["same"] or m["down"]:
            same, down = bool(m["same"]), down or bool(m["down"])
        if not word:
            continue
        stat = "" if word in _WISH_ANY else _WISH_NEG.get(word) or names[word]                  # ("" = anything)
        if down and stat and stat not in bad and _WISH_ALSO.get(word) in bad:          # (-mag: Magnetic can't be a negative, Magazine can)
            stat = _WISH_ALSO[word]
        if down or word in _WISH_NEG:                    # (harmless and no neg are clear without a minus)
            if stat and stat not in (*bad, Wish.HARMLESS, Wish.NO_NEG):
                return None, f"{stat} can't be the negative on {weapon}."
            neg += [stat] if stat not in neg else []
        elif stat and stat not in (*good, *spliced):
            return None, f"{weapon} can't roll {stat}."
        elif same and slots:
            slots[-1] += [stat] if stat not in slots[-1] else []
        else:
            slots.append([stat])
        same = False
    neg = [] if "" in neg else neg or list(unsaid if slots else ())
    slots = [[] if "" in slot else slot for slot in slots]                                      # (this one or anything = anything)
    if len(slots) > 3:
        return None, "A riven has 3 positives at most."
    alone = [slot[0] for slot in slots if len(slot) == 1]
    twice = next((stat for stat in alone if alone.count(stat) > 1), None)
    if twice:
        return None, f"{twice} is in there twice."
    some = [stat for slot in slots for stat in slot if stat in SPLICED]
    if len(some) > 1:
        return None, "A riven can only have one spliced stat."
    if some and [some[0]] not in slots:
        return None, f"{some[0]} is a splice, so it can't be one of a few. Give it its own spot."
    slots = [slot for slot in slots if slot]
    return {"pos": slots + [[] for _ in range(3 - len(slots))], "neg": neg}, ""


class Odds:
    """How likely a roll with a weapon's riven is any good: each rating's chance, for every shape and every stat you could lock."""

    def __init__(self, weapon, kind, sheet):
        self.weapon, self.kind, self.sheet = weapon, kind, sheet
        self.good, self.bad = pool(weapon, kind)
        rolls = core.sheet_rolls(weapon, kind, sheet or {})
        named = {s for r in rolls for slot in [*r["pos"], r["neg"]] for step in slot for s, _ in step} | set(core.my_negs(weapon, sheet))
        named |= {s for r in core.my_rolls(weapon, sheet) for s in (*r["pos"], *r["neg"])}
        named |= {s for b in core.riven_builds(weapon, (), sheet) if b.get("general") for r in b["rolls"] for s in r["pos"]}
        self.named, self._known = named, {}

    @staticmethod
    def _sort(stat):
        """Stats no list says anything about are only rated by these two things, so one stands for all of its sort."""
        return stat in core._RIVEN_FILLER, stat in core.RIVEN_FINE_NEG

    def rank(self, pos, neg):
        """The rating of a roll (its place in core.RIVEN_RANKS), worked out once for all that are alike."""
        key, used = [], {}
        for s in sorted(pos):
            if s in self.named:
                key.append(s)
            else:
                sort = self._sort(s)
                used[sort] = used.get(sort, 0) + 1
                key.append((sort, used[sort]))
        bad = neg if neg is None or neg in self.named else ("neg", self._sort(neg))
        key = frozenset(key), bad
        if key not in self._known:
            rate = core.rate_riven(self.weapon, self.kind, list(pos), [neg] if neg else [], self.sheet)["rank"]
            self._known[key] = core.RIVEN_RANKS.index(rate) if rate in core.RIVEN_RANKS else len(core.RIVEN_RANKS)
        return self._known[key]

    def _draws(self, shape, lock, splice):
        """(the positives that stay, the negative that does, what the other positives are drawn from, how many) for a roll of that shape. None: there's no such roll."""
        keep, good = lock or (None, True)
        stay = tuple(s for s in (splice, keep if good else None) if s)
        if keep and not good and not shape[1] or len(stay) > shape[0]:
            return None
        return stay, None if good else keep, [s for s in self.good if s not in stay and s != keep], shape[0] - len(stay)

    def table(self, shape, lock=None, splice=None):
        """{rating (its place in RIVEN_RANKS): how likely one roll of that shape is it}. lock: (stat, True for a positive) that stays, splice: the spliced stat on it."""
        got, out = self._draws(shape, lock, splice), {}
        if got is None:
            return out
        stay, bad, rest, draw = got
        sets = math.comb(len(rest), draw)
        for drawn in itertools.combinations(rest, draw):
            pos = (*stay, *drawn)
            bads = [None] if not shape[1] else [bad] if bad else [s for s in self.bad if s not in pos]
            for neg in bads:
                rank = self.rank(pos, neg)
                out[rank] = out.get(rank, 0) + 1 / sets / len(bads)
        return out

    def _wished(self, wish, shape, lock=None, splice=None):
        """How likely one roll of that shape is what you want."""
        got, hit = self._draws(shape, lock, splice), 0
        if got is None or shape[0] < len(wish.slots) or not shape[1] and not wish.neg_fit(None) or got[1] and not wish.neg_fit(got[1]):
            return 0
        stay, bad, rest, draw = got
        for drawn in itertools.combinations(rest, draw):
            pos = (*stay, *drawn)
            if wish.pos_fit(pos):
                bads = [s for s in self.bad if s not in pos] if shape[1] and not bad else []
                hit += sum(map(wish.neg_fit, bads)) / len(bads) if bads else 1
        return hit / math.comb(len(rest), draw)

    def chance(self, want, shape=None, lock=None, splice=None):
        """How likely one roll is what you want: rated that (one of core.RIVEN_RANKS) or better, or a Wish. shape None: any, as when nothing is locked."""
        shapes = [shape] if shape else SHAPES
        fine = [s for s in shapes if getattr(want, "shape", None) in (None, s)]
        if isinstance(want, Wish):
            return sum(self._wished(want, s, lock, splice) for s in fine) / len(shapes)
        top = core.RIVEN_RANKS.index(want)
        return sum(sum(p for rank, p in self.table(s, lock, splice).items() if rank <= top) for s in fine) / len(shapes)

    def locks(self, want, shape=None, stats=None, splice=None, least=0.0):
        """
        What each lock does for the odds: [{"lock": (stat, is it a positive) or None, "shape", "chance", "rolls": on average until it's what you want, "kuva", "worth": is it
        one to lock on the way (way)}], the least Kuva first. A lock also keeps the shape. want: as in chance. shape, stats [(stat, is it a positive)]: only for a
        riven like that, else every shape and stat. splice: (the spliced stat on your riven, its shape), both stay whatever you lock. The one without a lock also has "way": the
        Kuva it takes with locks on the way, and "way_rolls", and "hold": {(a lock that only keeps the shape, that shape): the Kuva from there on} (holds). least: how good a positive has to be before you'd lock it on the way, 0 to 1 like core.riven_zones.
        """
        spliced, every = splice[0] if splice else None, shape is None and stats is None
        shape = splice[1] if splice else shape
        free = {"lock": None, "shape": shape if splice else None, "chance": self.chance(want, shape if splice else None, None, spliced)}
        out = [free]
        for s in [shape] if shape else SHAPES:
            for lock in stats if stats is not None else [(x, True) for x in self.good] + [(x, False) for x in self.bad if s[1]]:
                if lock[0] in (self.good if lock[1] else self.bad):                                      # (a stat that can't come up anymore: not known)
                    out.append({"lock": lock, "shape": s, "chance": self.chance(want, s, lock, spliced)})
        for x in out:
            x["rolls"] = 1 / x["chance"] if x["chance"] > 1e-9 else None
            x["kuva"] = x["rolls"] * KUVA_MOST * (LOCKED if x["lock"] else 1) if x["rolls"] else None
        costs = {(x["lock"], x["shape"]): x["kuva"] for x in out if x["lock"] and x["kuva"]}
        free["hold"] = self.holds(want, costs, least) if every and not splice and free["chance"] else {}
        free["way"], free["way_rolls"] = self.way(want, costs, splice, least, free["hold"]) if every else (free["kuva"], free["rolls"])
        for x in out:
            x["worth"] = bool(x["lock"] and x["kuva"] and x["chance"] < 0.999 and (free["way"] is None or x["kuva"] < free["way"]))     # (else you have it already)
        return sorted(out, key=lambda x: (x["kuva"] is None, x["kuva"] or 0))

    def holds(self, want, costs, least=0.0):
        """
        The locks that only keep the shape, when what you want has to be one: {(lock, shape): the Kuva it takes from there on, going over to a better lock once there's one}.
        d, Dec 28: "this is saying nothing to lock, even though I want a 3p1n in the end. It should tell me to lock something to keep it a 3p1n". Mostly that's the
        negative: all the positives can still change then.
        """
        shape = only_shape(want)
        if shape is None:
            return {}
        locks = [(s, False) for s in self.bad] * shape[1] + [(s, True) for s in self.good]
        got = {(lock, shape): self.way(want, costs, least=least, keep=(lock, shape))[0] for lock in locks}
        return {key: kuva for key, kuva in got.items() if kuva and kuva < costs.get(key, math.inf) * 0.999}                     # (the others are worth it by themselves)

    def way(self, want, costs, splice=None, least=0.0, holds=(), keep=None):
        """
        (the Kuva it takes on average the cheapest way, how many rolls): roll without a lock until it's there, or until there's a stat that's worth locking, and go on with that
        one locked. costs: {((stat, is it a positive), shape): the Kuva from there on}. (None, None): it never happens. splice, least: as in locks. holds: like costs, for
        locks that only keep the shape. keep: (lock, shape), one of those: that stays until there's a better one.
        """
        done, ends = 0, {}                               # how likely one roll is what you want, {the best lock's cost: how likely a roll has it}
        top = None if isinstance(want, Wish) else core.RIVEN_RANKS.index(want)
        stay, shapes, only, (held, positive) = splice[:1] if splice else (), [splice[1]] if splice else [keep[1]] if keep else SHAPES, getattr(want, "shape", None), keep[0] if keep else ("", False)
        stay, pool_, price = (held,) if positive else stay, [s for s in self.good if s != held], KUVA_MOST * (LOCKED if keep else 1)
        for shape in shapes:
            many, has_bad = shape[0] - len(stay), shape[1]
            each = 1 / len(shapes) / math.comb(len(pool_), many)
            good, bad = ({s: costs[(s, way), shape] for s in stats if ((s, way), shape) in costs} for stats, way in ((self.good, True), (self.bad, False)))
            hold = {lock: kuva for (lock, to), kuva in dict(holds).items() if to == shape}
            for drawn in itertools.combinations(pool_, many):
                pos = (*stay, *drawn)
                bads = [held] if keep and not positive else [s for s in self.bad if s not in pos] if has_bad else [None]
                right = only in (None, shape)
                some, fits = sorted(good[s] for s in drawn if s in good), right and top is None and want.pos_fit(pos)
                holding = min((hold[s, True] for s in pos if (s, True) in hold), default=math.inf) if hold else math.inf
                for neg in bads:
                    if (fits and want.neg_fit(neg)) if top is None else right and self.rank(pos, neg) <= top:
                        done += each / len(bads)
                    else:                                # (a positive only counts when it rolled good enough: the best one that did. A negative always does)
                        left, last = each / len(bads), min(bad.get(neg, math.inf), hold.get((neg, False), math.inf), holding)
                        for cost in some:
                            if cost >= last or left < 1e-15:
                                break
                            ends[cost] = ends.get(cost, 0) + left * (1 - least)
                            left *= least
                        if last < math.inf and left > 1e-15:
                            ends[last] = ends.get(last, 0) + left
        spent, sure, rolls = price, done, 1
        for cost in sorted(ends):
            if sure and cost >= spent / sure:            # (from here on it's cheaper to roll again)
                break
            spent, sure, rolls = spent + ends[cost] * cost, sure + ends[cost], rolls + ends[cost] * cost / (KUVA_MOST * LOCKED)
        return (spent / sure, rolls / sure) if sure > 1e-9 else (None, None)


class Plan:
    """
    The cheapest way to a roll with a splice, from any riven for the weapon: roll until it has one of the two stats, lock that one, roll until the other one is there too, splice
    them, then roll the rest. d, Dec 26: "add 1, 2, 3", 2 being a plan for splices.

    A lock here is (stat, is it a positive, is it good enough), with None for a stat the splice isn't made of: that one's only good for keeping the shape. least: how good the
    splice has to be, 0 to 1 like core.riven_zones. It gets the better one of the two, so one that's good enough will do. lock: the same for a positive you lock once it's spliced.
    """
    FREE, HOLD, HALF, LAST = "free", "hold", "half", "last"                  # rolling without a lock, with one that keeps the shape, with half of the splice, with the splice
    SPLICE = "splice"

    def __init__(self, odds, wish, least=0.0, lock=0.0):
        self.odds, self.wish, self.stat, self.least, self.lock = odds, wish, wish.splice, least, lock
        can = lambda a, b: a in odds.good and b in (*odds.good, *odds.bad) or b in odds.good and a in odds.bad
        self.pairs = [pair for pair in splices(odds.kind).get(self.stat, ()) if can(*pair)]
        self.parts = list(dict.fromkeys(s for pair in self.pairs for s in pair))
        self.rows = {shape: odds.locks(wish, splice=(self.stat, shape), least=lock) for shape in SHAPES} if self.pairs else {}          # what to lock once it's spliced
        self.kuva, self.count, self.next = {}, {}, {}    # of each (lock, shape): the Kuva from there on, {which part of the way: rolls}, {the next (lock, shape): how likely}
        for shape, rows in self.rows.items():
            free = next(x for x in rows if not x["lock"])
            if free["way"]:
                there = free["chance"] > 0.999           # (with the splice you have it all)
                self.kuva[self.SPLICE, shape], self.count[self.SPLICE, shape] = (0, {}) if there else (free["way"], {self.LAST: free["way_rolls"]})
                self._solve(shape)
        got = self._stop({(items, shape): p / len(SHAPES) for shape in SHAPES for items, p in self._has(shape).items()}, KUVA_MOST, self.FREE) if self.kuva else None
        self.all, self.rolls, self.first = got or (None, {}, {})                                    # the Kuva from nothing, {part of the way: rolls}, what it stops for first

    def _has(self, shape, lock=None):
        """{the locks one roll of that shape gives you (a frozenset): how likely}. lock: what stays."""
        odds, (stat, good, _sure) = self.odds, lock or (None, True, False)
        parts = [s for s in self.parts if s in odds.good and s != stat]
        others = [s for s in odds.good if s not in self.parts][bool(lock and stat is None):]
        bads, twice = set(odds.bad), sum(s in odds.bad for s in others)
        draw, out = shape[0] - bool(lock and good), {}
        for k in range(min(draw, len(parts)) + 1):
            for got in itertools.combinations(parts, k):
                more = draw - k                          # so many of the others, n of them ones that could be the negative
                for n in range(more + 1):
                    p = math.comb(twice, n) * math.comb(len(others) - twice, more - n) / math.comb(len(parts) + len(others), draw)
                    if not p:
                        continue
                    have = [(s, True) for s in got] + [(None, True)] * bool(more)
                    if not shape[1] or lock and not good:
                        self._graded(out, have, p, lock)
                        continue
                    left = len(bads) - n - sum(s in bads for s in (*got, stat))
                    can = [s for s in self.parts if s in bads and s not in got and s != stat]
                    for s in can:
                        self._graded(out, have + [(s, False)], p / left, lock)
                    if left > len(can):
                        self._graded(out, have + [(None, False)], p * (left - len(can)) / left, lock)
        return out

    def _graded(self, out, have, p, lock):
        """Adds a roll to out, each half of the splice once for good enough and once for not."""
        halves, rest = [x for x in have if x[0]], [(*x, False) for x in have if not x[0]] + [lock] * bool(lock)
        for sure in itertools.product((True, False) if self.least > 0 else (True,), repeat=len(halves)):
            key = frozenset([(*x, ok) for x, ok in zip(halves, sure)] + rest)
            out[key] = out.get(key, 0) + p * math.prod(1 - self.least if ok else self.least for ok in sure)

    def _ready(self, items):
        """Can those be spliced, and is it good enough?"""
        on = {s: max(ok for x, _good, ok in items if x == s) for s, _good, _ok in items if s}
        return any(a in on and b in on and (on[a] or on[b]) for a, b in self.pairs)

    def _stop(self, chances, price, part):
        """(the Kuva it takes, {part of the way: rolls}, {the next (lock, shape): how likely}) when you roll until there's something that's worth going on with. chances:
        {(what a roll has, its shape): how likely}. None: there never is."""
        ways = {}
        for (items, shape), p in chances.items():
            can = [(self.SPLICE, shape)] if self._ready(items) else [(x, shape) for x in items]
            best = min((self.kuva[x], str(x), x) for x in can if x in self.kuva) if any(x in self.kuva for x in can) else None
            if best:
                ways[best] = ways.get(best, 0) + p
        spent, sure, taken = price, 0, {}
        for cost, _name, step in sorted(ways):
            if sure and cost >= spent / sure:
                break
            spent, sure, taken[step] = spent + ways[cost, _name, step] * cost, sure + ways[cost, _name, step], ways[cost, _name, step]
        if sure < 1e-12:
            return None
        count = {part: 1 / sure}
        for step, p in taken.items():
            for name, n in self.count[step].items():
                count[name] = count.get(name, 0) + n * p / sure
        return spent / sure, count, {step: p / sure for step, p in taken.items()}

    def on(self, r):
        """
        What to do with a riven (a row like core.check_riven's) to get there: {"do": "last" (the splice is on it), "splice" (both halves are), "lock" or "roll", "lock": (stat,
        is it a positive) or None, "kuva": from here on, "at": where on the way that is}. None: there's no way.
        """
        if self.all is None:
            return None
        shape, some = (len(r["pos"]), len(r["neg"])), {True: {x["stat"]: how_good(x) for x in r["pos"]}, False: {x["stat"]: 1 - how_good(x) for x in r["neg"]}}      # (raw: big = good)
        here = [{"do": "roll", "lock": None, "kuva": self.all, "at": None}]
        if self.stat in some[True]:
            stats = {(s, good) for good, on in some.items() for s in on} - too_low(r, self.lock)
            rows = [x for x in self.rows[shape] if x["kuva"] and x["chance"] < 0.999 and x["lock"] in stats]
            here += [{"do": "last", "lock": x["lock"], "kuva": x["kuva"], "at": (self.SPLICE, shape)} for x in rows]
            if (self.SPLICE, shape) in self.kuva:
                here.append({"do": "last", "lock": None, "kuva": self.kuva[self.SPLICE, shape], "at": (self.SPLICE, shape)})
        else:
            items = frozenset((s if s in self.parts else None, good, s in self.parts and raw >= self.least) for good, on in some.items() for s, raw in on.items() if s not in SPLICED)
            if self._ready(items) and (self.SPLICE, shape) in self.kuva and not SPLICED & set(some[True]):        # (one splice a riven: another one has to go first)
                here.append({"do": "splice", "lock": None, "kuva": self.kuva[self.SPLICE, shape], "at": (self.SPLICE, shape)})
            for item in items:
                if (item, shape) in self.kuva:
                    stat = item[0] or next(s for s in some[item[1]] if s not in (*self.parts, *SPLICED))
                    here.append({"do": "lock", "lock": (stat, item[1]), "kuva": self.kuva[item, shape], "at": (item, shape)})
        return min(here, key=lambda x: (x["kuva"], x["do"] != "splice"))

    def made_of(self):
        """'Heat + Toxin', 'Crit Chance + Zoom or Multishot', 'Magazine + Reload Speed, or Recoil + Ammo Max'."""
        both = set.intersection(*map(set, self.pairs)) if len(self.pairs) > 1 else ()
        if both:
            same = next(iter(both))
            return f"{same} + " + " or ".join(next(s for s in pair if s != same) for pair in self.pairs)
        return ", or ".join(" + ".join(pair) for pair in self.pairs)

    def steps(self, r=None):
        """The way there, a step at a time: [{"do": what, in words, "why": more about it, "rolls": how many on average (None: it takes none), "kuva"}]. r: from that riven on."""
        here = self.on(r) if r else {"do": "roll", "lock": None, "at": None, "kuva": self.all}
        if here is None or here["kuva"] is None:
            return []
        at, one_of = here["at"], lambda names: " or ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))
        count, out = dict(self.rolls if at is None else self.count[at]), []
        grade = next((g for g, low, _high in reversed(core.riven_zones()) if low <= self.least + 1e-9), "") if self.least > 0 else ""
        named = lambda steps: [s for s in self.parts if any(x[0] == s for (x, _shape) in steps if x != self.SPLICE)]
        picky = lambda steps: grade and all(x[2] for (x, _shape) in steps if x != self.SPLICE and x[0])          # (it only goes on with one that's good enough)
        better = f", {grade} or better" if grade and grade != "S" else f", {grade}" if grade else ""
        shapes = lambda steps: " or ".join(f"{p}p{n}n".replace("0n", "") for p, n in sorted({shape for _x, shape in steps}, reverse=True))
        hold = None
        if count.get(self.FREE):
            holds = [step for step in self.first if step[0] != self.SPLICE and not step[0][0]]
            if holds:
                hold = max(holds, key=self.first.get)
                out.append({"do": f"Roll until it's a {shapes(holds)}", "why": "Nothing locked", "part": self.FREE})
            else:
                out.append({"do": f"Roll until it has {one_of(named(self.first))}{better if picky(self.first) else ''}" + (f", on a {shapes(self.first)}" if len({s for _x, s in self.first}) < len(SHAPES) else ""), "why": "Nothing locked", "part": self.FREE})
        elif at and at[0] != self.SPLICE and not at[0][0]:
            hold = at
        if count.get(self.HOLD) and hold:
            nexts = {**self.next.get(hold, {}), **{k: v for step in self.next.get(hold, {}) if step[0] != self.SPLICE and not step[0][0] for k, v in self.next.get(step, {}).items()}}
            said = here["lock"] and ("the negative" if not here["lock"][1] else here["lock"][0]) or ("the negative" if hold[1][1] else "any stat")
            out.append({"do": f"Lock {said}, roll until it has {one_of(named(nexts))}{better if picky(nexts) else ''}", "why": f"The lock is only there so it stays a {shapes([hold])}", "part": self.HOLD})
        if count.get(self.HALF):
            first = here["do"] == "lock" and here["lock"][0] in self.parts
            mate = first and one_of([s for pair in self.pairs if here["lock"][0] in pair for s in pair if s != here["lock"][0]])
            out.append({"do": (f"Lock {here['lock'][0]}, roll until it has {mate} too" if first else "Lock that one" + " instead" * bool(count.get(self.HOLD)) + ", roll until it has the other half too")
                        + (f", one of them {better[2:]}" if grade else ""),
                        "why": ("The splice is as good as the better one. " if grade else "") + ("The other half can also be the negative"
                                if any(s in self.odds.bad for s in self.parts) else f"{self.stat} is {self.made_of()}"), "part": self.HALF})
        if here["do"] != "last":
            out.append({"do": f"Splice them into {self.stat}", "why": "Takes a Riven Splicer. A random stat takes the other spot", "part": None})
        ends = [shape for (x, shape) in self.kuva if x == self.SPLICE]
        shape = at[1] if at else max(ends, key=lambda s: sum(p for (_x, to), p in self.first.items() if to == s))
        lock = here["lock"] if here["do"] == "last" else None
        rest = [one_of(sorted(slot)) for slot in self.wish.slots if slot != {self.stat} and (not lock or slot != {lock[0]})]
        worth = list(dict.fromkeys(x["lock"][0] for x in self.rows[shape] if x["worth"] and x["lock"][1]))[:3]
        neg = "" if not self.wish.neg else "no negative" if self.wish.neg == {Wish.NO_NEG} else "a harmless negative" if Wish.HARMLESS in self.wish.neg else \
            f"{one_of(sorted(self.wish.neg - {Wish.NO_NEG}))} as the negative"
        want = " + ".join(filter(None, [*rest, neg if not lock or lock[1] else ""]))
        if count.get(self.LAST) or here["do"] == "last":
            out.append({"do": (f"Lock {lock[0] if lock[1] else 'the negative'} too, roll" if lock else "Roll") + f" until it has {want}",
                        "why": f"{self.stat} stays by itself" + (f". Lock {one_of(worth)} when it comes up" if worth and not lock else ""), "part": self.LAST})
        price = {self.FREE: KUVA_MOST, self.HOLD: KUVA_MOST * LOCKED, self.HALF: KUVA_MOST * LOCKED}
        for step in out:
            part = step.pop("part")
            step["rolls"] = count.get(part) if part else None
            step["kuva"] = None if part is None else step["rolls"] * price[part] if part in price else here["kuva"] - sum(price[k] * n for k, n in count.items() if k in price)
        if lock and out:
            step["rolls"] = step["kuva"] / (KUVA_MOST * LOCKED)
        return out

    def _solve(self, shape):
        """What it takes from every lock, the cheapest first: from there you only ever go on to a cheaper one."""
        some = [(s, good, ok) for s in self.parts for good in (True, False) if s in (self.odds.good if good else self.odds.bad) and (good or shape[1])
                for ok in ((True, False) if self.least > 0 else (True,))] + [(None, True, False)] + [(None, False, False)] * shape[1]
        rolls = {lock: {(items, shape): p for items, p in self._has(shape, lock).items()} for lock in some}
        while rolls:
            got = {lock: self._stop(chances, KUVA_MOST * LOCKED, self.HALF if lock[0] else self.HOLD) for lock, chances in rolls.items()}
            lock = min((lock for lock in got if got[lock]), key=lambda x: got[x][0], default=None)
            if lock is None:
                return
            self.kuva[lock, shape], self.count[lock, shape], self.next[lock, shape] = got[lock]
            del rolls[lock]


def how_good(stat):
    """How good a stat of a riven rolled, 0 to 1 like core.riven_zones. The middle of its grade when only that's known."""
    if stat.get("how") is not None:
        return stat["how"]
    return next(((low + high) / 2 for grade, low, high in core.riven_zones() if grade == stat.get("grade")), 0.5)


def too_low(r, least):
    """The positives of a riven that didn't roll good enough to lock, as Odds.locks names a lock. A lock keeps a stat as it is, and then you're stuck with it. A negative is always fine:
    which one it is matters, not how much. d, Dec 26: "there will need to be logic behind it", "what negatives are acceptable, what grades are needed"."""
    return {(x["stat"], True) for x in r["pos"] if how_good(x) < least - 1e-9 and x["stat"] not in SPLICED}


def spliced_on(r):
    """(the spliced stat on a riven, its shape), None without one."""
    return next(((x["stat"], (len(r["pos"]), len(r["neg"]))) for x in r["pos"] if x["stat"] in SPLICED), None)


class Goal:
    """What it takes to get what you want on a weapon: "rows" are Odds.locks', "plan" is there when it has to be spliced. want, splice: as Odds.locks takes them, least: as Plan does,
    lock: how good a positive has to be before you'd lock it."""
    KEEP = 1.05                                          # a lock that keeps the shape may cost so much more than rolling free: about the same is good enough (c)

    def __init__(self, odds, want, splice=None, least=0.0, lock=0.0):
        self.lock = lock
        self.plan = Plan(odds, want, least, lock) if isinstance(want, Wish) and want.splice else None
        self.splice, self.odds, self.want = splice, odds, want
        if self.plan is None:
            self.rows = odds.locks(want, splice=splice, least=lock)
        elif splice and splice[0] == want.splice:
            self.rows = self.plan.rows[splice[1]]
        else:                                            # (once it's spliced: on the shapes that can be it)
            self.rows = [x for (step, shape), _kuva in sorted(self.plan.kuva.items(), key=lambda x: x[1]) if step == Plan.SPLICE for x in self.plan.rows[shape]]
        free = next((x for x in self.rows if not x["lock"]), None)
        self.all = self.plan.all if self.plan else free and free["way"]                                 # the Kuva from nothing (with a splice on yours: from there)

    def done(self, r):
        """Is that riven what you want already?"""
        pos, neg = [x["stat"] for x in r["pos"]], next((x["stat"] for x in r["neg"]), None)
        return self.want.fit(pos, neg) if isinstance(self.want, Wish) else (
            getattr(self.want, "shape", None) in (None, (len(pos), len(r["neg"]))) and self.odds.rank(pos, neg) <= core.RIVEN_RANKS.index(self.want))

    def on(self, r):
        """What to do with a riven, as Plan.on says it."""
        if self.plan:
            return self.plan.on(r)
        stats, shape = {(x["stat"], True) for x in r["pos"]} | {(x["stat"], False) for x in r["neg"]}, (len(r["pos"]), len(r["neg"]))
        low, free = too_low(r, self.lock), next((x for x in self.rows if not x["lock"]), {})
        hold = [(lock, kuva) for (lock, to), kuva in free.get("hold", {}).items() if to == shape and lock in stats and not (lock in low and isinstance(self.want, Wish)
                and any(lock[0] in slot for slot in self.want.slots))]
        stats -= low
        here = [{"do": "lock", "lock": x["lock"], "kuva": x["kuva"], "at": None} for x in self.rows if x["lock"] in stats and x["shape"] == shape and x["kuva"] and x["chance"] < 0.999]
        here += [{"do": "roll", "lock": None, "kuva": self.all, "at": None}] * bool(self.all)
        best, keep = min(here, key=lambda x: x["kuva"], default=None), min(hold, key=lambda x: x[1], default=None)
        if best and keep and keep[1] < best["kuva"] * (1 if best["lock"] else self.KEEP):
            return {"do": "lock", "lock": keep[0], "kuva": keep[1], "at": None, "hold": shape}
        return best

    def wanted(self, r):
        """The positives of a riven that are what you want there (not the ones that can be anything)."""
        return self.want.wanted(r) if isinstance(self.want, Wish) else r["pos"]

    MOST = 6                                             # searches for one riven to start from

    def searches(self):
        """What a riven to start from has: [(positives, negatives)], for a search each, the best ones first."""
        if self.plan:
            halves = [(s, good) for s in self.plan.parts for good in (True, False) if s in (self.plan.odds.good if good else self.plan.odds.bad)
                      and any(x[:2] == (s, good) for (x, _shape) in self.plan.kuva if x != Plan.SPLICE)]
            both = [pair for pair in self.plan.pairs if all(s in self.plan.odds.good for s in pair)]
            return ([((self.plan.stat,), ())] + [(pair, ()) for pair in both] + [((s,), ()) if good else ((), (s,)) for s, good in sorted(halves, key=lambda x: not x[1])])[:self.MOST]
        return [((s,), ()) if good else ((), (s,)) for s, good in dict.fromkeys(x["lock"] for x in self.rows if x["worth"])][:self.MOST]


def kuva_of(rolls, locked=False):
    """What the next reroll of a riven that had `rolls` costs."""
    return (KUVA[rolls] if rolls < len(KUVA) else KUVA_MOST) * (LOCKED if locked else 1)
