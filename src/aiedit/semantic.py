"""Поиск по смыслу кадров: косинусная близость запроса к эмбеддингам SigLIP 2 (NumPy, FAISS не нужен).

Поддерживает версионирование файлов по пространству векторов:
    data/<media_id>/embeddings_<space_id>.npy
с прозрачным fallback на классический data/<media_id>/embeddings.npy для уже проиндексированных видео.
"""

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import models_registry
from .media import media_dir
from .vram import models as vram_models

_cache: dict[str, tuple[str, float, np.ndarray]] = {}   # media_id -> (path, mtime, матрица float16)
_lock = threading.Lock()


@dataclass
class FrameHit:
    media_id: str
    shot_idx: int
    time: float       # лучший кадр шота
    cos: float


def clear_cache(media_id: str | None = None) -> None:
    """Сбросить кеш матриц в памяти (например, при хот-свапе embed-модели)."""
    with _lock:
        if media_id is None:
            _cache.clear()
        else:
            _cache.pop(media_id, None)


# Автосброс при смене или выгрузке embed-модели
vram_models.register_unload_hook("embed", clear_cache, by_slot=True)


def embeddings_path(media_id: str, space_id: str | None = None, *, for_write: bool = False) -> Path:
    """Путь к файлу эмбеддингов для пространства space_id (с fallback на embeddings.npy при чтении)."""
    d = media_dir(media_id)
    sid = space_id or models_registry.active_embed_space()
    versioned = d / f"embeddings_{sid}.npy"
    legacy = d / "embeddings.npy"
    if for_write:
        return versioned
    if versioned.exists():
        return versioned
    if sid == "siglip2-so400m-384" and legacy.exists():
        return legacy
    return versioned


def matrix(media_id: str, space_id: str | None = None) -> np.ndarray | None:
    path = embeddings_path(media_id, space_id, for_write=False)
    if not path.exists():
        return None
    key = str(path)
    mtime = path.stat().st_mtime
    with _lock:
        hit = _cache.get(media_id)
        if hit is None or hit[0] != key or hit[1] != mtime:
            hit = _cache[media_id] = (key, mtime, np.load(path))
        return hit[2]


def search(con: sqlite3.Connection, query_vec: np.ndarray, media_id: str | None, top_k: int,
           space_id: str | None = None, min_gap_s: float = 10.0) -> list[FrameHit]:
    """Лучшие моменты по похожести кадра.
    В коротких шотах берётся 1 лучший кадр на шот; в длинных планах (напр. интервью без склеек) —
    множественные пики с шагом не ближе min_gap_s, чтобы находить все повторяющиеся действия."""
    ids = [media_id] if media_id else [r[0] for r in con.execute("SELECT DISTINCT media_id FROM shot_frames")]
    hits: list[FrameHit] = []
    for mid in ids:
        m = matrix(mid, space_id=space_id)
        if m is None:
            continue
        if m.shape[1] != query_vec.shape[0]:
            continue    # другое пространство векторов (ждёт пересчёта)
        rows = con.execute("SELECT shot_idx, time FROM shot_frames WHERE media_id=? ORDER BY row", (mid,)).fetchall()
        if len(rows) != len(m):
            continue    # индекс и файл разошлись (идёт пересчёт): пропускаем, а не врём
        scores = m.astype(np.float32) @ query_vec
        shot_idx = np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows))
        times = np.fromiter((r[1] for r in rows), dtype=np.float64, count=len(rows))
        for s in np.unique(shot_idx):
            sel = np.flatnonzero(shot_idx == s)
            span = float(times[sel[-1]] - times[sel[0]]) if len(sel) > 1 else 0.0
            if span <= 25.0:
                best = sel[np.argmax(scores[sel])]
                hits.append(FrameHit(mid, int(s), float(times[best]), float(scores[best])))
            else:
                # На длинном плане: жадный NMS по времени — возвращаем все локальные пики не ближе min_gap_s
                order = sel[np.argsort(-scores[sel])]
                chosen_t: list[float] = []
                for idx in order:
                    t = float(times[idx])
                    if all(abs(t - ct) >= min_gap_s for ct in chosen_t):
                        chosen_t.append(t)
                        hits.append(FrameHit(mid, int(s), t, float(scores[idx])))
                        if len(chosen_t) >= top_k:
                            break
    hits.sort(key=lambda h: -h.cos)
    return hits[:top_k]
