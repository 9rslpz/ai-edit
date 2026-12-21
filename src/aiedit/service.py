"""Данные для приложения: то, что MCP-инструменты отдают текстом, здесь структурами (JSON).

Модуль не знает про HTTP. Каждая функция берёт соединение с БД и возвращает словари и списки.
"""

import json
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import numpy as np

from . import cards, config, labels, llm_router, models_registry, queries, scoring, semantic, settings as settings_mod, snap, sound, speech
from . import plan as planlib
from .analyzers import STAGES, embed
from .llm_client import llm_client
from .media import media_dir, quick_hash, run_tool
from .vram import models

MEDIA_ID_RE = re.compile(r"^m[0-9a-f]{10}$")
DONE_STATUSES = {"done", "done_with_errors"}


def media_name(row) -> str:
    return Path(row["path"]).name


def _media(con: sqlite3.Connection, media_id: str) -> sqlite3.Row:
    row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if row is None:
        raise LookupError(f"нет файла с media_id={media_id}")
    return row


# ---------- библиотека и задания ----------

def job_view(con: sqlite3.Connection, job: sqlite3.Row, media: sqlite3.Row | None = None) -> dict:
    from .pipeline import estimate_seconds

    stages = con.execute("SELECT stage, status, seconds, error FROM job_stages WHERE job_id=? ORDER BY ord", (job["id"],)).fetchall()
    finished = sum(1 for s in stages if s["status"] in ("done", "cached", "skipped", "error"))
    remaining = None
    if job["status"] in ("queued", "running") and media is not None and media["duration"]:
        left = [estimate_seconds(con, s["stage"], media["duration"]) for s in stages if s["status"] in ("pending", "running")]
        remaining = sum(x for x in left if x is not None) if left and all(x is not None for x in left) else None
    return {"id": job["id"], "status": job["status"], "progress": finished / len(stages) if stages else 0.0,
            "stages": [{"stage": s["stage"], "status": s["status"], "seconds": s["seconds"], "error": s["error"]} for s in stages],
            "remaining": remaining, "errors": [f"{s['stage']}: {s['error']}" for s in stages if s["status"] == "error"]}


def _media_tags(con: sqlite3.Connection, media_id: str) -> list[dict]:
    try:
        rows = con.execute(
            "SELECT t.id, t.name, t.color FROM tags t JOIN media_tags mt ON mt.tag_id = t.id "
            "WHERE mt.media_id=? ORDER BY t.name COLLATE NOCASE",
            (media_id,),
        ).fetchall()
        return [{"id": r["id"], "name": r["name"], "color": r["color"]} for r in rows]
    except sqlite3.OperationalError:
        return []


def media_stale_stages(con: sqlite3.Connection, media_id: str) -> list[str]:
    """Стадии, посчитанные другой моделью (отличается cache_fingerprint от текущего ModelRegistry)."""
    stage_slot = {
        "vad": "vad",
        "shots": "shots_primary",
        "embed": "embed",
        "audio_events": "audio_events",
        "beats": "beats",
        "objects": "objects",
    }
    stale: list[str] = []
    try:
        rows = con.execute("SELECT stage, model_id, cache_fingerprint FROM media_stage_meta WHERE media_id=?", (media_id,)).fetchall()
    except sqlite3.OperationalError:
        return []
    for r in rows:
        if r["stage"] == "asr":
            # Определяем слот по реально использованной модели
            mid = r["model_id"]
            slot = "asr_other" if ("parakeet" in mid or "en" in mid) else "asr_ru"
        else:
            slot = stage_slot.get(r["stage"])
        if not slot:
            continue
        spec = models_registry.active_spec(slot)  # type: ignore[arg-type]
        if spec and r["cache_fingerprint"] != spec.cache_fingerprint:
            stale.append(r["stage"])
    return stale


def _calc_derived_bytes(media_id: str) -> int:
    d = config.DATA_DIR / media_id
    return _dir_size(d) if d.is_dir() else 0


