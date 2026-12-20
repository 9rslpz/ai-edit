"""Добавление файла в индекс и постановка анализа в очередь. Общее для MCP-инструмента и приложения."""

import sqlite3
import time
from pathlib import Path

from . import config
from .media import MediaError, media_id_for, probe, quick_hash
from .pipeline import Pipeline


class IngestError(ValueError):
    """Файл нельзя добавить: сообщение объясняет почему и что сделать."""


def ingest(con: sqlite3.Connection, pipeline: Pipeline, path: str, language: str = "auto", force: bool = False,
           only_stages: set[str] | None = None) -> dict:
    """-> {media_id, job_id, existed, row}. Повторное добавление того же файла (по хешу, даже с другого пути)
    не пересчитывает готовые стадии, если не задан force."""
    if language not in config.LANGUAGES:
        raise IngestError(f"Язык речи должен быть одним из: {', '.join(config.LANGUAGES)}. Получено: {language!r}")
    p = Path(path.strip().strip('"').strip("'")).expanduser()
    if not p.is_file():
        raise IngestError(f"файл не найден: {p}. Нужен полный путь, например F:\\видео\\клип.mp4")
    p = p.resolve()

    file_hash = quick_hash(p)
    media_id = media_id_for(file_hash)
    now = time.time()
    exists = con.execute("SELECT 1 FROM media WHERE id=?", (media_id,)).fetchone()
    if exists and not force:
        with con:
            con.execute("UPDATE media SET path=?, language=?, updated_at=? WHERE id=?", (str(p), language, now, media_id))
    else:
        try:
            info = probe(p)
        except MediaError as e:
            raise IngestError(f"ffprobe не смог прочитать файл: {e}") from e
        fields = {"id": media_id, "path": str(p), "hash": file_hash, "language": language, "created_at": now,
                  "updated_at": now, **info}
        updates = ", ".join(f"{k}=excluded.{k}" for k in fields if k not in ("id", "created_at"))
        with con:
            con.execute(f"INSERT INTO media({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))}) "
                        f"ON CONFLICT(id) DO UPDATE SET {updates}", tuple(fields.values()))
    job_id = pipeline.submit(con, media_id, force, only_stages=only_stages)
    return {"media_id": media_id, "job_id": job_id, "existed": bool(exists),
            "row": con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()}
