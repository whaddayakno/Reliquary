#!/usr/bin/env python3
"""
Draws Reliquary's icon: a gold R in a gold shrine with a purple gem on top. Own shapes only, no game artwork.
Writes reliquary.ico (all Windows sizes), reliquary.png (256 px, for the window) and tools/icon_preview.png
(a check sheet, not shipped).

    python tools/make_icon.py        (needs Pillow + numpy - only for regenerating the icon)
"""
import math
import os

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

OUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 2048                # drawn big, then shrunk
K = S / 256             # the shapes below are on a 256 grid
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]
SMALL = 32              # up to this size: bigger R, no light and no fine line, so the R stays readable

FRAME = [(0, "#fff0c4"), (.45, "#e9bd62"), (1, "#a06a26")]
FRAME_INNER = [(0, "#8a5a20"), (1, "#e2b258")]
INSIDE = [(0, "#6b48b8"), (.55, "#37236b"), (1, "#170e2e")]
LETTER = [(0, "#f9e2a6"), (1, "#d6a24a")]


def curve(*p, n=60):
    """Points on a Bezier curve with 3 or 4 control points."""
    p, out = [np.array(q, float) for q in p], []
    for t in np.linspace(0, 1, n):
        q = p
        while len(q) > 1:
            q = [a + (b - a) * t for a, b in zip(q, q[1:])]
        out.append(tuple(q[0]))
    return out


def turn(cx, cy, r, start, end, n=80):
    return [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a))) for a in np.linspace(start, end, n)]


def arch(left, top, bottom, corner):
    """The shrine's outline."""
    half, side = 128 - left, top + (128 - left) * 1.28
    right = curve((128, top), (128 + half * .62, top + (side - top) * .24), (128 + half, top + (side - top) * .58), (128 + half, side))
    right += curve((128 + half, bottom - corner), (128 + half, bottom), (128 + half - corner, bottom))
    return right + [(256 - x, y) for x, y in reversed(right)]


# The R, 101 wide and 140 high: one outline and the hole in it
BOWL_END = 66.9
R = ([(0, 0)] + turn(56, 42, 42, -90, BOWL_END) + [(101, 140), (71, 140), (45, 84), (26, 84), (26, 140), (0, 140)],
     [(26, 24)] + turn(55, 42, 18, -90, 90) + [(26, 60)])


def px(points):
    return [(x * K, y * K) for x, y in points]


def mask(*shapes):
    """White inside the first shape, black inside the others."""
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    for i, points in enumerate(shapes):
        d.polygon(px(points), fill=0 if i else 255)
    return m


def outline(points, width):
    m = Image.new("L", (S, S), 0)
    d, r = ImageDraw.Draw(m), width * K / 2
    d.line(px(points + points[:1]), fill=255, width=round(2 * r))
    for x, y in px(points):
        d.ellipse((x - r, y - r, x + r, y + r), fill=255)      # Pillow's own joints leave spikes on curves
    return m


def faded(m, how_much):
    """The mask, made fainter by a number or by an S x S array from 0 to 1."""
    return Image.fromarray((np.asarray(m, np.float32) * how_much).astype(np.uint8), "L")


def colors(stops, t):
    t = np.broadcast_to(t, (S, S))
    rgb = [[int(c[i:i + 2], 16) for i in (1, 3, 5)] for _, c in stops]
    return Image.fromarray(np.stack([np.interp(t, [s for s, _ in stops], [c[i] for c in rgb]) for i in range(3)],
                                    -1).astype(np.uint8), "RGB")


def slant(points):
    """0 at the top left of the shape, 1 at its bottom right."""
    (x0, x1), (y0, y1) = [(min(v), max(v)) for v in zip(*points)]
    g = np.arange(S, dtype=np.float32) / K
    return np.clip(((g[None, :] - x0) / (x1 - x0) + (g[:, None] - y0) / (y1 - y0)) / 2, 0, 1)


def away(y):
    """How far every pixel is from the middle of the shrine at height y."""
    g = np.arange(S, dtype=np.float32) / K
    return np.sqrt((g[None, :] - 128) ** 2 + (g[:, None] - y) ** 2)


