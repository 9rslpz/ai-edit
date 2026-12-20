"""Полировка видео-стыков в FCP7 XML: подгонка по направлению движения и экспозиции + стоп-кадры перехода.

Аудиодорожки (озвучка, музыка) и позиции слотов [start, end] на таймлайне не изменяются ни на один кадр.
Вся обработка кадров идёт локально на CPU через OpenCV без обращения к внешним LLM.
"""

from __future__ import annotations

import argparse
import gzip
import math
import sqlite3
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .analyzers.motion import compute_flow

FLOW_SIZE = (96, 54)
INTERNAL_CUT_DIFF = 0.35
PRPROJ_TICKS_PER_SEC = 254016000000.0


@dataclass(frozen=True)
class EdgeMetrics:
    vx: float
    vy: float
    zoom: float
    luma: float
    contrast: float
    sharp: float
    cut_score: float = 0.0


@dataclass(frozen=True)
class SpeechSpan:
    """Интервал речи на таймлайне (в секундах от начала секвенции)."""
    start: float
    end: float
    text: str = ""


@dataclass
class PolishChange:
    track_index: int
    clip_a: str
    clip_b: str
    cut_time_s: float
    action: str          # "unchanged" | "slip" | "freeze" | "slip+freeze"
    slip_frames: int
    hold_frames: int
    cost_before: float
    cost_after: float
    hold_path: str | None = None
    reason: str = ""
    speech_safe: bool = True
    vo_before: str = ""
    vo_after: str = ""


@dataclass
class PolishReport:
    input_xml: str
    output_xml: str
    cuts_checked: int = 0
    slipped: int = 0
    frozen: int = 0
    changes: list[PolishChange] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"Готово: {self.output_xml}",
            f"Проверено стыков: {self.cuts_checked}; сдвинуто (slip): {self.slipped}; стоп-кадров (freeze): {self.frozen}",
        ]
        for ch in self.changes:
            if ch.action == "unchanged":
                continue
            vo = ""
            if ch.vo_before or ch.vo_after:
                vo = f" | VO: «{ch.vo_before}» -> «{ch.vo_after}»"
            sp_tag = "пауза/граница" if ch.speech_safe else "внутри фразы"
            lines.append(
                f"  [{ch.cut_time_s:.2f} с, {sp_tag}] {ch.clip_a} -> {ch.clip_b}: {ch.action} "
                f"(slip={ch.slip_frames:+d} к, hold={ch.hold_frames} к, штраф {ch.cost_before:.3f} -> {ch.cost_after:.3f})"
                + (f" [{ch.reason}]" if ch.reason else "")
                + vo
            )
        for w in self.warnings:
            lines.append(f"Предупреждение: {w}")
        return "\n".join(lines)


def frame_metrics(prev_gray: np.ndarray, curr_gray: np.ndarray) -> EdgeMetrics:
    """Метрики перехода между двумя последовательными уменьшенными кадрами uint8."""
    import cv2

    vx, vy, zoom = compute_flow(prev_gray, curr_gray)
    luma = float(curr_gray.mean()) / 255.0
    contrast = float(curr_gray.std()) / 255.0
    sharp = float(np.log1p(cv2.Laplacian(curr_gray, cv2.CV_64F).var()))
    cut_score = float(np.abs(curr_gray.astype(np.int16) - prev_gray.astype(np.int16)).mean()) / 255.0
    return EdgeMetrics(vx=vx, vy=vy, zoom=zoom, luma=luma, contrast=contrast, sharp=sharp, cut_score=cut_score)


def pair_cost(a: EdgeMetrics, b: EdgeMetrics, w_motion: float = 1.0, w_exposure: float = 1.0) -> float:
    """Штраф стыка (меньше = плавнее): совпадение вектора движения камеры, зума и экспозиции."""
    na = math.hypot(a.vx, a.vy)
    nb = math.hypot(b.vx, b.vy)
    motion_thresh = 0.0025
    if na > motion_thresh and nb > motion_thresh:
        cos_sim = (a.vx * b.vx + a.vy * b.vy) / (na * nb)
        dir_pen = (1.0 - cos_sim) * 0.65
    elif max(na, nb) > motion_thresh:
        # один статичен, другой движется
        dir_pen = 0.35
    else:
        dir_pen = 0.0
    speed_pen = abs(na - nb) * 10.0 + abs(a.zoom - b.zoom) * 5.0
    motion_cost = dir_pen + speed_pen
    exposure_cost = abs(a.luma - b.luma) * 2.5 + abs(a.contrast - b.contrast) * 1.5
    return w_motion * motion_cost + w_exposure * exposure_cost


