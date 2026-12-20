"""Движение: средняя разница и вектор оптического потока по прокси (CPU, без нейросети). Склейки не считаются."""

import sqlite3

import numpy as np

from ..media import Media, iter_video_frames
from .base import Analyzer

SIZE = (64, 64)


def compute_flow(prev_gray: np.ndarray, curr_gray: np.ndarray) -> tuple[float, float, float]:
    """Глобальный оптический поток между двумя кадрами uint8 одного размера -> (vx, vy, zoom).

    vx, vy — медианное смещение пикселей в долях ширины/высоты; zoom > 0 при наезде камеры, < 0 при отъезде.
    """
    import cv2

    if prev_gray.shape != curr_gray.shape or prev_gray.size == 0:
        return 0.0, 0.0, 0.0
    flow = cv2.calcOpticalFlowFarneback(
        prev_gray, curr_gray, None, pyr_scale=0.5, levels=2, winsize=11, iterations=2, poly_n=5, poly_sigma=1.1, flags=0
    )
    h, w = prev_gray.shape[:2]
    dx = flow[..., 0] / max(w, 1)
    dy = flow[..., 1] / max(h, 1)
    vx = float(np.median(dx))
    vy = float(np.median(dy))

    # Радиальная составляющая относительно центра после вычитания общего сдвига = зум
    yy, xx = np.mgrid[0:h, 0:w]
    rx = (xx - (w - 1) / 2.0) / max(w / 2.0, 1.0)
    ry = (yy - (h - 1) / 2.0) / max(h / 2.0, 1.0)
    r2 = rx * rx + ry * ry
    mask = r2 > 0.04
    if mask.any():
        radial = ((dx - vx) * rx + (dy - vy) * ry)[mask] / np.sqrt(r2[mask])
        zoom = float(np.median(radial))
    else:
        zoom = 0.0
    return vx, vy, zoom


def mask_transitions(times: np.ndarray, energy: np.ndarray, boundaries: list[tuple[float, float]]) -> np.ndarray:
    """Кадры, на которых смена шота или идёт переход, заменяем линейной интерполяцией соседей.
    boundaries: [(от, до)] в секундах; жёсткая склейка = (t, t). Если подряд все кадры закрашены, берётся медиана."""
    if len(times) == 0:
        return energy
    step = float(np.median(np.diff(times))) if len(times) > 1 else 0.25
    bad = np.zeros(len(times), dtype=bool)
    for a, b in boundaries:
        # разница кадров i-1 -> i содержит границу, если она в (t[i-1], t[i]]; с каждой стороны берём кадр запаса
        bad |= (times >= a - step * 1.01) & (times <= b + step * 1.01)
    if not bad.any():
        return energy
    out = energy.copy()
    good = ~bad
    if not good.any():
        return np.full_like(out, float(np.median(energy)))
    out[bad] = np.interp(times[bad], times[good], energy[good])
    return out


class Motion(Analyzer):
    name = "motion"
    version = "2"
    depends_on = ["proxy", "shots"]

    def skip_reason(self, media: Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        shots = db.execute("SELECT start, trans_start, trans_end FROM shots WHERE media_id=? ORDER BY idx",
                           (media.id,)).fetchall()
        boundaries = [(s["trans_start"], s["trans_end"]) if s["trans_start"] is not None else (s["start"], s["start"])
                      for s in shots[1:]]
        times, vals, flows, prev_u8, prev_i16 = [], [], [], None, None
        for t, g in iter_video_frames(media.dir / "proxy.mp4", size=SIZE, gray=True):
            gi = g.astype(np.int16)
            if prev_i16 is not None:
                times.append(t)
                vals.append(float(np.abs(gi - prev_i16).mean()) / 255.0)
                flows.append(compute_flow(prev_u8, g))
            prev_u8, prev_i16 = g, gi
        t_arr = np.asarray(times)
        energy = mask_transitions(t_arr, np.asarray(vals), boundaries)
        flow_arr = np.asarray(flows, dtype=np.float64) if flows else np.zeros((0, 3), dtype=np.float64)
        vx = mask_transitions(t_arr, flow_arr[:, 0], boundaries) if len(t_arr) else np.zeros(0)
        vy = mask_transitions(t_arr, flow_arr[:, 1], boundaries) if len(t_arr) else np.zeros(0)
        zoom = mask_transitions(t_arr, flow_arr[:, 2], boundaries) if len(t_arr) else np.zeros(0)
        with db:
            db.execute("DELETE FROM motion WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO motion(media_id, time, energy) VALUES (?,?,?)",
                           [(media.id, round(float(t), 3), round(float(e), 5)) for t, e in zip(t_arr, energy)])
            db.execute("DELETE FROM motion_flow WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO motion_flow(media_id, time, vx, vy, zoom) VALUES (?,?,?,?,?)",
                           [(media.id, round(float(t), 3), round(float(x), 5), round(float(y), 5), round(float(z), 5))
                            for t, x, y, z in zip(t_arr, vx, vy, zoom)])
