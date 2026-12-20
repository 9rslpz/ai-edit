"""Подготовка медиа: аудио 16 кГц и видеопрокси для остальных стадий."""

import sqlite3

from .. import media as m
from .base import Analyzer


class Audio16k(Analyzer):
    name = "audio16k"

    def skip_reason(self, media: m.Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: m.Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        m.extract_audio(media.path, media.dir / "audio16k.wav")


class Proxy(Analyzer):
    name = "proxy"

    def skip_reason(self, media: m.Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: m.Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        m.make_proxy(media.path, media.dir / "proxy.mp4")