def media_item(con: sqlite3.Connection, row: sqlite3.Row) -> dict:
    job = con.execute("SELECT * FROM jobs WHERE media_id=? ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    shots = con.execute("SELECT COUNT(*) FROM shots WHERE media_id=?", (row["id"],)).fetchone()[0]
    d = row["duration"] or 0.0
    keys = row.keys()
    status = row["status"] if "status" in keys else "active"
    notes = row["notes"] if "notes" in keys else ""
    derived = row["derived_bytes"] if "derived_bytes" in keys else 0
    return {"id": row["id"], "name": media_name(row), "path": row["path"], "duration": d, "width": row["width"],
            "height": row["height"], "fps": row["fps"], "vfr": bool(row["is_vfr"]), "audio": bool(row["audio_tracks"]),
            "language": row["language"], "created_at": row["created_at"], "shots": shots or None,
            "status": status, "notes": notes, "tags": _media_tags(con, row["id"]),
            "derived_bytes": derived, "stale_stages": media_stale_stages(con, row["id"]),
            "job": job_view(con, job, row) if job else None, "ready": bool(job and job["status"] in DONE_STATUSES),
            "exists": Path(row["path"]).exists(), "thumb": f"/api/media/{row['id']}/frame?t={min(d * 0.1, 2.0):.2f}&w=160" if row["width"] else None}


def media_list(con: sqlite3.Connection) -> list[dict]:
    return [media_item(con, r) for r in con.execute("SELECT * FROM media ORDER BY updated_at DESC")]


def library_list(
    con: sqlite3.Connection,
    *,
    q: str = "",
    tag: str | None = None,
    collection_id: int | None = None,
    status: str | None = None,
    lang: str | None = None,
    stale_only: bool = False,
    sort: str | None = None,
) -> list[dict]:
    """Расширенный список библиотеки с фильтрами, тегами, коллекциями и сортировкой."""
    items = media_list(con)
    ql = (q or "").strip().lower()
    if ql:
        items = [m for m in items if ql in m["name"].lower() or ql in (m.get("notes") or "").lower()]
    if status and status != "all":
        if status == "missing":
            items = [m for m in items if not m["exists"]]
        else:
            items = [m for m in items if m.get("status") == status]
    if lang and lang != "all":
        items = [m for m in items if m.get("language") == lang]
    if tag:
        tl = tag.strip().lower()
        items = [m for m in items if any(t["name"].lower() == tl for t in m.get("tags", []))]
    if collection_id is not None:
        mids = {r[0] for r in con.execute("SELECT media_id FROM collection_media WHERE collection_id=?", (collection_id,))}
        items = [m for m in items if m["id"] in mids]
    if stale_only:
        items = [m for m in items if m.get("stale_stages")]

    sort_key = sort or settings_mod.get_settings().library.default_sort
    if sort_key == "name_asc":
        items.sort(key=lambda m: m["name"].lower())
    elif sort_key == "duration_desc":
        items.sort(key=lambda m: -(m["duration"] or 0.0))
    elif sort_key == "created_desc":
        items.sort(key=lambda m: -(m["created_at"] or 0.0))
    elif sort_key == "size_desc":
        items.sort(key=lambda m: -(m.get("derived_bytes") or 0))
    return items


def _has(con, media_id: str, stage: str) -> bool:
    return con.execute("SELECT 1 FROM stage_cache WHERE media_id=? AND stage=?", (media_id, stage)).fetchone() is not None


def media_detail(con: sqlite3.Connection, media_id: str) -> dict:
    row = _media(con, media_id)
    d = media_item(con, row)
    out: dict = {"stages": {s.name: _has(con, media_id, s.name) for s in STAGES}, "warnings": [],
                 "excluded_count": len(excluded_list(con, media_id))}
    if _has(con, media_id, "vad"):
        n, total = con.execute("SELECT COUNT(*), COALESCE(SUM(end - start), 0) FROM speech_segments WHERE media_id=?", (media_id,)).fetchone()
        speech_info = {"seconds": total, "share": total / row["duration"] if row["duration"] else 0.0, "segments": n}
        if _has(con, media_id, "asr"):
            langs = con.execute("SELECT lang, SUM(end - start) AS d FROM asr_chunks WHERE media_id=? GROUP BY lang ORDER BY d DESC", (media_id,)).fetchall()
            tot = sum(x["d"] for x in langs) or 1.0
            speech_info["languages"] = [{"lang": x["lang"], "share": x["d"] / tot} for x in langs]
            speech_info["words"] = con.execute("SELECT COUNT(*) FROM words WHERE media_id=?", (media_id,)).fetchone()[0]
        out["speech"] = speech_info
    if _has(con, media_id, "shots"):
        shots = con.execute("SELECT start, end, transition_in FROM shots WHERE media_id=? ORDER BY idx", (media_id,)).fetchall()
        kinds: dict[str, int] = {}
        for s in shots[1:]:
            kinds[s["transition_in"]] = kinds.get(s["transition_in"], 0) + 1
        lens = sorted(s["end"] - s["start"] for s in shots)
        out["shots"] = {"count": len(shots), "median": lens[len(lens) // 2] if lens else 0.0,
                        "transitions": [{"kind": k, "ru": cards.TRANSITION_RU.get(k, k), "count": n} for k, n in sorted(kinds.items(), key=lambda x: -x[1])]}
        miss = con.execute("SELECT COUNT(*) FROM shot_flags WHERE media_id=? AND kind='transnet_only'", (media_id,)).fetchone()[0]
        if miss:
            out["warnings"].append(f"Детекторы шотов разошлись в {miss} местах: TransNetV2 видит склейку, OmniShotCut нет.")
    if _has(con, media_id, "audio_events"):
        ev = con.execute("SELECT label, SUM(end - start) AS d FROM audio_events WHERE media_id=? GROUP BY label ORDER BY d DESC LIMIT 14", (media_id,)).fetchall()
        out["sound"] = [{"label": e["label"], "ru": sound.card_name(e["label"]), "seconds": e["d"]} for e in ev if e["label"] not in sound.CARD_IGNORE][:5]
    if _has(con, media_id, "beats"):
        bpm = queries.tempo_bpm(con, media_id)
        n, dn = con.execute("SELECT COUNT(*), COALESCE(SUM(is_downbeat), 0) FROM beats WHERE media_id=?", (media_id,)).fetchone()
        out["rhythm"] = {"bpm": bpm, "beats": n, "downbeats": dn}
    if _has(con, media_id, "loudness"):
        lo = con.execute("SELECT MIN(rms_db), AVG(rms_db), MAX(rms_db) FROM loudness WHERE media_id=?", (media_id,)).fetchone()
        if lo[0] is not None:
            out["loudness"] = {"min": lo[0], "mean": lo[1], "max": lo[2]}
    if _has(con, media_id, "motion"):
        v = [x[0] for x in con.execute("SELECT energy FROM motion WHERE media_id=?", (media_id,))]
        if v:
            out["motion"] = {"mean": float(np.mean(v)), "word": queries.motion_word(float(np.mean(v)))}
    if _has(con, media_id, "objects"):
        out["objects"] = [{"label": o["label"], "ru": labels.COCO_RU.get(o["label"], o["label"]), "shots": o["shots"], "seconds": o["seconds"]}
                          for o in queries.objects_overview(con, media_id, 6)]
    if row["irregular_frames"] and not row["is_vfr"]:
        out["warnings"].append(f"{row['irregular_frames']} пропущенных кадров: средний fps {row['avg_fps']:.2f} вместо {row['fps']:g}.")
    if row["is_vfr"]:
        out["warnings"].append("Переменный fps: время кадров берётся по меткам, но в Premiere возможен сдвиг синхронизации.")
    if row["audio_tracks"] and row["audio_tracks"] > 1:
        out["warnings"].append(f"Аудиодорожек {row['audio_tracks']}, анализируется первая.")
    if d["job"]:
        out["warnings"] += [f"Стадия {e}" for e in d["job"]["errors"]]
    if not d["exists"]:
        out["warnings"].append("Исходного файла больше нет по прежнему пути: анализ в индексе остался, но плеер и экспорт работать не будут.")
    return {**d, **out}


# ---------- шоты и сигналы ----------

def shots_list(con: sqlite3.Connection, media_id: str) -> list[dict]:
    _media(con, media_id)
    return [{"idx": r["idx"], "id": cards.shot_id(r["idx"]), "start": r["start"], "end": r["end"], "transition": r["transition_in"],
             "transition_ru": cards.TRANSITION_RU.get(r["transition_in"], r["transition_in"]),
             "trans": [r["trans_start"], r["trans_end"]] if r["trans_start"] is not None else None,
             "jump": bool(r["has_jump"]), "agreement": r["agreement"]}
            for r in con.execute("SELECT * FROM shots WHERE media_id=? ORDER BY idx", (media_id,))]


def shot_brief(con: sqlite3.Connection, media_id: str, shot: sqlite3.Row) -> dict:
    """Сводка по шоту для карточки: речь, звук, объекты, движение, ритм, громкость, пометки."""
    start, end, idx = shot["start"], shot["end"], shot["idx"]
    words = con.execute("SELECT text, lang FROM words WHERE media_id=? AND start >= ? AND start < ? ORDER BY start", (media_id, start, end)).fetchall()
    text = " ".join(w["text"] for w in words)
    langs = [w["lang"] for w in words]
    events = con.execute("SELECT label, MAX(prob) AS p FROM audio_events WHERE media_id=? AND end > ? AND start < ? AND prob >= ? GROUP BY label ORDER BY p DESC LIMIT 12",
                         (media_id, start, end, config.AUDIO_CARD_MIN_PROB)).fetchall()
    objs = con.execute("SELECT label, max_count, avg_area FROM shot_objects WHERE media_id=? AND shot_idx=? ORDER BY max_count * avg_area DESC LIMIT 4", (media_id, idx)).fetchall()
    motion = queries.motion_mean(con, media_id, start, end)
    bs = queries.beats_in(con, media_id, start, end)
    flags = [f for f in con.execute("SELECT time, kind, detail FROM shot_flags WHERE media_id=?", (media_id,)) if f["kind"] == "transnet_only" and start <= f["time"] < end]
    return {"speech": {"text": text, "lang": max(set(langs), key=langs.count) if langs else None, "words": len(words)},
            "sound": [{"label": e["label"], "ru": sound.card_name(e["label"]), "prob": e["p"]} for e in events if e["label"] not in sound.CARD_IGNORE][:3],
            "objects": [{"label": o["label"], "ru": labels.COCO_RU.get(o["label"], o["label"]), "count": o["max_count"],
                         "size": labels.size_word(o["avg_area"]),
                         "size_en": "large" if o["avg_area"] >= 0.25 else "medium" if o["avg_area"] >= 0.06 else "small"} for o in objs],
            "motion": {"value": motion, "word": queries.motion_word(motion),
                       "word_en": "low" if motion < config.MOTION_LOW else "medium" if motion < config.MOTION_HIGH else "high"} if motion is not None else None,
            "beats": {"count": len(bs), "down": sum(b["is_downbeat"] for b in bs)} if bs else None,
            "loudness": queries.loudness_mean(con, media_id, start, end),
            "flags": [f"TransNetV2 видит склейку на {f['time']:.2f} с, OmniShotCut нет" for f in flags],
            "unconfirmed": shot["agreement"] == "omni_only"}


def shot_detail(con: sqlite3.Connection, media_id: str, idx: int) -> dict:
    shot = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (media_id, idx)).fetchone()
    if shot is None:
        raise LookupError(f"нет шота {idx} у {media_id}")
    words = con.execute("SELECT start, end, text FROM words WHERE media_id=? AND start >= ? AND start < ? ORDER BY start", (media_id, shot["start"], shot["end"])).fetchall()
    return {"idx": idx, "id": cards.shot_id(idx), "start": shot["start"], "end": shot["end"], "transition": shot["transition_in"],
            "transition_ru": cards.TRANSITION_RU.get(shot["transition_in"], shot["transition_in"]),
            "trans": [shot["trans_start"], shot["trans_end"]] if shot["trans_start"] is not None else None,
            **shot_brief(con, media_id, shot), "words": [{"start": w["start"], "end": w["end"], "text": w["text"]} for w in words]}


# ---------- правки проекта: исключение неверных моментов и слияние ложных склеек ----------

def excluded_list(con: sqlite3.Connection, media_id: str) -> list[dict]:
    _media(con, media_id)
    try:
        rows = con.execute(
            "SELECT id, media_id, kind, start, end, frame_time, query, created_at "
            "FROM excluded_moments WHERE media_id=? ORDER BY id DESC",
            (media_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def exclude_moment(con: sqlite3.Connection, media_id: str, kind: str, start: float, end: float,
                   frame_time: float | None = None, query: str = "") -> dict:
    _media(con, media_id)
    with con:
        eid = con.execute(
            "INSERT INTO excluded_moments(media_id, kind, start, end, frame_time, query, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (media_id, kind or "all", float(start), float(end), frame_time, (query or "").strip()[:200], time.time()),
        ).lastrowid
    row = con.execute("SELECT * FROM excluded_moments WHERE id=?", (eid,)).fetchone()
    return dict(row)


def excluded_clear(con: sqlite3.Connection, media_id: str, excl_id: int | None = None) -> int:
    _media(con, media_id)
    with con:
        if excl_id is not None:
            cur = con.execute("DELETE FROM excluded_moments WHERE media_id=? AND id=?", (media_id, excl_id))
        else:
            cur = con.execute("DELETE FROM excluded_moments WHERE media_id=?", (media_id,))
    return cur.rowcount


def _excluded_rows(con: sqlite3.Connection, media_id: str | None) -> dict[str, list[sqlite3.Row]]:
    out: dict[str, list[sqlite3.Row]] = {}
    try:
        sql = "SELECT media_id, kind, start, end, frame_time FROM excluded_moments"
        rows = con.execute(sql + (" WHERE media_id=?" if media_id else ""), (media_id,) if media_id else ()).fetchall()
        for r in rows:
            out.setdefault(r["media_id"], []).append(r)
    except sqlite3.OperationalError:
        pass
    return out


def _is_excluded(excl_map: dict[str, list[sqlite3.Row]], media_id: str, kind: str, start: float, end: float,
                 frame_time: float | None = None) -> bool:
    for ex in excl_map.get(media_id, ()):
        if ex["kind"] not in ("all", kind):
            continue
        if frame_time is not None and ex["frame_time"] is not None:
            if abs(float(frame_time) - float(ex["frame_time"])) <= 3.0:
                return True
        elif min(end, float(ex["end"])) > max(start, float(ex["start"])):
            return True
    return False


def merge_shot(con: sqlite3.Connection, media_id: str, shot_idx: int) -> list[dict]:
    """Объединить ложно определённый шот shot_idx (>0) с предыдущим (shot_idx - 1) в БД проекта."""
    _media(con, media_id)
    if shot_idx <= 0:
        raise ValueError("Первый шот нельзя объединить с предыдущим.")
    prev = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (media_id, shot_idx - 1)).fetchone()
    cur = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (media_id, shot_idx)).fetchone()
    if prev is None or cur is None:
        raise LookupError(f"Шот {shot_idx} не найден.")

    with con:
        con.execute(
            "UPDATE shots SET end=?, end_frame=? WHERE media_id=? AND idx=?",
            (cur["end"], cur["end_frame"], media_id, shot_idx - 1),
        )
        con.execute("DELETE FROM shots WHERE media_id=? AND idx=?", (media_id, shot_idx))
        con.execute("UPDATE shots SET idx = idx - 1 WHERE media_id=? AND idx > ?", (media_id, shot_idx))

        con.execute("UPDATE shot_frames SET shot_idx = ? WHERE media_id=? AND shot_idx=?", (shot_idx - 1, media_id, shot_idx))
        con.execute("UPDATE shot_frames SET shot_idx = shot_idx - 1 WHERE media_id=? AND shot_idx > ?", (media_id, shot_idx))

        con.execute("UPDATE objects SET shot_idx = ? WHERE media_id=? AND shot_idx=?", (shot_idx - 1, media_id, shot_idx))
        con.execute("UPDATE objects SET shot_idx = shot_idx - 1 WHERE media_id=? AND shot_idx > ?", (media_id, shot_idx))

        # Сводку shot_objects на склеенном шоте пересчитываем из objects
        con.execute("DELETE FROM shot_objects WHERE media_id=? AND shot_idx IN (?, ?)", (media_id, shot_idx - 1, shot_idx))
        con.execute("UPDATE shot_objects SET shot_idx = shot_idx - 1 WHERE media_id=? AND shot_idx > ?", (media_id, shot_idx))
        merged_objs = con.execute(
            "SELECT label, COUNT(*) AS cnt, AVG(avg_area) AS area, SUM(detections) AS frames "
            "FROM objects WHERE media_id=? AND shot_idx=? GROUP BY label",
            (media_id, shot_idx - 1),
        ).fetchall()
        con.executemany(
            "INSERT INTO shot_objects(media_id, shot_idx, label, max_count, avg_area, frames) VALUES (?,?,?,?,?,?)",
            [(media_id, shot_idx - 1, r["label"], r["cnt"], r["area"], r["frames"]) for r in merged_objs],
        )
        con.execute(
            "DELETE FROM shot_flags WHERE media_id=? AND time BETWEEN ? AND ?",
            (media_id, float(cur["start"]) - 0.5, float(cur["start"]) + 0.5),
        )
    return shots_list(con, media_id)


def signals(con: sqlite3.Connection, media_id: str, bins: int = 600) -> dict:
    """Данные «полосы сигнала»: громкость и движение по bins частям (0..1), биты, склейки, речь, события звука."""
    row = _media(con, media_id)
    d = float(row["duration"] or 0.0)
    bins = max(20, min(int(bins), 4000))
    centers = (np.arange(bins) + 0.5) * d / bins if d else np.zeros(bins)

    def curve(sql: str, scale) -> list[float]:
        rows = con.execute(sql, (media_id,)).fetchall()
        if not rows or not d:
            return []
        t = np.array([r[0] for r in rows]); v = np.array([r[1] for r in rows])
        return [round(float(x), 3) for x in np.clip(scale(np.interp(centers, t, v)), 0, 1)]

    events = [{"start": e["start"], "end": e["end"], "label": e["label"], "ru": sound.card_name(e["label"]), "prob": e["prob"]}
              for e in con.execute("SELECT * FROM audio_events WHERE media_id=? AND prob >= 0.4 ORDER BY start", (media_id,))
              if e["label"] not in sound.CARD_IGNORE]
    return {"duration": d, "bins": bins,
            "loudness": curve("SELECT time, rms_db FROM loudness WHERE media_id=? ORDER BY time", lambda x: (x + 60.0) / 55.0),
            "motion": curve("SELECT time, energy FROM motion WHERE media_id=? ORDER BY time", lambda x: x / 0.12),
            "beats": [[r["time"], r["is_downbeat"]] for r in con.execute("SELECT time, is_downbeat FROM beats WHERE media_id=? ORDER BY time", (media_id,))],
            "speech": [[r["start"], r["end"]] for r in con.execute("SELECT start, end FROM speech_segments WHERE media_id=? ORDER BY start", (media_id,))],
            "events": events}


def signals_mini(con: sqlite3.Connection, media_id: str, bins: int = 512) -> dict:
    """Лёгкий профиль громкости для мини-карточек в ленте (~2 КБ вместо мегабайтов)."""
    row = _media(con, media_id)
    d = float(row["duration"] or 0.0)
    bins = max(64, min(int(bins), 1024))
    rows = con.execute("SELECT time, rms_db FROM loudness WHERE media_id=? ORDER BY time", (media_id,)).fetchall()
    if not rows or not d:
        return {"duration": d, "bins": bins, "loudness": []}
    centers = (np.arange(bins) + 0.5) * d / bins
    t = np.array([r[0] for r in rows])
    v = np.array([r[1] for r in rows])
    vals = np.clip((np.interp(centers, t, v) + 60.0) / 55.0, 0, 1)
    return {"duration": d, "bins": bins, "loudness": [round(float(x), 3) for x in vals]}


def transcript(con: sqlite3.Connection, media_id: str, start: float = 0.0, end: float | None = None, words: bool = False) -> list[dict]:
    _media(con, media_id)
    cond, args = " AND end > ?" + (" AND start < ?" if end is not None else ""), (media_id, start) + ((end,) if end is not None else ())
    if words:
        return [{"start": r["start"], "end": r["end"], "text": r["text"], "conf": r["confidence"]}
                for r in con.execute(f"SELECT start, end, text, confidence FROM words WHERE media_id=?{cond} ORDER BY start", args)]
    return [{"start": r["start"], "end": r["end"], "lang": r["lang"], "text": r["text"]}
            for r in con.execute(f"SELECT start, end, lang, text FROM asr_chunks WHERE media_id=?{cond} ORDER BY start", args)]


# ---------- поиск ----------

def _shot_at(con: sqlite3.Connection, media_id: str, t: float) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM shots WHERE media_id=? AND start <= ? AND end > ? ORDER BY idx LIMIT 1", (media_id, t, t)).fetchone()


def _hit(con: sqlite3.Connection, kind: str, media_id: str, shot: sqlite3.Row | None, start: float, end: float, *,
         score: float | None = None, score_text: str = "", frame_time: float | None = None, title: str = "", text: str = "",
         media_cache: dict | None = None, extra: dict | None = None) -> dict:
    cache = media_cache if media_cache is not None else {}
    if media_id not in cache:
        cache[media_id] = _media(con, media_id)
    m = cache[media_id]
    t = frame_time if frame_time is not None else (start + end) / 2
    return {"kind": kind, "media_id": media_id, "media_name": media_name(m), "start": start, "end": end,
            "shot_idx": shot["idx"] if shot else None, "shot_id": cards.shot_id(shot["idx"]) if shot else None,
            "score": score, "score_text": score_text, "frame_time": t, "title": title, "text": text,
            "thumb": f"/api/media/{media_id}/frame?t={t:.2f}&w=360" if m["width"] else None,
            "brief": shot_brief(con, media_id, shot) if shot else None,
            "transition": shot["transition_in"] if shot else None,
            "transition_ru": cards.TRANSITION_RU.get(shot["transition_in"], shot["transition_in"]) if shot else None, **(extra or {})}


def _clean_visual_query(q: str) -> str:
    """Убрать обёртки вроде 'all moments when ...' / 'покажи все моменты где ...' для SigLIP 2."""
    import re
    s = q.strip()
    s = re.sub(r"^(?:(?:find|show|get)\s+)?(?:all\s+)?(?:(?:moments|clips|scenes|parts|times)\s+)?(?:(?:when|where|with)\s+)?", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^(?:(?:найди|покажи)\s+)?(?:все\s+)?(?:(?:моменты|кадры|сцены)\s+)?(?:(?:когда|где)\s+)?", "", s, flags=re.IGNORECASE)
    return s.strip() or q.strip()


def search_frames(con: sqlite3.Connection, query: str, media_id: str | None, top_k: int) -> list[dict]:
    q = _clean_visual_query(query)
    if not q:
        raise ValueError("Опишите, что в кадре: например «двое идут по улице» или «чёрный экран».")
    if media_id:
        _media(con, media_id)
        if not _has(con, media_id, "embed"):
            raise ValueError("У этого видео ещё нет разметки смысла кадров. Дождитесь конца анализа.")
    elif not con.execute("SELECT 1 FROM shot_frames LIMIT 1").fetchone():
        raise ValueError("Ни одно видео ещё не размечено. Добавьте видео и дождитесь анализа.")
    spec = models_registry.active_spec("embed")
    space_id = spec.space_id if spec and spec.space_id else "siglip2-so400m-384"
    weak_cos = settings_mod.get_settings().analysis.semantic_weak_cos
    model, processor = models.get(spec.id if spec else "siglip2", embed.load_siglip, slot="embed", caller="search")
    vec = embed.encode_text(model, processor, [embed.query_text(q)])[0]
    excl = _excluded_rows(con, media_id)
    excl_extra = sum(len(v) for v in excl.values())
    cache: dict = {}
    out = []
    limit = max(1, min(top_k, 60))
    for h in semantic.search(con, vec, media_id, min(60, limit + excl_extra), space_id=space_id):
        shot = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (h.media_id, h.shot_idx)).fetchone()
        # На длинных планах (>25 с) показываем локальное окно +-4 с вокруг найденного кадра, а не весь 40-минутный шот
        shot_len = float(shot["end"] - shot["start"])
        if shot_len > 25.0:
            win_start = max(float(shot["start"]), round(h.time - 4.0, 2))
            win_end = min(float(shot["end"]), round(h.time + 4.0, 2))
        else:
            win_start, win_end = float(shot["start"]), float(shot["end"])
        if _is_excluded(excl, h.media_id, "frame", win_start, win_end, h.time):
            continue
        out.append(_hit(con, "frame", h.media_id, shot, win_start, win_end, score=h.cos, score_text=f"сходство {h.cos:.3f}",
                        frame_time=h.time, title=f"{cards.shot_id(h.shot_idx)}", media_cache=cache,
                        extra={"weak": h.cos < weak_cos}))
        if len(out) >= limit:
            break
    return out


def search_speech(con: sqlite3.Connection, query: str, media_id: str | None, top_k: int) -> list[dict]:
    if not query.strip():
        raise ValueError("Введите слово или фразу из речи.")
    if media_id:
        _media(con, media_id)
    excl = _excluded_rows(con, media_id)
    cache: dict = {}
    out = []
    for h in speech.search(con, query, media_id, max(1, min(top_k + len(excl.get(media_id or "", ())), 60))):
        if _is_excluded(excl, h.media_id, "speech", h.start, h.end):
            continue
        shot = _shot_at(con, h.media_id, h.start)
        out.append(_hit(con, "speech", h.media_id, shot, h.start, h.end, score=h.score, score_text=f"совпадение {h.score:.0f}%",
                        title=shot and cards.shot_id(shot["idx"]) or "", text=h.context, media_cache=cache))
        if len(out) >= max(1, min(top_k, 60)):
            break
    return out


def search_sound(con: sqlite3.Connection, label: str, media_id: str | None, min_prob: float, top_k: int) -> list[dict]:
    found = sound.resolve(label, sound.load_labels())
    if not found:
        raise ValueError("Не знаю такого звука. Попробуйте: смех, аплодисменты, музыка, крик, выстрел, собака, сирена, дождь.")
    excl = _excluded_rows(con, media_id)
    marks = ",".join("?" * len(found))
    cond = f"label IN ({marks})" + (" AND media_id=?" if media_id else "")
    args = (*found, *((media_id,) if media_id else ()))
    rows = con.execute(f"SELECT * FROM audio_events WHERE {cond} AND prob >= ? ORDER BY prob DESC LIMIT ?", (*args, min_prob, max(1, min(top_k + 30, 100)))).fetchall()
    cache: dict = {}
    out = []
    for r in rows:
        if _is_excluded(excl, r["media_id"], "sound", r["start"], r["end"]):
            continue
        out.append(_hit(con, "sound", r["media_id"], _shot_at(con, r["media_id"], r["start"]), r["start"], r["end"], score=r["prob"],
                        score_text=f"{r['prob'] * 100:.0f}%", title=sound.card_name(r["label"]), media_cache=cache,
                        extra={"label": r["label"]}))
        if len(out) >= max(1, min(top_k, 100)):
            break
    return out


def search_objects(con: sqlite3.Connection, label: str, media_id: str | None, top_k: int) -> list[dict]:
    found = labels.resolve_label(label)
    if not found:
        raise ValueError("Не знаю такого класса. Попробуйте: человек, машина, собака, кошка, телефон, галстук, бутылка.")
    excl = _excluded_rows(con, media_id)
    marks = ",".join("?" * len(found))
    cond = f"label IN ({marks})" + (" AND media_id=?" if media_id else "")
    args = (*found, *((media_id,) if media_id else ()))
    rows = con.execute(f"SELECT * FROM objects WHERE {cond} ORDER BY avg_area * avg_conf DESC LIMIT ?", (*args, max(1, min(top_k + 30, 100)))).fetchall()
    cache: dict = {}
    out = []
    for r in rows:
        end_t = max(r["end"], r["start"] + 0.25)
        if _is_excluded(excl, r["media_id"], "object", r["start"], end_t):
            continue
        shot = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (r["media_id"], r["shot_idx"])).fetchone()
        out.append(_hit(con, "object", r["media_id"], shot, r["start"], end_t, score=r["avg_conf"],
                        score_text=f"{labels.size_word(r['avg_area'])}, {r['avg_area'] * 100:.0f}% кадра",
                        title=labels.COCO_RU.get(r["label"], r["label"]), media_cache=cache,
                        extra={"label": r["label"], "area": r["avg_area"], "frame_time": (r["start"] + r["end"]) / 2}))
        out[-1]["thumb"] = f"/api/media/{r['media_id']}/frame?t={(r['start'] + r['end']) / 2:.2f}&w=360"
        if len(out) >= max(1, min(top_k, 100)):
            break
    return out


