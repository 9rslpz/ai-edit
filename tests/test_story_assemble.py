"""Тесты глобального сборщика таймлайна под озвучку (без моделей и скачиваний)."""

import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np
import opentimelineio as otio

from aiedit import db as dbm
from aiedit import service
from aiedit.cut_polish import EdgeMetrics, SpeechSpan
from aiedit.story_assemble import CandidateWindow, StorySlot, build_vo_slots, fill_slot_gaps, optimize_chain


def test_build_vo_slots_groups_short_phrases():
    spans = [
        SpeechSpan(0.0, 0.8, "Привет,"),
        SpeechSpan(0.9, 1.8, "идем дальше."),
        SpeechSpan(3.0, 6.2, "Здесь большой диалог про игру."),
    ]
    slots = build_vo_slots(spans, min_slot_s=2.0, max_slot_s=6.0, merge_gap_s=0.4)
    assert len(slots) == 2
    assert (slots[0].start, slots[0].end) == (0.0, 1.8)
    assert slots[0].text == "Привет, идем дальше."
    assert (slots[1].start, slots[1].end) == (3.0, 6.2)


def test_build_vo_slots_splits_long_span_and_fills_gaps():
    long_span = [SpeechSpan(0.0, 9.6, "Первая часть истории, а потом вторая длинная часть сюжета без паузы.")]
    split = build_vo_slots(long_span, min_slot_s=1.8, max_slot_s=4.5)
    assert len(split) == 3
    assert all(s.length <= 5.0 for s in split)
    assert abs(split[0].start - 0.0) < 1e-6 and abs(split[-1].end - 9.6) < 1e-6

    gapped = [
        StorySlot(0.0, 2.0, "кадр один", "climb canyon"),
        StorySlot(2.033, 4.033, "кадр полтора", "ropes"),
        StorySlot(4.000, 5.2, "кадр два", "ropes"),
        StorySlot(11.0, 13.0, "финал", "village"),
    ]
    filled = fill_slot_gaps(gapped, max_extend_gap_s=2.0, max_extended_len_s=5.0, bridge_max_len_s=3.0)
    assert filled[0].end == 2.033  # 1-кадровая дыра закрыта
    assert filled[1].end == 4.000  # 1-кадровый нахлёст выровнен без перекрытия
    assert filled[-1].start == 11.0
    # Вся дорожка [0..13] без чёрных дыр и нахлёстов
    for a, b in zip(filled, filled[1:]):
        assert abs(a.end - b.start) < 1e-6


def test_optimize_chain_picks_matching_flow_across_far_sources_and_avoids_repeats():
    slots = [
        StorySlot(0.0, 2.0, "сцена 1"),
        StorySlot(2.0, 4.0, "сцена 2"),
    ]
    # В слоте 0 камера едет влево (vx=+0.05), яркость 0.4
    c0 = CandidateWindow("m1", 0, 10.0, 12.0, 0.9, 0.8, EdgeMetrics(0.05, 0, 0, 0.4, 0.1, 4.0), EdgeMetrics(0.05, 0, 0, 0.4, 0.1, 4.0))
    # В слоте 1: кандидат A имеет чуть выше сюжет (0.92), но едет ВПРАВО (vx=-0.05) и яркость 0.9 (плохой стык!)
    # Кандидат B (из другого далёкого файла m2) имеет сюжет 0.88, но идеально едет ВЛЕВО (vx=+0.05) и яркость 0.41!
    c1_bad_cut = CandidateWindow("m1", 1, 20.0, 22.0, 0.92, 0.8, EdgeMetrics(-0.05, 0, 0, 0.9, 0.1, 4.0), EdgeMetrics(-0.05, 0, 0, 0.9, 0.1, 4.0))
    c1_good_cut = CandidateWindow("m2", 5, 140.0, 142.0, 0.88, 0.8, EdgeMetrics(0.05, 0, 0, 0.41, 0.1, 4.0), EdgeMetrics(0.05, 0, 0, 0.41, 0.1, 4.0))

    chosen = optimize_chain(slots, [[c0], [c1_bad_cut, c1_good_cut]], w_story=1.0, w_cut=1.0)
    assert chosen[1].media_id == "m2" and chosen[1].src_in == 140.0

    # Проверка антиповтора: если оба слота предлагают один и тот же кусок, второй заменяется на альтернативу
    c1_dup = CandidateWindow("m1", 0, 10.0, 12.0, 0.99, 0.9, EdgeMetrics(0.05, 0, 0, 0.4, 0.1, 4.0), EdgeMetrics(0.05, 0, 0, 0.4, 0.1, 4.0))
    chosen2 = optimize_chain(slots, [[c0], [c1_dup, c1_good_cut]])
    assert chosen2[1].media_id == "m2"


