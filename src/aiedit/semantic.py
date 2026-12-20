"""Поиск по смыслу кадров: косинусная близость запроса к эмбеддингам SigLIP 2 (NumPy, FAISS не нужен)."""

import sqlite3
import threading
from dataclasses import dataclass

import numpy as np

from . import config
from .media import media_dir

_cache: dict[str, tuple[float, np.ndarray]] = {}   # media_id -> (mtime файла, матрица float16)
_lock = threading.Lock()


@dataclass
class FrameHit:
    media_id: str
    shot_idx: int
    time: float       # лучший кадр шота
    cos: float


def matrix(media_id: str) -> np.ndarray | None:
    path = media_dir(media_id) / "embeddings.npy"
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    with _lock:
        hit = _cache.get(media_id)
        if hit is None or hit[0] != mtime:
            hit = _cache[media_id] = (mtime, np.load(path))
        return hit[1]


def search(con: sqlite3.Connection, query_vec: np.ndarray, media_id: str | None, top_k: int) -> list[FrameHit]:
    """Лучшие шоты по похожести лучшего кадра шота. query_vec: L2-нормированный float32 [d]."""
    ids = [media_id] if media_id else [r[0] for r in con.execute("SELECT DISTINCT media_id FROM shot_frames")]
    hits: list[FrameHit] = []
    for mid in ids:
        m = matrix(mid)
        if m is None:
            continue
        rows = con.execute("SELECT shot_idx, time FROM shot_frames WHERE media_id=? ORDER BY row", (mid,)).fetchall()
        if len(rows) != len(m):
            continue    # индекс и файл разошлись (идёт пересчёт): пропускаем, а не врём
        scores = m.astype(np.float32) @ query_vec
        shot_idx = np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows))
        times = np.fromiter((r[1] for r in rows), dtype=np.float64, count=len(rows))
        for s in np.unique(shot_idx):
            sel = np.flatnonzero(shot_idx == s)
            best = sel[np.argmax(scores[sel])]
            hits.append(FrameHit(mid, int(s), float(times[best]), float(scores[best])))
    hits.sort(key=lambda h: -h.cos)
    return hits[:top_k]
