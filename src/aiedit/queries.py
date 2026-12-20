"""Запросы к ритму, громкости, движению и объектам: общие для MCP-инструментов и приложения."""

import sqlite3

import numpy as np

from . import config


def tempo_bpm(con: sqlite3.Connection, media_id: str) -> float | None:
    """Темп музыки по медиане интервалов между битами. Меньше 8 битов: музыки нет или она случайная, темпа нет."""
    t = [r[0] for r in con.execute("SELECT time FROM beats WHERE media_id=? ORDER BY time", (media_id,))]
    if len(t) < 8:
        return None
    return 60.0 / float(np.median(np.diff(t)))


def beats_in(con: sqlite3.Connection, media_id: str, start: float, end: float | None, downbeats_only: bool = False):
    cond = " AND is_downbeat=1" if downbeats_only else ""
    cond += " AND time < ?" if end is not None else ""
    args = (media_id, start) + ((end,) if end is not None else ())
    return con.execute(f"SELECT time, is_downbeat FROM beats WHERE media_id=? AND time >= ?{cond} ORDER BY time",
                       args).fetchall()


def motion_word(energy: float | None) -> str:
    if energy is None:
        return ""
    return "низкое" if energy < config.MOTION_LOW else "высокое" if energy >= config.MOTION_HIGH else "среднее"


def motion_mean(con: sqlite3.Connection, media_id: str, start: float, end: float) -> float | None:
    v = con.execute("SELECT AVG(energy) FROM motion WHERE media_id=? AND time >= ? AND time < ?",
                    (media_id, start, end)).fetchone()[0]
    return None if v is None else float(v)


def flow_mean(con: sqlite3.Connection, media_id: str, start: float, end: float) -> tuple[float, float, float] | None:
    """Средний вектор оптического потока (vx, vy, zoom) на [start, end)."""
    row = con.execute("SELECT AVG(vx), AVG(vy), AVG(zoom) FROM motion_flow WHERE media_id=? AND time >= ? AND time < ?",
                      (media_id, start, end)).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0]), float(row[1]), float(row[2])


def flow_direction_word(vx: float, vy: float, zoom: float, eps: float = 0.004) -> str:
    """Человекочитаемое направление движения камеры (обратное оптическому потоку фона)."""
    # Если камера панорамирует влево, поток фона течёт вправо (vx > 0)
    cam_x, cam_y = -vx, -vy
    parts = []
    if abs(cam_x) >= eps and abs(cam_x) >= abs(cam_y) * 0.5:
        parts.append("вправо" if cam_x > 0 else "влево")
    if abs(cam_y) >= eps and abs(cam_y) >= abs(cam_x) * 0.5:
        parts.append("вниз" if cam_y > 0 else "вверх")
    if abs(zoom) >= eps * 1.2:
        parts.append("наезд" if zoom > 0 else "отъезд")
    return "+".join(parts) if parts else "статика"


def loudness_mean(con: sqlite3.Connection, media_id: str, start: float, end: float) -> float | None:
    """Средняя громкость окна в дБ (RMS по времени): окна, центр которых лежит в [start, end)."""
    v = con.execute("SELECT AVG(rms_db) FROM loudness WHERE media_id=? AND time >= ? AND time < ?",
                    (media_id, start, end)).fetchone()[0]
    return None if v is None else float(v)


def profile(con: sqlite3.Connection, media_id: str, start: float, end: float, bins: int) -> list[dict]:
    """Кривая движения и громкости на [start, end) в bins равных частях."""
    edges = np.linspace(start, end, bins + 1)
    out = []
    for a, b in zip(edges[:-1], edges[1:]):
        m = motion_mean(con, media_id, float(a), float(b))
        out.append({"start": float(a), "end": float(b), "motion": m, "loudness": loudness_mean(con, media_id, float(a), float(b)),
                    "beats": len(beats_in(con, media_id, float(a), float(b)))})
    return out


def objects_overview(con: sqlite3.Connection, media_id: str, limit: int = 8) -> list[sqlite3.Row]:
    """Классы, замеченные в файле: в скольких шотах и сколько секунд суммарно (по трекам)."""
    return con.execute(
        "SELECT o.label AS label, COUNT(DISTINCT o.shot_idx) AS shots, SUM(o.end - o.start) AS seconds, "
        "MAX(o.avg_conf) AS conf FROM objects o WHERE o.media_id=? GROUP BY o.label ORDER BY shots DESC, seconds DESC LIMIT ?",
        (media_id, limit)).fetchall()