def choose_best_slip(
    tail_a: EdgeMetrics,
    candidates_b: dict[int, EdgeMetrics],
    blocked_deltas: set[int] | None = None,
    w_motion: float = 1.0,
    w_exposure: float = 1.0,
) -> tuple[int, float, float]:
    """Выбрать сдвиг delta в кадрах для клипа B -> (best_delta, base_cost, best_cost)."""
    base_cost = pair_cost(tail_a, candidates_b[0], w_motion, w_exposure)
    best_delta = 0
    best_score = base_cost
    best_raw = base_cost
    blocked = blocked_deltas or set()
    max_abs = max((abs(d) for d in candidates_b), default=1) or 1

    for delta, met in candidates_b.items():
        if delta in blocked:
            continue
        raw = pair_cost(tail_a, met, w_motion, w_exposure)
        reg = 0.015 * (abs(delta) / max_abs)
        if raw + reg < best_score - 1e-6:
            best_score = raw + reg
            best_raw = raw
            best_delta = delta
    return best_delta, base_cost, best_raw


def _path_from_pathurl(pathurl: str) -> Path | None:
    if not pathurl:
        return None
    u = urllib.parse.urlparse(pathurl)
    if u.scheme != "file":
        return None
    p = urllib.parse.unquote(u.path)
    # file://localhost/F:/foo -> /F:/foo on Windows
    if len(p) >= 3 and p[0] == "/" and p[2] == ":":
        p = p[1:]
    elif u.netloc and u.netloc.lower() != "localhost":
        p = f"//{u.netloc}{p}"
    return Path(p)


def _pathurl_from_path(path: Path) -> str:
    return path.resolve().as_uri()


def _read_rate(el: ET.Element | None, default_fps: float = 30.0) -> tuple[float, int, bool]:
    if el is None:
        return default_fps, int(round(default_fps)), False
    tb_el = el.find("timebase")
    ntsc_el = el.find("ntsc")
    tb = int(tb_el.text) if tb_el is not None and tb_el.text else int(round(default_fps))
    ntsc = (ntsc_el is not None and (ntsc_el.text or "").strip().upper() == "TRUE")
    fps = (tb * 1000.0 / 1001.0) if ntsc else float(tb)
    return fps, tb, ntsc


class _CaptureCache:
    def __init__(self) -> None:
        self._caps: dict[str, object] = {}

    def get(self, path: Path):
        import cv2

        key = str(path)
        if key not in self._caps:
            cap = cv2.VideoCapture(key)
            self._caps[key] = cap if cap.isOpened() else None
        return self._caps[key]

    def read_window_gray(self, path: Path, start_frame: int, count: int) -> dict[int, np.ndarray]:
        """Один seek на start_frame и последовательное чтение count кадров (в десятки раз быстрее seek на каждый кадр)."""
        import cv2

        cap = self.get(path)
        if cap is None or count <= 0:
            return {}
        s0 = max(0, start_frame)
        cap.set(cv2.CAP_PROP_POS_FRAMES, s0)
        out: dict[int, np.ndarray] = {}
        for i in range(count):
            ok, bgr = cap.read()
            if not ok or bgr is None:
                break
            small = cv2.resize(bgr, FLOW_SIZE, interpolation=cv2.INTER_AREA)
            out[s0 + i] = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        return out

    def read_full_frame(self, path: Path, frame_idx: int):
        import cv2

        cap = self.get(path)
        if cap is None:
            return None
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, frame_idx))
        ok, bgr = cap.read()
        return bgr if ok and bgr is not None else None

    def close(self) -> None:
        for cap in self._caps.values():
            if cap is not None:
                cap.release()
        self._caps.clear()


def _sample_edge_metrics(cache: _CaptureCache, path: Path, center_frame: int, radius: int) -> tuple[dict[int, EdgeMetrics], set[int]]:
    """Снять метрики в окне [center_frame - radius, center_frame + radius]."""
    start = max(1, center_frame - radius)
    end = center_frame + radius
    grays = cache.read_window_gray(path, start - 1, (end - start) + 2)
    if (start - 1) not in grays:
        return {}, set()

    metrics: dict[int, EdgeMetrics] = {}
    cuts: set[int] = set()
    for fi in range(start, end + 1):
        if fi in grays and (fi - 1) in grays:
            m = frame_metrics(grays[fi - 1], grays[fi])
            delta = fi - center_frame
            metrics[delta] = m
            if m.cut_score >= INTERNAL_CUT_DIFF:
                cuts.add(delta)

    # Блокируем сдвиги, которые перепрыгивают через внутреннюю склейку исходника
    blocked: set[int] = set()
    for c in cuts:
        if c > 0:
            for d in metrics:
                if d >= c:
                    blocked.add(d)
        elif c < 0:
            for d in metrics:
                if d <= c:
                    blocked.add(d)
    return metrics, blocked


