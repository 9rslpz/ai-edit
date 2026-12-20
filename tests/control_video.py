"""Контрольное видео из настоящих клипов tests/media с заранее известными границами.

Известная разметка (кадры при 30 fps, всего 999):
  0-180    клип A (576x576); внутри него настоящая жёсткая склейка на кадре 148 (на белый кадр)
  180      жёсткая склейка на клип B, который начинается с чёрного (проявление 180-191)
  330-360  растворение B -> C
  480-510  затемнение через чёрное C -> A
  639-660  шторка A -> B
  819      джамп-кат внутри клипа B (с 16-й секунды сразу на 30-ю)
"""

import subprocess
from pathlib import Path

from aiedit import config

MEDIA = Path(__file__).parent / "media"
A = MEDIA / "video5370582477360375891.mp4"
B = MEDIA / "video5424589616638373659.mp4"
C = MEDIA / "video5424589616638373660.mp4"
SEGMENTS = [(A, 0, 6), (B, 0, 6), (C, 0, 6), (A, 6, 6), (B, 10, 6), (B, 30, 6)]


def available() -> bool:
    return all(p.exists() for p in (A, B, C))


def build(out: Path) -> Path:
    fc = []
    for i, (_, ss, d) in enumerate(SEGMENTS):
        fc.append(f"[{i}:v]trim=start={ss}:duration={d},setpts=PTS-STARTPTS,fps=30,"
                  f"scale=640:480:force_original_aspect_ratio=decrease,pad=640:480:(ow-iw)/2:(oh-ih)/2,"
                  f"setsar=1,format=yuv420p,settb=AVTB[v{i}]")
    fc += ["[v0][v1]concat=n=2:v=1:a=0[c1]",
           "[c1][v2]xfade=transition=dissolve:duration=1:offset=11[c2]",
           "[c2][v3]xfade=transition=fadeblack:duration=1:offset=16[c3]",
           "[c3][v4]xfade=transition=wipeleft:duration=0.7:offset=21.3[c4]",
           "[c4][v5]concat=n=2:v=1:a=0[out]"]
    args = [config.FFMPEG, "-nostdin", "-y", "-v", "error"]
    for f, _, _ in SEGMENTS:
        args += ["-i", str(f)]
    args += ["-filter_complex", ";".join(fc), "-map", "[out]", "-an", "-c:v", "libx264", "-crf", "18", str(out)]
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL)
    return out
