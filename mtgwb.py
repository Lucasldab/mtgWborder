"""MTG white-border proxy generator.

Fetch cards from Scryfall, replace black border with white, output PNGs or 9-up PDF.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from PIL import Image, ImageDraw

SCRYFALL_API = "https://api.scryfall.com"
USER_AGENT = "mtgWborder/0.1"
REQUEST_DELAY_S = 0.1  # Scryfall asks for 50-100ms between requests

# Scryfall PNG image dimensions
IMG_W, IMG_H = 745, 1040

# Print sizing: real MTG card = 2.5" x 3.5" at 300 DPI = 750 x 1050
PRINT_W, PRINT_H = 750, 1050
PAGE_DPI = 300
PAGE_W, PAGE_H = int(8.5 * PAGE_DPI), int(11 * PAGE_DPI)  # US Letter


@dataclass(frozen=True)
class FrameConfig:
    """Border geometry for one frame style. All values in source-image pixels."""

    border_top: int
    border_bottom: int
    border_left: int
    border_right: int
    corner_radius: int

    @classmethod
    def modern(cls) -> "FrameConfig":
        return cls(border_top=36, border_bottom=29, border_left=29,
                   border_right=29, corner_radius=20)

    @classmethod
    def old(cls) -> "FrameConfig":
        return cls(border_top=42, border_bottom=42, border_left=35,
                   border_right=35, corner_radius=26)


# ---------- Scryfall ----------

def _is_old_frame(card: dict) -> bool:
    """Pre-8th-Edition frames use thicker borders."""
    return card.get("frame") in {"1993", "1997"}


def _image_url(card: dict) -> str | None:
    if "image_uris" in card:
        return card["image_uris"].get("png")
    # Double-faced: take front face
    faces = card.get("card_faces") or []
    if faces and "image_uris" in faces[0]:
        return faces[0]["image_uris"].get("png")
    return None


def fetch_named(name: str, set_code: str | None = None) -> dict:
    params: dict[str, str] = {"exact": name}
    if set_code:
        params["set"] = set_code
    r = requests.get(
        f"{SCRYFALL_API}/cards/named",
        params=params,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=30,
    )
    if r.status_code == 404:
        raise LookupError(f"Card not found: {name!r}"
                          + (f" in set {set_code!r}" if set_code else ""))
    r.raise_for_status()
    time.sleep(REQUEST_DELAY_S)
    return r.json()


def fetch_collection(names: list[str]) -> list[dict]:
    """Batched lookup. Scryfall caps at 75 identifiers per request."""
    out: list[dict] = []
    for i in range(0, len(names), 75):
        chunk = names[i : i + 75]
        body = {"identifiers": [{"name": n} for n in chunk]}
        r = requests.post(
            f"{SCRYFALL_API}/cards/collection",
            json=body,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=60,
        )
        r.raise_for_status()
        data = r.json()
        out.extend(data.get("data", []))
        for miss in data.get("not_found", []):
            print(f"  ! not found: {miss.get('name')}", file=sys.stderr)
        time.sleep(REQUEST_DELAY_S)
    return out


def fetch_image(url: str) -> Image.Image:
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    r.raise_for_status()
    time.sleep(REQUEST_DELAY_S)
    return Image.open(io.BytesIO(r.content)).convert("RGBA")


# ---------- Decklist parsing ----------

# Matches: "4 Lightning Bolt", "4x Lightning Bolt", "4 Lightning Bolt (M11) 146",
# optionally with leading "SB:" or "Sideboard:" prefix (stripped).
_LINE_RE = re.compile(
    r"""^\s*
        (?:SB:\s*|Sideboard:\s*)?
        (?P<count>\d+)\s*x?\s+
        (?P<name>.+?)
        (?:\s*\([A-Za-z0-9]+\)\s*[\w-]*)?     # optional set + collector
        \s*$""",
    re.VERBOSE,
)


def parse_decklist(text: str) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if line.lower() in {"deck", "sideboard", "commander", "companion", "maybeboard"}:
            continue
        m = _LINE_RE.match(line)
        if not m:
            print(f"  ! skipping unparseable line: {line!r}", file=sys.stderr)
            continue
        entries.append((int(m["count"]), m["name"].strip()))
    return entries


# ---------- Border whitening ----------

def whiten_border(img: Image.Image, cfg: FrameConfig) -> Image.Image:
    """Paint a white rounded-rect frame over the card's black border.

    Strategy: build a mask of the border region (everything between the outer
    rounded rect and the inner rounded rect), then fill those pixels white on
    a copy of the image. Preserves original pixels in the card art region and
    keeps transparent pixels outside the outer corner radius.
    """
    if img.size != (IMG_W, IMG_H):
        img = img.resize((IMG_W, IMG_H), Image.LANCZOS)

    bt, bb, bl, br = (
        cfg.border_top, cfg.border_bottom, cfg.border_left, cfg.border_right,
    )
    r_out = cfg.corner_radius
    r_in = max(r_out - min(bt, bb, bl, br), 4)

    # Border region mask: outer rounded rect minus inner rounded rect.
    mask = Image.new("L", img.size, 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle((0, 0, IMG_W - 1, IMG_H - 1), radius=r_out, fill=255)
    d.rounded_rectangle(
        (bl, bt, IMG_W - 1 - br, IMG_H - 1 - bb), radius=r_in, fill=0
    )

    white = Image.new("RGBA", img.size, (255, 255, 255, 255))
    out = img.copy()
    out.paste(white, (0, 0), mask)
    return out


# ---------- Calibration ----------

def _is_white(px: tuple[int, ...], threshold: int = 230) -> bool:
    """RGB pixel is 'white-border white' if all channels above threshold."""
    return px[0] >= threshold and px[1] >= threshold and px[2] >= threshold


def _scan_to_frame(
    pixel_at, length: int, run_required: int = 3
) -> int:
    """Walk indices 0..length-1 calling pixel_at(i) until run_required
    consecutive non-white pixels appear. Returns the index where the run
    starts (i.e. the border thickness)."""
    run = 0
    for i in range(length):
        if _is_white(pixel_at(i)):
            run = 0
        else:
            run += 1
            if run >= run_required:
                return i - run_required + 1
    return 0


def calibrate(img: Image.Image) -> dict:
    """Measure border thickness + corner radius from a white-bordered card.

    Strategy:
      - border thickness: from each edge, scan toward center along several
        offset probes (not just the midline — center column may hit title
        text). Take the median; require 3 consecutive non-white pixels to
        confirm a true frame edge (defeats PNG noise).
      - corner radius: along the top/bottom edges, walk inward until the
        first opaque-and-white pixel. That offset = outer arc radius.
    """
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()

    # Probe multiple offsets from the midline so we don't sit on the title
    # text or a vertical color band.
    cx, cy = w // 2, h // 2
    x_probes = [cx - 80, cx - 40, cx, cx + 40, cx + 80]
    y_probes = [cy - 120, cy - 60, cy, cy + 60, cy + 120]

    top_vals = [_scan_to_frame(lambda i, x=x: px[x, i], h) for x in x_probes]
    bot_vals = [
        _scan_to_frame(lambda i, x=x: px[x, h - 1 - i], h) for x in x_probes
    ]
    left_vals = [_scan_to_frame(lambda i, y=y: px[i, y], w) for y in y_probes]
    right_vals = [
        _scan_to_frame(lambda i, y=y: px[w - 1 - i, y], w) for y in y_probes
    ]

    def median(vals: list[int]) -> int:
        s = sorted(vals)
        return s[len(s) // 2]

    top, bot, left, right = (
        median(top_vals), median(bot_vals), median(left_vals), median(right_vals)
    )
    border = round((top + bot + left + right) / 4)

    # 2) Corner radius: scan top-left corner. The outer arc has radius r when
    # the first fully-transparent-or-out-of-card pixel meets the white border.
    # Simpler proxy: along the top edge (y=0), find the first x where pixel is
    # white. That x equals the corner radius (sub-pixel error ~1px).
    rgba = img.convert("RGBA").load()
    r_top_left = next(
        (x for x in range(w) if rgba[x, 0][3] > 0 and _is_white(rgba[x, 0])),
        0,
    )
    r_top_right = next(
        (x for x in range(w) if rgba[w - 1 - x, 0][3] > 0 and _is_white(rgba[w - 1 - x, 0])),
        0,
    )
    r_bot_left = next(
        (x for x in range(w) if rgba[x, h - 1][3] > 0 and _is_white(rgba[x, h - 1])),
        0,
    )
    r_bot_right = next(
        (x for x in range(w) if rgba[w - 1 - x, h - 1][3] > 0 and _is_white(rgba[w - 1 - x, h - 1])),
        0,
    )
    corner = round((r_top_left + r_top_right + r_bot_left + r_bot_right) / 4)

    return {
        "size": (w, h),
        "border_top": top,
        "border_bottom": bot,
        "border_left": left,
        "border_right": right,
        "border_top_samples": top_vals,
        "border_bottom_samples": bot_vals,
        "border_left_samples": left_vals,
        "border_right_samples": right_vals,
        "border_avg": border,
        "corner_top_left": r_top_left,
        "corner_top_right": r_top_right,
        "corner_bot_left": r_bot_left,
        "corner_bot_right": r_bot_right,
        "corner_avg": corner,
    }


def run_calibrate(name: str, set_code: str | None) -> int:
    print(f"Fetching {name!r}" + (f" from set {set_code!r}" if set_code else ""))
    card = fetch_named(name, set_code)
    if card.get("border_color") != "white":
        print(f"  ! warning: border_color={card.get('border_color')!r} "
              f"(want 'white' for calibration)", file=sys.stderr)
    url = _image_url(card)
    if not url:
        print("No image available.", file=sys.stderr)
        return 1
    img = fetch_image(url)
    m = calibrate(img)

    print()
    print(f"Image size: {m['size'][0]} x {m['size'][1]}")
    print(f"Frame: {card.get('frame')}  Border color: {card.get('border_color')}")
    print()
    print("Border thickness (px, median of 5 probes per edge):")
    print(f"  top    = {m['border_top']}  samples={m['border_top_samples']}")
    print(f"  bottom = {m['border_bottom']}  samples={m['border_bottom_samples']}")
    print(f"  left   = {m['border_left']}  samples={m['border_left_samples']}")
    print(f"  right  = {m['border_right']}  samples={m['border_right_samples']}")
    print(f"  avg    = {m['border_avg']}")
    print()
    print("Corner radius (px):")
    print(f"  top-left     = {m['corner_top_left']}")
    print(f"  top-right    = {m['corner_top_right']}")
    print(f"  bottom-left  = {m['corner_bot_left']}")
    print(f"  bottom-right = {m['corner_bot_right']}")
    print(f"  avg          = {m['corner_avg']}")
    print()
    label = "old" if _is_old_frame(card) else "modern"
    bv = round((m["border_top"] + m["border_bottom"]) / 2)
    bh = round((m["border_left"] + m["border_right"]) / 2)
    print(f"Suggested FrameConfig.{label}():")
    print(f"  return cls(border_v={bv}, border_h={bh}, "
          f"corner_radius={m['corner_avg']})")
    return 0


# ---------- Output ----------

def save_png(img: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")


def build_pdf(cards: list[Image.Image], path: Path) -> None:
    """9-up (3x3) US Letter @ 300 DPI."""
    if not cards:
        raise ValueError("No cards to render")

    cols, rows = 3, 3
    grid_w, grid_h = cols * PRINT_W, rows * PRINT_H
    margin_x = (PAGE_W - grid_w) // 2
    margin_y = (PAGE_H - grid_h) // 2

    pages: list[Image.Image] = []
    for page_start in range(0, len(cards), cols * rows):
        page = Image.new("RGB", (PAGE_W, PAGE_H), (255, 255, 255))
        chunk = cards[page_start : page_start + cols * rows]
        for idx, card in enumerate(chunk):
            cx, cy = idx % cols, idx // cols
            resized = card.convert("RGB").resize((PRINT_W, PRINT_H), Image.LANCZOS)
            page.paste(resized, (margin_x + cx * PRINT_W, margin_y + cy * PRINT_H))
        pages.append(page)

    path.parent.mkdir(parents=True, exist_ok=True)
    pages[0].save(
        path, "PDF", resolution=PAGE_DPI, save_all=True, append_images=pages[1:]
    )


# ---------- Pipeline ----------

def process_card(card: dict, override: FrameConfig | None = None) -> Image.Image | None:
    url = _image_url(card)
    if not url:
        print(f"  ! no image for {card.get('name')}", file=sys.stderr)
        return None
    if override is not None:
        cfg = override
    else:
        cfg = FrameConfig.old() if _is_old_frame(card) else FrameConfig.modern()
    img = fetch_image(url)
    return whiten_border(img, cfg)


def slugify(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    return s or "card"


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    override: FrameConfig | None = None
    if any([args.border_top, args.border_bottom, args.border_left,
            args.border_right, args.corner_radius]):
        d = FrameConfig.modern()
        override = FrameConfig(
            border_top=args.border_top or d.border_top,
            border_bottom=args.border_bottom or d.border_bottom,
            border_left=args.border_left or d.border_left,
            border_right=args.border_right or d.border_right,
            corner_radius=args.corner_radius or d.corner_radius,
        )

    # Resolve cards
    if args.decklist:
        text = Path(args.decklist).read_text(encoding="utf-8")
        entries = parse_decklist(text)
        unique = list({n for _, n in entries})
        print(f"Fetching {len(unique)} unique cards from {len(entries)} entries...")
        fetched = fetch_collection(unique)
        by_name = {c["name"]: c for c in fetched}
        # Lowercase fallback for case-insensitive match
        by_name_ci = {c["name"].lower(): c for c in fetched}
        ordered: list[dict] = []
        for count, name in entries:
            card = by_name.get(name) or by_name_ci.get(name.lower())
            if not card:
                print(f"  ! skipping (not found): {name}", file=sys.stderr)
                continue
            ordered.extend([card] * count)
        cards_data = ordered
    else:
        print(f"Fetching: {args.card}")
        cards_data = [fetch_named(args.card)]

    if not cards_data:
        print("No cards resolved.", file=sys.stderr)
        return 1

    # Process
    print(f"Processing {len(cards_data)} card images...")
    images: list[Image.Image] = []
    for i, c in enumerate(cards_data, 1):
        print(f"  [{i}/{len(cards_data)}] {c['name']}")
        img = process_card(c, override=override)
        if img is not None:
            images.append(img)

    if not images:
        print("Nothing to output.", file=sys.stderr)
        return 1

    # Output
    if args.format == "pdf":
        target = out_dir if out_dir.suffix.lower() == ".pdf" else out_dir / "deck.pdf"
        build_pdf(images, target)
        print(f"Wrote PDF: {target} ({len(images)} cards, "
              f"{(len(images) + 8) // 9} pages)")
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        seen: dict[str, int] = {}
        for card, img in zip(cards_data, images):
            base = slugify(card["name"])
            seen[base] = seen.get(base, 0) + 1
            suffix = f"_{seen[base]}" if seen[base] > 1 else ""
            save_png(img, out_dir / f"{base}{suffix}.png")
        print(f"Wrote {len(images)} PNGs to {out_dir}/")

    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description="Generate white-bordered MTG card images from Scryfall."
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--card", help="Single card name (exact match)")
    src.add_argument("--decklist", help="Path to decklist file")
    src.add_argument(
        "--calibrate", metavar="NAME",
        help="Measure border + corner radius from a white-bordered reference card",
    )
    p.add_argument(
        "--set", dest="set_code", default=None,
        help="Set code for --calibrate (e.g. 9ed, 3ed, 4ed)",
    )
    p.add_argument(
        "--format", choices=("png", "pdf"), default="pdf",
        help="Output format (default: pdf, 9 cards per page)",
    )
    p.add_argument(
        "--out", default="out",
        help="Output directory (or .pdf path for pdf format)",
    )
    p.add_argument("--border-top", type=int, default=0)
    p.add_argument("--border-bottom", type=int, default=0)
    p.add_argument("--border-left", type=int, default=0)
    p.add_argument("--border-right", type=int, default=0)
    p.add_argument("--corner-radius", type=int, default=0,
                   help="Override outer corner radius in px")
    args = p.parse_args()
    if args.calibrate:
        return run_calibrate(args.calibrate, args.set_code)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