def highlights(con: sqlite3.Connection, media_id: str, query: str | None, weights: dict | None, top_k: int,
               min_len: float, max_len: float) -> dict:
    row = _media(con, media_id)
    for stage in ("shots", "loudness"):
        if not _has(con, media_id, stage):
            raise ValueError("Для подбора моментов нужны шоты и громкость: дождитесь конца анализа.")
    if top_k < 1 or min_len <= 0 or max_len < min_len:
        raise ValueError("Нужно: количество не меньше 1 и 0 < минимум ≤ максимум длины.")
    qs = None
    if query and query.strip():
        if not _has(con, media_id, "embed"):
            raise ValueError("У этого видео нет разметки смысла кадров, поиск по запросу недоступен.")
        spec = models_registry.active_spec("embed")
        model, processor = models.get(spec.id if spec else "siglip2", embed.load_siglip, slot="embed", caller="search")
        qs = scoring.shot_query_scores(con, media_id, embed.encode_text(model, processor, [embed.query_text(_clean_visual_query(query))])[0])
    excl = _excluded_rows(con, media_id)
    cands, sig = scoring.score_highlights(con, media_id, row["duration"], weights, top_k + len(excl.get(media_id, ())), min_len, max_len, qs)
    media = media_item(con, row)
    items = []
    for c in cands:
        t = (c.start + c.end) / 2
        if _is_excluded(excl, media_id, "highlight", c.start, c.end, t):
            continue
        items.append({"kind": "highlight", "media_id": media_id, "media_name": media["name"], "start": c.start, "end": c.end,
                      "score": c.score, "score_text": f"{c.score:+.2f}", "frame_time": t, "text": c.text,
                      "title": f"{cards.shot_id(c.first_shot)}–{cards.shot_id(c.last_shot)}" if c.last_shot != c.first_shot else cards.shot_id(c.first_shot),
                      "thumb": f"/api/media/{media_id}/frame?t={t:.2f}&w=360" if row["width"] else None,
                      "parts": [{"key": k, "title": scoring.TITLES[k], "value": v, "detail": c.details.get(k, "")}
                                for k, v in sorted(c.parts.items(), key=lambda kv: -abs(kv[1]))]})
        if len(items) >= top_k:
            break
    return {"items": items, "missing": sig.missing, "weights": scoring.merge_weights(weights)}