def draw(small=False):
    thick, size, middle, gem, gem_y = (13, 1.08, 157, 27, 31) if small else (15, .92, 154, 23, 29)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- the frame, raised: a light outer half and a dark inner half
    outer = arch(26, 14, 250, 14)
    inner = arch(26 + thick * .55, 14 + thick * .7, 250 - thick * .55, 8.4)
    hole = arch(26 + thick, 14 + thick * 1.28, 250 - thick, 4.2)
    img.paste(colors(FRAME, slant(outer)), (0, 0), mask(outer))
    img.paste(colors(FRAME_INNER, slant(inner)), (0, 0), mask(inner))
    inside = mask(hole)
    img.paste(colors(INSIDE, np.clip(away(140) / 130, 0, 1)), (0, 0), inside)

    if not small:
        # --- soft light behind the R, and a fine gold line
        rays = Image.new("L", (S, S), 0)
        d, step = ImageDraw.Draw(rays), 2 * math.pi / 12
        for i in range(12):
            a = step * (i + .5)
            d.polygon(px([(128, 154)] + [(128 + 200 * math.cos(b), 154 + 200 * math.sin(b)) for b in (a - step / 4, a + step / 4)]), fill=255)
        light = np.interp(away(145) / 125, [0, 1], [.38, .04])
        img.paste("#b99cff", (0, 0), faded(ImageChops.multiply(rays, inside), light))
        img.paste("#e9c67a", (0, 0), faded(outline(arch(49, 45, 227, 2), 2.5), .55))

    # --- the gem at the top, on a dark edge
    w, h = gem * .72, gem
    top, bottom, left, right, center = (128, gem_y - h), (128, gem_y + h), (128 - w, gem_y), (128 + w, gem_y), (128, gem_y)
    img.paste("#1b1033", (0, 0), mask([(128, gem_y - h - 5), (128 + w + 4.5, gem_y), (128, gem_y + h + 5), (128 - w - 4.5, gem_y)]))
    for corner, side, color in ((top, left, "#f3e6ff"), (top, right, "#c9a2ff"), (bottom, left, "#a673f0"), (bottom, right, "#6f3fc4")):
        img.paste(color, (0, 0), mask([corner, side, center]))

    # --- the R: one piece, the same gold and the same bright edge all around, on a soft shadow
    shape, gap = [[(128 + (x - 50) * size, middle + (y - 70) * size) for x, y in part] for part in R]
    letter = mask(shape, gap)
    shadow = ImageChops.offset(letter, 0, round(4 * K)).resize((S // 4, S // 4)).filter(ImageFilter.GaussianBlur(K)).resize((S, S))
    img.paste("#0a0518", (0, 0), faded(ImageChops.multiply(shadow, inside), .7))
    g = np.arange(S, dtype=np.float32)[:, None] / K
    img.paste(colors(LETTER, np.clip((g - middle) / (140 * size) + .5, 0, 1)), (0, 0), letter)
    if not small:
        edge = ImageChops.lighter(outline(shape, 9 * size), outline(gap, 9 * size))
        img.paste("#fff6da", (0, 0), faded(ImageChops.multiply(edge, letter), .75))
    return img


def main():
    big, little = draw(), draw(small=True)
    icons = [(little if s <= SMALL else big).resize((s, s), Image.LANCZOS) for s in SIZES]
    icons[-1].save(os.path.join(OUT, "reliquary.png"))
    icons[-1].save(os.path.join(OUT, "reliquary.ico"), sizes=[(s, s) for s in SIZES], append_images=icons[:-1])
    # check sheet: every size on light and dark, and the small ones zoomed in
    sheet = Image.new("RGBA", (sum(SIZES) + 20 * len(SIZES) + 20, 3 * 296), (240, 240, 240, 255))
    sheet.paste((32, 32, 36, 255), (0, 296, sheet.width, sheet.height))
    x = 20
    for icon in icons:
        for row in (0, 1):
            sheet.alpha_composite(icon, (x, row * 296 + 20))
        x += icon.width + 20
    for i, icon in enumerate(icons[:4]):
        sheet.alpha_composite(icon.resize((192, 192), Image.NEAREST), (10 + i * 204, 2 * 296 + 20))
    sheet.save(os.path.join(OUT, "tools", "icon_preview.png"))
    print("wrote reliquary.ico, reliquary.png, tools/icon_preview.png")


if __name__ == "__main__":
    main()
