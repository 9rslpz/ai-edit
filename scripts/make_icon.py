"""Рисует значок VOLUMED (строгий монохромный геометрический V в стиле Palantir) и сохраняет scripts/volumed-v.ico.

    python scripts/make_icon.py            пересобрать volumed-v.ico
    python scripts/make_icon.py --png out.png    ещё и сохранить картинку 256 px для просмотра
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).parent / "volumed-v.ico"
SIZES = [16, 24, 32, 48, 64, 128, 256]
BG = (9, 11, 14, 255)
EDGE = (42, 47, 58, 255)
BLUE = (77, 124, 255, 255)
STEEL = (130, 140, 158, 255)


def draw(size: int) -> Image.Image:
    k = 8                                       # рисуем крупнее и уменьшаем: гладкие края
    s = size * k
    u = s / 32
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # строгая обсидиановая плитка с тонкой стальной кромкой
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=4.2 * u, fill=EDGE)
    d.rounded_rectangle((0.8 * u, 0.8 * u, s - 1 - 0.8 * u, s - 1 - 0.8 * u), radius=3.6 * u, fill=BG)

    # острый геометрический V без скруглённых концов
    v_poly = [
        (7.0 * u, 7.0 * u),
        (11.0 * u, 7.0 * u),
        (16.0 * u, 19.2 * u),
        (21.0 * u, 7.0 * u),
        (25.0 * u, 7.0 * u),
        (17.7 * u, 23.0 * u),
        (14.3 * u, 23.0 * u),
    ]
    d.polygon(v_poly, fill=BLUE)

    # строгая базовая риска под вершиной (визуальный якорь)
    d.rectangle((10.5 * u, 25.4 * u, 21.5 * u, 27.2 * u), fill=STEEL)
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
