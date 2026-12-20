"""Общий интерфейс стадий анализа."""

import sqlite3

from ..media import Media


class Analyzer:
    name: str = ""
    version: str = "1"          # сменить при смене модели/параметров -> стадия перезапустится
    needs_vram_mb: int = 0      # оценка пика; 0 = CPU
    depends_on: list[str] = []

    def cache_version(self, media: Media) -> str:
        """Ключ кеша стадии; переопределить, если результат зависит от настроек файла (например, языка)."""
        return self.version

    def skip_reason(self, media: Media) -> str | None:
        """Причина не запускать стадию для этого файла (например, нет аудио) или None."""
        return None

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        """Посчитать и записать результат в БД. low_memory: повтор после нехватки VRAM, батч поменьше."""
        raise NotImplementedError