def _make_solid_pan(path: Path, brightness: int, direction: int, n_frames: int = 120) -> None:
    rng = np.random.default_rng(10 + direction)
    w, h = 160, 90
    big = cv2.resize(rng.integers(30, 220, size=(h // 4, (w + 300) // 4), dtype=np.uint8), (w + 300, h))
    big = np.clip(big.astype(np.int16) + brightness, 10, 245).astype(np.uint8)
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30.0, (w, h))
    try:
        for i in range(n_frames):
            x0 = max(0, min(300, 150 - i * direction * 2))
            vw.write(cv2.cvtColor(big[:, x0 : x0 + w], cv2.COLOR_GRAY2BGR))
    finally:
        vw.release()


def test_assemble_story_preserves_vo_audio_and_builds_valid_xml(tmp_path: Path):
    v1 = tmp_path / "far_gameplay_1.mp4"
    v2 = tmp_path / "far_gameplay_2.mp4"
    _make_solid_pan(v1, brightness=0, direction=1, n_frames=120)
    _make_solid_pan(v2, brightness=0, direction=1, n_frames=120)

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    dbm.migrate(con)
    for mid, p in (("m_vid1", v1), ("m_vid2", v2)):
        con.execute(
            "INSERT INTO media(id, path, hash, duration, fps, fps_rational, width, height, audio_tracks, is_vfr, created_at, updated_at) "
            "VALUES (?,?,?,4.0,30.0,'30/1',160,90,0,0,0,0)",
            (mid, str(p), "h" + mid),
        )
        con.execute("INSERT INTO shots VALUES (?, 0, 0.0, 4.0, 0, 120, 'start', NULL, NULL, 0, 'start')", (mid,))
        con.executemany(
            "INSERT INTO motion_flow VALUES (?, ?, 0.03, 0.0, 0.0)",
            [(mid, 0.25 * i) for i in range(16)],
        )
        con.executemany(
            "INSERT INTO frame_quality VALUES (?, ?, 0.5, 4.0, 0.8)",
            [(mid, 0.25 * i) for i in range(16)],
        )

    base_xml = tmp_path / "base_vo.xml"
    base_xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="4">
  <project>
    <name>StoryTest</name>
    <children>
      <sequence id="seq-1">
        <name>StoryTest</name>
        <duration>120</duration>
        <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
        <media>
          <video>
            <format><samplecharacteristics><width>160</width><height>90</height></samplecharacteristics></format>
            <track>
              <clipitem id="old-v1">
                <name>old</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
                <start>0</start><end>30</end><in>0</in><out>30</out>
                <file id="f-shared"><name>far_gameplay_1.mp4</name><pathurl>{v1.resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>120</duration><media><video/></media></file>
              </clipitem>
            </track>
            <track>
              <clipitem id="v2-keep">
                <name>keep</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
                <start>10</start><end>40</end><in>0</in><out>30</out>
                <file id="f-shared"/>
              </clipitem>
            </track>
          </video>
          <audio>
            <track>
              <clipitem id="vo-a">
                <name>VO.wav</name>
                <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
                <start>0</start><end>58</end><in>0</in><out>58</out>
                <file id="f-vo"><name>VO.wav</name><pathurl>{(tmp_path / "VO.wav").resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>120</duration><media><audio/></media></file>
              </clipitem>
              <clipitem id="vo-b">
                <name>VO.wav</name>
                <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
                <start>62</start><end>120</end><in>62</in><out>120</out>
                <file id="f-vo"/>
              </clipitem>
            </track>
          </audio>
        </media>
      </sequence>
    </children>
  </project>
</xmeml>
""",
        encoding="utf-8",
    )

    out_xml = tmp_path / "assembled.xml"
    slots = [
        {"start": 0.0, "end": 2.0, "text": "начало", "query": ""},
        {"start": 2.0, "end": 4.0, "text": "продолжение", "query": ""},
    ]
    res = service.assemble_story(con, base_xml, out_xml, slots_data=slots, media_ids=["m_vid1", "m_vid2"], polish_cuts=True)
    assert res["slots"] == 2
    assert Path(out_xml).is_file()

    root = ET.parse(out_xml).getroot()
    vo_a = root.find(".//audio/track/clipitem[@id='vo-a']")
    vo_b = root.find(".//audio/track/clipitem[@id='vo-b']")
    assert (vo_a.findtext("start"), vo_a.findtext("end")) == ("0", "58")
    assert (vo_b.findtext("start"), vo_b.findtext("end")) == ("62", "120")

    # Проверяем, что заглушка f-shared на V2 не осиротела после замены V1 и полное описание идёт первым
    seen_first: set[str] = set()
    for f in root.findall(".//file"):
        fid = f.attrib.get("id")
        assert fid
        if fid not in seen_first:
            assert f.find("pathurl") is not None
            seen_first.add(fid)

    tl = otio.adapters.read_from_file(str(out_xml), adapter_name="fcp_xml")
    assert abs(tl.duration().to_seconds() - 4.0) < 0.05
