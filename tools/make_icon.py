#!/usr/bin/env python3
"""
Makes Reliquary's icon from tools/icon.svg (128 pixels and up) and tools/icon_small.svg (up to 96).
Writes reliquary.ico (every size Windows asks for), reliquary.png (256 px, for the window) and
tools/icon_preview.png (a check sheet, not shipped).

    python tools/make_icon.py        (needs Pillow, and Edge or Chrome to draw the SVGs - only for changing the icon)
"""
import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image

TOOLS = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.dirname(TOOLS)
# The taskbar shows 24 pixels at 100% scaling, 30 at 125%, up to 48 at 200%, title bars 16 to 32. The app gives Windows
# the one twice the taskbar's size (48, 60, 72, 84 or 96, see WindowIcon in reliquary_gui.py).
SIZES = [16, 20, 24, 28, 30, 32, 36, 40, 42, 48, 60, 64, 72, 84, 96, 128, 256]
SMALL = 96
BIG = 1024


def browser():
    places = [os.path.join(os.environ.get(v, ""), p) for v in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData")
              for p in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe")]
    found = [p for p in places if os.path.isfile(p)] + [w for n in ("google-chrome", "chromium", "msedge") if (w := shutil.which(n))]
    return found[0] if found else sys.exit("Edge or Chrome is needed to draw the icon")


def draw(svg):
    """The SVG as a BIG x BIG picture with a see-through background."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        page, shot = os.path.join(tmp, "icon.html"), os.path.join(tmp, "icon.png")
        with open(os.path.join(TOOLS, svg), encoding="utf-8") as f:
            text = f.read().replace("<svg ", f'<svg width="{BIG}" height="{BIG}" style="display:block" ', 1)
        with open(page, "w", encoding="utf-8") as f:
            f.write(f'<!doctype html><meta charset="utf-8"><body style="margin:0">{text}')
        args = [browser(), "--headless", "--disable-gpu", "--hide-scrollbars", "--default-background-color=00000000",
                "--force-device-scale-factor=1", f"--window-size={BIG},{BIG}", f"--screenshot={shot}", f"--user-data-dir={tmp}/profile"]
        if sys.platform != "win32":
            args.append("--no-sandbox")
        subprocess.run([*args, page], check=True, capture_output=True, timeout=60)
        with Image.open(shot) as im:
            return im.convert("RGBA")


def main():
    big, small = draw("icon.svg"), draw("icon_small.svg")
    icons = [small.resize((s, s), Image.BOX) if s <= SMALL else big.resize((s, s), Image.LANCZOS) for s in SIZES]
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
    for i, icon in enumerate(icons[:5]):
        sheet.alpha_composite(icon.resize((192, 192), Image.NEAREST), (10 + i * 204, 2 * 296 + 20))
    sheet.save(os.path.join(TOOLS, "icon_preview.png"))
    print("wrote reliquary.ico, reliquary.png, tools/icon_preview.png")


if __name__ == "__main__":
    main()
