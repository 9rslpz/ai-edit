"""Глобальная сборка видеодорожки под готовую озвучку по базе VOLUMED.

Для каждого сюжетного слота озвучки [start, end] ищет подходящие по смыслу (SigLIP 2) и качеству шоты
по ВСЕМ проиндексированным исходникам, нарезает окна кандидатов внутри шотов и выбирает глобально
оптимальную цепочку алгоритмом Витерби (динамическое программирование): чтобы сюжет совпадал, фрагменты
не повторялись, а на стыках совпадали направление движения камеры (motion_flow) и яркость (frame_quality).
"""

from __future__ import annotations

import copy
import math
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import export_xml, semantic
from . import plan as planlib
from .cut_polish import EdgeMetrics, SpeechSpan, _add_timecode, extract_vo_speech_spans, pair_cost, polish_fcp7_xml


@dataclass(frozen=True)
class StorySlot:
    start: float
    end: float
    text: str
    query: str = ""

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class CandidateWindow:
    media_id: str
    shot_idx: int
    src_in: float
    src_out: float
    story_score: float
    quality_score: float
    in_edge: EdgeMetrics
    out_edge: EdgeMetrics
    note: str = ""


def _split_long_span(sp: SpeechSpan, max_slot_s: float) -> list[SpeechSpan]:
    """Разбить слишком длинный речевой спан по границам знаков/слов на куски <= max_slot_s."""
    dur = sp.end - sp.start
    if dur <= max_slot_s or max_slot_s <= 0.5:
        return [sp]
    n_parts = max(2, math.ceil(dur / max_slot_s))
    words = sp.text.split()
    if len(words) < n_parts:
        step = dur / n_parts
        return [
            SpeechSpan(sp.start + i * step, sp.start + (i + 1) * step, sp.text if i == 0 else "")
            for i in range(n_parts)
        ]

    # Распределяем слова по долям времени пропорционально длине (чуть предпочитая знаки препинания)
    total_chars = sum(len(w) + 1 for w in words)
    out: list[SpeechSpan] = []
    w_idx = 0
    t_cur = sp.start
    for p_i in range(n_parts):
        if p_i == n_parts - 1:
            part_words = words[w_idx:]
            t_next = sp.end
        else:
            target_frac = (p_i + 1) / n_parts
            target_chars = target_frac * total_chars
            best_end = min(len(words) - (n_parts - 1 - p_i), max(w_idx + 1, w_idx + len(words) // n_parts))
            acc = sum(len(words[k]) + 1 for k in range(w_idx))
            best_diff = 1e9
            for k in range(w_idx + 1, len(words) - (n_parts - 1 - p_i) + 1):
                acc += len(words[k - 1]) + 1
                bonus = 18.0 if words[k - 1][-1] in ",.!?;:—-" else 0.0
                diff = abs(acc - target_chars) - bonus
                if diff < best_diff:
                    best_diff = diff
                    best_end = k
            part_words = words[w_idx:best_end]
            w_idx = best_end
            char_pos = sum(len(words[k]) + 1 for k in range(w_idx))
            t_next = sp.start + dur * (char_pos / max(total_chars, 1))
        out.append(SpeechSpan(t_cur, t_next, " ".join(part_words)))
        t_cur = t_next
    return out


def build_vo_slots(
    spans: list[SpeechSpan],
    min_slot_s: float = 2.0,
    max_slot_s: float = 5.5,
    merge_gap_s: float = 0.45,
) -> list[StorySlot]:
    """Сгруппировать (и при необходимости нарезать) речевые фрагменты в монтажные слоты min_slot_s..max_slot_s."""
    if not spans:
        return []
    ordered: list[SpeechSpan] = []
    for sp in sorted((s for s in spans if s.end > s.start), key=lambda s: s.start):
        ordered.extend(_split_long_span(sp, max_slot_s))
    slots: list[StorySlot] = []
    cur_start = ordered[0].start
    cur_end = ordered[0].end
    cur_texts = [ordered[0].text.strip()] if ordered[0].text.strip() else []

    for sp in ordered[1:]:
        gap = sp.start - cur_end
        new_len = sp.end - cur_start
        cur_len = cur_end - cur_start
        # Склеиваем, если не перепрыгиваем через длинную паузу (> 0.9 с) и укладываемся в длину слота
        if gap <= max(merge_gap_s, 0.9) and (
            (cur_len < min_slot_s and new_len <= max_slot_s * 1.25) or (gap <= merge_gap_s and new_len <= max_slot_s)
        ):
            cur_end = max(cur_end, sp.end)
            if sp.text.strip():
                cur_texts.append(sp.text.strip())
        else:
            txt = " ".join(cur_texts)
            slots.append(StorySlot(start=cur_start, end=cur_end, text=txt, query=txt))
            cur_start, cur_end = sp.start, sp.end
            cur_texts = [sp.text.strip()] if sp.text.strip() else []

    txt = " ".join(cur_texts)
    slots.append(StorySlot(start=cur_start, end=cur_end, text=txt, query=txt))
    return slots


def fill_slot_gaps(
    slots: list[StorySlot],
    *,
    max_extend_gap_s: float = 2.2,
    max_extended_len_s: float = 6.5,
    bridge_max_len_s: float = 4.5,
) -> list[StorySlot]:
    """Убрать паузы и 1-кадровые нахлёсты на V1: стыки делают точно end == next.start."""
    if not slots:
        return []
    out: list[StorySlot] = []
    for i, s in enumerate(slots):
        start = max(s.start, out[-1].end) if out else s.start
        end = max(start + 0.05, s.end)
        cur = StorySlot(start=start, end=end, text=s.text, query=s.query)
        if i + 1 < len(slots):
            nxt = slots[i + 1]
            gap = nxt.start - cur.end
            # Убираем 1-кадровые нахлёсты (<0) и маленькие/средние паузы без чёрных дыр
            if gap <= 0.05 or (gap <= max_extend_gap_s and (nxt.start - cur.start) <= max_extended_len_s):
                new_end = max(cur.start + 0.05, nxt.start)
                out.append(StorySlot(start=cur.start, end=new_end, text=cur.text, query=cur.query))
            else:
                out.append(cur)
                t = cur.end
                while nxt.start - t > 0.04:
                    step = min(bridge_max_len_s, nxt.start - t)
                    if (nxt.start - (t + step)) < 1.2 and (nxt.start - t) <= bridge_max_len_s * 1.35:
                        step = nxt.start - t
                    q = cur.query or nxt.query or "dark ruins gameplay wide shot"
                    out.append(StorySlot(start=t, end=t + step, text="", query=q))
                    t += step
        else:
            out.append(cur)
    return out


def _edge_from_index(con: sqlite3.Connection, media_id: str, t: float, half_win: float = 0.35) -> EdgeMetrics:
    """Достать приближённые метрики края из SQLite (motion_flow + frame_quality) без декодирования видео."""
    a, b = t - half_win, t + half_win
    fl = con.execute(
        "SELECT AVG(vx), AVG(vy), AVG(zoom) FROM motion_flow WHERE media_id=? AND time >= ? AND time <= ?",
        (media_id, a, b),
    ).fetchone()
    if fl is None or fl[0] is None:
        fl = con.execute(
            "SELECT vx, vy, zoom FROM motion_flow WHERE media_id=? ORDER BY ABS(time - ?) LIMIT 1",
            (media_id, t),
        ).fetchone()
    vx, vy, zoom = (float(fl[0]), float(fl[1]), float(fl[2])) if (fl and fl[0] is not None) else (0.0, 0.0, 0.0)

    fq = con.execute(
        "SELECT AVG(luma), AVG(sharp), AVG(peak) FROM frame_quality WHERE media_id=? AND time >= ? AND time <= ?",
        (media_id, a, b),
    ).fetchone()
    if fq is None or fq[0] is None:
        fq = con.execute(
            "SELECT luma, sharp, peak FROM frame_quality WHERE media_id=? ORDER BY ABS(time - ?) LIMIT 1",
            (media_id, t),
        ).fetchone()
    luma = float(fq[0]) if (fq and fq[0] is not None) else 0.5
    sharp = float(fq[1]) if (fq and fq[1] is not None) else 3.0
    peak = float(fq[2]) if (fq and fq[2] is not None) else 0.7
    contrast = max(0.0, min(0.5, (peak - luma) * 0.6))
    return EdgeMetrics(vx=vx, vy=vy, zoom=zoom, luma=luma, contrast=contrast, sharp=sharp)


def _quality_score(con: sqlite3.Connection, media_id: str, start: float, end: float) -> float:
    """Оценка качества окна 0..1: штрафуем совсем тёмные (peak < 0.08) и мыльные куски."""
    fq = con.execute(
        "SELECT AVG(luma), AVG(sharp), MIN(peak) FROM frame_quality WHERE media_id=? AND time >= ? AND time <= ?",
        (media_id, start, end),
    ).fetchone()
    if fq is None or fq[0] is None:
        return 0.7
    luma, sharp, min_peak = float(fq[0]), float(fq[1]), float(fq[2])
    dark_pen = 0.6 if min_peak < 0.08 else 0.0
    blur_pen = max(0.0, (2.5 - sharp) * 0.15)
    return float(max(0.0, min(1.0, 0.8 + 0.15 * min(luma, 0.7) - dark_pen - blur_pen)))


def find_candidates_for_slot(
    con: sqlite3.Connection,
    slot: StorySlot,
    query_vec: np.ndarray | None,
    media_ids: list[str],
    *,
    top_shots: int = 20,
    window_step_s: float = 0.75,
    max_windows_per_shot: int = 8,
) -> list[CandidateWindow]:
    """Подобрать кандидаты-окна заданной длины slot.length среди всех указанных видео в базе."""
    length = max(0.2, slot.length)
    scored_shots: list[tuple[str, int, float, float, float]] = []
    seen_sh: set[tuple[str, int]] = set()

    if query_vec is not None and media_ids:
        hits_all = []
        for mid in media_ids:
            hits = semantic.search(con, query_vec, mid, top_k=top_shots * 3)
            if not hits:
                continue
            cos_vals = np.array([h.cos for h in hits], dtype=np.float64)
            med, top = float(np.median(cos_vals)), float(cos_vals.max())
            span = max(top - med, 1e-6)
            for h in hits:
                norm = float(np.clip((h.cos - med) / span, 0.0, 1.0)) if len(hits) > 1 else 1.0
                # Небольшой бонус за абсолютный косинус, чтобы не пропадало сравнение между файлами
                score = 0.65 * norm + 0.35 * float(np.clip((h.cos - 0.02) / 0.14, 0.0, 1.0))
                hits_all.append((h.media_id, h.shot_idx, score))
        hits_all.sort(key=lambda x: x[2], reverse=True)
        for mid, sidx, sc in hits_all:
            if (mid, sidx) in seen_sh:
                continue
            row = con.execute("SELECT start, end FROM shots WHERE media_id=? AND idx=?", (mid, sidx)).fetchone()
            if row is None or (row["end"] - row["start"]) < length:
                continue
            seen_sh.add((mid, sidx))
            scored_shots.append((mid, sidx, float(row["start"]), float(row["end"]), sc))
            if len(scored_shots) >= top_shots:
                break

    # Добираем длинные шоты, если подходящих по смыслу меньше, чем нужно для антиповтора на всём таймлайне
    if len(scored_shots) < min(10, top_shots) and media_ids:
        marks = ",".join("?" * len(media_ids))
        rows = con.execute(
            f"SELECT media_id, idx, start, end FROM shots WHERE media_id IN ({marks}) AND (end - start) >= ? ORDER BY (end - start) DESC, idx LIMIT ?",
            (*media_ids, length, top_shots * 2),
        ).fetchall()
        for r in rows:
            key = (r["media_id"], int(r["idx"]))
            if key in seen_sh:
                continue
            seen_sh.add(key)
            scored_shots.append((r["media_id"], int(r["idx"]), float(r["start"]), float(r["end"]), 0.25 if query_vec is not None else 0.5))
            if len(scored_shots) >= top_shots:
                break

    candidates: list[CandidateWindow] = []
    for mid, sidx, s_start, s_end, st_score in scored_shots:
        slack = s_end - s_start - length
        if slack <= 0.05:
            starts = [s_start]
        else:
            n_win = min(max_windows_per_shot, max(1, int(slack / window_step_s) + 1))
            starts = [float(x) for x in np.linspace(s_start, s_end - length, n_win)]
        for a in starts:
            b = a + length
            q = _quality_score(con, mid, a, b)
            in_e = _edge_from_index(con, mid, a)
            out_e = _edge_from_index(con, mid, b)
            candidates.append(
                CandidateWindow(
                    media_id=mid,
                    shot_idx=sidx,
                    src_in=round(a, 3),
                    src_out=round(b, 3),
                    story_score=st_score,
                    quality_score=q,
                    in_edge=in_e,
                    out_edge=out_e,
                    note=slot.query[:60] or f"S{sidx:03d}",
                )
            )
    return candidates


def _overlaps(a: CandidateWindow, b: CandidateWindow, pad_s: float = 0.5) -> bool:
    return a.media_id == b.media_id and not (a.src_out + pad_s <= b.src_in or b.src_out + pad_s <= a.src_in)


def optimize_chain(
    slots: list[StorySlot],
    pool: list[list[CandidateWindow]],
    *,
    w_story: float = 1.0,
    w_quality: float = 0.4,
    w_cut: float = 0.55,
    repeat_penalty: float = 2.5,
) -> list[CandidateWindow]:
    """Алгоритм Витерби (DP) по всему ролику: максимум сюжета+качества минус штрафы стыков и повторов."""
    n = len(slots)
    if n == 0 or any(not p for p in pool):
        return []

    dp: list[list[float]] = []
    back: list[list[int]] = []

    base0 = [w_story * c.story_score + w_quality * c.quality_score for c in pool[0]]
    dp.append(base0)
    back.append([-1] * len(pool[0]))

    for i in range(1, n):
        cur_scores: list[float] = []
        cur_prev: list[int] = []
        contiguous = abs(slots[i].start - slots[i - 1].end) <= 0.15
        for j, cand_b in enumerate(pool[i]):
            node_val = w_story * cand_b.story_score + w_quality * cand_b.quality_score
            best_val = -1e18
            best_k = 0
            for k, cand_a in enumerate(pool[i - 1]):
                cut_pen = w_cut * pair_cost(cand_a.out_edge, cand_b.in_edge) if contiguous else 0.0
                rep_pen = repeat_penalty if _overlaps(cand_a, cand_b) else 0.0
                val = dp[i - 1][k] + node_val - cut_pen - rep_pen
                if val > best_val:
                    best_val = val
                    best_k = k
            cur_scores.append(best_val)
            cur_prev.append(best_k)
        dp.append(cur_scores)
        back.append(cur_prev)

    # Обратный проход
    idx = int(np.argmax(dp[-1]))
    chosen = [pool[-1][idx]]
    for i in range(n - 1, 0, -1):
        idx = back[i][idx]
        chosen.append(pool[i - 1][idx])
    chosen.reverse()

    # Дополнительная локальная дедупликация по более ранним слотам, если остались далёкие повторы
    used: list[CandidateWindow] = [chosen[0]]
    for i in range(1, n):
        cur = chosen[i]
        if any(_overlaps(cur, u) for u in used):
            alts = sorted(
                (c for c in pool[i] if not any(_overlaps(c, u) for u in used)),
                key=lambda c: w_story * c.story_score + w_quality * c.quality_score - w_cut * pair_cost(used[-1].out_edge, c.in_edge),
                reverse=True,
            )
            if alts:
                cur = alts[0]
        used.append(cur)
    return used


def _clear_track_preserving_file_defs(seq: ET.Element, target_track: ET.Element) -> dict[str, str]:
    """Очистить target_track, перенеся полные определения <file>, на которые ссылаются другие дорожки.

    Возвращает словарь {pathurl: file_id} уже существующих в других дорожках файлов.
    """
    saved: dict[str, ET.Element] = {}
    for f in target_track.findall(".//file"):
        fid = f.attrib.get("id")
        if fid and f.find("pathurl") is not None and fid not in saved:
            saved[fid] = copy.deepcopy(f)

    for ch in list(target_track):
        target_track.remove(ch)

    defined: set[str] = set()
    existing_paths: dict[str, str] = {}
    for f in seq.findall(".//file"):
        fid = f.attrib.get("id")
        if not fid:
            continue
        pu = f.findtext("pathurl")
        if pu is not None:
            defined.add(fid)
            existing_paths.setdefault(pu, fid)
        elif fid in saved and fid not in defined:
            full_el = saved[fid]
            f.clear()
            f.attrib["id"] = fid
            for sub in full_el:
                f.append(copy.deepcopy(sub))
            defined.add(fid)
            pu_new = f.findtext("pathurl")
            if pu_new is not None:
                existing_paths.setdefault(pu_new, fid)
    return existing_paths


def assemble_onto_xml(
    con: sqlite3.Connection,
    base_xml: str | Path,
    output_xml: str | Path,
    slots: list[StorySlot],
    media_ids: list[str] | None = None,
    *,
    query_vecs: dict[int, np.ndarray] | None = None,
    vo_media_id: str | None = None,
    polish_cuts: bool = True,
    mode: str = "auto",
    continuous_video: bool = True,
) -> dict:
    """Собрать новую видеодорожку V1 поверх аудиодорожек из base_xml и (опционально) отполировать стыки."""
    if not media_ids:
        media_ids = [r[0] for r in con.execute("SELECT id FROM media WHERE width > 0 ORDER BY updated_at DESC")]
    if not media_ids:
        raise ValueError("в индексе VOLUMED нет ни одного проиндексированного видео")

    if continuous_video:
        slots = fill_slot_gaps(slots)

    vecs = dict(query_vecs or {})
    missing_q = [(i, s.query.strip()) for i, s in enumerate(slots) if i not in vecs and s.query.strip()]
    if missing_q and con.execute("SELECT 1 FROM shot_frames LIMIT 1").fetchone():
        from .analyzers import embed
        from .vram import models

        model, processor = models.get("siglip2", embed.load_siglip)
        texts = [embed.query_text(q) for _, q in missing_q]
        encoded = embed.encode_text(model, processor, texts)
        for (i, _), v in zip(missing_q, encoded):
            vecs[i] = v

    pool = [
        find_candidates_for_slot(con, s, vecs.get(i), media_ids)
        for i, s in enumerate(slots)
    ]
    if any(not p for p in pool):
        bad = [i for i, p in enumerate(pool) if not p]
        raise ValueError(f"не найдено подходящих видео-шотов нужной длины для слотов: {bad[:5]}")

    chosen = optimize_chain(slots, pool)

    # Строим план с фиксированными record_start из слотов озвучки и пишем FCP7 XML на V1
    in_xml = Path(base_xml)
    out_xml = Path(output_xml)
    tree = ET.parse(in_xml)
    root = tree.getroot()
    seq = root.find(".//sequence")
    if seq is None:
        raise ValueError("в base_xml не найдена последовательность <sequence>")
    seq_name_el = seq.find("name")
    if seq_name_el is not None and seq_name_el.text and not seq_name_el.text.endswith("_VOLUMED"):
        seq_name_el.text = f"{seq_name_el.text}_VOLUMED"
    proj_name_el = root.find("./project/name")
    if proj_name_el is not None and proj_name_el.text and not proj_name_el.text.endswith("_VOLUMED"):
        proj_name_el.text = f"{proj_name_el.text}_VOLUMED"

    seq_tb = int(seq.findtext("./rate/timebase") or 30)
    seq_ntsc = (seq.findtext("./rate/ntsc") or "FALSE").strip().upper() == "TRUE"
    seq_fps = (seq_tb * 1000.0 / 1001.0) if seq_ntsc else float(seq_tb)

    # Убираем старую V1 (track[0]) и ставим собранную цепочку, аудио оставляем 100% нетронутым
    v_parent = seq.find("./media/video")
    if v_parent is None:
        raise ValueError("в base_xml нет <media><video>")
    tracks = v_parent.findall("track")
    v1 = tracks[0] if tracks else ET.SubElement(v_parent, "track")
    existing_paths = _clear_track_preserving_file_defs(seq, v1)

    media_rows = {
        r["id"]: r
        for r in con.execute("SELECT * FROM media")
    }
    file_map: dict[str, str] = {}
    for idx, (slot, cand) in enumerate(zip(slots, chosen), start=1):
        m = media_rows[cand.media_id]
        mp = Path(m["path"])
        pu = mp.resolve().as_uri()
        if cand.media_id not in file_map and pu in existing_paths:
            file_map[cand.media_id] = existing_paths[pu]
        st_f = int(round(slot.start * seq_fps))
        en_f = int(round(slot.end * seq_fps))
        in_f = int(round(cand.src_in * seq_fps))
        out_f = in_f + (en_f - st_f)

        ci = ET.SubElement(v1, "clipitem", id=f"volumed-story-{idx}")
        ET.SubElement(ci, "name").text = (cand.note or mp.name)[:80]
        ET.SubElement(ci, "enabled").text = "TRUE"
        ET.SubElement(ci, "duration").text = str(out_f - in_f)
        rc = ET.SubElement(ci, "rate")
        ET.SubElement(rc, "timebase").text = str(seq_tb)
        ET.SubElement(rc, "ntsc").text = "TRUE" if seq_ntsc else "FALSE"
        ET.SubElement(ci, "start").text = str(st_f)
        ET.SubElement(ci, "end").text = str(en_f)
        ET.SubElement(ci, "in").text = str(in_f)
        ET.SubElement(ci, "out").text = str(out_f)

        fid = file_map.get(cand.media_id)
        if fid is None:
            fid = f"volumed-src-{cand.media_id}"
            file_map[cand.media_id] = fid
            f_el = ET.SubElement(ci, "file", id=fid)
            ET.SubElement(f_el, "name").text = mp.name
            ET.SubElement(f_el, "pathurl").text = mp.resolve().as_uri()
            rf = ET.SubElement(f_el, "rate")
            ET.SubElement(rf, "timebase").text = str(seq_tb)
            ET.SubElement(rf, "ntsc").text = "TRUE" if seq_ntsc else "FALSE"
            ET.SubElement(f_el, "duration").text = str(max(int(round((m["duration"] or 3600) * seq_fps)), out_f + 300))
            _add_timecode(f_el, seq_tb, seq_ntsc)
            fm = ET.SubElement(f_el, "media")
            fv = ET.SubElement(fm, "video")
            fsc = ET.SubElement(fv, "samplecharacteristics")
            ET.SubElement(fsc, "width").text = str(m["width"] or 1920)
            ET.SubElement(fsc, "height").text = str(m["height"] or 1080)
        else:
            ET.SubElement(ci, "file", id=fid)

    # Гарантируем, что полное описание каждого <file id="..."> стоит на его ПЕРВОМ появлении в документе
    full_by_id: dict[str, ET.Element] = {}
    for f in seq.findall(".//file"):
        fid = f.attrib.get("id")
        if fid and f.find("pathurl") is not None and fid not in full_by_id:
            full_by_id[fid] = copy.deepcopy(f)
    seen_ids: set[str] = set()
    for f in seq.findall(".//file"):
        fid = f.attrib.get("id")
        if not fid or fid not in full_by_id:
            continue
        if fid not in seen_ids:
            seen_ids.add(fid)
            if f.find("pathurl") is None:
                f.clear()
                f.attrib["id"] = fid
                for sub in full_by_id[fid]:
                    f.append(copy.deepcopy(sub))
        elif f.find("pathurl") is not None:
            f.clear()
            f.attrib["id"] = fid

    assembled_xml = out_xml.with_name(f"{out_xml.stem}_raw.xml") if polish_cuts else out_xml
    assembled_xml.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(tree, space="  ")
    tree.write(assembled_xml, encoding="utf-8", xml_declaration=True)

    polish_summary = None
    if polish_cuts:
        spans = extract_vo_speech_spans(con, assembled_xml, vo_media_id=vo_media_id)
        rep = polish_fcp7_xml(assembled_xml, out_xml, mode=mode, video_tracks=[0], speech_spans=spans or None)
        polish_summary = rep.summary()

    return {
        "output_xml": str(out_xml),
        "slots": len(slots),
        "clips": [
            {
                "slot": i + 1,
                "record_start": round(s.start, 3),
                "record_end": round(s.end, 3),
                "media_id": c.media_id,
                "src_in": c.src_in,
                "src_out": c.src_out,
                "story_score": round(c.story_score, 3),
                "query": s.query,
            }
            for i, (s, c) in enumerate(zip(slots, chosen))
        ],
        "polish_summary": polish_summary,
    }
