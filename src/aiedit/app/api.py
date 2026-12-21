"""HTTP-слой приложения VOLUMED: JSON API и статические файлы интерфейса.

Сервер слушает только 127.0.0.1. Защита от чужих страниц в браузере: (1) проверка заголовка Host против DNS-rebinding,
(2) все изменяющие запросы требуют токен из страницы (случайный на запуск). Доступа к произвольным файлам нет: видео и кадры
отдаются только для файлов, добавленных в индекс.
"""

import asyncio
import logging
import os
import secrets
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import config
from .. import db as dbm
from .. import frames, service
from .. import settings as settings_mod
from ..ingest import IngestError, ingest
from ..llm_client import llm_client
from ..media import MediaError
from ..pipeline import Pipeline
from ..vram import models as vram_models

log = logging.getLogger("aiedit.app")
STATIC = Path(__file__).parent / "static"
TOKEN = secrets.token_urlsafe(24)
_frame_inflight: dict[tuple[str, int, int], asyncio.Future] = {}
_frame_sem: asyncio.Semaphore | None = None


def _get_frame_sem() -> asyncio.Semaphore:
    global _frame_sem
    if _frame_sem is None:
        _frame_sem = asyncio.Semaphore(3)
    return _frame_sem


class RevalidatingStatic(StaticFiles):
    """Статика никогда не застревает в кеше WebView2 (включая дочерние ES-модули без ?v=)."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp


class SearchBody(BaseModel):
    kind: str = Field(pattern="^(all|frame|speech|sound|object)$")
    query: str = ""
    media_id: str | None = None
    top_k: int = 12
    min_prob: float = 0.4


class HighlightBody(BaseModel):
    media_id: str
    query: str | None = None
    weights: dict[str, float] | None = None
    top_k: int = 12
    min_len: float = 2.0
    max_len: float = 12.0


class AddMediaBody(BaseModel):
    path: str
    language: str = "auto"
    force: bool = False


def create_app(pipeline: Pipeline, allowed_hosts: set[str], bridge=None) -> FastAPI:
    app = FastAPI(title="VOLUMED", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    def db():
        return closing(dbm.connect())

    # ---- защита и ошибки ----
    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host", "").lower() not in allowed_hosts:
            return JSONResponse({"error": "Запрос с чужим адресом отклонён."}, status_code=403)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-volumed-token") != TOKEN:
            return JSONResponse({"error": "Нет токена приложения: откройте VOLUMED заново."}, status_code=403)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def bad_value(_: Request, e: ValueError):
        return JSONResponse({"error": str(e)}, status_code=400)

    @app.exception_handler(LookupError)
    async def not_found(_: Request, e: LookupError):
        return JSONResponse({"error": str(e)}, status_code=404)

    @app.exception_handler(MediaError)
    async def media_error(_: Request, e: MediaError):
        return JSONResponse({"error": str(e)}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, e: Exception):
        log.exception("необработанная ошибка в %s %s", request.method, request.url.path)
        return JSONResponse({"error": f"Внутренняя ошибка: {type(e).__name__}: {e}. Подробности в data/logs/volumed.log."}, status_code=500)

    # ---- система ----
    @app.get("/api/health")
    def health():
        return {"app": "VOLUMED", "ok": True}

    @app.get("/api/window/focus")
    def window_focus():
        if bridge is not None and bridge.focus():
            return {"focused": True}
        return {"focused": False}

    @app.get("/api/system")
    def system():
        return service.system_info()

    @app.post("/api/system/clear-cache")
    def clear_cache(body: dict | None = None):
        return {"freed": service.clear_cache((body or {}).get("media_id"))}

    @app.post("/api/open-folder")
    def open_folder():
        config.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(config.EXPORT_DIR))         # noqa: S606  только папка экспорта, путь не приходит из запроса
        return {"folder": str(config.EXPORT_DIR)}

    @app.post("/api/pick-files")
    def pick_files():
        if bridge is None:
            raise ValueError("Выбор файла через окно доступен только в приложении. Вставьте путь к файлу вручную.")
        return {"paths": bridge.pick_files()}

    # ---- библиотека ----
    @app.get("/api/media")
    def media_list():
        with db() as con:
            return {"items": service.media_list(con)}

    @app.post("/api/media")
    def media_add(body: AddMediaBody):
        try:
            with db() as con:
                res = ingest(con, pipeline, body.path, body.language, body.force)
                return {"media_id": res["media_id"], "job_id": res["job_id"], "existed": res["existed"], "item": service.media_item(con, res["row"])}
        except IngestError as e:
            raise ValueError(str(e)) from e

    @app.get("/api/media/{media_id}")
    def media_detail(media_id: str):
        with db() as con:
            return service.media_detail(con, media_id)

    @app.delete("/api/media/{media_id}")
    def media_delete(media_id: str):
        with db() as con:
            return {"freed": service.purge_media(con, media_id)}

    @app.post("/api/media/{media_id}/reanalyze")
    def media_reanalyze(media_id: str, body: dict | None = None):
        opts = body or {}
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
            if row is None:
                raise LookupError(f"нет файла с media_id={media_id}")
            only = opts.get("only_stages")
            missing_only = bool(opts.get("missing_only", False))
            force = bool(opts.get("force", not missing_only))
            priority = int(opts.get("priority", 0))
            if only:
                stages = set(only)
            elif missing_only:
                stages = service.missing_stages_for(con, media_id)
                if not stages:
                    return {"job_id": None, "item": service.media_item(con, row), "message": "Все стадии уже актуальны."}
            else:
                stages = None
            job_id = pipeline.submit(con, media_id, force=force, only_stages=stages, priority=priority)
            return {"job_id": job_id, "item": service.media_item(con, row)}

    # ---- настройки (Фаза 1) ----
    @app.get("/api/settings")
    def settings_get():
        return settings_mod.settings_payload()

    @app.patch("/api/settings")
    def settings_patch(body: dict):
        res = settings_mod.update_settings(body)
        for slot in res["reloaded_slots"]:
            vram_models.release(only_slot=slot)
        if "embed" in res["reloaded_slots"]:
            from .. import semantic
            semantic.clear_cache()
        return res

    @app.post("/api/settings/reset")
    def settings_reset(body: dict | None = None):
        section = (body or {}).get("section")
        res = settings_mod.reset_settings(section)
        for slot in res["reloaded_slots"]:
            vram_models.release(only_slot=slot)
        return res

    # ---- модели и хот-свап (Фаза 3) ----
    @app.get("/api/models")
    def models_get():
        return service.models_overview()

    @app.post("/api/models/select")
    def models_select(body: dict):
        slot = str(body.get("slot") or "")
        model_id = str(body.get("model_id") or "")
        on_change = str(body.get("on_change") or "mark_stale")
        with db() as con:
            return service.model_select(con, slot, model_id, on_change=on_change, pipeline=pipeline)

    @app.post("/api/models/preset")
    def models_preset(body: dict):
        return service.model_apply_preset(str(body.get("preset") or ""))

    @app.post("/api/models/unload")
    def models_unload(body: dict | None = None):
        slot = (body or {}).get("slot")
        released = vram_models.release(only_slot=slot) if slot else vram_models.release()
        return {"ok": True, "released": released, "vram": vram_models.status()}

    # ---- библиотека (Фаза 2) ----
    @app.get("/api/library")
    def library(q: str = "", tag: str | None = None, collection_id: int | None = None,
                status: str | None = None, lang: str | None = None, stale_only: bool = False,
                sort: str | None = None):
        with db() as con:
            return {"items": service.library_list(
                con, q=q, tag=tag, collection_id=collection_id, status=status,
                lang=lang, stale_only=stale_only, sort=sort,
            )}

    @app.patch("/api/media/{media_id}")
    def media_patch(media_id: str, body: dict):
        with db() as con:
            return service.media_update(
                con, media_id,
                notes=body.get("notes"),
                status=body.get("status"),
                language=body.get("language"),
            )

    @app.post("/api/media/{media_id}/relink")
    def media_relink(media_id: str, body: dict):
        with db() as con:
            return service.media_relink(
                con, media_id, str(body.get("new_path") or ""), force=bool(body.get("force", False))
            )

    @app.get("/api/media/{media_id}/disk-usage")
    def media_disk_usage(media_id: str):
        with db() as con:
            return service.media_disk_usage(con, media_id)

    @app.post("/api/media/batch")
    def media_batch(body: dict):
        with db() as con:
            return service.media_batch(
                con, pipeline, list(body.get("media_ids") or []), str(body.get("action") or ""),
                only_stages=body.get("only_stages"),
                missing_only=bool(body.get("missing_only", False)),
                tag=body.get("tag"),
                priority=int(body.get("priority", 0)),
            )

    @app.get("/api/tags")
    def tags_get():
        with db() as con:
            return {"items": service.tags_list(con)}

    @app.post("/api/tags")
    def tags_post(body: dict):
        with db() as con:
            return service.tag_create(con, str(body.get("name") or ""), str(body.get("color") or "#4d7cff"))

    @app.delete("/api/tags/{tag_id}")
    def tags_del(tag_id: int):
        with db() as con:
            service.tag_delete(con, tag_id)
        return {"ok": True}

    @app.post("/api/media/{media_id}/tags")
    def media_tag_add(media_id: str, body: dict):
        with db() as con:
            return {"tags": service.media_tag_set(con, media_id, str(body.get("name") or ""), attach=True)}

    @app.delete("/api/media/{media_id}/tags")
    def media_tag_remove(media_id: str, name: str):
        with db() as con:
            return {"tags": service.media_tag_set(con, media_id, name, attach=False)}

    @app.get("/api/collections")
    def collections_get():
        with db() as con:
            return {"items": service.collections_list(con)}

    @app.post("/api/collections")
    def collections_post(body: dict):
        with db() as con:
            return service.collection_create(con, str(body.get("name") or ""), str(body.get("description") or ""))

    @app.delete("/api/collections/{collection_id}")
    def collections_del(collection_id: int):
        with db() as con:
            service.collection_delete(con, collection_id)
        return {"ok": True}

    @app.post("/api/collections/{collection_id}/media/{media_id}")
    def collection_attach(collection_id: int, media_id: str):
        with db() as con:
            service.collection_set_media(con, collection_id, media_id, attach=True)
        return {"ok": True}

    @app.delete("/api/collections/{collection_id}/media/{media_id}")
    def collection_detach(collection_id: int, media_id: str):
        with db() as con:
            service.collection_set_media(con, collection_id, media_id, attach=False)
        return {"ok": True}

    # ---- очередь анализа (Фаза 2) ----
    @app.get("/api/queue")
    def queue_get():
        with db() as con:
            return pipeline.queue_snapshot(con)

    @app.post("/api/queue/pause")
    def queue_pause():
        pipeline.pause()
        return {"paused": True}

    @app.post("/api/queue/resume")
    def queue_resume():
        pipeline.resume()
        return {"paused": False}

    @app.post("/api/queue/{job_id}/cancel")
    def queue_cancel(job_id: int):
        with db() as con:
            ok = pipeline.cancel(con, job_id)
        return {"ok": ok, "job_id": job_id}

    @app.patch("/api/queue/{job_id}")
    def queue_priority(job_id: int, body: dict):
        ok = pipeline.set_priority(job_id, int(body.get("priority", 0)))
        return {"ok": ok, "job_id": job_id}

    # ---- локальные LLM (Фазы 4-5) ----
    @app.get("/api/llm/status")
    def llm_status():
        return llm_client.status()

    @app.post("/api/llm/test")
    def llm_test():
        res = llm_client.chat_json(
            [{"role": "system", "content": "Reply ONLY with JSON: {\"ok\": true, \"pong\": \"ready\"}."},
             {"role": "user", "content": "ping"}],
            temperature=0.0,
            max_tokens=48,
        )
        return {"ok": bool(res and res.get("ok")), "reply": res, "status": llm_client.status()}

    @app.post("/api/llm/search")
    def llm_search(body: dict):
        q = str(body.get("query") or "")
        media_id = body.get("media_id")
        top_k = int(body.get("top_k", 12))
        min_prob = float(body.get("min_prob", 0.4))
        with db() as con:
            return service.smart_search(con, q, media_id, top_k=top_k, min_prob=min_prob)

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int):
        with db() as con:
            j = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if j is None:
                raise LookupError(f"нет задания {job_id}")
            return service.job_view(con, j, con.execute("SELECT * FROM media WHERE id=?", (j["media_id"],)).fetchone())

    # ---- содержимое видео ----
    @app.get("/api/media/{media_id}/shots")
    def shots(media_id: str):
        with db() as con:
            return {"items": service.shots_list(con, media_id)}

    @app.get("/api/media/{media_id}/shots/{idx}")
    def shot(media_id: str, idx: int):
        with db() as con:
            return service.shot_detail(con, media_id, idx)

    @app.post("/api/media/{media_id}/shots/{idx}/merge")
    def shot_merge(media_id: str, idx: int):
        with db() as con:
            return {"items": service.merge_shot(con, media_id, idx)}

    @app.get("/api/media/{media_id}/exclusions")
    def exclusions_get(media_id: str):
        with db() as con:
            return {"items": service.excluded_list(con, media_id)}

    @app.post("/api/media/{media_id}/exclusions")
    def exclusions_add(media_id: str, body: dict):
        with db() as con:
            return service.exclude_moment(
                con,
                media_id,
                str(body.get("kind") or "all"),
                float(body["start"]),
                float(body["end"]),
                frame_time=float(body["frame_time"]) if body.get("frame_time") is not None else None,
                query=str(body.get("query") or ""),
            )

    @app.delete("/api/media/{media_id}/exclusions")
    def exclusions_clear(media_id: str, id: int | None = None):
        with db() as con:
            return {"removed": service.excluded_clear(con, media_id, excl_id=id)}

    @app.get("/api/media/{media_id}/signals")
    def signals(media_id: str, bins: int = 600):
        with db() as con:
            return service.signals(con, media_id, bins)

    @app.get("/api/media/{media_id}/signals/mini")
    def signals_mini(media_id: str, bins: int = 512):
        with db() as con:
            return service.signals_mini(con, media_id, bins)

    @app.get("/api/media/{media_id}/transcript")
    def transcript(media_id: str, start: float = 0.0, end: float | None = None, words: bool = False):
        with db() as con:
            return {"items": service.transcript(con, media_id, start, end, words)}

    @app.get("/api/media/{media_id}/frame")
    async def frame(request: Request, media_id: str, t: float = 0.0, w: int = Query(360, ge=16, le=1600)):
        if await request.is_disconnected():
            return Response(status_code=499)
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if row is None:
            raise LookupError(f"нет файла с media_id={media_id}")
        if not row["width"]:
            raise ValueError("в файле нет видео")
        src = Path(row["path"])
        if not src.exists():
            raise LookupError("исходного файла больше нет по прежнему пути")

        ts_ms = int(round(min(max(t, 0.0), max((row["duration"] or 0.0) - 0.05, 0.0)) * 1000))
        cached = frames.frame_path(media_id, ts_ms / 1000.0, w)
        headers = {
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": f'"{media_id}-{ts_ms}-{w}"',
        }
        if cached.exists():
            return FileResponse(cached, media_type="image/jpeg", headers=headers)

        key = (media_id, ts_ms, w)
        fut = _frame_inflight.get(key)
        if fut is None:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            _frame_inflight[key] = fut

            async def _extract():
                try:
                    async with _get_frame_sem():
                        if await request.is_disconnected():
                            if not fut.done():
                                fut.cancel()
                            return
                        p = await asyncio.to_thread(frames.extract_frame, media_id, src, t, row["duration"], w)
                        if not fut.done():
                            fut.set_result(p)
                except BaseException as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                finally:
                    if _frame_inflight.get(key) is fut:
                        _frame_inflight.pop(key, None)

            asyncio.create_task(_extract())

        try:
            path = await asyncio.shield(fut)
        except asyncio.CancelledError:
            return Response(status_code=499)
        if await request.is_disconnected():
            return Response(status_code=499)
        return FileResponse(path, media_type="image/jpeg", headers=headers)

    @app.get("/api/media/{media_id}/playback")
    def playback(media_id: str):
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if row is None:
            raise LookupError(f"нет файла с media_id={media_id}")
        if not row["width"]:
            return {"status": "no_video"}
        if not Path(row["path"]).exists():
            raise LookupError("исходного файла больше нет по прежнему пути")
        state = service.ensure_preview(row)
        return {"status": "ready" if state == "ready" else "running" if state == "running" else "error",
                "message": state if state.startswith("error") else "", "url": f"/api/media/{media_id}/video",
                "converted": service.needs_preview(row)}

    @app.get("/api/media/{media_id}/video")
    def video(media_id: str):
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if row is None:
            raise LookupError(f"нет файла с media_id={media_id}")
        path = service.playback_file(row)
        if path is None or not path.exists():
            return JSONResponse({"error": "Видео для плеера ещё готовится."}, status_code=409)
        return FileResponse(path, media_type="video/mp4" if path.suffix.lower() in (".mp4", ".m4v") else None)

    # ---- поиск и подбор ----
    @app.post("/api/search")
    def search(body: SearchBody):
        with db() as con:
            if body.kind == "all":
                return service.smart_search(con, body.query, body.media_id, top_k=body.top_k, min_prob=body.min_prob)
            if body.kind == "frame":
                items = service.search_frames(con, body.query, body.media_id, body.top_k)
            elif body.kind == "speech":
                items = service.search_speech(con, body.query, body.media_id, body.top_k)
            elif body.kind == "sound":
                items = service.search_sound(con, body.query, body.media_id, body.min_prob, body.top_k)
            else:
                items = service.search_objects(con, body.query, body.media_id, body.top_k)
        return {"items": items}

    @app.post("/api/highlights")
    def highlights(body: HighlightBody):
        with db() as con:
            return service.highlights(con, body.media_id, body.query, body.weights, body.top_k, body.min_len, body.max_len)

    @app.post("/api/snap/beat")
    def snap_beat(body: dict):
        with db() as con:
            return service.snap_beat(con, str(body["media_id"]), float(body["time"]), float(body.get("tolerance_ms", 120)))

    @app.post("/api/snap/speech")
    def snap_speech(body: dict):
        with db() as con:
            return service.snap_speech(con, str(body["media_id"]), float(body["time"]))

    # ---- монтажи ----
    @app.get("/api/plans")
    def plans():
        with db() as con:
            return {"items": service.plans_list(con)}

    @app.post("/api/plans")
    def plan_create(body: dict | None = None):
        with db() as con:
            return service.plan_create(con, (body or {}).get("name", ""))

    @app.post("/api/plans/validate")
    def plan_validate(body: dict):
        with db() as con:
            return service.plan_validate(con, body)

    @app.post("/api/plans/export")
    def plan_export(body: dict):
        with db() as con:
            return service.plan_export(con, body["plan"], body.get("name"))

    @app.get("/api/plans/{plan_id}")
    def plan_get(plan_id: int):
        with db() as con:
            return service.plan_get(con, plan_id)

    @app.put("/api/plans/{plan_id}")
    def plan_save(plan_id: int, body: dict):
        with db() as con:
            return service.plan_save(con, plan_id, body)

    @app.delete("/api/plans/{plan_id}")
    def plan_delete(plan_id: int):
        with db() as con:
            service.plan_delete(con, plan_id)
        return {"ok": True}

    # ---- интерфейс ----
    @app.get("/", response_class=HTMLResponse)
    def index():
        # версия статики = самое свежее время изменения файлов: правки интерфейса не застревают в кеше окна
        version = int(max((p.stat().st_mtime for p in STATIC.rglob("*") if p.is_file()), default=0))
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN).replace("__V__", str(version))
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.mount("/static", RevalidatingStatic(directory=STATIC), name="static")
    return app
