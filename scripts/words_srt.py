"""Субтитры «по слову» из индекса, чтобы проверить таймкоды на слух.

Запуск:  python scripts\\words_srt.py <media_id> [папка]
По умолчанию кладёт .srt рядом с исходным видео под тем же именем: VLC подхватит сам.
"""

import sys
from contextlib import closing
from pathlib import Path

from aiedit import db as dbm


def ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main(media_id: str, out_dir: str | None = None) -> Path:
    with closing(dbm.connect()) as con:
        path = Path(con.execute("SELECT path FROM media WHERE id=?", (media_id,)).fetchone()["path"])
        words = con.execute("SELECT start, end, text FROM words WHERE media_id=? ORDER BY start",
                            (media_id,)).fetchall()
    out = (Path(out_dir) if out_dir else path.parent) / (path.stem + ".srt")
    lines = []
    for i, w in enumerate(words, 1):
        lines += [str(i), f"{ts(w['start'])} --> {ts(w['end'])}", f"{w['text']}  [{w['start']:.2f}]", ""]
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
