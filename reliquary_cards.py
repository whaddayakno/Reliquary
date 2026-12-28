"""
Mods and rivens drawn as cards that look like the ones in the game (d, Dec 23: "yes do mods and rivens", "make sure all the text fits
inside nicely"). warframe.market's own pictures are the old design, and the newer ones are only the artwork.

Everything here is drawn from the shapes below, in plain Python and without a picture file. The artwork in the card is Warframe's own
(core.card_art). layout() works out where everything goes, paint() draws all but the words (slow, about 0.2 s: not on the window's thread),
and the window puts the words on top, so they're as sharp as its other text.

Units: a mod is 256 wide, as in the game's files, and its frame's top edge is at y = 0. SCALE pixels per unit.
"""
import copy
import math
import random
import struct
from functools import lru_cache
from itertools import accumulate, groupby

SCALE = 1.2
WIDE, LEAST = 256, 353                                    # a card's size; it only gets higher when the words need it
MIDDLE = WIDE / 2
ART_LEAST = 96                                           # so much of the artwork always shows
TEXT_WIDE = 212                                          # the words' width at most
TITLE, BODY, SMALL = 17.5, 14, 13                         # letter sizes
TITLE_LEAST, BODY_LEAST, RIVEN_LEAST = 12, 10.5, 11.5
SET_ROW = 14                                             # the row of boxes on a set's mod
GRADE = 34                                               # a grade in front of a stat, with the space after it
TAB = 65                                                 # the bar that says what it's for starts so much above the bottom

# the words, the frame dark to light, the light along its inside, the diamonds on top
TIERS = {
    "Common": dict(text="#d3a391", dark="#2b150e", mid="#7a4230", light="#c98a6c", shine="#ffe3d2", glow="#e8814f", diamonds=1),
    "Uncommon": dict(text="#e2e4e8", dark="#25282e", mid="#6c7078", light="#c3c7ce", shine="#ffffff", glow="#cfe0f2", diamonds=2),
    "Rare": dict(text="#fbe7bb", dark="#33240c", mid="#8d671f", light="#e4bd5c", shine="#fffbe2", glow="#f3cd6b", diamonds=3),
    "Legendary": dict(text="#eef1f4", dark="#5c5f63", mid="#94979b", light="#dfe2e5", shine="#ffffff", glow="#63d6c4", diamonds=4),
    "Riven": dict(text="#c3a0ec", dark="#241b3c", mid="#7a5bb0", light="#b89af0", shine="#f4edff", glow="#a884ea", diamonds=5)}
# how far the frame reaches over the card: left and right, top, bottom
OVER = {"Riven": (19, 14, 11), "Legendary": (3, 7, 12)}
OVER_USUAL = (3, 7, 3)

# polarity symbols on a 100 x 100 square: the outlines, then what's cut out of them
POLARITIES = {
    "Madurai": ([(8, 24), (41, 8), (41, 45), (69, 21), (77, 18), (86, 20), (96, 31), (74, 41), (52, 56), (35, 74), (22, 94), (18, 94), (21, 33), (16, 27)],),
    "Vazarin": ([(7, 13), (71, 11), (78, 5), (86, 32), (88, 50), (83, 71), (71, 94), (63, 74), (49, 52), (30, 31)],
                [(55, 36), (77, 35), (76, 47), (71, 59)]),
    "Naramon": ([(4, 38), (78, 38), (80, 24), (84, 29), (97, 60), (26, 60), (20, 76), (16, 68)],),
    "Zenurik": ([(3, 22), (30, 23), (50, 27), (63, 34), (69, 40), (40, 40), (26, 45), (20, 46), (14, 34)],
                [(27, 53), (55, 51), (74, 56), (88, 63), (95, 70), (70, 68), (55, 71), (45, 76), (40, 72), (35, 62)]),
    "Unairu": ([(8, 60), (10, 42), (18, 27), (32, 16), (48, 12), (66, 11), (63, 20), (53, 28), (51, 35), (92, 49), (91, 52), (50, 50), (35, 51),
                (27, 57), (25, 72), (25, 85), (16, 78), (10, 70)],),
    "Penjaga": ([(16, 15), (47, 3), (48, 70), (64, 78), (29, 96), (29, 20)], [(60, 39), (85, 28), (85, 54), (60, 64)]),
    "Universal": ([(80, 3), (57, 6), (40, 17), (31, 35), (31, 54), (36, 71), (20, 64), (9, 48), (9, 31), (21, 13), (42, 3)],
                  [(66, 29), (83, 38), (92, 52), (89, 70), (75, 87), (55, 97), (24, 97), (46, 88), (61, 74), (69, 57), (71, 43)])}


# ---------------------------------------------------------------- drawing

def rgb(color):
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def mix(a, b, t):
    """The color t of the way from a to b."""
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(rgb(a), rgb(b)))


def tile(w, h, r, top, bottom, edge=None, glow=None, strong=0.0):
    """The pixels (4 bytes each, see-through outside the round corners) of a box w x h: from the color top to bottom, a line of the color edge around it, and
    a glow from the left side, strong 0 to 1."""
    r = min(r, w // 2, h // 2)
    fade = [strong * max(0.0, 1 - x / (w * 0.75)) ** 2 for x in range(w)] if glow else ()
    solid = lambda x, y, r, d: max(0.0, min(1.0, r + 0.5 - ((x - r - d) ** 2 + (y - r - d) ** 2) ** 0.5))           # (of a corner pixel, d in from the side)
    line, shine, rows, out = rgb(edge or top), rgb(glow or top), {}, bytearray()

    def middle(y):
        tone = rgb(mix(top, bottom, y / max(1, h - 1)))
        if tone not in rows:
            rows[tone] = b"".join(bytes([round(c + (s - c) * f) for c, s in zip(tone, shine)] + [255]) for f in fade) if glow else bytes((*tone, 255)) * w
        return rows[tone]
    side = bytes((*line, 255))
    for y in range(h):
        row = bytearray(middle(y))
        if edge:
            row[:4] = row[-4:] = side
            if y in (0, h - 1):
                row[:] = side * w
        k = min(y, h - 1 - y)
        for x in range(r if k < r else 0):
            out_, in_ = solid(x + 0.5, k + 0.5, r, 0), solid(x + 0.5, k + 0.5, r - 1, 1) if edge else 1.0
            for at in (x * 4, (w - 1 - x) * 4):
                inside = row[at:at + 3] if k and x else middle(y)[at:at + 3]
                row[at:at + 4] = bytes([round(a + (b - a) * in_) for a, b in zip(line, inside)] + [round(255 * out_)])
        out += row
    return bytes(out)


def ghost(pixels, solid):
    """A picture's pixels, only so solid (0 to 1)."""
    out = bytearray(pixels)
    out[3::4] = bytes(pixels[3::4]).translate(bytes(round(a * solid) for a in range(256)))
    return bytes(out)


def corner(pixels, size, high, r):
    """The top of a square picture for the right side of a tile: it fades out to the left and to the top, and its corners there are round."""
    row, out = size * 4, bytearray(pixels[:size * high * 4])
    for x in range(size):
        t = min(1.0, x / (size * 0.8))
        solid = bytes(round(a * t * t * (3 - 2 * t)) for a in range(256))
        out[x * 4 + 3::row] = bytes(out[x * 4 + 3::row]).translate(solid)
    for y in range(round(high * 0.4)):
        solid = bytes(round(a * (0.15 + 0.85 * y / (high * 0.4))) for a in range(256))
        out[y * row + 3:(y + 1) * row:4] = bytes(out[y * row + 3:(y + 1) * row:4]).translate(solid)
    for y in range(r):
        for x in range(r):
            part = max(0.0, min(1.0, r - ((r - x - 0.5) ** 2 + (r - y - 0.5) ** 2) ** 0.5 + 0.5))
            for yy in (y, high - 1 - y):
                at = yy * row + (size - 1 - x) * 4 + 3
                out[at] = round(out[at] * part)
    return bytes(out)


# The running man, on a square of 24: his head, body, arms and legs, each a line from x, y to x, y and how thick it is to either side
RUNNER = ((14.6, 3.6, 14.6, 3.6, 2.5), (12.9, 8.2, 10.9, 13.2, 2.0), (13.2, 8.0, 16.4, 11.2, 1.15), (16.4, 11.2, 20.0, 10.6, 1.15), (12.4, 7.6, 8.0, 8.2, 1.15),
          (8.0, 8.2, 6.2, 11.8, 1.15), (11.2, 13.4, 15.2, 16.2, 1.4), (15.2, 16.2, 14.0, 21.8, 1.3), (10.6, 13.6, 9.2, 18.2, 1.4), (9.2, 18.2, 3.8, 18.8, 1.3))


def runner(size, color):
    """The pixels of the running man (a fast fissure), size x size, in this color on nothing."""
    out, s, ink = bytearray(), 24 / size, rgb(color)

    def far(x, y, x0, y0, x1, y1, thick):                # how far outside of one of his lines
        dx, dy = x1 - x0, y1 - y0
        t = max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / (dx * dx + dy * dy or 1)))
        return ((x - x0 - t * dx) ** 2 + (y - y0 - t * dy) ** 2) ** 0.5 - thick
    for y in range(size):
        for x in range(size):
            out += bytes((*ink, round(255 * max(0.0, min(1.0, 0.5 - min(far((x + 0.5) * s, (y + 0.5) * s, *part) for part in RUNNER) / s)))))
    return bytes(out)