def snap_beat(con: sqlite3.Connection, media_id: str, t: float, tolerance_ms: float = 120.0) -> dict:
    _media(con, media_id)
    s = snap.snap_to_beat(con, media_id, t, tolerance_ms)
    return {"time": s.time, "beat": s.beat, "beat_delta_ms": s.beat_delta_ms, "downbeat": s.downbeat,
            "downbeat_delta_ms": s.downbeat_delta_ms, "nearest": s.nearest_beat, "nearest_delta_ms": s.nearest_delta_ms}


def snap_speech(con: sqlite3.Connection, media_id: str, t: float) -> dict:
    row = _media(con, media_id)
    s = snap.snap_to_speech_boundary(con, media_id, t, row["duration"])
    no_speech = s.gap is None or s.gap == (0.0, row["duration"])
    return {"time": s.time, "snapped": s.snapped, "delta_ms": s.delta_ms, "inside_speech": s.inside_speech,
            "gap": list(s.gap) if s.gap else None, "no_speech": no_speech}


# ---------- монтажи ----------

def _plan_row(con: sqlite3.Connection, plan_id: int) -> sqlite3.Row:
    row = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        raise LookupError(f"нет монтажа {plan_id}")
    return row


def _plan_view(row: sqlite3.Row, full: bool = True) -> dict:
    data = json.loads(row["data"])
    out = {"id": row["id"], "name": row["name"], "updated_at": row["updated_at"], "clips": len(data.get("clips", [])),
           "duration": sum(max(0.0, float(c.get("src_out", 0)) - float(c.get("src_in", 0))) for c in data.get("clips", []))}
    if full:
        out["plan"] = data
    return out


