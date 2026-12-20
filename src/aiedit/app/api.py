"""HTTP-слой приложения VOLUMED: JSON API и статические файлы интерфейса.

Сервер слушает только 127.0.0.1. Защита от чужих страниц в браузере: (1) проверка заголовка Host против DNS-rebinding,
(2) все изменяющие запросы требуют токен из страницы (случайный на запуск). Доступа к произвольным файлам нет: видео и кадры
отдаются только для файлов, добавленных в индекс.
"""

import logging
import os
import secrets
import threading
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import config
from .. import db as dbm
from .. import frames, service
from ..ingest import IngestError, ingest
from ..media import MediaError
from ..pipeline import Pipeline

log = logging.getLogger("aiedit.app")
STATIC = Path(__file__).parent / "static"
TOKEN = secrets.token_urlsafe(24)
_frame_slots = threading.BoundedSemaphore(4)       # ffmpeg на миниатюры: не больше 4 одновременно


class RevalidatingStatic(StaticFiles):
    """Статика всегда сверяется с диском: после правок интерфейс не показывает старые файлы."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


class SearchBody(BaseModel):
    kind: str = Field(pattern="^(frame|speech|sound|object)$")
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
    def media_reanalyze(media_id: str):
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
            if row is None:
                raise LookupError(f"нет файла с media_id={media_id}")
            res = ingest(con, pipeline, row["path"], row["language"], force=True)
            return {"job_id": res["job_id"], "item": service.media_item(con, res["row"])}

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

    @app.get("/api/media/{media_id}/signals")
    def signals(media_id: str, bins: int = 600):
        with db() as con:
            return service.signals(con, media_id, bins)

    @app.get("/api/media/{media_id}/transcript")
    def transcript(media_id: str, start: float = 0.0, end: float | None = None, words: bool = False):
        with db() as con:
            return {"items": service.transcript(con, media_id, start, end, words)}

    @app.get("/api/media/{media_id}/frame")
    def frame(media_id: str, t: float = 0.0, w: int = Query(360, ge=16, le=1600)):
        with db() as con:
            row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if row is None:
            raise LookupError(f"нет файла с media_id={media_id}")
        if not row["width"]:
            raise ValueError("в файле нет видео")
        if not Path(row["path"]).exists():
            raise LookupError("исходного файла больше нет по прежнему пути")
        with _frame_slots:
            path = frames.extract_frame(media_id, Path(row["path"]), t, row["duration"], w)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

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
