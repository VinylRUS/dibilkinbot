#!/usr/bin/env python3
"""Генератор шаблона-макета рамки для художника (v3.19.0, идея §5).

Пишет static/cosmetics/frame_template.png — 512×512, прозрачный фон:
- внешний bleed-круг (зона глóва/деталей, выходящих за край аватара)
- гайд аватара Ø 70% канвы (~358 px) — «перекрывать нельзя»
- safe-зона Ø 55% — гарантированно не закрыть лицо
- деления на 12/24 для радиальных деталей

Плюс памятка рядом: static/cosmetics/frame_template_readme.md.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 512
GOLD = (255, 215, 0, 180)     # гайды — заметные, но тонкие
RED = (255, 90, 90, 200)
BLUE = (90, 160, 255, 200)

OUT = Path("/home/z/my-project/repo/static/cosmetics/frame_template.png")


def main() -> None:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = cy = SIZE // 2

    # Гайд аватара: Ø 70% = 358 px — зону перекрывать нельзя
    r_avatar = 179
    d.ellipse([cx - r_avatar, cy - r_avatar, cx + r_avatar, cy + r_avatar],
              outline=RED, width=2)

    # Safe-зона: Ø 55% = 282 px — «точно не закрыть лицо»
    r_safe = 141
    d.ellipse([cx - r_safe, cy - r_safe, cx + r_safe, cy + r_safe],
              outline=BLUE, width=2)

    # Bleed-зона: внешний Ø 90% — рамка/декор живут между safe и bleed
    r_bleed = 230
    d.ellipse([cx - r_bleed, cy - r_bleed, cx + r_bleed, cy + r_bleed],
              outline=GOLD, width=2)

    # Деления: 12 секторов (тонкие) + 4 оси (заметнее)
    import math
    for i in range(24):
        ang = math.tau * i / 24
        r1 = r_avatar + 6
        r2 = r_bleed - 6
        major = i % 6 == 0
        w = 2 if major else 1
        d.line([(cx + r1 * math.cos(ang), cy + r1 * math.sin(ang)),
                (cx + r2 * math.cos(ang), cy + r2 * math.sin(ang))],
               fill=GOLD, width=w)

    # Центр-метка (аватар центр)
    d.line([(cx - 8, cy), (cx + 8, cy)], fill=BLUE, width=1)
    d.line([(cx, cy - 8), (cx, cy + 8)], fill=BLUE, width=1)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT)
    print(f"written: {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
