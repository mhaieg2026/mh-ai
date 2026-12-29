"""أيقونة MH AI: دايرة ذهبية بخط MH على خلفية سودا — لكل مقاسات أندرويد.

بيتولّد منها:
* أيقونة launcher عادية (48 → 192) ونسخة round.
* adaptive icon: طبقة أمامية شفافة (الدايرة في نطاق الأمان) + خلفية سودا.
"""

from __future__ import annotations

import os
from PIL import Image, ImageDraw, ImageFont

INK = (14, 15, 18)
GOLD = (201, 162, 39)
FONT = "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
OUT = "mobile/android-icons/res"
BASE = 1024


def draw_logo(size: int, circle_ratio: float, background: tuple[int, int, int] | None) -> Image.Image:
    """الدايرة الذهبية وMH جواها. background=None معناها طبقة شفافة."""
    img = Image.new("RGBA", (size, size), background + (255,) if background else (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    diameter = int(size * circle_ratio)
    left = (size - diameter) // 2
    top = (size - diameter) // 2
    draw.ellipse([left, top, left + diameter, top + diameter], fill=GOLD + (255,))
    # الخط: ارتفاع الحروف ~ 34% من قطر الدايرة، واتنين متساويين في العرض.
    text = "MH"
    target = int(diameter * 0.40)
    font_size = target
    font = ImageFont.truetype(FONT, font_size)
    box = draw.textbbox((0, 0), text, font=font)
    while (box[2] - box[0]) > diameter * 0.62 and font_size > 10:
        font_size -= 4
        font = ImageFont.truetype(FONT, font_size)
        box = draw.textbbox((0, 0), text, font=font)
    width = box[2] - box[0]
    height = box[3] - box[1]
    draw.text(
        (size / 2 - width / 2 - box[0], size / 2 - height / 2 - box[1]),
        text,
        font=font,
        fill=INK + (255,),
    )
    return img


def rounded(img: Image.Image, size: int) -> Image.Image:
    """قص دايرة كاملة للنسخة round."""
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, size, size], fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


DENSITIES = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
FOREGROUND = {"mdpi": 108, "hdpi": 162, "xhdpi": 216, "xxhdpi": 324, "xxxhdpi": 432}


def main() -> None:
    os.makedirs("mobile/assets", exist_ok=True)
    # معاينة للموافقة: الأيقونة كما ستظهر على الشاشة.
    preview = draw_logo(512, 0.74, INK)
    preview.convert("RGB").save("mobile/assets/icon-preview-512.png")
    draw_logo(1024, 0.74, INK).convert("RGB").save("mobile/assets/icon-master-1024.png")

    for name, px in DENSITIES.items():
        folder = os.path.join(OUT, f"mipmap-{name}")
        os.makedirs(folder, exist_ok=True)
        full = draw_logo(px, 0.74, INK)
        full.save(os.path.join(folder, "ic_launcher.png"))
        rounded(full, px).save(os.path.join(folder, "ic_launcher_round.png"))
    for name, px in FOREGROUND.items():
        folder = os.path.join(OUT, f"mipmap-{name}")
        # 0.62 = نطاق الأمان في الـadaptive icon (66 من 108).
        draw_logo(px, 0.62, None).save(os.path.join(folder, "ic_launcher_foreground.png"))

    anydpi = os.path.join(OUT, "mipmap-anydpi-v26")
    os.makedirs(anydpi, exist_ok=True)
    adaptive = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <background android:drawable="@color/ic_launcher_background"/>\n'
        '    <foreground android:drawable="@mipmap/ic_launcher_foreground"/>\n'
        '</adaptive-icon>\n'
    )
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        with open(os.path.join(anydpi, name), "w", encoding="utf-8") as handle:
            handle.write(adaptive)
    values = os.path.join(OUT, "values")
    os.makedirs(values, exist_ok=True)
    with open(os.path.join(values, "ic_launcher_background.xml"), "w", encoding="utf-8") as handle:
        handle.write(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<resources>\n"
            '    <color name="ic_launcher_background">#0E0F12</color>\n'
            "</resources>\n"
        )
    print("icons written")


if __name__ == "__main__":
    main()
