"""Задания анализа: очередь, порядок стадий, кеш, ошибки.

Один рабочий поток: стадии идут строго по очереди, поэтому две тяжёлые модели
никогда не окажутся в VRAM одновременно.
"""

import logging
import queue
import sqlite3
import threading
import time
from pathlib import Path

from . import db as dbm
from .analyzers import STAGES, Analyzer
from .media import Media
from .vram import is_oom, models

log = logging.getLogger("aiedit.pipeline")


class Pipeline:
    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path
        self._q: queue.Queue[int] = queue.Queue()

    def start(self) -> None:
        con = dbm.connect(self._db_path)
        with con:
            # задания, оборванные прошлым запуском сервера
            con.execute("UPDATE job_stages SET status='error', error='сервер перезапущен во время стадии' "
                        "WHERE status='running'")
            con.execute("UPDATE jobs SET status='interrupted', finished_at=? WHERE status IN ('queued','running')",
                        (time.time(),))
        con.close()
        threading.Thread(target=self._worker, name="aiedit-pipeline", daemon=True).start()

    def submit(self, con: sqlite3.Connection, media_id: str, force: bool = False, only_stages: set[str] | None = None) -> int:
        with con:
            job_id = con.execute("INSERT INTO jobs(media_id, status, force, created_at) VALUES (?, 'queued', ?, ?)",
                                 (media_id, int(force), time.time())).lastrowid
            rows = []
            for i, a in enumerate(STAGES):
                st = "pending" if (only_stages is None or a.name in only_stages) else "skipped"
                err = None if st == "pending" else "пропущено (выборочный профиль)"
                rows.append((job_id, media_id, a.name, i, st, a.version, err))
            con.executemany(
                "INSERT INTO job_stages(job_id, media_id, stage, ord, status, analyzer_version, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows)
        self._q.put(job_id)
        return job_id

    def _worker(self) -> None:
        con = dbm.connect(self._db_path)
        while True:
            job_id = self._q.get()
            try:
                self._run_job(con, job_id)
            except Exception:
                log.exception("задание %s упало целиком", job_id)
                with con:
                    con.execute("UPDATE jobs SET status='done_with_errors', finished_at=? WHERE id=?",
                                (time.time(), job_id))

    def _run_job(self, con: sqlite3.Connection, job_id: int) -> None:
        job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        media = Media.from_row(con.execute("SELECT * FROM media WHERE id=?", (job["media_id"],)).fetchone())
        with con:
            con.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (time.time(), job_id))
        log.info("задание %s: %s (%s)", job_id, media.id, media.path)

        not_done: set[str] = set()   # упали или пропущены -> зависимые стадии не запускаем
        ran: set[str] = set()        # реально пересчитаны -> кеш зависимых устарел
        pre_skipped = {
            r[0] for r in con.execute("SELECT stage FROM job_stages WHERE job_id=? AND status='skipped'", (job_id,))
        }
        for a in STAGES:
            if a.name in pre_skipped:
                not_done.add(a.name)
                continue
            status = self._run_stage(con, job_id, a, media, bool(job["force"]), not_done, ran)
            if status in ("error", "skipped"):
                not_done.add(a.name)
            elif status == "done":
                ran.add(a.name)

        has_errors = con.execute("SELECT 1 FROM job_stages WHERE job_id=? AND status='error'", (job_id,)).fetchone()
        with con:
            con.execute("UPDATE jobs SET status=?, finished_at=? WHERE id=?",
                        ("done_with_errors" if has_errors else "done", time.time(), job_id))

    def _run_stage(self, con: sqlite3.Connection, job_id: int, a: Analyzer, media: Media, force: bool,
                   not_done: set[str], ran: set[str]) -> str:
        def update(**fields) -> None:
            cols = ", ".join(f"{k}=?" for k in fields)
            with con:
                con.execute(f"UPDATE job_stages SET {cols} WHERE job_id=? AND stage=?",
                            (*fields.values(), job_id, a.name))

        missing = [d for d in a.depends_on if d in not_done]
        if missing:
            update(status="skipped", error=f"не выполнена стадия {', '.join(missing)}")
            return "skipped"
        reason = a.skip_reason(media)
        if reason:
            update(status="skipped", error=reason)
            return "skipped"
        version = a.cache_version(media)
        if not force and not any(d in ran for d in a.depends_on):
            row = con.execute("SELECT analyzer_version FROM stage_cache WHERE media_id=? AND stage=?",
                              (media.id, a.name)).fetchone()
            if row and row[0] == version:
                update(status="cached", analyzer_version=version)
                return "cached"

        t0 = time.time()
        update(status="running", started_at=t0, analyzer_version=version)
        try:
            try:
                a.run(media, con)
            except Exception as e:
                if not is_oom(e):
                    raise
                # не хватило памяти: выгрузить всё и один раз повторить с меньшим батчем
                log.warning("стадия %s: нехватка памяти, повтор в экономном режиме", a.name)
                models.release()
                a.run(media, con, low_memory=True)
        except Exception as e:
            log.exception("стадия %s для %s упала", a.name, media.id)
            update(status="error", error=f"{type(e).__name__}: {e}", finished_at=time.time(),
                   seconds=time.time() - t0)
            return "error"
        finally:
            models.release()
        t1 = time.time()
        with con:
            con.execute("INSERT OR REPLACE INTO stage_cache(media_id, stage, analyzer_version, finished_at) "
                        "VALUES (?, ?, ?, ?)", (media.id, a.name, version, t1))
        update(status="done", finished_at=t1, seconds=t1 - t0)
        return "done"


def estimate_seconds(con: sqlite3.Connection, stage: str, duration: float) -> float | None:
    """Оценка времени стадии по прошлым запускам: средние секунды работы на секунду медиа."""
    row = con.execute(
        "SELECT AVG(js.seconds / m.duration) FROM job_stages js JOIN media m ON m.id = js.media_id "
        "WHERE js.stage=? AND js.status='done' AND m.duration > 0", (stage,)).fetchone()
    return row[0] * duration if row and row[0] is not None else None
