"""Привязка времени к ритму и к паузам речи, чтобы монтажные точки не рубили слова и попадали в бит."""

import sqlite3
from dataclasses import dataclass

from . import speech

CUT_MARGIN = 0.05        # отступ от края паузы, куда ставим точку реза, с


@dataclass
class BeatSnap:
    time: float
    beat: float | None            # ближайший бит в пределах допуска
    beat_delta_ms: float | None
    downbeat: float | None        # ближайшая сильная доля в пределах допуска
    downbeat_delta_ms: float | None
    nearest_beat: float | None    # ближайший бит вообще, даже за допуском (для подсказки)
    nearest_delta_ms: float | None


def snap_to_beat(con: sqlite3.Connection, media_id: str, time: float, tolerance_ms: float = 120.0) -> BeatSnap:
    rows = con.execute("SELECT time, is_downbeat FROM beats WHERE media_id=? AND time BETWEEN ? AND ? ORDER BY time",
                       (media_id, time - 5.0, time + 5.0)).fetchall()

    def nearest(items):
        if not items:
            return None, None
        t = min(items, key=lambda x: abs(x - time))
        return t, (t - time) * 1000.0

    tol = tolerance_ms
    bt, bd = nearest([r[0] for r in rows])
    dt, dd = nearest([r[0] for r in rows if r[1]])
    return BeatSnap(time, bt if bd is not None and abs(bd) <= tol else None, bd if bd is not None and abs(bd) <= tol else None,
                    dt if dd is not None and abs(dd) <= tol else None, dd if dd is not None and abs(dd) <= tol else None,
                    bt, bd)


@dataclass
class SpeechSnap:
    time: float                   # запрошенное
    snapped: float                # безопасная точка реза
    delta_ms: float
    inside_speech: bool           # запрошенная точка падала на речь
    gap: tuple[float, float] | None


def snap_to_speech_boundary(con: sqlite3.Connection, media_id: str, time: float, duration: float,
                            min_gap: float = 0.12) -> SpeechSnap:
    """Ближайшая к time точка внутри паузы между участками речи (с отступом от слов), где резать безопасно.
    Если time уже в паузе, возвращается он же. Паузы короче min_gap не годятся. Нет пауз: время как есть."""
    gaps = [(a, b) for a, b in speech.silences(con, media_id, duration) if b - a >= min_gap]
    inside = not any(a <= time <= b for a, b in gaps)
    best, best_gap = None, None
    for a, b in gaps:
        lo = a + (CUT_MARGIN if a > 0 else 0.0)
        hi = b - (CUT_MARGIN if b < duration else 0.0)
        if lo > hi:
            lo = hi = (a + b) / 2
        t = min(max(time, lo), hi)
        if best is None or abs(t - time) < abs(best - time):
            best, best_gap = t, (a, b)
    if best is None:
        return SpeechSnap(time, time, 0.0, False, None)
    return SpeechSnap(time, best, (best - time) * 1000.0, inside, best_gap)
