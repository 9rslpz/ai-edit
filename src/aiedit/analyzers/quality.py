"""Качество кадра: яркость и резкость по прокси (CPU). Нужны штрафам «тёмный» и «размытый кадр» в подборе моментов."""

import sqlite3

import numpy as np

from ..media import Media, iter_video_frames
from .base import Analyzer

SIZE = (160, 160)


class Quality(Analyzer):
    name = "quality"
    version = "2"
    depends_on = ["proxy"]

    def skip_reason(self, media: Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        import cv2

        rows = []
        for t, g in iter_video_frames(media.dir / "proxy.mp4", size=SIZE, gray=True):
            lap = cv2.Laplacian(g, cv2.CV_64F)
            rows.append((media.id, round(t, 3), round(float(g.mean()) / 255.0, 4), round(float(np.log1p(lap.var())), 4),
                         round(float(np.percentile(g, 95)) / 255.0, 4)))
        with db:
            db.execute("DELETE FROM frame_quality WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO frame_quality(media_id, time, luma, sharp, peak) VALUES (?,?,?,?,?)", rows)
