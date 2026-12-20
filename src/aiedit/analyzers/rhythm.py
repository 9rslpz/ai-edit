"""Ритм и громкость: биты и сильные доли (beat_this), кривая громкости (RMS, dBFS)."""

import sqlite3

import numpy as np

from .. import config, models_registry
from ..media import Media, read_audio16k
from ..vram import models
from .base import Analyzer

SR = config.AUDIO_SR


def load_beat_this():
    from beat_this.inference import Audio2Beats

    return Audio2Beats(checkpoint_path=config.BEAT_CKPT, device="cuda", float16=True, dbn=False)


def beat_rows(beats: np.ndarray, downbeats: np.ndarray, tol: float = 0.03) -> list[tuple[float, int]]:
    """Биты и сильные доли -> [(время, is_downbeat)] по возрастанию. Сильная доля без бита рядом (модель
    отдаёт их независимо) добавляется как бит, иначе в ритме остался бы пропуск."""
    beats = np.sort(np.asarray(beats, dtype=np.float64))
    rows = {round(float(b), 3): 0 for b in beats}
    for d in np.asarray(downbeats, dtype=np.float64):
        near = beats[np.argmin(np.abs(beats - d))] if len(beats) else None
        key = round(float(near if near is not None and abs(near - d) <= tol else d), 3)
        rows[key] = 1
    return sorted(rows.items())


def rms_curve(signal: np.ndarray, sr: int, win_s: float, hop_s: float) -> tuple[np.ndarray, np.ndarray]:
    """Громкость по окнам: (центры окон в секундах, RMS в dBFS, пол -100). Окно короче файла: одно значение."""
    win, hop = max(1, int(win_s * sr)), max(1, int(hop_s * sr))
    if len(signal) == 0:
        return np.zeros(0), np.zeros(0)
    csum = np.concatenate([[0.0], np.cumsum(signal.astype(np.float64) ** 2)])
    starts = np.arange(0, max(len(signal) - win, 0) + 1, hop)
    ends = np.minimum(starts + win, len(signal))
    mean_sq = (csum[ends] - csum[starts]) / (ends - starts)
    db = np.maximum(10 * np.log10(mean_sq + 1e-12), -100.0)
    return (starts + ends) / 2 / sr, db


class Beats(Analyzer):
    name = "beats"
    version = "1"
    needs_vram_mb = 500
    depends_on = ["audio16k"]

    def cache_version(self, media: Media) -> str:
        spec = models_registry.active_spec("beats")
        fp = spec.cache_fingerprint if spec else config.BEAT_CKPT
        return f"{self.version}:{fp}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        signal = read_audio16k(media.dir)
        spec = models_registry.active_spec("beats")
        tracker = models.get(spec.id if spec else "beat_this", load_beat_this, slot="beats", caller="pipeline")
        beats, downbeats = tracker(signal, SR) if len(signal) > SR else (np.zeros(0), np.zeros(0))
        rows = beat_rows(beats, downbeats)
        with db:
            db.execute("DELETE FROM beats WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO beats(media_id, time, is_downbeat) VALUES (?,?,?)",
                           [(media.id, t, d) for t, d in rows])


class Loudness(Analyzer):
    name = "loudness"
    version = "1"
    depends_on = ["audio16k"]

    def skip_reason(self, media: Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        times, db_vals = rms_curve(read_audio16k(media.dir), SR, 2 * config.LOUDNESS_HOP_S, config.LOUDNESS_HOP_S)
        with db:
            db.execute("DELETE FROM loudness WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO loudness(media_id, time, rms_db) VALUES (?,?,?)",
                           [(media.id, round(float(t), 3), round(float(v), 2)) for t, v in zip(times, db_vals)])