@lru_cache(maxsize=20000)
def _over(value, solid):
    """What every possible value of a pixel becomes under `value`, `solid` / 256 of it."""
    return bytes((old * (256 - solid) + value * solid + 128) >> 8 for old in range(256))


class Sheet:
    """A picture to draw on, with smooth edges: red, green and blue apart, a byte per pixel. Points are in units from (left, top)."""
    FINE = 4                                             # lines per pixel, for the edges

    def __init__(self, left, top, right, bottom, scale, back):
        self.left, self.top, self.scale = left, top, scale
        self.w, self.h = math.ceil((right - left) * scale), math.ceil((bottom - top) * scale)
        self.planes = [bytearray([c]) * (self.w * self.h) for c in rgb(back)]

    def _blend(self, at, n, color, solid):
        for plane, value in zip(self.planes, color):
            plane[at:at + n] = bytes([value]) * n if solid >= 256 else plane[at:at + n].translate(_over(value, solid))

    def fill(self, points, color, alpha=1.0, to=None):
        """A shape. to: the color at its bottom, `color` is the one at its top then."""
        s, fine = self.scale, self.FINE
        pts = [((x - self.left) * s, (y - self.top) * s) for x, y in points]
        low, high = min(y for _x, y in pts), max(y for _x, y in pts)
        edges = [(ay, by, ax, (bx - ax) / (by - ay)) if ay < by else (by, ay, bx, (ax - bx) / (ay - by))
                 for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]) if ay != by]
        first, last = rgb(color), rgb(to or color)
        for row in range(max(0, int(low)), min(self.h, math.ceil(high))):
            cover, part = {}, 256 // fine                # where the cover changes, and by how much (256 = all of the pixel)
            for k in range(fine):
                y = row + (k + 0.5) / fine
                cuts = sorted(x0 + (y - y0) * slope for y0, y1, x0, slope in edges if y0 <= y < y1)
                for a, b in zip(cuts[::2], cuts[1::2]):
                    a, b = min(max(a, 0), self.w), min(max(b, 0), self.w)
                    for x, sign in ((a, part), (b, -part)):
                        i = int(x)
                        rest = round((x - i) * sign)
                        cover[i] = cover.get(i, 0) + sign - rest
                        cover[i + 1] = cover.get(i + 1, 0) + rest
            if not cover:
                continue
            t = min(1, max(0, (row + 0.5 - low) / max(1e-6, high - low))) if to else 0
            tone = tuple(round(a + (b - a) * t) for a, b in zip(first, last))
            stops, solid = sorted(cover), 0
            for i, x in enumerate(stops[:-1]):
                solid += cover[x]
                much, n = round(solid * alpha), min(stops[i + 1], self.w) - x
                if much > 0 and n > 0:
                    self._blend(row * self.w + x, n, tone, much)

    def line(self, points, width, color, alpha=1.0, to=None):
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            long = math.hypot(bx - ax, by - ay) or 1
            nx, ny = (ay - by) / long * width / 2, (bx - ax) / long * width / 2
            self.fill([(ax + nx, ay + ny), (bx + nx, by + ny), (bx - nx, by - ny), (ax - nx, ay - ny)], color, alpha, to)

    def glow(self, points, width, color, alpha):
        """Light along a line, less of it further away."""
        for k in range(5):
            self.line(points, width * (5 - k) / 5, color, alpha * (k + 1) / 9)

    def picture(self, rgba, size, x, y, w, h, shade):
        """size x size pixels (4 bytes each) as they are, their left top at (x, y), only what's inside w x h. shade(t): how much of
        the light is left at t (0 to 1) of the way down."""
        x0, y0 = round((x - self.left) * self.scale), round((y - self.top) * self.scale)
        wide, high = min(size, round(w * self.scale)), round(h * self.scale)
        over = max(0, size - high) // 3                  # (the top of a picture matters more than its bottom)
        for row in range(min(high, size)):
            at, keep = (row + over) * size * 4, shade(row / max(1, high - 1))
            dim, to = _over(0, 256 - round(256 * keep)), (y0 + row) * self.w + x0
            solid = rgba[at + 3:at + wide * 4:4]
            for k, plane in enumerate(self.planes):
                new = rgba[at + k:at + wide * 4:4].translate(dim)
                if min(solid) < 255:                     # (the rivens' picture has holes)
                    new = bytes((n * s + o * (255 - s)) // 255 for n, s, o in zip(new, solid, plane[to:to + wide]))
                plane[to:to + wide] = new

    def copy(self):
        new = copy.copy(self)
        new.planes = [bytearray(p) for p in self.planes]
        return new

    def shrink(self, n):
        """The same picture n times smaller, each pixel the middle color of n x n."""
        w, h = self.w // n, self.h // n
        new = copy.copy(self)
        new.w, new.h, new.scale, new.planes = w, h, self.scale / n, []
        for plane in self.planes:
            small = bytearray()
            for y in range(h):
                lines = [plane[(y * n + k) * self.w:][:w * n] for k in range(n)]
                small += bytes(sum(square) // (n * n) for square in zip(*(line[k::n] for line in lines for k in range(n))))
            new.planes.append(small)
        return new

    def put(self, other, x, y):
        """Another sheet on this one, its left top at pixel (x, y)."""
        for plane, new in zip(self.planes, other.planes):
            for row in range(other.h):
                at = (y + row) * self.w + x
                plane[at:at + other.w] = new[row * other.w:(row + 1) * other.w]

    def bmp(self):
        """It as a BMP file: big, but there's nothing to work out."""
        rgb24, side = bytearray(self.w * self.h * 3), self.w * 3
        for k, plane in enumerate(self.planes):
            rgb24[2 - k::3] = plane
        end = bytes(-side % 4)
        rows = b"".join(bytes(rgb24[y * side:(y + 1) * side]) + end for y in reversed(range(self.h)))
        number = lambda n, size=4: n.to_bytes(size, "little")
        return (b"BM" + number(54 + len(rows)) + number(0) + number(54) + number(40) + number(self.w) + number(self.h) + number(1, 2)
                + number(24, 2) + number(0) + number(len(rows)) + number(0) * 4 + rows)

    def rgba(self, clear=None):
        """Its pixels, 4 bytes each. clear: this color is see-through."""
        out = bytearray(b"\xff") * (self.w * self.h * 4)
        for k, plane in enumerate(self.planes):
            out[k::4] = plane
        if clear:
            none = rgb(clear)
            out[3::4] = bytes(0 if pixel == none else 255 for pixel in zip(*self.planes))
        return bytes(out)


# ---------------------------------------------------------------- where everything goes

def _breaks(text):
    """A text in pieces that can start a new line: at spaces, and after a hyphen inside a word ('Acri-' 'saticron')."""
    out = []
    for word in text.split():
        parts = [p for p in word.replace("-", "-\0").split("\0") if p]
        if len(parts) > 1 and len(parts[0]) > 2:         # (not after the minus of '-40%')
            out += [(parts[0], " ")] + [(p, "") for p in parts[1:]]
        else:
            out.append((word, " "))
    return out


def wrap(text, wide, measure):
    """Lines of at most `wide`, as even as they can be without another line. A single piece that's too long stays too long."""
    pieces = _breaks(text)

    def lines(most):
        out = []
        for piece, before in pieces:
            if out and measure(out[-1] + before + piece) <= most:
                out[-1] += before + piece
            else:
                out.append(piece)
        return out
    best = lines(wide)
    if len(best) > 1:
        low, high = max(measure(p) for p, _b in pieces), wide
        for _ in range(7):
            half = (low + high) / 2
            low, high = (low, half) if len(lines(half)) == len(best) else (half, high)
        best = min((lines(high), best), key=len)
    return best


def fit(texts, wide, size, least, most, measure):
    """The texts wrapped, in the biggest letters (size down to least) that keep every line inside `wide` and give at most `most` lines:
    (size, [lines of each])."""
    while True:
        done = [wrap(t, wide, lambda s: measure(s, size)) for t in texts]
        flat = [line for lines in done for line in lines]
        if size <= least or len(flat) <= most and all(measure(line, size) <= wide for line in flat):
            return size, done
        size = max(least, size - 0.5)


def layout(card, measure, scale=SCALE, least=LEAST):
    """
    card: {"tier" (one of TIERS), "name", "body": [lines], "drain": '9', "polarity", "rank", "top" (its max rank)} and at the bottom
    either "for" ('RIFLE') or "left" / "rolls" ('MR 14', 24). "set": [how many mods are in its set, what one of them gives].
    "grades": a riven's, one per line of the body: they show in front of it. least: how high the card is at least.
    measure(text, size, bold) says how wide a text is, in pixels, in letters `size` (a whole number) pixels high.
    -> {"tier", "high", "art" (how high the artwork is), "words": [(x, y, anchor, size, bold, color, text)] in pixels, ...} for paint.
    """
    tier, over = TIERS[card["tier"]], OVER.get(card["tier"], OVER_USUAL)
    measure = lru_cache(maxsize=None)(measure)
    units = lambda bold: lambda text, size: measure(text, round(size * scale), bold) / scale           # (as the window writes them)
    title, (name,) = fit([card["name"]], TEXT_WIDE, TITLE, TITLE_LEAST, 2, units(True))
    group, grades = card.get("set"), card.get("grades")
    body_wide = TEXT_WIDE - GRADE if grades else TEXT_WIDE
    body, lines = fit(card["body"] + ([group[1]] if group else []), body_wide, BODY, BODY_LEAST, 9, units(False)) if card["body"] else (BODY, [])
    if card["tier"] == "Riven" and lines:                # a stat per line, if smaller letters can do that
        small = fit(card["body"], body_wide, BODY, RIVEN_LEAST, len(lines), units(False))
        body, lines = small if all(len(x) == 1 for x in small[1]) else (body, lines)
    title_row, row, gap = title * 1.22, body * 1.28, 4 if grades else 2.5
    tall = title_row * len(name) + (5 + sum(row * len(x) for x in lines) + gap * (len(lines) - 1) if lines else 0) + (SET_ROW if group else 0)
    foot = TAB + 7 if card.get("for") or card.get("left") or card.get("rolls") else 46
    high = max(least, math.ceil(ART_LEAST + 8 + tall + foot))
    art = high - foot - tall - 8
    words, color = [], tier["text"]

    def say(x, y, anchor, size, bold, text, tone=color):
        words.append((round((x + over[0]) * scale), round((y + over[1]) * scale), anchor, round(size * scale), bold, tone, text))
    y = art + 8
    for line in name:
        say(MIDDLE, y + title_row / 2, "center", title, True, line)
        y += title_row
    y += 5
    boxes, marks = None, []
    if grades:                                           # the stats start one under the other then, each behind its grade
        left = MIDDLE - (GRADE + max(units(False)(line, body) for part in lines for line in part)) / 2
    for k, part in enumerate(lines):
        if group and k == len(lines) - 1:                # a box per mod of its set, over what the set gives
            boxes = (y + SET_ROW / 2 - 1, group[0])
            y += SET_ROW
        if grades:
            middle = y + row * len(part) / 2
            marks.append((round((left + over[0]) * scale), round((middle - 8 + over[1]) * scale), round((GRADE - 6) * scale), round(16 * scale), grades[k]))
        for line in part:
            say(*((left + GRADE, y + row / 2, "w") if grades else (MIDDLE, y + row / 2, "center")), body, False, line, mix(color, "#8d929c", 0.18))
            y += row
        y += gap
    bar, wide = high - TAB + 13, units(True)
    if card.get("for"):
        small, ((text, *_more),) = fit([card["for"]], 182, SMALL, 9, 1, wide)
        say(MIDDLE, bar, "center", small, True, text)
    if card.get("left"):
        say(*((40, bar, "w") if card.get("rolls") else (MIDDLE, bar, "center")), SMALL, True, card["left"])
    if card.get("rolls"):
        say(WIDE - 40, bar, "e", SMALL, True, f"{card['rolls']:,}")
    drain = str(card.get("drain") or "")
    symbol = 225.5 if card["tier"] == "Riven" else 229.5                         # (their crystals reach further in)
    drain_x = symbol - 3 if card.get("polarity") in POLARITIES else 242
    if drain:
        say(drain_x, 17, "e", SMALL, True, drain)
    return {"tier": card["tier"], "high": high, "art": art, "words": words, "scale": scale, "polarity": card.get("polarity") or "",
            "scene": card["art"] if card.get("scene") else "",
            "drain": drain and (min(205, drain_x - wide(drain, SMALL) - 9), symbol),       # its plate's point, and the polarity's left
            "rank": card.get("rank") or 0, "top": card.get("top") or 0, "bar": bool(foot > TAB), "set": boxes,
            "grades": marks,
            "rolls": wide(f"{card['rolls']:,}", SMALL) if card.get("rolls") else None,
            "size": (math.ceil((WIDE + 2 * over[0]) * scale), math.ceil((high + over[1] + over[2]) * scale))}


def strip(pixels, w, h):
    """The middle of a square artwork (w x w, 4 bytes a pixel) as a tile w x h, darker towards the bottom, where its name goes."""
    first, out = round((w - h) * 0.4), bytearray()
    for y in range(h):
        light = 0.85 - 0.6 * max(0, y / h - 0.25) / 0.75
        darker = bytes(round(v * light) for v in range(256))
        row = bytearray(pixels[(first + y) * w * 4:(first + y + 1) * w * 4])
        solid = row[3::4]
        row = row.translate(darker)
        row[3::4] = solid
        out += row
    return bytes(out)


RIVEN_MARK = 33                                          # a riven's own mark reaches down to here


def art_size(plan):
    """How many pixels wide and high paint() wants the artwork."""
    wide = min(118, plan["art"] - RIVEN_MARK - 6) if plan["tier"] == "Riven" and not plan["scene"] else WIDE - 8
    return round(wide * plan["scale"])


# ---------------------------------------------------------------- the frames

def paint(plan, art=None, back="#1b1d23"):
    """The card without its words: (width, height, pixels). art: art_size(plan) squared pixels of the artwork, 4 bytes each. back: the
    color around the card."""
    s = sheet(plan, art, back)
    return s.w, s.h, s.rgba()


def sheet(plan, art=None, back="#1b1d23", kept=None):
    """The same as a Sheet. kept: a dict that keeps the frames, for many cards with the same artwork: most of them are alike."""
    frame = repr((plan["tier"], plan["high"], plan["art"], plan["drain"], plan["rank"], plan["top"], plan["bar"], plan["set"], plan["scale"], plan["scene"], back))
    s = kept[frame].copy() if kept and frame in kept else _frame(plan, art, back)
    if kept is not None and frame not in kept:
        kept[frame] = s.copy()
    color, bar = TIERS[plan["tier"]]["text"], plan["high"] - TAB + 13
    if plan["drain"]:
        _polarity(s, plan["polarity"], plan["drain"][1], 10, 14, color)
    if plan["rolls"] is not None:
        _again(s, WIDE - 40 - plan["rolls"] - 11, bar, 5, color)
    return s


def _frame(plan, art, back):
    name, high, tier = plan["tier"], plan["high"], TIERS[plan["tier"]]
    side, over, under = OVER.get(name, OVER_USUAL)
    s = Sheet(-side, -over, WIDE + side, high + under, plan["scale"], back)
    both = Both(s)
    _ground(s, plan, tier)
    if name == "Riven" and not plan["scene"]:            # its picture is only a mark then, see-through around it
        s.fill([(4, 2), (WIDE - 4, 2), (WIDE - 4, plan["art"]), (4, plan["art"])], "#3a2a5e", to="#120e1c")
    if art:
        size, wide = art_size(plan), art_size(plan) / plan["scale"]
        end = lambda t: 1 if t < 0.86 else 1 - (t - 0.86) / 0.14 * 0.72
        if name == "Riven" and not plan["scene"]:
            s.picture(art, size, MIDDLE - wide / 2, RIVEN_MARK + (plan["art"] - RIVEN_MARK - wide) / 2, wide, wide, lambda t: 0.8)
        else:
            s.picture(_broken(art, size, plan["scene"]) if plan["scene"] else art, size, 4, 2, WIDE - 8, plan["art"] - 2, end)
    s.line([(4, plan["art"]), (WIDE - 4, plan["art"])], 1, tier["glow"], 0.35)
    if plan["bar"]:
        _plate(s, [(23, high - TAB + 13), (35, high - TAB), (221, high - TAB), (233, high - TAB + 13), (221, high - TAB + 26), (35, high - TAB + 26)], tier)
    if plan["set"]:
        y, n = plan["set"]
        for k in range(n):
            x = MIDDLE + 22 * (k - (n - 1) / 2)
            box = [(x - 10, y - 3.4), (x + 10, y - 3.4), (x + 10, y + 3.4), (x - 10, y + 3.4)]
            if not k:
                s.fill(box, tier["mid"])
            s.line(box + box[:1], 1.1, tier["text"])
    if plan["drain"]:
        x = plan["drain"][0]                             # (longer for '+7')
        _plate(s, [(x, 17), (x + 11, 4.5), (251, 4.5), (251, 29.5), (x + 11, 29.5)], tier)
    for x in (2.6, WIDE - 2.6):                          # the lit edges
        s.glow([(x, 26), (x, high - 60)], 7, tier["glow"], 0.5)
        s.line([(x, 22), (x, high - 60)], 1.1, mix(tier["glow"], "#ffffff", 0.45), 0.85)
    (_riven if name == "Riven" else _legendary if name == "Legendary" else _metal)(both, tier, high)
    _diamonds(s, tier, -3.8 if name == "Riven" else -1.3)
    _ranks(s, plan, high + (8 if name == "Legendary" else 0))
    return s


THUMB_FINE = 3                                           # a small card is drawn so many times bigger first


def thumb(card, high, art, back, kept):
    """A whole card, `high` pixels high, as a Sheet. Its words are too small to read: a bar for each. art, kept: as for picture_sheet."""
    about = lambda text, size, bold: 0.53 * size * len(text)                       # (how wide a text is, near enough for bars)
    scale = high * THUMB_FINE / (LEAST + OVER["Riven"][1] + OVER["Riven"][2])
    plan = layout(card, about, scale)
    if plan["high"] > LEAST:                             # a card with more on it is higher: smaller then
        plan = layout(card, about, scale * LEAST / (plan["high"] + 2))
    plan["art"] = 10 * round(plan["art"] / 10)           # (these hardly show at this size, and many cards can share a frame then)
    plan["rolls"] = plan["rolls"] and 14
    key = "thumb", repr({k: v for k, v in plan.items() if k not in ("words", "grades", "rolls")}), plan["rolls"] is not None, back
    if key not in kept:
        kept[key] = sheet(plan, art(art_size(plan)), back, kept).shrink(THUMB_FINE)
    s = kept[key].copy()
    s.left, s.top, s.scale = 0, 0, 1 / THUMB_FINE        # (the words are in the big one's pixels)
    for x, y, anchor, size, bold, color, text in plan["words"]:
        x -= about(text, size, bold) * {"center": 0.5, "e": 1, "w": 0}[anchor]
        for word in text.split():
            wide = about(word, size, bold)
            s.fill([(x, y - size * 0.3), (x + wide, y - size * 0.3), (x + wide, y + size * 0.3), (x, y + size * 0.3)], color, 0.85 if bold else 0.6)
            x += wide + size * 0.4
    return s


# ---------------------------------------------------------------- many cards in one picture

PICTURE_BACK = "#12151c"
PICTURE_INK = {"text": "#f5f7fa", "dim": "#a9b3c2", "price": "#ffd75e", "on grade": "#10131a", "shadow": "#000000"}
GRADE_COLORS = {"S": "#2dd4bf", "A": "#4ade80", "B": "#facc15", "C": "#fb923c", "F": "#f87171"}


def picture(cards, measure, title="", foot=""):
    """
    Cards as one picture, about as wide as it's high: 1 to 6 beside each other, each row as high as its highest card.
    cards: like layout's, and "price" / "note" (what's under the card). -> (plan for picture_sheet, the instructions for core.save_picture)
    An instruction is a line, tab separated: 'box X Y W H corner color' or 'text X Y W H size style color words', style: l / r / c for the
    side, b for bold. The letters get smaller where a text is wider than W.
    """
    across = len(cards) if len(cards) <= 4 else math.ceil(math.sqrt(len(cards)))
    scale = 1.5 if len(cards) <= 12 else 1.25
    px = lambda n: round(n * scale)
    edge, gap = px(18), px(4)
    out, put = [], []
    clean = lambda s: " ".join(str(s).split())

    def text(x, y, w, h, size, style, color, words):
        if clean(words):
            out.append("\t".join(map(str, ("text", round(x), round(y), round(w), round(h), size, style, color, clean(words)))))
    rows = [cards[i:i + across] for i in range(0, len(cards), across)]
    plans = [[layout(c, measure, scale) for c in row] for row in rows]
    plans = [[layout(c, measure, scale, max(p["high"] for p in done)) for c in row] for row, done in zip(rows, plans)]
    card_wide = max(p["size"][0] for row in plans for p in row)
    width = 2 * edge + across * card_wide + (across - 1) * gap
    y = edge
    if clean(title):
        text(edge, y, width - 2 * edge, px(26), px(18), "lb", PICTURE_INK["text"], title)
        y += px(26 + 6)
    for row, done in zip(rows, plans):
        high, under = max(p["size"][1] for p in done), any(c.get("price") or c.get("note") for c in row)
        for k, (card, plan) in enumerate(zip(row, done)):
            x = edge + k * (card_wide + gap)
            put.append((plan, x, y))
            for left, top, w, h, grade in plan["grades"]:
                out.append(f"box\t{x + left}\t{y + top}\t{w}\t{h}\t{px(3.5)}\t{GRADE_COLORS[grade[0]]}")
                text(x + left, y + top, w, h, px(11), "cb", PICTURE_INK["on grade"], grade.replace("-", "\u2212"))
            for wx, wy, anchor, size, bold, color, words in plan["words"]:
                w, h = measure(words, size, bold) * 1.04 + 4, size * 1.6
                left = wx - w / 2 if anchor == "center" else wx - w if anchor == "e" else wx
                for off, tone in ((1, PICTURE_INK["shadow"]), (0, color)):
                    text(x + left + off, y + wy - h / 2 + off, w, h, size, {"center": "c", "e": "r", "w": "l"}[anchor] + "b" * bold, tone, words)
            side = px(OVER["Riven"][0] + 8)                # the price on the left, the rest on the right; one alone is in the middle
            inner, price, note = card_wide - 2 * side, card.get("price"), card.get("note")
            text(x + side, y + high + px(1), inner * (0.45 if note else 1), px(24), px(19), "lb" if note else "cb", PICTURE_INK["price"], price or "")
            text(x + side + (inner * 0.47 if price else 0), y + high + px(1), inner * (0.53 if price else 1), px(24), px(12), "r" if price else "c",
                 PICTURE_INK["dim"], note or "")
        y += high + (px(24 + 18) if under else px(6))
    text(edge, y, width - 2 * edge, px(16), px(10.5), "l", PICTURE_INK["dim"], foot)
    return {"size": (width, y + (px(16) if clean(foot) else 0) + edge // 2), "cards": put}, "\n".join(out)


def picture_sheet(plan, art, kept=None):
    """All but the words and grades of a picture(). art(scene, size): the artwork of a plan, size squared pixels. kept: as in sheet()."""
    kept = {} if kept is None else kept
    whole = Sheet(0, 0, *plan["size"], 1, PICTURE_BACK)
    for card, x, y in plan["cards"]:
        whole.put(sheet(card, art(card["scene"], art_size(card)), PICTURE_BACK, kept), x, y)
    return whole


class Both:
    """The left half's shapes, and the same mirrored on the right. y counts from `top`."""

    def __init__(self, sheet):
        self.sheet, self.dx, self.dy = sheet, 0, 0

    def at(self, dx, dy):
        self.dx, self.dy = dx, dy

    def _two(self, points):
        left = [(x + self.dx, y + self.dy) for x, y in points]
        return left, [(WIDE - x, y) for x, y in left]

    def fill(self, points, *how, **more):
        for side in self._two(points):
            self.sheet.fill(side, *how, **more)

    def line(self, points, *how, **more):
        for side in self._two(points):
            self.sheet.line(side, *how, **more)

    def glow(self, points, *how):
        for side in self._two(points):
            self.sheet.glow(side, *how)


def _broken(art, size, seed):
    """A riven's artwork: some blocks of it are somewhere else, as in the game. The same ones every time, at every size."""
    pick, out = random.Random(seed), bytearray(art)
    for _ in range(26):
        n = size // pick.choice((9, 12, 16, 24))
        x, y = round(pick.random() * (size - n)), round(pick.betavariate(2, 2) * (size - n))
        dx, dy = (min(max(at + round(pick.uniform(-2, 2) * n), 0), size - n) for at in (x, y))
        paler = _over(pick.choice((60, 120, 170)), 70)
        for row in range(n):
            line, to = art[((dy + row) * size + dx) * 4:][:n * 4], ((y + row) * size + x) * 4
            out[to:to + n * 4] = line.translate(paler)
    out[3::4] = b"\xff" * (size * size)
    return bytes(out)


def _ground(s, plan, tier):
    """The dark, finely woven plate behind the words."""
    high, dark = plan["high"], mix("#12161a", tier["dark"], 0.35)
    s.fill([(3, 1), (253, 1), (253, high - 40), (236, high - 17), (20, high - 17), (3, high - 40)], dark, to=mix(dark, "#07080a", 0.5))
    x0, y0, y1 = round((3 - s.left) * s.scale) + 1, round((plan["art"] - s.top) * s.scale), round((high - 40 - s.top) * s.scale)
    n = round(250 * s.scale) - 2
    lighter, darker = _over(255, 9), _over(0, 70)
    for row in range(y0, y1):
        at = row * s.w + x0
        for plane in s.planes:
            line = plane[at:at + n]
            for shift, table in ((row % 4, lighter), ((row + 2) % 4, darker)):
                line[shift::4] = line[shift::4].translate(table)
            plane[at:at + n] = line


def _plate(s, points, tier):
    s.fill(points, "#0a0c10", 0.9)
    s.line(points + points[:1], 1.7, mix(tier["mid"], tier["light"], 0.6), to=tier["mid"])


def _polarity(s, name, x, y, size, color):
    """Its symbol; what's cut out of one is drawn in the plate's color."""
    shapes = POLARITIES.get(name) or ()
    for k, shape in enumerate(shapes):
        hole = name == "Vazarin" and k
        s.fill([(x + a * size / 100, y + b * size / 100) for a, b in shape], "#0a0c10" if hole else color)


def _again(s, x, y, r, color):
    """The arrow that goes round, in front of the rerolls."""
    ring = [(x + r * math.cos(a), y + r * math.sin(a)) for a in (math.radians(d) for d in range(-140, 131, 15))]
    s.line(ring, 1.5, color)
    ax, ay = ring[0]
    s.fill([(ax - 2.6, ay - 3.2), (ax + 3.4, ay + 0.6), (ax - 2.8, ay + 3.4)], color)


def _diamonds(s, tier, y):
    n = tier["diamonds"]
    for k in range(n):
        x = MIDDLE + 10 * (k - (n - 1) / 2)
        for r, color in ((5.4, "#08090c"), (3.7, tier["text"])):
            s.fill([(x, y - r), (x + r, y), (x, y + r), (x - r, y)], color)


def _ranks(s, plan, high):
    """A dot per rank along the bottom, lit up to the rank it has, with a line of light behind them at the highest."""
    top, y = min(plan["top"], 10), high - 11.5
    lit = min(plan["rank"], top)
    if top and lit == top:
        s.glow([(62, y), (WIDE - 62, y)], 9, "#2f9fe0", 0.8)
        s.line([(56, y), (WIDE - 56, y)], 1.4, "#7fd4ff", 0.9)
    for k in range(top):
        x = MIDDLE + 11 * (k - (top - 1) / 2)
        shape = lambda r: [(x, y - r), (x + r * 0.8, y), (x, y + r), (x - r * 0.8, y)]
        s.fill(shape(4.3), "#05070b")
        s.fill(shape(3.2), "#d9f5ff" if k < lit else "#3a3f49")


def _plinth(b, high, dy=0):
    """The dark foot under every frame, the ranks are on it."""
    b.at(0, high - 108.2 + dy)
    b.fill([(26, 92), (45, 110), (73, 110), (75, 108), (128, 108), (128, 92)], "#121017", to="#26222c")
    b.line([(44, 101.5), (128, 101.5)], 1, "#4d4855")
    b.line([(47, 105), (72, 105), (74, 104), (128, 104)], 0.9, "#4a4552", 0.8)
    b.fill([(41, 105), (45, 103), (48, 109.5), (45, 109.8)], "#85808c", 0.8)


def _top(b, tier, light, dark):
    """The thin frame along the top."""
    b.at(0, -16.3)
    b.fill([(4, 17), (6, 15.3), (25, 15.3), (27, 14.2), (96, 14.2), (99, 11.2), (128, 11.2), (128, 20), (109, 20), (106, 17.4), (27, 17.4),
            (25, 19), (8, 19), (8, 51), (6, 48), (4, 46)], dark)
    b.line([(5, 24), (5.2, 17), (6.4, 15.9), (25, 15.9), (27, 14.8), (96, 14.8), (100, 11.8), (110, 11.8)], 1.3, light)
    b.line([(4.6, 24), (4.6, 46)], 0.9, light, 0.45)
    b.fill([(98, 14.6), (101, 12), (110, 12), (110, 15)], light, 0.7)
    b.line([(108, 18.4), (128, 18.4)], 1.2, light)
    b.fill([(110, 13.4), (128, 13.4), (128, 16.8), (110, 16.8)], mix(tier["mid"], "#0c0d11", 0.35))
    b.fill([(4, 45), (8.6, 50.5), (8.6, 47), (6, 44)], light, 0.55)


def _metal(b, tier, high):
    """Common, uncommon and rare: a wing of metal around each lower corner."""
    dark, mid, light, shine = (tier[k] for k in ("dark", "mid", "light", "shine"))
    _top(b, tier, mix(light, "#b9bcc4", 0.5), "#0a0a0e")
    _plinth(b, high)
    b.glow([(12, 34), (13, 60), (16, 73), (27, 80.5), (64, 80), (128, 80.5)], 20, tier["glow"], 0.62)
    b.fill([(66, 95.8), (76, 90), (87, 81.5), (128, 81.5), (128, 95.8)], "#0a090e", to="#1d1a22")       # the bar between them
    b.line([(80, 89.5), (128, 89.5)], 0.9, "#716a78", 0.7)
    b.line([(86, 82), (128, 82)], 1.4, mix(mid, light, 0.5))
    b.fill([(110, 77.4), (128, 77.4), (128, 80.6), (110, 80.6)], mix(dark, "#6f6a62", 0.35), 0.85)
    b.fill([(4.4, 24.5), (7, 27), (13.4, 34), (12.4, 39), (12, 55), (14, 59.5), (4, 74), (2, 74), (2, 52), (4.4, 49)], "#1c1b22", to="#08080b")
    b.fill([(4.8, 25), (6.8, 28), (6.8, 48), (4, 53), (4, 50), (5.2, 47)], "#d5d5dd", 0.85, to="#77757f")
    b.fill([(2, 52), (8.4, 52), (8.4, 62), (2, 72)], "#5b5863", 0.8, to="#131218")
    b.line([(7, 27.5), (12.8, 33.8)], 1.1, "#c9c9d2", 0.8)
    b.line([(9.4, 34), (9.4, 58)], 0.8, "#4b4954", 0.8)
    b.fill([(13.6, 58.6), (14.6, 69), (17, 74), (22.5, 78.8), (28, 81), (60, 81), (66, 79), (87.5, 79), (79, 86.6), (69.5, 92.6), (65.5, 95.8),
            (21.5, 95.8), (15, 92), (8.6, 86), (2.8, 77), (3, 73.6), (8.4, 67)], mix(dark, mid, 0.35), to=mid)
    b.fill([(12, 63), (13.4, 70), (16.4, 75.6), (23, 81), (29, 83.2), (29, 88), (22, 87.6), (14.6, 80), (10.4, 72), (10, 67)], mix(mid, dark, 0.45), to=mid)
    b.fill([(3.2, 74), (5.4, 71.6), (8, 78.6), (14, 86.6), (21, 92), (30, 93), (65, 93), (68.6, 93.2), (65.4, 95.7), (21.6, 95.7), (15, 91.8),
            (8.8, 86)], mid, to=light)                    # its lower edge
    b.fill([(7.4, 68.6), (9.4, 67), (10.6, 73.4), (14.6, 80.6), (21.6, 88), (27, 89.4), (71, 89.4), (67, 92), (25, 92), (18, 89), (11, 81.6),
            (6.6, 73.6)], light, to=shine)                # the shine along its bend
    b.line([(8, 71), (12.8, 80.4), (20, 88.6), (26, 90.6), (47, 90.6)], 1.5, shine)
    b.line([(9.4, 86.4), (15.4, 92), (22, 94.8), (62, 94.8)], 0.9, light, 0.8)
    b.line([(13.4, 60), (9.6, 66)], 1, light)
    b.fill([(33, 89.2), (36.6, 85.2), (45.4, 85.2), (45.4, 89.2)], "#0c0905")
    b.line([(33.6, 88.6), (36.8, 85.6), (45, 85.6)], 1, light)
    b.fill([(49, 91), (59.6, 91), (58.6, 93), (49, 93)], mix(dark, "#000000", 0.4))
    b.line([(48, 88.2), (68, 88.2)], 1.3, mix(light, tier["glow"], 0.5))
    b.line([(87, 79.8), (69.4, 91.8)], 3.6, "#0c0a08")
    b.line([(85.6, 79.8), (69, 91)], 0.9, light)
    b.line([(88, 80.4), (69.6, 93)], 1.1, mix(light, shine, 0.5))
    b.line([(14.2, 62), (15, 69), (17.4, 74.2), (23, 79), (28, 81.2), (60, 81.2), (66, 79.4), (86, 79.4)], 1, mix(tier["glow"], shine, 0.35), 0.75)
    b.fill([(1.6, 45), (4, 42.6), (5.4, 45), (4, 47.6)], mix(tier["glow"], "#ffffff", 0.4), 0.8)


def _legendary(b, tier, high):
    """Primed mods: white, with a horn up each side."""
    dark, mid, light, shine = (tier[k] for k in ("dark", "mid", "light", "shine"))
    _top(b, tier, "#f4f6f8", "#6d7176")
    _plinth(b, high, 9)
    b.at(0, high - 108.2)
    b.glow([(14, 40), (16, 68), (24, 84), (30, 88), (128, 87)], 16, tier["glow"], 0.35)
    b.fill([(4.4, 34), (7, 36), (13, 43), (12.4, 48), (12, 62), (13.4, 67), (4, 83), (2, 83), (2, 61), (4.4, 58)], "#1a1e25", to="#08090c")
    b.fill([(4.8, 34.4), (6.8, 37), (6.8, 57), (4, 62), (4, 59), (5.2, 56)], "#bccbd8", 0.85, to="#66727e")
    b.fill([(2, 61), (8.4, 61), (8.4, 71), (2, 81)], "#4d5965", 0.8, to="#10141a")
    b.fill([(7, 8), (8.6, 17), (12.6, 29), (19.6, 43), (18, 51), (15.8, 60), (15.2, 69), (12.6, 67), (12, 52), (13.4, 43), (7, 36)], mid, to=light)
    b.fill([(7.2, 14), (9, 19), (12.8, 30), (19.6, 43), (18, 51), (15.8, 60), (15, 68), (13, 66), (14.6, 54), (16.4, 43.6), (11.4, 32.6), (7.6, 21)], shine)
    b.line([(7.6, 21.6), (11, 32), (15.8, 43.6), (14, 53)], 1, dark, 0.8)
    b.fill([(12.4, 68), (15.6, 69.4), (19.6, 74), (23.6, 79), (23.8, 83), (21.6, 85.6), (30, 88.4), (35, 87.4), (110, 87.4), (122, 85.4), (128, 85.2),
            (128, 104), (19, 104), (12, 100), (4.4, 91), (2, 86), (4, 82)], light, to=mid)
    b.fill([(12, 69.4), (15.4, 71), (22.8, 79.6), (23, 83), (20.6, 84.4), (10, 78.4), (9, 75.6)], shine)
    b.line([(9.6, 78.2), (20.6, 85), (23.4, 83.4)], 0.9, dark, 0.8)
    b.fill([(11, 74.2), (13, 74.2), (15.8, 78), (12.8, 77.4)], dark)
    b.fill([(8.4, 80), (11.6, 80.6), (24, 87.4), (30, 89), (128, 88.4), (128, 97), (30, 97), (20, 94.6), (12.6, 90), (8, 85.4)], shine)
    b.line([(8, 85.6), (12.8, 90.6), (20, 95), (30, 97), (128, 97)], 0.9, dark, 0.55)
    b.line([(44, 96.4), (72, 96.4)], 1.1, "#54575c")
    b.fill([(79, 95.2), (86, 95.2), (86, 97.2), (79, 97.2)], "#54575c")
    b.line([(68, 90.4), (110, 90.4), (117, 90), (122, 88), (128, 87.8)], 0.9, "#5d6065", 0.85)
    b.line([(20, 100.4), (128, 100.4)], 0.8, "#777b80", 0.6)
    b.line([(4.6, 91), (12.2, 99.8), (19.4, 103.6), (128, 103.6)], 0.8, "#c9ccd0", 0.8)
    b.fill([(1.6, 54), (4, 51.4), (5.4, 54), (4, 56.8)], "#c9fff4", 0.9)


# the rivens' crystals: (points, a color per edge: 0 dark to 4 white, how solid). The first are furthest back.
_CRYSTALS_TOP = [
    ([(1, 20), (9, 17), (12, 24), (12, 38), (9, 38), (8.6, 31)], 1, 0.9), ([(3, 17), (6, 12), (12, 11), (11, 18)], 2, 0.95),
    ([(21, 41), (25, 42), (30, 48), (28, 50.6), (22, 49)], 1, 0.85), ([(22, 33), (26, 38.6), (23, 38)], 2, 0.8),
    ([(45, 4), (60, 4), (61, 11), (47, 10)], 1, 0.9), ([(83, 5), (100, 5), (103, 9.6), (89, 10.6)], 2, 0.95),
    ([(103, 6), (113, 7), (108, 10.6), (102, 9.6)], 2, 0.8), ([(94, 14), (101, 15), (98, 18), (95, 17)], 1, 0.8),
    ([(67, 14.6), (82, 14.6), (80, 19.6), (75, 21.6), (71, 27.6), (72, 21), (69, 19)], 1, 0.9), ([(24, 17), (58, 17), (56, 19.4), (29, 21)], 1, 0.75),
    ([(2.4, 71), (6, 71), (12, 77), (12, 96), (7, 92), (3, 81)], 2, 0.9), ([(19, 78), (23, 78), (23, 94.6), (20, 96), (17, 88)], 2, 0.75)]
_CRYSTALS_FRONT = [
    ([(13, 7), (16, 5), (43, 5), (50, 16), (25, 16.8), (20, 21), (17.6, 29), (10, 16.6)], 3, 1), ([(16, 5), (24, 16), (18, 22), (12.4, 14)], 2, 1),
    ([(28, 5), (38, 16), (28, 16), (25, 12)], 4, 0.55), ([(41, 6), (50, 16), (46, 16), (37, 6)], 4, 0.7), ([(17.6, 5), (28, 5), (24, 11)], 2, 0.9),
    ([(10.6, 72), (18, 69), (17.6, 90), (18.6, 114.6), (12.6, 110), (9, 94), (9.4, 82)], 3, 1), ([(12, 71), (17, 70), (12, 78.6)], 2, 0.9),
    ([(16.6, 72), (17, 82), (10.4, 89), (10, 80)], 4, 0.9), ([(17, 88), (17.4, 95), (11, 95)], 2, 1), ([(10.4, 95), (17.6, 103), (17.8, 113), (12.6, 100)], 1, 0.95),
    ([(12, 99), (14.4, 101), (13.6, 110), (12.4, 109)], 3, 0.9)]
_CRYSTALS_LOW = [
    ([(1, 57), (8, 56), (13, 60), (17.6, 68), (11, 64)], 3, 0.9), ([(13, 49), (18, 43), (17, 51)], 3, 0.9), ([(4, 82), (13, 81), (26, 86), (14, 87.6), (11.6, 90), (8, 88)], 1, 0.95),
    ([(13, 96), (26, 90), (28, 100), (21, 102)], 1, 0.95), ([(17, 71), (20, 71), (26, 87), (14, 80), (13, 76)], 1, 0.95), ([(24, 23), (26, 24), (26, 32), (23.6, 31)], 1, 0.9),
    ([(25, 31), (31, 32), (39, 40), (38, 45), (34, 41)], 1, 0.9), ([(24, 95), (31, 86), (39, 87), (39, 97), (30, 103)], 1, 1), ([(41, 105), (50, 104), (50.6, 108), (41, 117)], 3, 0.95),
    ([(58, 76), (86, 76), (90, 86), (60, 86)], 1, 0.75), ([(107, 73.6), (115, 75), (116, 82), (111, 81)], 1, 0.75), ([(86, 78), (100, 80), (90, 90), (80, 90)], 1, 0.7)]
_CRYSTALS_LOW_FRONT = [
    ([(21, 77.6), (36, 59), (37, 68), (47, 77), (42, 84), (23, 84)], 1, 1), ([(23, 78), (35.4, 60.6), (34, 71), (26, 80)], 2, 0.85), ([(24, 86), (39, 71), (43, 78), (40, 86), (27, 89)], 3, 1),
    ([(28, 84.6), (38.6, 73.6), (39, 78), (31, 85.6)], 0, 0.55), ([(40, 78), (48, 80), (46, 88), (41, 90)], 2, 1), ([(16, 21), (15.4, 13.6), (19, 11), (20, 5), (23.8, 0.6), (24, 32), (18, 30)], 4, 1),
    ([(17, 13), (20.6, 11.4), (17, 17.6)], 2, 0.9), ([(18, 23), (22, 28), (21, 29)], 2, 0.9), ([(60, 77), (66, 80), (69, 90), (62, 86)], 2, 0.9), ([(70, 90), (80, 79.6), (87, 78), (79, 90)], 2, 0.85)]


def _crystals(b, shapes, tones):
    for points, tone, alpha in shapes:
        b.fill(points, tones[min(4, tone + 1)], alpha, to=tones[tone])
        b.line(points + points[:1], 0.8, tones[min(4, tone + 2)], 0.85)


def _riven(b, tier, high):
    """Rivens: dark metal overgrown with violet crystals."""
    tones, metal = ["#33285f", "#5d4d99", "#8d7bd8", "#c3b2fa", "#fbf8ff"], ("#0c0b10", "#221e29")
    b.at(-12.5, -16.3)                                    # the top
    _crystals(b, _CRYSTALS_TOP, tones)
    b.fill([(11, 20), (18, 27), (18.6, 42), (22, 50), (27.6, 50), (29, 58), (19, 69), (11, 70), (10, 58), (7.6, 48), (8, 42), (10.6, 38)], *metal[:1], to=metal[1])
    b.line([(12.6, 32), (13, 44), (15.4, 48), (15.4, 64)], 1, "#5d5866")
    b.line([(9.6, 49), (9.8, 57), (12, 59)], 1.1, "#c9bcd2", 0.9)
    b.line([(23, 51), (23, 60)], 1.4, "#a78fb0", 0.9)
    b.line([(28.6, 50), (28.8, 58), (20, 66.6), (15, 70)], 1.9, "#efd9ee")
    b.fill([(48, 8), (82, 8), (92, 16.8), (50, 16.8)], "#5a3a78", to="#191420")
    b.fill([(84, 9.6), (128 + 12.5, 10), (128 + 12.5, 15), (92, 16.4)], "#2b2731", to="#0a090d")
    b.line([(50, 9.6), (81, 9.6)], 1.6, "#8f5cb4")
    b.line([(56, 12.4), (82, 12.4)], 1.7, "#e9d6f1")
    b.line([(61, 7.4), (72, 7.4)], 1, "#d9cfe2")
    b.line([(81, 8), (92, 16.4)], 2.2, "#f0e2f6")
    b.line([(86, 9), (94, 16)], 1.2, "#7d57a4")
    _crystals(b, _CRYSTALS_FRONT, tones)
    s, y = b.sheet, 4                                    # the mark in the middle: two triangles, one over the other
    star = lambda r, turn, dy=0: [(MIDDLE + r * math.cos(math.radians(a + turn)), y + 11 + dy + r * math.sin(math.radians(a + turn))) for a in (90, 210, 330)]
    for wide, alpha in ((17.6, 0.35), (15.8, 0.6)):
        s.fill(star(wide, 0), "#8a4fd6", alpha)
        s.fill(star(wide * 0.8, 180, -1), "#8a4fd6", alpha)
    s.fill(star(14, 0), "#ffffff")
    s.fill(star(10.6, 180, -1), "#ffffff")
    s.fill(star(5.4, 180, -1), "#8c63c4")
    s.fill(star(3, 180, -1), "#ffffff")
    b.at(-18, high - 108.2)                               # the bottom
    _crystals(b, _CRYSTALS_LOW, tones)
    b.fill([(18, 30), (33.6, 41), (33.6, 58), (36, 60), (22, 78), (18, 70), (13, 60), (13, 54), (18, 48)], *metal[:1], to=metal[1])
    b.line([(21.6, 36), (21.6, 53), (19, 58), (19, 68)], 1, "#6a6474")
    b.line([(25, 40), (25, 68)], 0.8, "#2f2a37")
    b.line([(21, 31), (33.6, 42)], 1.8, "#eccff0")
    b.fill([(44, 96), (128 + 18, 84), (128 + 18, 112), (70, 113.6), (60, 113.6), (50, 100), (35, 106)], "#0b0a0e", to="#201c26")      # the bar and its foot
    b.fill([(34, 106), (47, 90), (60, 79), (68, 90), (80, 90), (99, 80), (103, 82.6), (124, 82.6), (132, 91), (128, 92), (121, 85.4), (103, 85.4), (88, 96), (48, 96)],
           "#6d4c96", to="#8d63b8")
    b.line([(35, 106), (48, 90.6), (56, 88)], 1.8, "#e6cbea")
    b.line([(60.6, 80), (67, 90.6), (79, 90.6), (99.6, 80.6)], 1.7, "#f3e6fb")
    b.line([(62, 94), (87, 94), (103, 83.6)], 1.3, "#b77de6")
    b.line([(103, 82.8), (123, 82.8), (131, 91), (135, 88.4), (128 + 18, 88)], 1.4, "#eee4f4")
    b.line([(100, 95.6), (111, 95.6), (116, 89)], 1.2, "#cfc8d4")
    b.line([(47, 98.4), (84, 98.4)], 1.3, "#b9afbd")
    b.line([(70, 100.6), (128 + 18, 100.6)], 1, "#8f8895")
    b.line([(58, 99), (67, 107.4), (128 + 18, 107.4)], 1.9, "#d9d6dc")
    b.line([(51, 102), (62, 112), (128 + 18, 111)], 1.2, "#8f8a94")
    _crystals(b, _CRYSTALS_LOW_FRONT, tones)


# ---------- the ducat symbol, as a letter ----------
# Tk has no pictures between words, nor in a table's cells. So the symbol is a font of one letter, drawn here (after the game's, much simpler: it's
# often only 12 pixels high) and given to Windows while the app runs (reliquary_gui.load_sign).
SIGN = "\u2fe0"                                           # no letter has this number, so every other font leaves it to this one
_SIGN_FONT = "Reliquary Signs"


def _sign_shapes():
    """Its outlines on a square of 1000, y goes up: three bars, a ring behind them, a roof and three feet."""
    def arc(cy, rx, ry, start, end, wide=95, n=10):
        at = [math.radians(start + (end - start) * i / n) for i in range(n + 1)]
        return [(500 + rx * math.cos(a), cy + ry * math.sin(a)) for a in at] + [(500 + (rx - wide) * math.cos(a), cy + (ry - wide) * math.sin(a)) for a in reversed(at)]
    left = [[(40, 830), (300, 640), (300, 150), (180, 150), (180, 560)], [(200, 90), (300, 90), (330, -90)], arc(420, 430, 420, 152, 222)]
    return left + [[(1000 - x, y) for x, y in shape] for shape in left] + [[(425, 800), (575, 800), (575, 60), (500, -30), (425, 60)], arc(560, 330, 400, 50, 130)]


def sign_font():
    """The font file (TrueType): SIGN, and nothing else."""
    def pack(kind, *numbers):
        return struct.pack(f">{len(numbers)}{kind}", *numbers)

    def turned(points):                                  # (every outline the same way around, or where two of them meet would be empty)
        area = sum((x1 - x0) * (y1 + y0) for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1]))
        return points if area > 0 else points[::-1]
    shapes = [turned([(round(x), round(y)) for x, y in shape]) for shape in _sign_shapes()]
    dots = [dot for shape in shapes for dot in shape]
    box = min(x for x, _y in dots), min(y for _x, y in dots), max(x for x, _y in dots), max(y for _x, y in dots)
    moves = [(x - x0, y - y0) for (x0, y0), (x, y) in zip([(0, 0)] + dots, dots)]
    drawn = pack("h", len(shapes), *box) + pack("H", *(n - 1 for n in accumulate(map(len, shapes))), 0) + bytes([1] * len(dots))
    drawn += pack("h", *(x for x, _y in moves)) + pack("h", *(y for _x, y in moves))
    drawn += bytes(-len(drawn) % 4)
    said = [name.encode("utf-16-be") for name in (_SIGN_FONT, "Regular", _SIGN_FONT, _SIGN_FONT, _SIGN_FONT.replace(" ", ""))]
    names = b"".join(pack("H", 3, 1, 0x409, kind, len(name), start) for kind, name, start in zip((1, 2, 3, 4, 6), said, accumulate(map(len, said), initial=0)))
    code, wide, up, down = ord(SIGN), 1000, 1079, 251    # (up, down: Segoe UI's, or lines with it would be higher)
    tables = {
        b"OS/2": pack("h", 4, wide) + pack("H", 400, 5, 0) + bytes(20 + 2 + 10 + 16) + b"RELQ" + pack("H", 0x40, code, code) + pack("h", up, -down, 0) + pack("H", up, down)
        + pack("I", 1, 0) + pack("h", 500, 700) + pack("H", 0, 32, 1),
        b"cmap": pack("H", 0, 1, 3, 1) + pack("I", 12) + pack("H", 4, 32, 0, 4, 4, 1, 0, code, 0xFFFF, 0, code, 0xFFFF, (1 - code) & 0xFFFF, 1, 0, 0),
        b"glyf": drawn,
        b"head": pack("I", 0x10000, 0x10000, 0, 0x5F0F3CF5) + pack("H", 3, 1000) + bytes(16) + pack("h", *box) + pack("H", 0, 6) + pack("h", 2, 1, 0),
        b"hhea": pack("I", 0x10000) + pack("h", up, -down, 0, wide, box[0], wide - box[2], box[2], 1, 0, 0, 0, 0, 0, 0, 0) + pack("H", 2),
        b"hmtx": pack("H", wide, 0, wide) + pack("h", box[0]),
        b"loca": pack("I", 0, 0, len(drawn)),
        b"maxp": pack("I", 0x10000) + pack("H", 2, len(dots), len(shapes), 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0),
        b"name": pack("H", 0, len(said), 6 + len(names)) + names + b"".join(said),
        b"post": pack("I", 0x30000, 0) + pack("h", -100, 50) + pack("I", 0, 0, 0, 0, 0),
    }

    def total(data):
        return sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF
    index, body, start = pack("I", 0x10000) + pack("H", len(tables), 128, 3, len(tables) * 16 - 128), b"", 12 + 16 * len(tables)
    for tag, data in tables.items():
        full = data + bytes(-len(data) % 4)
        if tag == b"head":
            check = start + len(body) + 8
        index += tag + pack("I", total(full), start + len(body), len(data))
        body += full
    made = index + body
    return made[:check] + pack("I", (0xB1B0AFBA - total(made)) & 0xFFFFFFFF) + made[check + 4:]