def _add_timecode(parent: ET.Element, tb: int, ntsc: bool) -> None:
    tc = ET.SubElement(parent, "timecode")
    r = ET.SubElement(tc, "rate")
    ET.SubElement(r, "timebase").text = str(tb)
    ET.SubElement(r, "ntsc").text = "TRUE" if ntsc else "FALSE"
    ET.SubElement(tc, "string").text = "00:00:00:00"
    ET.SubElement(tc, "frame").text = "0"
    ET.SubElement(tc, "displayformat").text = "NDF"


def _build_still_file_element(file_id: str, png_path: Path, width: int, height: int, tb: int, ntsc: bool, duration: int) -> ET.Element:
    f_el = ET.Element("file", id=file_id)
    ET.SubElement(f_el, "name").text = png_path.name
    ET.SubElement(f_el, "pathurl").text = _pathurl_from_path(png_path)
    r_el = ET.SubElement(f_el, "rate")
    ET.SubElement(r_el, "timebase").text = str(tb)
    ET.SubElement(r_el, "ntsc").text = "TRUE" if ntsc else "FALSE"
    ET.SubElement(f_el, "duration").text = str(max(duration, 3600))
    _add_timecode(f_el, tb, ntsc)
    media_el = ET.SubElement(f_el, "media")
    vid_el = ET.SubElement(media_el, "video")
    sc_el = ET.SubElement(vid_el, "samplecharacteristics")
    ET.SubElement(sc_el, "width").text = str(width)
    ET.SubElement(sc_el, "height").text = str(height)
    return f_el


def _make_hold_clipitem(
    clip_id: str,
    file_el: ET.Element,
    name: str,
    start: int,
    end: int,
    tb: int,
    ntsc: bool,
) -> ET.Element:
    ci = ET.Element("clipitem", id=clip_id)
    ET.SubElement(ci, "name").text = name
    ET.SubElement(ci, "enabled").text = "TRUE"
    ET.SubElement(ci, "duration").text = str(end - start)
    r_el = ET.SubElement(ci, "rate")
    ET.SubElement(r_el, "timebase").text = str(tb)
    ET.SubElement(r_el, "ntsc").text = "TRUE" if ntsc else "FALSE"
    ET.SubElement(ci, "start").text = str(start)
    ET.SubElement(ci, "end").text = str(end)
    ET.SubElement(ci, "in").text = "0"
    ET.SubElement(ci, "out").text = str(end - start)
    ci.append(file_el)
    return ci


def speech_context_at(
    spans: list[SpeechSpan] | None,
    cut_t: float,
    a_start: float,
    b_end: float,
    pause_tol_s: float = 0.22,
) -> tuple[bool, str, str]:
    """Проверить, лежит ли стык cut_t на паузе/границе фразы, и вернуть фразы озвучки до и после."""
    if not spans:
        return True, "", ""
    # Безопасно, если cut_t не попадает глубоко внутрь речевого фрагмента (с отступом pause_tol_s от краёв)
    inside = any((s.start + pause_tol_s) < cut_t < (s.end - pause_tol_s) for s in spans)
    before_txt = " ".join(s.text.strip() for s in spans if s.end > a_start and s.start < cut_t and s.text.strip())
    after_txt = " ".join(s.text.strip() for s in spans if s.end > cut_t and s.start < b_end and s.text.strip())
    return (not inside), before_txt[-100:], after_txt[:100]


