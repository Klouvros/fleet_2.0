#!/usr/bin/env python3
"""
Generate crisp static PNG app icons for Fleet 2.0 PWA under `static/icons/`
using Pillow (zero Node.js / external design dependencies).

Design:
- Dark slate (#0f172a) rounded-friendly solid background
- Emerald (#10b981) subtle accent ring & badge dot
- Centered "F2" + "QML" monogram strictly within the inner 60% safe zone
  (~20% outer padding on every side so Android adaptive masks never clip)

Outputs:
- static/icons/icon-192.png       (192x192)
- static/icons/icon-512.png       (512x512)
- static/icons/apple-touch-icon.png (180x180)
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT_DIR = Path(__file__).resolve().parent.parent
ICONS_DIR = ROOT_DIR / "static" / "icons"

BG_SLATE = (15, 23, 42, 255)         # #0f172a
CARD_SLATE = (30, 41, 59, 255)       # #1e293b
BORDER_SLATE = (51, 65, 85, 255)     # #334155
EMERALD = (16, 185, 129, 255)        # #10b981
EMERALD_SOFT = (52, 211, 153, 255)   # #34d399
WHITE = (255, 255, 255, 255)
MUTED = (148, 163, 184, 255)         # #94a3b8


def _load_font(size: int, *, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Resolve a crisp geometric sans-serif TrueType font on Windows/Linux/macOS."""
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_icon(target_size: int) -> Image.Image:
    """Render at 4x supersampling and downscale with LANCZOS for crisp anti-aliased edges."""
    scale = 4
    size = target_size * scale
    img = Image.new("RGBA", (size, size), BG_SLATE)
    draw = ImageDraw.Draw(img)

    # Outer 20% safe-zone padding so Android adaptive masks never clip artwork
    pad = int(round(size * 0.19))
    inner_box = [pad, pad, size - pad, size - pad]
    inner_radius = int(round(size * 0.13))
    stroke_w = max(2, int(round(size * 0.014)))

    # Subtle elevated inner badge panel inside the safe zone
    draw.rounded_rectangle(
        inner_box,
        radius=inner_radius,
        fill=CARD_SLATE,
        outline=BORDER_SLATE,
        width=stroke_w,
    )

    # Emerald top accent bar centered cleanly inside the inner badge
    bar_w = int(round(size * 0.24))
    bar_h = max(4, int(round(size * 0.022)))
    bar_x0 = (size - bar_w) // 2
    bar_y0 = pad + int(round(size * 0.065))
    draw.rounded_rectangle(
        [bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h],
        radius=bar_h // 2,
        fill=EMERALD,
    )

    # Primary monogram: "F2" (F in white, 2 in emerald)
    f2_font = _load_font(int(round(size * 0.29)), bold=True)
    bbox_f = draw.textbbox((0, 0), "F", font=f2_font)
    bbox_2 = draw.textbbox((0, 0), "2", font=f2_font)
    w_f = bbox_f[2] - bbox_f[0]
    w_2 = bbox_2[2] - bbox_2[0]
    h_f2 = max(bbox_f[3] - bbox_f[1], bbox_2[3] - bbox_2[1])
    kern = int(round(size * 0.012))
    total_w = w_f + kern + w_2

    text_x = (size - total_w) // 2
    text_y = int(round(size * 0.44)) - (h_f2 // 2) - bbox_f[1]

    draw.text((text_x - bbox_f[0], text_y), "F", font=f2_font, fill=WHITE)
    draw.text((text_x + w_f + kern - bbox_2[0], text_y), "2", font=f2_font, fill=EMERALD_SOFT)

    # Subtitle monogram: "QML" centered below inside safe zone
    sub_font = _load_font(int(round(size * 0.088)), bold=True)
    sub_text = "QML"
    sub_bbox = draw.textbbox((0, 0), sub_text, font=sub_font)
    sub_w = sub_bbox[2] - sub_bbox[0]
    sub_h = sub_bbox[3] - sub_bbox[1]
    sub_x = (size - sub_w) // 2 - sub_bbox[0]
    sub_y = (size - pad) - int(round(size * 0.105)) - (sub_h // 2) - sub_bbox[1]
    draw.text((sub_x, sub_y), sub_text, font=sub_font, fill=MUTED)

    out = img.resize((target_size, target_size), Image.Resampling.LANCZOS)
    return out.convert("RGB")


def main() -> None:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    targets = [
        ("icon-192.png", 192),
        ("icon-512.png", 512),
        ("apple-touch-icon.png", 180),
    ]
    for filename, px in targets:
        dest = ICONS_DIR / filename
        icon = render_icon(px)
        icon.save(dest, format="PNG", optimize=True)
        print(f"[OK] Generated {dest.relative_to(ROOT_DIR)} ({px}x{px}, {dest.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
