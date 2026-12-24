#!/usr/bin/env python3
"""Draws Reliquary's icon: a gold shrine with a gold R in it. Own shapes only, no game artwork.

Run it from anywhere:  python tools/make_icon.py   (needs Pillow and numpy; the app itself doesn't)
Writes reliquary.ico, reliquary.png and tools/icon_preview.png (a check sheet, not shipped).
"""
import os

import numpy as np
from PIL import Image, ImageDraw

OUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 2048                # drawn big, then shrunk
K = S / 256             # shapes below are on a 256 grid
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]
SMALL = 32              # up to this size: thinner frame and bigger R, so the R stays readable

GOLD = [(0, "#ffe9a8"), (.5, "#eebb4d"), (1, "#b9782a")]
PURPLE = [(0, "#4a3278"), (1, "#1d1238")]

# The R, 136 wide and 160 high. The round part and the leg end at the same x, and both top corners are cut,
# so the gaps left and right are the same.
R_BOX = (62, 48, 198, 208)
R = [
    ([(62, 60), (74, 48), (98, 48), (98, 208), (62, 208)], GOLD),
    ([(98, 48), (168, 48), (198, 78), (198, 86), (162, 86), (154, 80), (98, 80)], "#ffe39a"),
    ([(198, 86), (198, 114), (166, 146), (146, 114), (162, 100), (162, 86)], "#d9993a"),
    ([(98, 114), (146, 114), (166, 146), (98, 146)], "#efbb50"),
    ([(112, 146), (166, 146), (198, 194), (198, 208), (154, 208)], "#b87a2c"),
    ([(62, 60), (74, 48), (98, 48), (98, 80)], "#fff6d6"),
]


def rgb(h):
    return np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], np.float32)


def blend(stops, box, diagonal):
    """An S x S picture going through the colors across the box (x0, y0, x1, y1 on the 256 grid)."""
    x0, y0, x1, y1 = box
    g = np.arange(S, dtype=np.float32) / K
    ty = np.clip((g - y0) / (y1 - y0), 0, 1)[:, None]
    tx = np.clip((g - x0) / (x1 - x0), 0, 1)[None, :]
    t = (tx + ty) / 2 if diagonal else np.broadcast_to(ty, (S, S))
    at = [s for s, _ in stops]
    return Image.fromarray(np.stack([np.interp(t, at, [rgb(c)[i] for _, c in stops]) for i in range(3)],
                                    -1).astype(np.uint8), "RGB")


def fill(img, points, paint, box, diagonal=True):
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).polygon([(x * K, y * K) for x, y in points], fill=255)
    img.paste(paint if isinstance(paint, str) else blend(paint, box, diagonal), (0, 0), mask)


def arch(inset):
    """The shrine's outline, moved in by inset on every side."""
    left, bottom, top = 28 + inset, 248 - inset, 4 + inset * 1.15
    a, b, c, d = (left, 134), (left, 78 + inset * .5), (62 + inset * .7, 32 + inset * .9), (128, top)
    t = np.linspace(0, 1, 200)
    side = [tuple((1 - u) ** 3 * np.array(a) + 3 * (1 - u) ** 2 * u * np.array(b)
                  + 3 * (1 - u) * u * u * np.array(c) + u ** 3 * np.array(d)) for u in t]
    half = [(left, bottom)] + side
    return half + [(256 - x, y) for x, y in reversed(half)]


def draw(small=False):
    frame, scale, middle = (15, .90, 145) if small else (20, .78, 143)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    fill(img, arch(0), GOLD, (28, 4, 228, 248))
    fill(img, arch(frame), PURPLE, (48, 26, 208, 228), diagonal=False)
    # a soft glow behind the R
    g = np.arange(S, dtype=np.float32) / K
    far = np.sqrt((g[None, :] - 128) ** 2 + (g[:, None] - middle) ** 2) / 84
    inside = Image.new("L", (S, S), 0)
    ImageDraw.Draw(inside).polygon([(x * K, y * K) for x, y in arch(frame)], fill=255)
    glow = np.clip(1 - far, 0, 1) * .36 * np.asarray(inside, np.float32)
    img.paste((255, 207, 107, 255), (0, 0), Image.fromarray(glow.astype(np.uint8), "L"))
    # the R, its box centered left to right
    x0, y0, x1, y1 = R_BOX
    def put(x, y):
        return 128 + (x - (x0 + x1) / 2) * scale, middle + (y - (y0 + y1) / 2) * scale
    for points, paint in R:
        points = [put(x, y) for x, y in points]
        xs, ys = zip(*points)
        fill(img, points, paint, (min(xs), min(ys), max(xs), max(ys)))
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
        sheet.alpha_composite(icon.resize((192, 192), Image.NEAREST), (20 + i * 212, 2 * 296 + 20))
    sheet.save(os.path.join(OUT, "tools", "icon_preview.png"))
    print("wrote reliquary.ico, reliquary.png, tools/icon_preview.png")


if __name__ == "__main__":
    main()