def extract_vo_speech_spans(
    con: sqlite3.Connection | None,
    xml_path: str | Path,
    vo_media_id: str | None = None,
    audio_track_index: int = 0,
) -> list[SpeechSpan]:
    """Построить список речевых интервалов на таймлайне по аудиодорожке FCP7 XML и (опционально) индексу VOLUMED."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    seq = root.find(".//sequence")
    if seq is None:
        return []
    seq_fps, _, _ = _read_rate(seq.find("rate"), 30.0)
    atracks = seq.findall("./media/audio/track")
    if audio_track_index >= len(atracks):
        return []

    spans: list[SpeechSpan] = []
    words: list[sqlite3.Row] = []
    segments: list[sqlite3.Row] = []
    if con is not None and vo_media_id:
        words = con.execute("SELECT start, end, text FROM words WHERE media_id=? ORDER BY start", (vo_media_id,)).fetchall()
        segments = con.execute("SELECT start, end FROM speech_segments WHERE media_id=? ORDER BY start", (vo_media_id,)).fetchall()

    for ci in atracks[audio_track_index].findall("clipitem"):
        st_f = int(ci.findtext("start") or -1)
        en_f = int(ci.findtext("end") or -1)
        in_f = int(ci.findtext("in") or 0)
        out_f = int(ci.findtext("out") or 0)
        if st_f < 0 or en_f <= st_f:
            continue
        cfps, _, _ = _read_rate(ci.find("rate"), seq_fps)
        tl_start = st_f / seq_fps
        tl_end = en_f / seq_fps
        src_in = in_f / cfps
        src_out = out_f / cfps
        offset = tl_start - src_in

        if segments:
            seg_hits = [s for s in segments if s["end"] > src_in and s["start"] < src_out]
            if seg_hits:
                for s in seg_hits:
                    sa = max(s["start"], src_in)
                    sb = min(s["end"], src_out)
                    a = sa + offset
                    b = sb + offset
                    if b - a <= 0.02:
                        continue
                    # Берём слова по центру слова, чтобы соседние куски не дублировали граничное слово
                    txt = " ".join(w["text"] for w in words if sa <= (w["start"] + w["end"]) * 0.5 <= sb)
                    spans.append(SpeechSpan(start=a, end=b, text=txt))
                continue
        spans.append(SpeechSpan(start=tl_start, end=tl_end, text=""))
    spans.sort(key=lambda s: s.start)
    return spans


def prproj_to_fcp7_xml(
    prproj_path: str | Path,
    output_xml: str | Path,
    sequence_name: str | None = None,
    search_dirs: list[str | Path] | None = None,
) -> Path:
    """Экспортировать секвенцию из Premiere .prproj в FCP7 XML (xmeml) с сохранением видео- и аудиодорожек."""
    p = Path(prproj_path)
    if not p.is_file():
        raise FileNotFoundError(f".prproj не найден: {p}")

    with gzip.open(p, "rb") as f:
        root = ET.fromstring(f.read().decode("utf-8", errors="replace"))

    by_id = {el.attrib["ObjectID"]: el for el in root if "ObjectID" in el.attrib}
    by_uid = {el.attrib["ObjectUID"]: el for el in root if "ObjectUID" in el.attrib}

    def res(el: ET.Element | None) -> ET.Element | None:
        if el is None:
            return None
        r = el.attrib.get("ObjectRef") or el.attrib.get("ObjectURef")
        return by_id.get(r) or by_uid.get(r)

    seqs = root.findall("Sequence")
    if not seqs:
        raise ValueError("в .prproj не найдено ни одной последовательности")
    seq = next((s for s in seqs if s.findtext("Name") == sequence_name), seqs[0]) if sequence_name else seqs[0]
    seq_name = seq.findtext("Name") or p.stem

    # Ищем потерянные медиафайлы по имени в папке проекта и доп. папках
    dirs = [p.parent, Path(r"F:\GESSsourse")] + [Path(d) for d in (search_dirs or [])]
    fallback_index: dict[str, Path] = {}
    for d in dirs:
        if d.is_dir():
            for fp in d.rglob("*"):
                if fp.is_file() and fp.name not in fallback_index:
                    fallback_index[fp.name] = fp

    def _resolve_media_path(raw: str) -> Path | None:
        if not raw:
            return None
        clean = Path(raw.replace("\\\\?\\", ""))
        if clean.is_file():
            return clean
        return fallback_index.get(clean.name)

    seq_fps = 30.0
    seq_w, seq_h = 1920, 1080
    for tg_e in seq.findall("./TrackGroups/TrackGroup"):
        tg = res(tg_e.find("Second"))
        if tg is not None and tg.tag == "VideoTrackGroup":
            fr = int(tg.findtext("./TrackGroup/FrameRate") or 0)
            if fr > 0:
                seq_fps = PRPROJ_TICKS_PER_SEC / fr
            break
    for prop_w in seq.findall(".//MZ.Sequence.PreviewFrameSizeWidth"):
        if prop_w.text:
            seq_w = int(prop_w.text)
    for prop_h in seq.findall(".//MZ.Sequence.PreviewFrameSizeHeight"):
        if prop_h.text:
            seq_h = int(prop_h.text)

    tb = int(round(seq_fps))
    ntsc = abs(seq_fps - tb) > 0.01

    xmeml = ET.Element("xmeml", version="4")
    xproj = ET.SubElement(xmeml, "project")
    ET.SubElement(xproj, "name").text = seq_name
    xchildren = ET.SubElement(xproj, "children")
    xseq = ET.SubElement(xchildren, "sequence", id="sequence-1")
    ET.SubElement(xseq, "name").text = seq_name
    dur_el = ET.SubElement(xseq, "duration")
    rate_el = ET.SubElement(xseq, "rate")
    ET.SubElement(rate_el, "timebase").text = str(tb)
    ET.SubElement(rate_el, "ntsc").text = "TRUE" if ntsc else "FALSE"
    _add_timecode(xseq, tb, ntsc)
    media_el = ET.SubElement(xseq, "media")
    v_el = ET.SubElement(media_el, "video")
    fmt_el = ET.SubElement(v_el, "format")
    sc_el = ET.SubElement(fmt_el, "samplecharacteristics")
    ET.SubElement(sc_el, "width").text = str(seq_w)
    ET.SubElement(sc_el, "height").text = str(seq_h)
    a_el = ET.SubElement(media_el, "audio")

    file_ids: dict[tuple[str, bool], str] = {}
    max_end_frame = 0
    clip_counter = 0
    image_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

    for tg_e in seq.findall("./TrackGroups/TrackGroup"):
        tg = res(tg_e.find("Second"))
        if tg is None or "Data" in tg.tag:
            continue
        is_video = tg.tag == "VideoTrackGroup"
        parent_media = v_el if is_video else a_el
        for tr_e in tg.findall(".//Tracks/Track"):
            tr = res(tr_e)
            if tr is None:
                continue
            tr_items = tr.findall(".//ClipItems/TrackItems/TrackItem")
            xtr = ET.SubElement(parent_media, "track")
            parsed_items = []
            for it_e in tr_items:
                it = res(it_e)
                if it is None:
                    continue
                st_t = int(it.findtext(".//Start") or 0) / PRPROJ_TICKS_PER_SEC
                en_t = int(it.findtext(".//End") or 0) / PRPROJ_TICKS_PER_SEC
                if en_t <= st_t:
                    continue
                sub = res(it.find(".//SubClip"))
                cl = res(sub.find(".//Clip")) if sub is not None else None
                in_t = int(cl.findtext(".//InPoint") or 0) / PRPROJ_TICKS_PER_SEC if cl is not None else 0.0
                out_t = int(cl.findtext(".//OutPoint") or 0) / PRPROJ_TICKS_PER_SEC if cl is not None else (en_t - st_t)
                src = res(cl.find(".//Source")) if cl is not None else None
                med = res(src.find(".//Media")) if src is not None else None
                raw_mp = med.findtext("ActualMediaFilePath") if med is not None else ""
                mp = _resolve_media_path(raw_mp or "")
                nm = (sub.findtext("Name") if sub is not None else "") or (mp.name if mp else "clip")
                if mp is None:
                    continue
                parsed_items.append((st_t, en_t, in_t, out_t, nm, mp))
            parsed_items.sort(key=lambda x: x[0])

            for st_t, en_t, in_t, out_t, nm, mp in parsed_items:
                st_f = int(round(st_t * seq_fps))
                en_f = int(round(en_t * seq_fps))
                if mp.suffix.lower() in image_exts:
                    in_f = 0
                    out_f = en_f - st_f
                else:
                    in_f = max(0, int(round(in_t * seq_fps)))
                    out_f = int(round(out_t * seq_fps))
                if en_f <= st_f:
                    continue
                if out_f <= in_f:
                    out_f = in_f + (en_f - st_f)
                max_end_frame = max(max_end_frame, en_f)
                clip_counter += 1
                ci = ET.SubElement(xtr, "clipitem", id=f"clipitem-{clip_counter}")
                ET.SubElement(ci, "name").text = nm
                ET.SubElement(ci, "enabled").text = "TRUE"
                ET.SubElement(ci, "duration").text = str(out_f - in_f)
                r_ci = ET.SubElement(ci, "rate")
                ET.SubElement(r_ci, "timebase").text = str(tb)
                ET.SubElement(r_ci, "ntsc").text = "TRUE" if ntsc else "FALSE"
                ET.SubElement(ci, "start").text = str(st_f)
                ET.SubElement(ci, "end").text = str(en_f)
                ET.SubElement(ci, "in").text = str(in_f)
                ET.SubElement(ci, "out").text = str(out_f)

                key = (str(mp.resolve()), is_video)
                if key not in file_ids:
                    fid = f"file-{len(file_ids) + 1}"
                    file_ids[key] = fid
                    f_el = ET.SubElement(ci, "file", id=fid)
                    ET.SubElement(f_el, "name").text = mp.name
                    ET.SubElement(f_el, "pathurl").text = _pathurl_from_path(mp)
                    rf = ET.SubElement(f_el, "rate")
                    ET.SubElement(rf, "timebase").text = str(tb)
                    ET.SubElement(rf, "ntsc").text = "TRUE" if ntsc else "FALSE"
                    ET.SubElement(f_el, "duration").text = str(max(out_f + 3600, 360000))
                    _add_timecode(f_el, tb, ntsc)
                    f_media = ET.SubElement(f_el, "media")
                    if is_video:
                        f_vid = ET.SubElement(f_media, "video")
                        f_sc = ET.SubElement(f_vid, "samplecharacteristics")
                        ET.SubElement(f_sc, "width").text = str(seq_w)
                        ET.SubElement(f_sc, "height").text = str(seq_h)
                    else:
                        f_aud = ET.SubElement(f_media, "audio")
                        f_asc = ET.SubElement(f_aud, "samplecharacteristics")
                        ET.SubElement(f_asc, "depth").text = "16"
                        ET.SubElement(f_asc, "samplerate").text = "48000"
                else:
                    ET.SubElement(ci, "file", id=file_ids[key])

    dur_el.text = str(max_end_frame)
    out = Path(output_xml)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part.xml")
    tree = ET.ElementTree(xmeml)
    ET.indent(tree, space="  ")
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    tmp.replace(out)
    return out


def polish_fcp7_xml(
    xml_path: str | Path,
    output_xml: str | Path | None = None,
    *,
    mode: str = "auto",              # "auto" | "slip" | "freeze"
    max_slip_s: float = 0.8,
    freeze_frames: int = 8,
    freeze_threshold: float = 0.65,
    w_motion: float = 1.0,
    w_exposure: float = 1.0,
    video_tracks: list[int] | None = None,
    speech_spans: list[SpeechSpan] | None = None,
    freeze_inside_speech: bool = False,
    pause_tol_s: float = 0.22,
) -> PolishReport:
    """Отполировать стыки на видеодорожках FCP7 XML (xmeml), не сдвигая ни один аудиоклип.

    mode='slip': только сдвиг [in, out] клипа B (при сохранении [start, end]).
    mode='freeze': на каждом стыке вставляет стоп-кадр на freeze_frames в начало клипа B.
    mode='auto': сдвигает [in, out] для совпадения движения и света; если штраф всё ещё > freeze_threshold,
    фиксирует переход стоп-кадром с лучшей экспозицией/резкостью.
    """
    if mode not in ("auto", "slip", "freeze"):
        raise ValueError(f"неизвестный mode={mode!r}, ожидалось auto | slip | freeze")

    in_path = Path(xml_path)
    if not in_path.is_file():
        raise FileNotFoundError(f"XML не найден: {in_path}")
    out_path = Path(output_xml) if output_xml else in_path.with_name(f"{in_path.stem}_polished.xml")

    tree = ET.parse(in_path)
    root = tree.getroot()
    seq = root.find(".//sequence")
    if seq is None:
        raise ValueError("в XML не найдена ни одна последовательность <sequence>")

    seq_fps, seq_tb, seq_ntsc = _read_rate(seq.find("rate"), 30.0)
    seq_w = int(seq.findtext("./media/video/format/samplecharacteristics/width") or 1920)
    seq_h = int(seq.findtext("./media/video/format/samplecharacteristics/height") or 1080)

    # Собираем словарь всех <file id="..."> с pathurl, чтобы резолвить повторные ссылки
    files: dict[str, dict] = {}
    for f_el in root.findall(".//file"):
        fid = f_el.attrib.get("id")
        if not fid:
            continue
        pu = f_el.findtext("pathurl")
        if pu:
            p = _path_from_pathurl(pu)
            ffps, ftb, fntsc = _read_rate(f_el.find("rate"), seq_fps)
            dur = int(f_el.findtext("duration") or 0)
            files[fid] = {"path": p, "fps": ffps, "tb": ftb, "ntsc": fntsc, "duration": dur}

    tracks = seq.findall("./media/video/track")
    target_indices = set(video_tracks) if video_tracks is not None else {0}
    max_slip_frames = max(0, int(round(max_slip_s * seq_fps)))
    hold_dir = out_path.parent / f"{out_path.stem}_holds"
    report = PolishReport(input_xml=str(in_path), output_xml=str(out_path))
    cache = _CaptureCache()
    hold_counter = 0

    try:
        for tr_idx, track in enumerate(tracks):
            if tr_idx not in target_indices:
                continue
            items = [el for el in track.findall("clipitem") if el.find("start") is not None and el.find("end") is not None]
            parsed: list[tuple[int, int, ET.Element]] = []
            for ci in items:
                st = int(ci.findtext("start") or -1)
                en = int(ci.findtext("end") or -1)
                if st >= 0 and en > st:
                    parsed.append((st, en, ci))
            parsed.sort(key=lambda x: x[0])

            inserts: list[tuple[int, ET.Element]] = []
            for idx in range(len(parsed) - 1):
                st_a, en_a, ci_a = parsed[idx]
                st_b, en_b, ci_b = parsed[idx + 1]
                # Считаем стыком только соседние клипы в пределах 1 кадра
                if abs(st_b - en_a) > 1:
                    continue
                f_a_el = ci_a.find("file")
                f_b_el = ci_b.find("file")
                fid_a = f_a_el.attrib.get("id") if f_a_el is not None else None
                fid_b = f_b_el.attrib.get("id") if f_b_el is not None else None
                info_a = files.get(fid_a or "")
                info_b = files.get(fid_b or "")
                if not info_a or not info_b or not info_a["path"] or not info_b["path"]:
                    continue
                if not info_a["path"].is_file() or not info_b["path"].is_file():
                    report.warnings.append(f"Нет исходника для стыка на {en_a / seq_fps:.2f} с")
                    continue
                if info_a["path"].suffix.lower() not in {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm"}:
                    continue
                if info_b["path"].suffix.lower() not in {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm"}:
                    continue

                out_a = int(ci_a.findtext("out") or 0)
                in_b = int(ci_b.findtext("in") or 0)
                out_b = int(ci_b.findtext("out") or 0)
                len_b = en_b - st_b
                if len_b <= 2:
                    continue
                # Разрез одного непрерывного куска (без прыжка во времени) уже идеально плавный
                if info_a["path"].resolve() == info_b["path"].resolve() and abs(out_a - in_b) <= 1:
                    continue

                cut_time_s = en_a / seq_fps
                speech_safe, vo_before, vo_after = speech_context_at(
                    speech_spans, cut_time_s, st_a / seq_fps, en_b / seq_fps, pause_tol_s=pause_tol_s
                )
                eff_max_slip_s = max_slip_s if speech_safe else min(max_slip_s, 0.25)

                clip_fps_a, _, _ = _read_rate(ci_a.find("rate"), seq_fps)
                clip_fps_b, _, _ = _read_rate(ci_b.find("rate"), seq_fps)
                # Масштабируем кадр к fps исходника, если он отличается от fps клипа
                src_scale_a = info_a["fps"] / max(clip_fps_a, 1e-6)
                src_scale_b = info_b["fps"] / max(clip_fps_b, 1e-6)
                frame_a = max(1, int(round((out_a - 1) * src_scale_a)))
                frame_b = max(1, int(round(in_b * src_scale_b)))

                met_a_map, _ = _sample_edge_metrics(cache, info_a["path"], frame_a, 1)
                if 0 not in met_a_map:
                    continue
                tail_a = met_a_map[0]

                slip_radius = 0 if mode == "freeze" else max(0, int(round(eff_max_slip_s * info_b["fps"])))
                # Учитываем границы исходника B в кадрах исходника
                dur_b_src = int(round((info_b["duration"] or 10**9) * src_scale_b))
                in_b_src = int(round(in_b * src_scale_b))
                out_b_src = int(round(out_b * src_scale_b))
                max_neg = -min(slip_radius, in_b_src)
                max_pos = min(slip_radius, max(0, dur_b_src - out_b_src))
                freeze_src = max(1, int(round(freeze_frames * src_scale_b)))
                met_b_map, blocked_b = _sample_edge_metrics(cache, info_b["path"], frame_b, max(slip_radius, freeze_src + 2))
                valid_b = {d: m for d, m in met_b_map.items() if max_neg <= d <= max_pos}
                if 0 not in valid_b:
                    continue

                report.cuts_checked += 1
                best_delta_src, base_cost, slip_cost = choose_best_slip(tail_a, valid_b, blocked_b, w_motion, w_exposure)
                slip_clip = int(round(best_delta_src / src_scale_b)) if mode != "freeze" else 0
                if in_b + slip_clip < 0:
                    slip_clip = -in_b

                new_in_b = in_b + slip_clip
                new_out_b = out_b + slip_clip
                applied_slip_src = int(round(slip_clip * src_scale_b))
                if slip_clip != 0:
                    ci_b.find("in").text = str(new_in_b)
                    ci_b.find("out").text = str(new_out_b)
                    report.slipped += 1

                cur_cost = slip_cost if slip_clip != 0 else base_cost
                can_freeze = (mode == "freeze") or speech_safe or freeze_inside_speech
                do_freeze = can_freeze and ((mode == "freeze") or (mode == "auto" and cur_cost > freeze_threshold))
                hold_n = 0
                hold_file_str = None
                final_cost = cur_cost

                if do_freeze and len_b > freeze_frames + 2:
                    hold_n = min(freeze_frames, len_b - 2)
                    # Выбираем кадр в окне начала B с лучшей комбинацией резкости и близости экспозиции к A
                    best_k = 0
                    best_hold_score = 1e9
                    for k in range(0, min(hold_n, 6)):
                        d_key = applied_slip_src + int(round(k * src_scale_b))
                        if d_key in met_b_map:
                            m = met_b_map[d_key]
                            # Статичный стоп-кадр гасит конфликт движения: оцениваем свет + резкость
                            sc = abs(tail_a.luma - m.luma) * 2.5 + abs(tail_a.contrast - m.contrast) * 1.5 - 0.12 * m.sharp
                            if sc < best_hold_score:
                                best_hold_score = sc
                                best_k = k

                    src_frame = max(0, int(round((in_b + slip_clip + best_k) * src_scale_b)))
                    full_bgr = cache.read_full_frame(info_b["path"], src_frame)
                    if full_bgr is not None:
                        import cv2

                        hold_dir.mkdir(parents=True, exist_ok=True)
                        hold_counter += 1
                        png_path = hold_dir / f"hold_{hold_counter:04d}.png"
                        cv2.imwrite(str(png_path), full_bgr)
                        h, w = full_bgr.shape[:2]
                        hold_fid = f"volumed-hold-file-{hold_counter}"
                        hold_cid = f"volumed-hold-clip-{hold_counter}"
                        file_el = _build_still_file_element(hold_fid, png_path, w or seq_w, h or seq_h, seq_tb, seq_ntsc, hold_n)
                        hold_ci = _make_hold_clipitem(hold_cid, file_el, png_path.name, st_b, st_b + hold_n, seq_tb, seq_ntsc)

                        # Сдвигаем начало B вперёд на hold_n (end_b не меняется -> слот и звук не сдвигаются!)
                        ci_b.find("start").text = str(st_b + hold_n)
                        ci_b.find("in").text = str(in_b + slip_clip + int(round(hold_n * (clip_fps_b / seq_fps))))
                        pos_in_track = list(track).index(ci_b)
                        inserts.append((pos_in_track, hold_ci))
                        report.frozen += 1
                        hold_file_str = str(png_path)
                        m_hold = met_b_map.get(applied_slip_src + int(round(best_k * src_scale_b)), valid_b[0])
                        final_cost = abs(tail_a.luma - m_hold.luma) * 2.5 + abs(tail_a.contrast - m_hold.contrast) * 1.5
                    else:
                        hold_n = 0

                if slip_clip != 0 and hold_n > 0:
                    action = "slip+freeze"
                elif slip_clip != 0:
                    action = "slip"
                elif hold_n > 0:
                    action = "freeze"
                else:
                    action = "unchanged"

                name_a = ci_a.findtext("name") or info_a["path"].name
                name_b = ci_b.findtext("name") or info_b["path"].name
                m_used = valid_b.get(applied_slip_src, valid_b[0])
                reason = f"luma {tail_a.luma:.2f}->{m_used.luma:.2f}"
                report.changes.append(
                    PolishChange(
                        track_index=tr_idx,
                        clip_a=name_a,
                        clip_b=name_b,
                        cut_time_s=cut_time_s,
                        action=action,
                        slip_frames=slip_clip,
                        hold_frames=hold_n,
                        cost_before=round(base_cost, 4),
                        cost_after=round(final_cost, 4),
                        hold_path=hold_file_str,
                        reason=reason,
                        speech_safe=speech_safe,
                        vo_before=vo_before,
                        vo_after=vo_after,
                    )
                )

            # Вставляем стоп-кадры с конца, чтобы не сбивать индексы в track
            for pos, el in sorted(inserts, key=lambda x: x[0], reverse=True):
                track.insert(pos, el)
    finally:
        cache.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.stem + ".part.xml")
    ET.indent(tree, space="  ")
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    tmp.replace(out_path)
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Полировка видео-стыков в FCP7 XML / .prproj с учётом озвучки.")
    p.add_argument("source", help="Путь к входному FCP7 XML или .prproj из Premiere Pro")
    p.add_argument("-o", "--out", help="Путь к выходному XML (по умолчанию <name>_polished.xml)")
    p.add_argument("--sequence", help="Имя секвенции внутри .prproj (если подан .prproj)")
    p.add_argument("--vo-media", help="media_id озвучки из index.sqlite для текста и пауз речи")
    p.add_argument("--mode", choices=("auto", "slip", "freeze"), default="auto")
    p.add_argument("--max-slip", type=float, default=0.8, help="Максимальный сдвиг точки реза в секундах")
    p.add_argument("--freeze-frames", type=int, default=8, help="Длительность стоп-кадра перехода в кадрах")
    p.add_argument("--freeze-threshold", type=float, default=0.65, help="Порог штрафа, выше которого ставится стоп-кадр")
    args = p.parse_args(argv)

    src = Path(args.source)
    if src.suffix.lower() == ".prproj":
        base_xml = src.with_name(f"{src.stem}_extracted.xml")
        prproj_to_fcp7_xml(src, base_xml, sequence_name=args.sequence)
        xml_in = base_xml
    else:
        xml_in = src

    from . import db as dbm
    con = dbm.connect()
    try:
        spans = extract_vo_speech_spans(con, xml_in, vo_media_id=args.vo_media)
    finally:
        con.close()

    rep = polish_fcp7_xml(
        xml_in,
        args.out,
        mode=args.mode,
        max_slip_s=args.max_slip,
        freeze_frames=args.freeze_frames,
        freeze_threshold=args.freeze_threshold,
        speech_spans=spans or None,
    )
    print(rep.summary())


if __name__ == "__main__":
    main()
