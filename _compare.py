"""Side-by-side comparison: original + N whitened variants in one PNG.

Usage:
  python _compare.py "Card Name" [SET]
  python _compare.py "Card Name" [SET] T B L R C   # single variant
"""
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from mtgwb import (
    fetch_named, fetch_image, _image_url, _is_old_frame,
    FrameConfig, whiten_border, IMG_W, IMG_H,
)

name = sys.argv[1] if len(sys.argv) > 1 else "Lightning Bolt"
set_code = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None

card = fetch_named(name, set_code)
url = _image_url(card)
orig = fetch_image(url)

if len(sys.argv) >= 8:
    variants = [tuple(int(x) for x in sys.argv[3:8])]
else:
    # Sweep: each tuple = (top, bottom, left, right, corner)
    variants = [
        (32, 29, 29, 29, 20),
        (36, 29, 29, 29, 20),
        (40, 29, 29, 29, 20),
        (44, 29, 29, 29, 20),
    ]

panels = [("original", orig)]
for v in variants:
    cfg = FrameConfig(border_top=v[0], border_bottom=v[1], border_left=v[2],
                      border_right=v[3], corner_radius=v[4])
    panels.append((f"t{v[0]} b{v[1]} l{v[2]} r{v[3]} c{v[4]}",
                   whiten_border(orig.copy(), cfg)))

# Stitch horizontally
label_h = 40
panel_w = IMG_W // 2  # half-size to keep file manageable
panel_h = IMG_H // 2
sheet = Image.new("RGB", (panel_w * len(panels), panel_h + label_h),
                  (240, 240, 240))
draw = ImageDraw.Draw(sheet)
try:
    font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 16)
except OSError:
    font = ImageFont.load_default()

for i, (label, img) in enumerate(panels):
    thumb = img.convert("RGB").resize((panel_w, panel_h), Image.LANCZOS)
    sheet.paste(thumb, (i * panel_w, label_h))
    draw.text((i * panel_w + 8, 10), label, fill=(0, 0, 0), font=font)

out = Path("compare")
out.mkdir(exist_ok=True)
slug = name.replace(" ", "_")
sheet_path = out / f"{slug}_sweep.png"
sheet.save(sheet_path)
print(f"Frame: {card.get('frame')}  Border: {card.get('border_color')}")
print(f"Wrote {sheet_path}")
