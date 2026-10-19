"""Draw the app icons into static/. Dev-only: needs Pillow, the server does not.

    python3 tools/make_icons.py

Two server units stacked: each has a CPU light (CPU1 blue, CPU2 orange, the chart colors),
three drive-bay slots and a green status light. The art sits inside the middle 80% so
Android's maskable crop and iOS's rounded corners never cut it. static/icon.svg is the
same drawing for browser tabs; keep the two in step by hand.
"""
import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "..", "static")
SUPERSAMPLE = 4
BG = (11, 12, 12, 255)
UNIT, UNIT_EDGE = (35, 36, 33, 255), (62, 63, 58, 255)
SLOT = (84, 83, 77, 255)
GOOD = (61, 220, 132)
CPUS = (((42, 120, 214), 146), ((235, 104, 52), 266))  # (color, unit top y) on a 512 grid
GLOW_ALPHA = 70
HOME_SCALE = 1.12  # home screen: stays inside the maskable safe zone
TAB_SCALE = 1.3    # browser tab: nothing crops it, and 16 px needs every pixel


def draw(size, rounded, art_scale):
    """One icon on a 512 grid, scaled to size. rounded=False fills the square (iOS/maskable).
    art_scale grows the drawing about the center, like the SVG's scale transform."""
    s = size * SUPERSAMPLE / 512
    k = s * art_scale
    full = size * SUPERSAMPLE

    def px(v):
        return round(full / 2 + (v - 256) * k)

    def box(x0, y0, x1, y1):
        return [px(x0), px(y0), px(x1), px(y1)]

    def dot(d, cx, cy, r, fill):
        d.ellipse(box(cx - r, cy - r, cx + r, cy + r), fill=fill)

    img = Image.new("RGBA", (full, full), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, full, full], radius=round((112 if rounded else 0) * s), fill=BG)
    for color, top in CPUS:
        d.rounded_rectangle(box(96, top, 416, top + 100), radius=round(26 * k), fill=UNIT,
                            outline=UNIT_EDGE, width=round(8 * k))
        for x in (214, 246, 278):
            d.rounded_rectangle(box(x, top + 28, x + 16, top + 72), radius=round(8 * k), fill=SLOT)

    # Lights: a soft halo layer under a solid dot.
    glow = Image.new("RGBA", (full, full), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    for color, top in CPUS:
        cy = top + 50
        for cx, c, r in ((152, color, 22), (360, GOOD, 17)):
            dot(g, cx, cy, r + 14, c + (GLOW_ALPHA,))
    img = Image.alpha_composite(img, glow)
    d = ImageDraw.Draw(img)
    for color, top in CPUS:
        cy = top + 50
        dot(d, 152, cy, 22, color + (255,))
        dot(d, 360, cy, 17, GOOD + (255,))
    return img.resize((size, size), Image.LANCZOS)


def main():
    out = {
        "icon-192.png": draw(192, False, HOME_SCALE),
        "icon-512.png": draw(512, False, HOME_SCALE),
        "apple-touch-icon.png": draw(180, False, HOME_SCALE).convert("RGB"),  # iOS wants no alpha
        "icon-32.png": draw(32, True, TAB_SCALE),
    }
    for name, img in out.items():
        img.save(os.path.join(STATIC, name), optimize=True)
    draw(256, True, TAB_SCALE).save(os.path.join(STATIC, "favicon.ico"), sizes=[(16, 16), (32, 32), (48, 48)])
    print("wrote", ", ".join(sorted(out) + ["favicon.ico"]))


if __name__ == "__main__":
    main()