def plans_list(con: sqlite3.Connection) -> list[dict]:
    return [_plan_view(r, full=False) for r in con.execute("SELECT * FROM plans ORDER BY updated_at DESC")]


def plan_create(con: sqlite3.Connection, name: str) -> dict:
    name = (name or "").strip() or "Новый монтаж"
    data = {"name": name, "fps": 30, "width": 1920, "height": 1080, "clips": [], "markers": []}
    now = time.time()
    with con:
        pid = con.execute("INSERT INTO plans(name, data, created_at, updated_at) VALUES (?,?,?,?)", (name, json.dumps(data, ensure_ascii=False), now, now)).lastrowid
    return _plan_view(_plan_row(con, pid))


def plan_get(con: sqlite3.Connection, plan_id: int) -> dict:
    return _plan_view(_plan_row(con, plan_id))


def plan_save(con: sqlite3.Connection, plan_id: int, data: dict) -> dict:
    _plan_row(con, plan_id)
    if not isinstance(data, dict):
        raise ValueError("Монтаж должен быть объектом с полями name, fps, clips, markers.")
    for key in ("clips", "markers"):
        if not isinstance(data.get(key, []), list):
            raise ValueError(f"Поле {key} должно быть списком.")
    name = str(data.get("name") or "Монтаж").strip()[:120]
    with con:
        con.execute("UPDATE plans SET name=?, data=?, updated_at=? WHERE id=?", (name, json.dumps(data, ensure_ascii=False), time.time(), plan_id))
    return _plan_view(_plan_row(con, plan_id))


def plan_delete(con: sqlite3.Connection, plan_id: int) -> None:
    _plan_row(con, plan_id)
    with con:
        con.execute("DELETE FROM plans WHERE id=?", (plan_id,))


def plan_validate(con: sqlite3.Connection, data: dict) -> dict:
    try:
        plan = planlib.parse_plan(data)
    except planlib.PlanError as e:
        return {"ok": False, "errors": [str(e)], "warnings": [], "duration": 0.0}
    rep = planlib.validate(con, plan)
    return {"ok": rep.ok, "errors": rep.errors, "warnings": rep.warnings, "duration": rep.duration, "plan": planlib.plan_to_dict(plan)}


