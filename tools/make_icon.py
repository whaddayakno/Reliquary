#!/usr/bin/env python3
"""
Draws Reliquary's icon: a glowing pale-gold orb wrapped in streaks of light, on a dark rounded tile.
Writes reliquary.ico (all Windows sizes) and reliquary.png (256 px, for the window).

    python tools/make_icon.py        (needs Pillow + numpy - only for regenerating the icon)
"""
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

S = 1024  # draw big, scale down for clean edges
OUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(len(a)))


def radial(size, center, radius, inner, outer, power=1.0):
    """RGBA image with a radial gradient from inner colour (centre) to outer colour (radius)."""
    y, x = np.mgrid[0:size, 0:size]
    d = np.sqrt((x - center[0]) ** 2 + (y - center[1]) ** 2) / radius
    t = np.clip(d, 0, 1) ** power
    arr = np.zeros((size, size, 4), np.float32)
    for c in range(4):
        arr[..., c] = inner[c] + (outer[c] - inner[c]) * t
    return Image.fromarray(arr.astype(np.uint8), "RGBA")


def linear(size, top, bottom):
    t = np.linspace(0, 1, size)[:, None]
    arr = np.zeros((size, size, 4), np.float32)
    for c in range(4):
        arr[..., c] = top[c] + (bottom[c] - top[c]) * t
    return Image.fromarray(arr.astype(np.uint8), "RGBA")


def mask(polys, size=S, blur=0):
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    for p in polys:
        d.polygon(p, fill=255)
    return m.filter(ImageFilter.GaussianBlur(blur)) if blur else m


def scale(points, cx, cy, k):
    return [(cx + (x - cx) * k, cy + (y - cy) * k) for x, y in points]


def glow_line(layer_size, draw_fn, blur, core_alpha=255, glow_alpha=200):
    """A thin bright stroke plus a blurred copy of itself, as an L mask."""
    m = Image.new("L", (layer_size, layer_size), 0)
    draw_fn(ImageDraw.Draw(m))
    soft = m.filter(ImageFilter.GaussianBlur(blur))
    out = np.maximum(np.asarray(m, np.float32) * core_alpha / 255,
                     np.minimum(np.asarray(soft, np.float32) * 3.0, 255) * glow_alpha / 255)
    return Image.fromarray(out.astype(np.uint8), "L")


