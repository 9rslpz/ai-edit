"""Рисует значок VOLUMED (синяя буква V на чёрной плитке, как favicon.svg) и сохраняет scripts/volumed-v.ico.

    python scripts/make_icon.py            пересобрать volumed-v.ico
    python scripts/make_icon.py --png out.png    ещё и сохранить картинку 256 px для просмотра
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).parent / "volumed-v.ico"
SIZES = [16, 24, 32, 48, 64, 128, 256]
BLACK, EDGE, BLUE = (0, 0, 0, 255), (28, 38, 62, 255), (77, 124, 255, 255)
V = [(8.2, 7.5), (16.0, 25.0), (23.8, 7.5)]     # вершины буквы в сетке 32 x 32
STROKE = 5.4                                    # толщина штриха в той же сетке


def draw(size: int) -> Image.Image:
    k = 8                                       # рисуем крупнее и уменьшаем: гладкие края
    s = size * k
    u = s / 32
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # тонкая светлая кромка, чтобы чёрная плитка не сливалась с тёмной панелью задач
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=7 * u, fill=EDGE)
    d.rounded_rectangle((0.7 * u, 0.7 * u, s - 1 - 0.7 * u, s - 1 - 0.7 * u), radius=6.3 * u, fill=BLACK)
    pts = [(x * u, y * u) for x, y in V]
    d.line(pts, fill=BLUE, width=round(STROKE * u), joint="curve")
    r = STROKE * u / 2
    for x, y in (pts[0], pts[-1]):              # скруглённые концы штрихов
        d.ellipse((x - r, y - r, x + r, y + r), fill=BLUE)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    big = draw(256)
    big.save(OUT, format="ICO", sizes=[(n, n) for n in SIZES], append_images=[draw(n) for n in SIZES if n != 256])
    print(OUT, OUT.stat().st_size, "байт")
    if "--png" in sys.argv:
        png = Path(sys.argv[sys.argv.index("--png") + 1])
        sheet = Image.new("RGBA", (256 + 32 + 48 + 16 + 5 * 12, 256), (30, 33, 40, 255))
        x = 12
        for n in (256, 48, 32, 16):
            im = draw(n)
            sheet.paste(im, (x, 0 if n == 256 else 12), im)
            x += n + 12
        sheet.save(png)
        print(png)