def plan_export(con: sqlite3.Connection, data: dict, file_name: str | None = None) -> dict:
    from . import export_xml

    plan = planlib.parse_plan(data)
    rep = planlib.validate(con, plan)
    if not rep.ok:
        raise ValueError("План не прошёл проверку: " + "; ".join(rep.errors))
    safe = re.sub(r'[\\/:*?"<>|]+', "_", (file_name or plan.name).strip()) or "VOLUMED"
    out = export_xml.export(con, plan, config.EXPORT_DIR / f"{safe}.xml")
    return {"path": str(out), "folder": str(out.parent), "warnings": rep.warnings, "duration": rep.duration, "hint": export_xml.IMPORT_HINT}


def polish_xml(
    xml_path: str | Path,
    output_xml: str | Path | None = None,
    mode: str = "auto",
    max_slip_s: float = 0.8,
    freeze_frames: int = 8,
    freeze_threshold: float = 0.65,
    video_tracks: list[int] | None = None,
    con: sqlite3.Connection | None = None,
    vo_media_id: str | None = None,
    audio_track_index: int = 0,
) -> dict:
    """Отполировать видео-стыки в FCP7 XML по движению, экспозиции и паузам озвучки."""
    from . import cut_polish

    spans = cut_polish.extract_vo_speech_spans(con, xml_path, vo_media_id=vo_media_id, audio_track_index=audio_track_index)
    rep = cut_polish.polish_fcp7_xml(
        xml_path,
        output_xml,
        mode=mode,
        max_slip_s=max_slip_s,
        freeze_frames=freeze_frames,
        freeze_threshold=freeze_threshold,
        video_tracks=video_tracks,
        speech_spans=spans or None,
    )
    return {
        "input_xml": rep.input_xml,
        "output_xml": rep.output_xml,
        "cuts_checked": rep.cuts_checked,
        "slipped": rep.slipped,
        "frozen": rep.frozen,
        "warnings": rep.warnings,
        "summary": rep.summary(),
        "changes": [
            {
                "track": c.track_index,
                "clip_a": c.clip_a,
                "clip_b": c.clip_b,
                "time_s": round(c.cut_time_s, 3),
                "action": c.action,
                "slip_frames": c.slip_frames,
                "hold_frames": c.hold_frames,
                "cost_before": c.cost_before,
                "cost_after": c.cost_after,
                "hold_path": c.hold_path,
                "speech_safe": c.speech_safe,
                "vo_before": c.vo_before,
                "vo_after": c.vo_after,
            }
            for c in rep.changes
        ],
    }


def vo_slots(
    con: sqlite3.Connection | None,
    xml_path: str | Path,
    vo_media_id: str | None = None,
    audio_track_index: int = 0,
    min_slot_s: float = 2.0,
    max_slot_s: float = 7.0,
) -> list[dict]:
    """Разбить озвучку в XML на сюжетные слоты [start, end, text] для глобальной сборки."""
    from . import cut_polish, story_assemble

    spans = cut_polish.extract_vo_speech_spans(con, xml_path, vo_media_id=vo_media_id, audio_track_index=audio_track_index)
    slots = story_assemble.build_vo_slots(spans, min_slot_s=min_slot_s, max_slot_s=max_slot_s)
    return [{"slot": i + 1, "start": round(s.start, 3), "end": round(s.end, 3), "text": s.text, "query": s.query}
            for i, s in enumerate(slots)]


def assemble_story(
    con: sqlite3.Connection,
    base_xml: str | Path,
    output_xml: str | Path,
    slots_data: list[dict] | None = None,
    media_ids: list[str] | None = None,
    vo_media_id: str | None = None,
    polish_cuts: bool = True,
    mode: str = "auto",
) -> dict:
    """Собрать видеодорожку по всей базе VOLUMED под слоты озвучки с оптимизацией стыков."""
    from . import cut_polish, story_assemble

    if slots_data:
        slots = [
            story_assemble.StorySlot(
                start=float(s["start"]),
                end=float(s["end"]),
                text=str(s.get("text") or ""),
                query=str(s.get("query") or s.get("text") or ""),
            )
            for s in slots_data
        ]
    else:
        spans = cut_polish.extract_vo_speech_spans(con, base_xml, vo_media_id=vo_media_id)
        slots = story_assemble.build_vo_slots(spans)
    return story_assemble.assemble_onto_xml(
        con, base_xml, output_xml, slots, media_ids=media_ids, vo_media_id=vo_media_id, polish_cuts=polish_cuts, mode=mode
    )


# ---------- плеер: видео, которое умеет показать WebView2 ----------

PLAYABLE_VIDEO = {"h264", "vp8", "vp9", "av1"}
PLAYABLE_AUDIO = {"aac", "mp3", "opus", "vorbis"}
PLAYABLE_EXT = {".mp4", ".m4v", ".mov", ".webm"}
_previews: dict[str, str] = {}          # media_id -> running | done | error: ...
_preview_lock = threading.Lock()