def draw():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    cx, cy, R = S / 2, S / 2 + 6, 300

    # --- tile: near-black rounded square with a faint warm glow behind the orb
    tile = Image.new("L", (S, S), 0)
    ImageDraw.Draw(tile).rounded_rectangle((40, 40, S - 40, S - 40), radius=210, fill=255)
    bg = linear(S, (30, 30, 36, 255), (12, 12, 16, 255))
    bg.alpha_composite(radial(S, (cx, cy), 560, (120, 96, 50, 255), (120, 96, 50, 0), power=1.4))
    img.paste(bg, (0, 0), tile)

    # --- outer halo
    img.alpha_composite(radial(S, (cx, cy), R * 1.45, (255, 236, 180, 200), (255, 236, 180, 0), power=1.8))

    # --- the orb: translucent, darker centre, bright pale-gold rim (like a glowing glass sphere)
    y, x = np.mgrid[0:S, 0:S]
    d = np.sqrt((x - cx) ** 2 + (y - cy) ** 2) / R
    inside = d <= 1
    t = np.clip(d, 0, 1)
    rim = t ** 5                                   # brightness climbs sharply toward the edge
    centre = (1 - t) ** 3 * 0.22                   # a little light deep in the middle
    lum = np.clip(rim * 1.05 + centre + 0.06, 0, 1)
    orb = np.zeros((S, S, 4), np.float32)
    dark, light = np.array([66, 54, 32]), np.array([255, 238, 186])
    for c in range(3):
        orb[..., c] = dark[c] + (light[c] - dark[c]) * lum
    # light from the upper left
    shade = np.clip(1.08 - ((x - cx) * 0.25 + (y - cy) * 0.35) / R * 0.35, 0.8, 1.15)
    orb[..., :3] = np.clip(orb[..., :3] * shade[..., None], 0, 255)
    orb[..., 3] = np.where(inside, 255, 0)
    # anti-aliased edge
    edge = np.clip((1 - d) * R / 1.5, 0, 1)
    orb[..., 3] = 255 * edge
    img.alpha_composite(Image.fromarray(orb.astype(np.uint8), "RGBA"))

    # faint swirling bands inside the orb (clipped to it)
    orb_mask = Image.fromarray((edge * 255).astype(np.uint8), "L")
    inner = Image.new("L", (S, S), 0)
    for ang, rx, ry, w, arc in [(10, 280, 70, 8, (190, 340)), (-16, 270, 110, 6, (10, 170)),
                                (24, 260, 50, 5, (200, 320)), (-6, 300, 150, 5, (215, 300)),
                                (4, 250, 30, 6, (20, 150))]:
        band = glow_line(S, lambda dr, rx=rx, ry=ry, w=w, arc=arc: dr.arc((cx - rx, cy - ry, cx + rx, cy + ry),
                                                                         arc[0], arc[1], fill=255, width=w),
                         blur=16, core_alpha=170, glow_alpha=110)
        inner = Image.fromarray(np.maximum(np.asarray(inner), np.asarray(band.rotate(ang, center=(cx, cy),
                                                                                    resample=Image.BICUBIC))), "L")
    inner = Image.fromarray((np.asarray(inner, np.float32) * np.asarray(orb_mask, np.float32) / 255).astype(np.uint8))
    img.paste((255, 240, 196, 255), (0, 0), inner)

    # --- streaks of light orbiting the sphere (wider than it, so they wrap around the edge)
    streaks = Image.new("L", (S, S), 0)
    for ang, rx, ry, w, arc in [(-14, 400, 120, 9, (150, 390)), (8, 380, 60, 7, (170, 370)),
                                (-30, 360, 150, 5, (-10, 200)), (22, 410, 95, 6, (200, 330))]:
        st = glow_line(S, lambda dr, rx=rx, ry=ry, w=w, arc=arc: dr.arc((cx - rx, cy - ry, cx + rx, cy + ry),
                                                                       arc[0], arc[1], fill=255, width=w),
                       blur=10, core_alpha=255, glow_alpha=160)
        st = st.rotate(ang, center=(cx, cy), resample=Image.BICUBIC)
        streaks = Image.fromarray(np.maximum(np.asarray(streaks), np.asarray(st)), "L")
    img.paste((255, 244, 210, 255), (0, 0), streaks)

    # --- a few sparks around it
    sparks = Image.new("L", (S, S), 0)
    sd = ImageDraw.Draw(sparks)
    rng = np.random.default_rng(7)
    for _ in range(26):
        a = rng.uniform(0, 2 * np.pi)
        r = R * rng.uniform(1.03, 1.35)
        px, py, sz = cx + r * np.cos(a), cy + r * np.sin(a) * 0.9, rng.uniform(3, 8)
        sd.ellipse((px - sz, py - sz, px + sz, py + sz), fill=int(rng.uniform(150, 255)))
    img.paste((255, 244, 210, 255), (0, 0), sparks.filter(ImageFilter.GaussianBlur(1.5)))

    # keep everything inside the tile
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    out.paste(img, (0, 0), tile)
    return out


def main():
    big = draw()
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "reliquary.png"))
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(OUT, "reliquary.ico"),
                                                sizes=[(s, s) for s in sizes])
    # preview sheet (not shipped): every size on light and dark backgrounds
    sheet = Image.new("RGBA", (sum(sizes) + 20 * len(sizes) + 20, 2 * 296), (240, 240, 240, 255))
    sheet.paste((32, 32, 36, 255), (0, 296, sheet.width, sheet.height))
    x = 20
    for s in sizes:
        icon = big.resize((s, s), Image.LANCZOS)
        for row in (0, 1):
            sheet.alpha_composite(icon, (x, row * 296 + 20))
        x += s + 20
    sheet.save(os.path.join(OUT, "tools", "icon_preview.png"))
    print("wrote reliquary.ico, reliquary.png, tools/icon_preview.png")


if __name__ == "__main__":
    main()
