"""Объекты: YOLO26 (80 классов COCO) + ByteTrack по кадрам прокси (4 кадра/с).

Трекер сбрасывается на первом кадре каждого шота: через склейку «тот же объект» не бывает. Номер трека
уникален в пределах файла. Для карточек считаем сводку по шоту: сколько объектов класса одновременно и
какую долю кадра они занимают.
"""

import bisect
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

from .. import config, models_registry, settings as settings_mod
from ..media import Media, iter_video_frames
from ..vram import models
from .base import Analyzer


@dataclass
class Track:
    shot_idx: int
    label: str
    times: list[float] = field(default_factory=list)
    areas: list[float] = field(default_factory=list)
    confs: list[float] = field(default_factory=list)


def load_yolo():
    from ultralytics import YOLO

    spec = models_registry.active_spec("objects")
    path = models_registry.resolve_local_path(spec) if spec else config.YOLO_WEIGHTS
    return YOLO(str(path or config.YOLO_WEIGHTS))


def summarize(frames: list[tuple[float, list[tuple[str, float, float, int | None]]]], shot_idx: int,
              next_track_id: int, min_area: float | None = None) -> tuple[list[tuple], list[tuple], int]:
    """Кадры одного шота -> (треки, сводка по классам, следующий свободный номер трека).
    frames: [(время, [(класс, площадь, уверенность, id трека или None)])]. Фильтр шума: класс или трек должны
    встретиться хотя бы в 2 кадрах (в шоте из 1–3 кадров достаточно одного, если уверенность ≥ 0.5)."""
    area_thr = config.OBJECT_MIN_AREA if min_area is None else min_area
    n = len(frames)
    need = 1 if n <= 3 else 2
    tracks: dict[tuple, Track] = {}
    per_label: dict[str, list] = defaultdict(list)       # класс -> [(время, площадь, уверенность)]
    counts: dict[str, int] = defaultdict(int)
    frames_with: dict[str, int] = defaultdict(int)
    areas: dict[str, list[float]] = defaultdict(list)
    for t, dets in frames:
        here: dict[str, int] = defaultdict(int)
        for label, area, conf, tid in dets:
            if area < area_thr:
                continue
            here[label] += 1
            areas[label].append(area)
            if tid is not None:
                tr = tracks.setdefault((tid, label), Track(shot_idx, label))
                tr.times.append(t), tr.areas.append(area), tr.confs.append(conf)
            per_label[label].append((t, area, conf))
        for label, c in here.items():
            counts[label] = max(counts[label], c)
            frames_with[label] += 1

    def keep(label: str, confs: list[float], n_seen: int) -> bool:
        return n_seen >= need and (need > 1 or max(confs) >= 0.5)

    summary = []
    for label, seen in frames_with.items():
        if keep(label, [c for _, _, c in per_label[label]], seen):
            summary.append((shot_idx, label, counts[label], float(np.mean(areas[label])), seen))
    rows = []
    for tr in tracks.values():
        if keep(tr.label, tr.confs, len(tr.times)):
            rows.append((next_track_id, shot_idx, tr.label, min(tr.times), max(tr.times),
                         float(np.mean(tr.areas)), float(np.mean(tr.confs)), len(tr.times)))
            next_track_id += 1
    return rows, summary, next_track_id


class Objects(Analyzer):
    name = "objects"
    version = "1"
    needs_vram_mb = 900
    depends_on = ["proxy", "shots"]

    def cache_version(self, media: Media) -> str:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("objects")
        fp = spec.cache_fingerprint if spec else "yolo26m"
        return f"{self.version}:{fp}:{s.analysis.object_conf}:{s.analysis.object_min_area}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("objects")
        shots = db.execute("SELECT idx, start, end FROM shots WHERE media_id=? ORDER BY idx", (media.id,)).fetchall()
        starts = [sh["start"] for sh in shots]
        model = models.get(spec.id if spec else "yolo26", load_yolo, slot="objects", caller="pipeline")
        imgsz = 480 if low_memory else s.analysis.yolo_imgsz

        track_rows, summary_rows = [], []
        next_id = 1
        cur_shot, cur_frames = -1, []

        def flush():
            nonlocal next_id
            if cur_shot >= 0:
                r, sm, next_id = summarize(cur_frames, cur_shot, next_id, min_area=s.analysis.object_min_area)
                track_rows.extend(r), summary_rows.extend(sm)

        obj_conf = s.analysis.object_conf
        import torch as _torch
        use_half = _torch.cuda.is_available()
        device = 0 if use_half else "cpu"

        for t, frame in iter_video_frames(media.dir / "proxy.mp4"):
            idx = max(0, bisect.bisect_right(starts, t + 1e-6) - 1)
            first = idx != cur_shot
            if first:
                flush()
                cur_shot, cur_frames = idx, []
            # persist учитывается только при первой регистрации трекера, поэтому на склейке сбрасываем его явно
            trackers = getattr(getattr(model, "predictor", None), "trackers", None)
            if first and trackers:
                trackers[0].reset()
            res = model.track(frame[:, :, ::-1], persist=True, tracker=config.YOLO_TRACKER, conf=obj_conf,
                              imgsz=imgsz, device=device, half=use_half, verbose=False)[0]
            dets = []
            if res.boxes is not None and len(res.boxes):
                ids = res.boxes.id.int().tolist() if res.boxes.id is not None else [None] * len(res.boxes)
                for (x, y, w, h), c, cf, tid in zip(res.boxes.xywhn.tolist(), res.boxes.cls.int().tolist(),
                                                    res.boxes.conf.tolist(), ids):
                    dets.append((res.names[c], float(w * h), float(cf), tid))
            cur_frames.append((t, dets))
        flush()

        with db:
            db.execute("DELETE FROM objects WHERE media_id=?", (media.id,))
            db.execute("DELETE FROM shot_objects WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO objects(media_id, track_id, shot_idx, label, start, end, avg_area, avg_conf, "
                           "detections) VALUES (?,?,?,?,?,?,?,?,?)",
                           [(media.id, tid, si, lb, round(a, 3), round(b, 3), round(ar, 4), round(cf, 3), n)
                            for tid, si, lb, a, b, ar, cf, n in track_rows])
            db.executemany("INSERT INTO shot_objects(media_id, shot_idx, label, max_count, avg_area, frames) "
                           "VALUES (?,?,?,?,?,?)",
                           [(media.id, si, lb, mc, round(ar, 4), fr) for si, lb, mc, ar, fr in summary_rows])
