"""Silero VAD: где есть речь. CPU, модель ~2 МБ."""

import sqlite3

from .. import config
from ..media import Media, read_audio16k
from ..vram import models
from .base import Analyzer


class Vad(Analyzer):
    name = "vad"
    version = "1"
    depends_on = ["audio16k"]

    def skip_reason(self, media: Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        import torch
        from silero_vad import get_speech_timestamps, load_silero_vad

        audio = torch.from_numpy(read_audio16k(media.dir))
        model = models.get("silero-vad", load_silero_vad)
        # длинную речь VAD сам режет в самой тихой точке, чтобы кусок влез в ASR
        segs = get_speech_timestamps(audio, model, sampling_rate=config.AUDIO_SR, return_seconds=True,
                                     threshold=config.VAD_THRESHOLD,
                                     min_speech_duration_ms=config.VAD_MIN_SPEECH_MS,
                                     min_silence_duration_ms=config.VAD_MIN_SILENCE_MS,
                                     speech_pad_ms=config.VAD_PAD_MS,
                                     max_speech_duration_s=config.ASR_CHUNK_MAX_S - 1, time_resolution=3)
        with db:
            db.execute("DELETE FROM speech_segments WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO speech_segments(media_id, start, end) VALUES (?, ?, ?)",
                           [(media.id, s["start"], s["end"]) for s in segs])
