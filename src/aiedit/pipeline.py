"""Задания анализа: очередь с приоритетами, пауза, кооперативная отмена, кеш и метаданные моделей.

Один рабочий поток: стадии идут строго по очереди, поэтому две тяжёлые модели
никогда не окажутся в VRAM одновременно.
"""

from __future__ import annotations

import itertools
import logging
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import db as dbm
from . import models_registry
from . import settings as settings_mod
from .analyzers import STAGES, Analyzer
from .media import Media
from .vram import is_oom, models

log = logging.getLogger("aiedit.pipeline")

_STAGE_TO_SLOT: dict[str, str] = {
    "vad": "vad",
    "asr": "asr_ru",
    "shots": "shots_primary",
    "embed": "embed",
    "audio_events": "audio_events",
    "beats": "beats",
    "objects": "objects",
}


class Pipeline:
    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path
        self._q: queue.PriorityQueue[tuple[int, int, int]] = queue.PriorityQueue()
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._paused = False
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._cancel_events: dict[int, threading.Event] = {}
        self._active_job_id: int | None = None
        self._active_stage: str | None = None
        self._pending_jobs: dict[int, int] = {}   # job_id -> priority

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

    def submit(
        self,
        con: sqlite3.Connection,
        media_id: str,
        force: bool = False,
        only_stages: set[str] | None = None,
        priority: int = 0,
    ) -> int:
        with con:
            job_id = con.execute(
                "INSERT INTO jobs(media_id, status, force, created_at) VALUES (?, 'queued', ?, ?)",
                (media_id, int(force), time.time()),
            ).lastrowid
            rows = []
            for i, a in enumerate(STAGES):
                st = "pending" if (only_stages is None or a.name in only_stages) else "skipped"
                err = None if st == "pending" else "пропущено (выборочный профиль)"
                rows.append((job_id, media_id, a.name, i, st, a.version, err))
            con.executemany(
                "INSERT INTO job_stages(job_id, media_id, stage, ord, status, analyzer_version, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        with self._lock:
            self._cancel_events[job_id] = threading.Event()
            self._pending_jobs[job_id] = priority
        # Меньше число = выше приоритет в PriorityQueue
        self._q.put((-priority, next(self._seq), job_id))
        return job_id

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._resume_event.clear()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._resume_event.set()

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def cancel(self, con: sqlite3.Connection, job_id: int) -> bool:
        """Кооперативная отмена ожидающего или выполняющегося задания."""
        row = con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return False
        if row["status"] in ("done", "done_with_errors", "cancelled", "interrupted"):
            return False
        with self._lock:
            ev = self._cancel_events.setdefault(job_id, threading.Event())
            ev.set()
            self._pending_jobs.pop(job_id, None)
        if row["status"] == "queued":
            with con:
                con.execute(
                    "UPDATE job_stages SET status='skipped', error='отменено пользователем' "
                    "WHERE job_id=? AND status='pending'",
                    (job_id,),
                )
                con.execute(
                    "UPDATE jobs SET status='cancelled', finished_at=? WHERE id=?",
                    (time.time(), job_id),
                )
        return True

    def set_priority(self, job_id: int, priority: int) -> bool:
        """Обновить приоритет ожидающей задачи."""
        with self._lock:
            if job_id not in self._pending_jobs:
                return False
            self._pending_jobs[job_id] = priority
        self._q.put((-priority, next(self._seq), job_id))
        return True

    def queue_snapshot(self, con: sqlite3.Connection) -> dict[str, Any]:
        """Состояние очереди для GET /api/queue."""
        with self._lock:
            paused = self._paused
            active_id = self._active_job_id
            active_stage = self._active_stage
            prios = dict(self._pending_jobs)
        rows = con.execute(
            "SELECT j.*, m.path FROM jobs j JOIN media m ON m.id = j.media_id "
            "WHERE j.status IN ('queued', 'running') ORDER BY j.created_at ASC"
        ).fetchall()
        items = []
        for r in rows:
            stages = con.execute(
                "SELECT status FROM job_stages WHERE job_id=?", (r["id"],)
            ).fetchall()
            done_cnt = sum(1 for st in stages if st["status"] in ("done", "cached", "skipped", "error"))
            items.append({
                "job_id": r["id"],
                "media_id": r["media_id"],
                "name": Path(r["path"]).name,
                "status": r["status"],
                "priority": prios.get(r["id"], 0),
                "progress": (done_cnt / len(stages)) if stages else 0.0,
                "stage": active_stage if r["id"] == active_id else None,
                "created_at": r["created_at"],
            })
        items.sort(key=lambda x: (0 if x["status"] == "running" else 1, -x["priority"], x["created_at"]))
        return {"paused": paused, "active_job_id": active_id, "active_stage": active_stage, "items": items}

    def _is_cancelled(self, job_id: int) -> bool:
        with self._lock:
            ev = self._cancel_events.get(job_id)
            return bool(ev and ev.is_set())

    def _worker(self) -> None:
        con = dbm.connect(self._db_path)
        while True:
            try:
                _prio, _seq, job_id = self._q.get(timeout=5.0)
            except queue.Empty:
                try:
                    models.maybe_idle_unload(settings_mod.get_settings().models.idle_unload_sec)
                except Exception:  # noqa: BLE001
                    pass
                continue
            # Ждём снятия паузы между заданиями
            while not self._resume_event.wait(timeout=1.0):
                try:
                    models.maybe_idle_unload(settings_mod.get_settings().models.idle_unload_sec)
                except Exception:  # noqa: BLE001
                    pass
            # Дедупликация после set_priority / отменённых заданий
            job = con.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None or job["status"] != "queued":
                with self._lock:
                    self._pending_jobs.pop(job_id, None)
                    self._cancel_events.pop(job_id, None)
                continue
            with self._lock:
                self._pending_jobs.pop(job_id, None)
                self._active_job_id = job_id
            try:
                self._run_job(con, job_id)
            except Exception:
                log.exception("задание %s упало целиком", job_id)
                with con:
                    con.execute("UPDATE jobs SET status='done_with_errors', finished_at=? WHERE id=?",
                                (time.time(), job_id))
            finally:
                with self._lock:
                    self._active_job_id = None
                    self._active_stage = None
                    self._cancel_events.pop(job_id, None)

    def _run_job(self, con: sqlite3.Connection, job_id: int) -> None:
        job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        media = Media.from_row(con.execute("SELECT * FROM media WHERE id=?", (job["media_id"],)).fetchone())
        if self._is_cancelled(job_id):
            with con:
                con.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE id=?", (time.time(), job_id))
            return
        with con:
            con.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (time.time(), job_id))
        log.info("задание %s: %s (%s)", job_id, media.id, media.path)

        not_done: set[str] = set()   # упали или пропущены -> зависимые стадии не запускаем
        ran: set[str] = set()        # реально пересчитаны -> кеш зависимых устарел
        pre_skipped = {
            r[0] for r in con.execute("SELECT stage FROM job_stages WHERE job_id=? AND status='skipped'", (job_id,))
        }
        cancelled = False
        for a in STAGES:
            # Пауза между стадиями
            while not self._resume_event.wait(timeout=0.5):
                if self._is_cancelled(job_id):
                    break
            if self._is_cancelled(job_id):
                cancelled = True
                with con:
                    con.execute(
                        "UPDATE job_stages SET status='skipped', error='отменено пользователем' "
                        "WHERE job_id=? AND stage=?",
                        (job_id, a.name),
                    )
                continue
            if a.name in pre_skipped:
                not_done.add(a.name)
                continue
            with self._lock:
                self._active_stage = a.name
            status = self._run_stage(con, job_id, a, media, bool(job["force"]), not_done, ran)
            if status in ("error", "skipped"):
                not_done.add(a.name)
            elif status == "done":
                ran.add(a.name)

        if cancelled:
            final = "cancelled"
        else:
            has_errors = con.execute("SELECT 1 FROM job_stages WHERE job_id=? AND status='error'", (job_id,)).fetchone()
            final = "done_with_errors" if has_errors else "done"
        # Обновляем размер производных файлов media_dir в БД, если включено auto_calc_disk_usage
        if settings_mod.get_settings().library.auto_calc_disk_usage:
            try:
                d = media.dir
                total = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.is_dir() else 0
                with con:
                    con.execute("UPDATE media SET derived_bytes=? WHERE id=?", (total, media.id))
            except OSError:
                pass
        with con:
            con.execute("UPDATE jobs SET status=?, finished_at=? WHERE id=?", (final, time.time(), job_id))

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
        slot_name = _STAGE_TO_SLOT.get(a.name)
        if a.name == "asr":
            # Выбираем фактический слот по реально использованной модели в asr_chunks
            lang_row = con.execute(
                "SELECT lang, COUNT(*) AS c FROM asr_chunks WHERE media_id=? GROUP BY lang ORDER BY c DESC LIMIT 1",
                (media.id,),
            ).fetchone()
            dominant = lang_row[0] if lang_row else media.language
            slot_name = "asr_ru" if dominant == "ru" else "asr_other"
        spec = models_registry.active_spec(slot_name) if slot_name else None  # type: ignore[arg-type]
        model_id = spec.id if spec else a.name
        fp = spec.cache_fingerprint if spec else version
        with con:
            con.execute("INSERT OR REPLACE INTO stage_cache(media_id, stage, analyzer_version, finished_at) "
                        "VALUES (?, ?, ?, ?)", (media.id, a.name, version, t1))
            con.execute(
                "INSERT OR REPLACE INTO media_stage_meta(media_id, stage, model_id, cache_fingerprint, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (media.id, a.name, model_id, fp, t1),
            )
        update(status="done", finished_at=t1, seconds=t1 - t0)
        return "done"


def estimate_seconds(con: sqlite3.Connection, stage: str, duration: float) -> float | None:
    """Оценка времени стадии по прошлым запускам: средние секунды работы на секунду медиа."""
    row = con.execute(
        "SELECT AVG(js.seconds / m.duration) FROM job_stages js JOIN media m ON m.id = js.media_id "
        "WHERE js.stage=? AND js.status='done' AND m.duration > 0", (stage,)).fetchone()
    return row[0] * duration if row and row[0] is not None else None