def needs_preview(row: sqlite3.Row) -> bool:
    """Исходник нельзя отдать плееру как есть: HEVC, ProRes, 10 бит, mkv, экзотический звук."""
    try:
        streams = json.loads(row["probe_json"])["streams"]
    except Exception:
        return True
    v = next((s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    a = [s for s in streams if s["codec_type"] == "audio"]
    if Path(row["path"]).suffix.lower() not in PLAYABLE_EXT:
        return True
    if v is not None and (v["codec_name"] not in PLAYABLE_VIDEO or v.get("pix_fmt") not in ("yuv420p", "yuvj420p")):
        return True
    return bool(a) and a[0]["codec_name"] not in PLAYABLE_AUDIO


def preview_path(media_id: str) -> Path:
    return media_dir(media_id) / "preview.mp4"


def ensure_preview(row: sqlite3.Row) -> str:
    """Статус плейбэк-копии: ready (можно играть исходник или копию), running, error: …. Копию делает фоновый поток."""
    mid = row["id"]
    if not needs_preview(row):
        return "ready"
    if preview_path(mid).exists():
        return "ready"
    with _preview_lock:
        state = _previews.get(mid)
        if state == "running" or (state or "").startswith("error"):
            return state
        _previews[mid] = "running"

    def work():
        out = preview_path(mid)
        tmp = out.with_name("preview.part.mp4")
        try:
            run_tool([config.FFMPEG, "-nostdin", "-y", "-v", "error", "-i", row["path"], "-map", "0:v:0", "-map", "0:a:0?",
                      "-vf", "scale=-2:'min(720,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                      "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(tmp)])
            tmp.replace(out)
            state = "ready"
        except Exception as e:  # noqa: BLE001  ошибку показываем пользователю, поток не должен падать молча
            tmp.unlink(missing_ok=True)
            state = f"error: {e}"
        with _preview_lock:
            _previews[mid] = state

    threading.Thread(target=work, name=f"preview-{mid}", daemon=True).start()
    return "running"


def playback_file(row: sqlite3.Row) -> Path | None:
    """Файл для плеера, если он уже готов (исходник или копия), иначе None."""
    if not needs_preview(row):
        return Path(row["path"])
    p = preview_path(row["id"])
    return p if p.exists() else None


# ---------- обслуживание ----------

def purge_media(con: sqlite3.Connection, media_id: str) -> int:
    """Убрать видео из индекса и стереть производные файлы в data/<id>/. Исходник не трогаем. -> освобождено байт."""
    if not MEDIA_ID_RE.match(media_id):
        raise ValueError("некорректный media_id")
    _media(con, media_id)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    with con:
        # job_stages ссылается на jobs, а не на media: без этой строки удаление заданий нарушало бы внешний ключ
        con.execute("DELETE FROM job_stages WHERE job_id IN (SELECT id FROM jobs WHERE media_id=?)", (media_id,))
        for t in tables:
            if t != "media" and any(c[1] == "media_id" for c in con.execute(f"PRAGMA table_info({t})")):
                con.execute(f"DELETE FROM {t} WHERE media_id=?", (media_id,))
        con.execute("DELETE FROM media WHERE id=?", (media_id,))
    semantic._cache.pop(media_id, None)
    d = (config.DATA_DIR / media_id).resolve()
    freed = 0
    if d.is_dir() and d.parent == config.DATA_DIR.resolve():
        freed = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        shutil.rmtree(d, ignore_errors=True)
    return freed


def clear_cache(media_id: str | None = None) -> int:
    """Стереть кадры-JPEG и плейбэк-копии (их можно построить заново). -> освобождено байт."""
    dirs = [config.DATA_DIR / media_id] if media_id else [p for p in config.DATA_DIR.iterdir() if p.is_dir() and MEDIA_ID_RE.match(p.name)]
    freed = 0
    for d in dirs:
        fr = d / "frames"
        if fr.is_dir():
            freed += sum(f.stat().st_size for f in fr.rglob("*") if f.is_file())
            shutil.rmtree(fr, ignore_errors=True)
        pv = d / "preview.mp4"
        if pv.exists():
            freed += pv.stat().st_size
            pv.unlink(missing_ok=True)
            _previews.pop(d.name, None)
    return freed


def _dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def _cache_bytes() -> int:
    """Кадры-JPEG и плейбэк-копии: всё, что clear_cache умеет стереть."""
    total = 0
    for d in config.DATA_DIR.iterdir():
        if d.is_dir() and MEDIA_ID_RE.match(d.name):
            total += _dir_size(d / "frames")
            pv = d / "preview.mp4"
            total += pv.stat().st_size if pv.exists() else 0
    return total


def system_info() -> dict:
    import torch

    gpu = None
    if torch.cuda.is_available():
        free, total = torch.cuda.mem_get_info()
        gpu = {"name": torch.cuda.get_device_name(0), "vram_total": total, "vram_free": free}
    usage = lambda p: (lambda u: {"free": u.free, "total": u.total})(shutil.disk_usage(p))
    hub = config.MODELS_DIR / "hf" / "hub"
    checks = {
        "Речь: GigaAM-v3": hub / "models--istupakov--gigaam-v3-onnx", "Речь: Parakeet v3": hub / "models--istupakov--parakeet-tdt-0.6b-v3-onnx",
        "Язык: Whisper base": hub / "models--Systran--faster-whisper-base", "Шоты: OmniShotCut v1.5": hub / "models--uva-cv-lab--OmniShotCut_v1.5",
        "Смысл кадров: SigLIP 2": hub / "models--google--siglip2-so400m-patch14-384", "Звук: CED-Base": hub / "models--mispeech--ced-base",
        "Объекты: YOLO26m": config.YOLO_WEIGHTS, "Ритм: beat_this": config.MODELS_DIR / "torch" / "hub" / "checkpoints" / "beat_this-final0.ckpt",
    }
    return {"gpu": gpu, "disk_data": usage(config.DATA_DIR), "disk_models": usage(config.MODELS_DIR),
            "data_dir": str(config.DATA_DIR.resolve()), "export_dir": str(config.EXPORT_DIR), "models_dir": str(config.MODELS_DIR),
            "models": [{"name": n, "ok": p.exists(), "size": _dir_size(p) if p.is_dir() else (p.stat().st_size if p.exists() else 0)} for n, p in checks.items()],
            "cache_bytes": _cache_bytes(), "ffmpeg": bool(config.FFMPEG),
            "vram": models.status(), "llm": llm_client.status()}


# ---------- расширенный контроль библиотеки (Фаза 2) ----------

def media_update(con: sqlite3.Connection, media_id: str, *, notes: str | None = None,
                 status: str | None = None, language: str | None = None) -> dict:
    row = _media(con, media_id)
    updates: dict = {}
    invalidated: list[str] = []
    if notes is not None:
        updates["notes"] = str(notes)[:4000]
    if status is not None:
        if status not in ("active", "archived"):
            raise ValueError("Статус должен быть active или archived.")
        updates["status"] = status
    if language is not None:
        if language not in config.LANGUAGES:
            raise ValueError(f"Язык должен быть одним из: {', '.join(config.LANGUAGES)}.")
        if language != row["language"]:
            updates["language"] = language
            invalidated.append("asr")
    if updates:
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in updates)
        with con:
            con.execute(f"UPDATE media SET {cols} WHERE id=?", (*updates.values(), media_id))
            if "asr" in invalidated:
                con.execute("DELETE FROM stage_cache WHERE media_id=? AND stage='asr'", (media_id,))
    return {"item": media_item(con, _media(con, media_id)), "invalidated_stages": invalidated}


def media_relink(con: sqlite3.Connection, media_id: str, new_path: str, force: bool = False) -> dict:
    """Перепривязать перемещённый исходник по hash без пересчёта индекса."""
    row = _media(con, media_id)
    p = Path(new_path.strip().strip('"').strip("'")).expanduser()
    if not p.is_file():
        raise ValueError(f"Файл не найден: {p}")
    p = p.resolve()
    new_hash = quick_hash(p)
    matched = (new_hash == row["hash"])
    if not matched and not force:
        raise ValueError("Хеш файла не совпадает с индексом. Если вы уверены, что это тот же файл, включите принудительную привязку.")
    with con:
        con.execute("UPDATE media SET path=?, file_size=?, updated_at=? WHERE id=?", (str(p), p.stat().st_size, time.time(), media_id))
    return {"item": media_item(con, _media(con, media_id)), "hash_matched": matched}


def media_disk_usage(con: sqlite3.Connection, media_id: str) -> dict:
    """Разбивка размера производных файлов data/<media_id>/ на диске."""
    _media(con, media_id)
    d = config.DATA_DIR / media_id
    parts: list[dict] = []
    total = 0
    if d.is_dir():
        for entry in sorted(d.iterdir()):
            sz = _dir_size(entry) if entry.is_dir() else entry.stat().st_size
            total += sz
            parts.append({"name": entry.name, "size": sz, "is_dir": entry.is_dir()})
    with con:
        con.execute("UPDATE media SET derived_bytes=? WHERE id=?", (total, media_id))
    return {"media_id": media_id, "total_bytes": total, "parts": parts}


def missing_stages_for(con: sqlite3.Connection, media_id: str) -> set[str]:
    """Стадии, которых нет в stage_cache или которые устарели после смены модели."""
    have = {r[0] for r in con.execute("SELECT stage FROM stage_cache WHERE media_id=?", (media_id,))}
    stale = set(media_stale_stages(con, media_id))
    return {s.name for s in STAGES if s.name not in have or s.name in stale}


def tags_list(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT t.id, t.name, t.color, COUNT(mt.media_id) AS count "
        "FROM tags t LEFT JOIN media_tags mt ON mt.tag_id = t.id "
        "GROUP BY t.id ORDER BY t.name COLLATE NOCASE"
    ).fetchall()
    return [{"id": r["id"], "name": r["name"], "color": r["color"], "count": r["count"]} for r in rows]


def tag_create(con: sqlite3.Connection, name: str, color: str = "#4d7cff") -> dict:
    nm = name.strip()[:40]
    if not nm:
        raise ValueError("Введите название тега.")
    with con:
        con.execute("INSERT OR IGNORE INTO tags(name, color) VALUES (?, ?)", (nm, color or "#4d7cff"))
    r = con.execute("SELECT id, name, color FROM tags WHERE name=? COLLATE NOCASE", (nm,)).fetchone()
    return {"id": r["id"], "name": r["name"], "color": r["color"]}


def tag_delete(con: sqlite3.Connection, tag_id: int) -> None:
    with con:
        con.execute("DELETE FROM tags WHERE id=?", (tag_id,))


def media_tag_set(con: sqlite3.Connection, media_id: str, tag_name: str, attach: bool = True) -> list[dict]:
    _media(con, media_id)
    if attach:
        t = tag_create(con, tag_name)
        with con:
            con.execute("INSERT OR IGNORE INTO media_tags(media_id, tag_id) VALUES (?, ?)", (media_id, t["id"]))
    else:
        r = con.execute("SELECT id FROM tags WHERE name=? COLLATE NOCASE", (tag_name.strip(),)).fetchone()
        if r:
            with con:
                con.execute("DELETE FROM media_tags WHERE media_id=? AND tag_id=?", (media_id, r["id"]))
    return _media_tags(con, media_id)


def collections_list(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT c.id, c.name, c.description, c.created_at, COUNT(cm.media_id) AS count "
        "FROM collections c LEFT JOIN collection_media cm ON cm.collection_id = c.id "
        "GROUP BY c.id ORDER BY c.name COLLATE NOCASE"
    ).fetchall()
    return [dict(r) for r in rows]


def collection_create(con: sqlite3.Connection, name: str, description: str = "") -> dict:
    nm = name.strip()[:80]
    if not nm:
        raise ValueError("Введите название коллекции.")
    with con:
        cid = con.execute(
            "INSERT INTO collections(name, description, created_at) VALUES (?, ?, ?)",
            (nm, description.strip()[:300], time.time()),
        ).lastrowid
    r = con.execute("SELECT * FROM collections WHERE id=?", (cid,)).fetchone()
    return dict(r)


def collection_delete(con: sqlite3.Connection, collection_id: int) -> None:
    with con:
        con.execute("DELETE FROM collections WHERE id=?", (collection_id,))


def collection_set_media(con: sqlite3.Connection, collection_id: int, media_id: str, attach: bool = True) -> None:
    _media(con, media_id)
    with con:
        if attach:
            con.execute("INSERT OR IGNORE INTO collection_media(collection_id, media_id) VALUES (?, ?)", (collection_id, media_id))
        else:
            con.execute("DELETE FROM collection_media WHERE collection_id=? AND media_id=?", (collection_id, media_id))


def media_batch(con: sqlite3.Connection, pipeline, media_ids: list[str], action: str, *,
                only_stages: list[str] | None = None, missing_only: bool = False,
                tag: str | None = None, priority: int = 0) -> dict:
    """Массовые операции над библиотекой: delete, clear_cache, recompute, archive, unarchive, tag_add, tag_remove."""
    ids = [m for m in dict.fromkeys(media_ids) if MEDIA_ID_RE.match(m)]
    if not ids:
        raise ValueError("Не выбрано ни одного корректного видео.")
    done = 0
    freed = 0
    jobs: list[int] = []
    for mid in ids:
        if action == "delete":
            freed += purge_media(con, mid)
            done += 1
        elif action == "clear_cache":
            freed += clear_cache(mid)
            done += 1
        elif action == "archive":
            media_update(con, mid, status="archived")
            done += 1
        elif action == "unarchive":
            media_update(con, mid, status="active")
            done += 1
        elif action == "tag_add" and tag:
            media_tag_set(con, mid, tag, attach=True)
            done += 1
        elif action == "tag_remove" and tag:
            media_tag_set(con, mid, tag, attach=False)
            done += 1
        elif action == "recompute":
            stages = set(only_stages) if only_stages else (missing_stages_for(con, mid) if missing_only else None)
            if missing_only and not stages:
                continue
            jobs.append(pipeline.submit(con, mid, force=(not missing_only), only_stages=stages, priority=priority))
            done += 1
        else:
            raise ValueError(f"Неизвестное массовое действие: {action}")
    return {"ok": True, "action": action, "count": done, "freed": freed, "job_ids": jobs}


# ---------- модели и хот-свап (Фаза 3) ----------

def models_overview() -> dict:
    reg = models_registry.registry_view()
    s = settings_mod.get_settings()
    nvme = Path(s.general.models_dir_nvme)
    hdd = Path(s.general.models_dir_hdd)
    def disk_free(p: Path) -> int:
        pr = p
        while not pr.exists() and pr.parent != pr:
            pr = pr.parent
        return shutil.disk_usage(pr).free
    reg["vram"] = models.status()
    reg["disk"] = {
        "nvme_dir": str(nvme),
        "nvme_free": disk_free(nvme),
        "hdd_dir": str(hdd),
        "hdd_free": disk_free(hdd),
    }
    return reg


def model_select(con: sqlite3.Connection, slot: str, model_id: str, on_change: str = "mark_stale",
                 pipeline=None) -> dict:
    """Горячее переключение модели в слоте с выгрузкой старой из VRAM."""
    spec = models_registry.get_spec(model_id)
    if spec is None or spec.slot != slot:
        raise ValueError(f"Модель {model_id!r} не найдена для слота {slot!r}.")
    if slot == "llm":
        res = settings_mod.update_settings({"llm": {"model_id": model_id}})
        models.release(only_slot="llm")
        return {"ok": True, "slot": slot, "model_id": model_id, "reloaded_slots": res["reloaded_slots"], "job_ids": []}

    res = settings_mod.update_settings({"models": {"preset": "custom", "slots": {slot: model_id}}})
    models.release(only_slot=slot)
    if slot == "embed":
        semantic.clear_cache()

    jobs: list[int] = []
    if on_change == "recompute_all" and pipeline is not None and spec.stage:
        for r in con.execute("SELECT id FROM media"):
            jobs.append(pipeline.submit(con, r["id"], force=True, only_stages={spec.stage}))
    return {
        "ok": True,
        "slot": slot,
        "model_id": model_id,
        "on_change": on_change,
        "reloaded_slots": res["reloaded_slots"],
        "job_ids": jobs,
    }


def model_apply_preset(preset: str) -> dict:
    if preset not in models_registry.PRESETS:
        raise ValueError(f"Неизвестный пресет: {preset}")
    slots_patch = models_registry.PRESETS[preset]
    res = settings_mod.update_settings({"models": {"preset": preset, "slots": slots_patch}})
    for sl in res["reloaded_slots"]:
        models.release(only_slot=sl)
    if "embed" in res["reloaded_slots"]:
        semantic.clear_cache()
    return {"ok": True, "preset": preset, "reloaded_slots": res["reloaded_slots"]}


def smart_search(con: sqlite3.Connection, query: str, media_id: str | None, top_k: int = 12,
                 min_prob: float = 0.4) -> dict:
    """Поиск по всем источникам (или через LLMRouter, если включена LLM)."""
    s = settings_mod.get_settings()
    if s.llm.enabled and s.llm.features.search_router:
        plan = llm_router.route_search(query)
        calls = plan["calls"]
    else:
        plan = {"used_llm": False, "original": query, "calls": [{"kind": "frame", "query": query}, {"kind": "speech", "query": query}]}
        calls = plan["calls"]

    items: list[dict] = []
    for call in calls:
        kind, cq = call["kind"], call["query"]
        try:
            if kind == "frame":
                exp = llm_router.expand_frame_query(cq)
                items.extend(search_frames(con, exp["expanded"], media_id, top_k))
            elif kind == "speech":
                items.extend(search_speech(con, cq, media_id, top_k))
            elif kind == "sound":
                items.extend(search_sound(con, cq, media_id, min_prob, top_k))
            elif kind == "object":
                items.extend(search_objects(con, cq, media_id, top_k))
        except ValueError:
            pass
    if not s.llm.enabled:
        # Детерминированное обогащение: если запрос совпадает с классом звука или объекта, тоже добавляем
        for fn in (lambda: search_sound(con, query, media_id, min_prob, 5), lambda: search_objects(con, query, media_id, 5)):
            try:
                items.extend(fn())
            except ValueError:
                pass
    # Сортируем по убыванию релевантности (для frame cos 0..1, speech score 0..100 -> нормализуем при смешанной выдаче)
    def norm_score(it: dict) -> float:
        sc = float(it.get("score") or 0.0)
        if it["kind"] == "speech":
            return sc / 100.0
        if it["kind"] == "frame":
            return min(1.0, sc * 5.0)
        return min(1.0, sc)
    items.sort(key=lambda x: -norm_score(x))
    return {"items": items[:max(1, min(top_k, 30))], "route": plan}
