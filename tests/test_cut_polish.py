"""Тесты вектора оптического потока и полировки видео-стыков FCP7 XML (без моделей и видео-скачиваний)."""

import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import cv2
import numpy as np
import opentimelineio as otio

from aiedit import db as dbm
from aiedit import queries, service
from aiedit.analyzers.motion import compute_flow
from aiedit.cut_polish import EdgeMetrics, choose_best_slip, pair_cost, polish_fcp7_xml


def _make_textured_frame(seed: int = 42, size: tuple[int, int] = (128, 96)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 220, size=(size[1] // 4, size[0] // 4), dtype=np.uint8)
    return cv2.resize(base, size, interpolation=cv2.INTER_LINEAR)


def test_compute_flow_direction_and_static():
    f1 = _make_textured_frame(1, (96, 96))
    # Сдвиг содержимого вправо на +4 пикселя (камера панорамирует влево)
    M_right = np.float32([[1, 0, 4], [0, 1, 0]])
    f_right = cv2.warpAffine(f1, M_right, (96, 96), borderMode=cv2.BORDER_REFLECT)
    vx, vy, zoom = compute_flow(f1, f_right)
    assert vx > 0.02 and abs(vy) < 0.015
    assert queries.flow_direction_word(vx, vy, zoom) == "влево"

    # Статика
    vx0, vy0, z0 = compute_flow(f1, f1)
    assert abs(vx0) < 1e-4 and abs(vy0) < 1e-4 and abs(z0) < 1e-4
    assert queries.flow_direction_word(vx0, vy0, z0) == "статика"


def test_db_migration_v9_and_flow_queries():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    dbm.migrate(con)
    con.execute("INSERT INTO media(id, path, hash, created_at, updated_at) VALUES ('m1', 'x.mp4', 'h1', 0, 0)")
    con.executemany(
        "INSERT INTO motion_flow(media_id, time, vx, vy, zoom) VALUES ('m1', ?, ?, ?, ?)",
        [(0.25 * i, -0.02, 0.0, 0.0) for i in range(8)],
    )
    fl = queries.flow_mean(con, "m1", 0.0, 2.0)
    assert fl is not None and fl[0] < -0.015
    assert queries.flow_direction_word(*fl) == "вправо"


def test_pair_cost_and_choose_best_slip_respects_cuts():
    tail_a = EdgeMetrics(vx=0.04, vy=0.0, zoom=0.0, luma=0.30, contrast=0.12, sharp=4.5)
    # delta=0: противоположное движение и яркость выше -> большой штраф
    # delta=2: совпадает движение и свет -> минимум
    # delta=4: идеально, но заблокирован внутренним cut'ом
    cands = {
        0: EdgeMetrics(vx=-0.04, vy=0.0, zoom=0.0, luma=0.80, contrast=0.12, sharp=4.5),
        1: EdgeMetrics(vx=0.01, vy=0.02, zoom=0.0, luma=0.45, contrast=0.12, sharp=4.5),
        2: EdgeMetrics(vx=0.038, vy=0.0, zoom=0.0, luma=0.31, contrast=0.12, sharp=4.5),
        4: EdgeMetrics(vx=0.04, vy=0.0, zoom=0.0, luma=0.30, contrast=0.12, sharp=4.5),
    }
    assert pair_cost(tail_a, cands[2]) < pair_cost(tail_a, cands[0])
    delta, before, after = choose_best_slip(tail_a, cands, blocked_deltas={4})
    assert delta == 2 and after < before


def _write_pan_video(path: Path, direction: int, brightness: int, n_frames: int = 45, fps: int = 30) -> None:
    """Создать синтетический mp4 со сдвигом фона влево/вправо и заданной яркостью."""
    w, h = 160, 90
    big = _make_textured_frame(7 + direction, (w + 160, h))
    big = np.clip(big.astype(np.int16) + brightness, 10, 245).astype(np.uint8)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    vw = cv2.VideoWriter(str(path), fourcc, float(fps), (w, h))
    try:
        for i in range(n_frames):
            # direction=+1 -> контент едет вправо (x0 уменьшается); direction=-1 -> влево
            if direction >= 0:
                x0 = max(0, 120 - i * 2)
            else:
                x0 = min(160, i * 2)
            gray = big[:, x0 : x0 + w]
            bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
            vw.write(bgr)
    finally:
        vw.release()


def test_polish_fcp7_xml_preserves_audio_and_slot_bounds(tmp_path: Path):
    vid_a = tmp_path / "clip_a.mp4"
    vid_b = tmp_path / "clip_b.mp4"
    _write_pan_video(vid_a, direction=1, brightness=-40, n_frames=45, fps=30)
    # В clip_b первые 10 кадров едут в другую сторону/другая яркость, но в тесте проверим оба режима
    _write_pan_video(vid_b, direction=-1, brightness=50, n_frames=60, fps=30)

    xml_in = tmp_path / "seq.xml"
    xml_in.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="4">
  <sequence id="seq-1">
    <name>TestVO</name>
    <duration>60</duration>
    <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
    <media>
      <video>
        <format><samplecharacteristics><width>160</width><height>90</height></samplecharacteristics></format>
        <track>
          <clipitem id="v1">
            <name>clip_a</name>
            <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>0</start><end>30</end><in>0</in><out>30</out>
            <file id="file-a">
              <name>clip_a.mp4</name>
              <pathurl>{vid_a.resolve().as_uri()}</pathurl>
              <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
              <duration>45</duration>
            </file>
          </clipitem>
          <clipitem id="v2">
            <name>clip_b</name>
            <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>30</start><end>60</end><in>10</in><out>40</out>
            <file id="file-b">
              <name>clip_b.mp4</name>
              <pathurl>{vid_b.resolve().as_uri()}</pathurl>
              <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
              <duration>60</duration>
            </file>
          </clipitem>
        </track>
      </video>
      <audio>
        <track>
          <clipitem id="vo-1">
            <name>VO1(AA).wav</name>
            <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>0</start><end>28</end><in>0</in><out>28</out>
            <file id="file-vo">
              <name>VO1(AA).wav</name>
              <pathurl>{(tmp_path / "VO1(AA).wav").resolve().as_uri()}</pathurl>
              <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
              <duration>60</duration>
            </file>
          </clipitem>
          <clipitem id="vo-2">
            <name>VO1(AA).wav</name>
            <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>32</start><end>60</end><in>32</in><out>60</out>
            <file id="file-vo"/>
          </clipitem>
        </track>
      </audio>
    </media>
  </sequence>
</xmeml>
""",
        encoding="utf-8",
    )

    out_xml = tmp_path / "seq_out.xml"
    res = service.polish_xml(xml_in, out_xml, mode="auto", max_slip_s=0.3, freeze_frames=6, freeze_threshold=0.2)
    assert res["cuts_checked"] == 1
    assert res["frozen"] == 1
    assert Path(out_xml).is_file()

    tree = ET.parse(out_xml)
    root = tree.getroot()
    # Аудиодорожка озвучки осталась абсолютно нетронутой!
    vo1 = root.find(".//audio/track/clipitem[@id='vo-1']")
    vo2 = root.find(".//audio/track/clipitem[@id='vo-2']")
    assert (vo1.findtext("start"), vo1.findtext("end"), vo1.findtext("in"), vo1.findtext("out")) == ("0", "28", "0", "28")
    assert (vo2.findtext("start"), vo2.findtext("end"), vo2.findtext("in"), vo2.findtext("out")) == ("32", "60", "32", "60")

    # Видеослоты покрывают ровно [0, 30] и [30, 60] без сдвигов
    vclips = root.findall("./sequence/media/video/track/clipitem")
    spans = [(int(c.findtext("start")), int(c.findtext("end"))) for c in vclips]
    assert spans == [(0, 30), (30, 36), (36, 60)]
    hold_png = Path(res["changes"][0]["hold_path"])
    assert hold_png.is_file()

    # OpenTimelineIO спокойно читает итоговый XML обратно
    tl = otio.adapters.read_from_file(str(out_xml), adapter_name="fcp_xml")
    assert abs(tl.duration().to_seconds() - 2.0) < 0.05


def test_polish_fcp7_xml_slip_aligns_matching_motion(tmp_path: Path):
    """Если в клипе B через 6 кадров движение начинает совпадать с A, slip находит этот сдвиг."""
    vid_a = tmp_path / "a.mp4"
    vid_b = tmp_path / "b.mp4"
    _write_pan_video(vid_a, direction=1, brightness=0, n_frames=30, fps=30)

    # В clip_b первые 6 кадров едут в -1 (влево), затем 34 кадра едут в +1 (вправо, как clip_a)
    w, h = 160, 90
    big = _make_textured_frame(11, (w + 200, h))
    vw = cv2.VideoWriter(str(vid_b), cv2.VideoWriter_fourcc(*"mp4v"), 30.0, (w, h))
    try:
        x = 100
        for i in range(45):
            if i < 6:
                x += 2      # контент едет влево (противоположно A)
            else:
                x -= 2      # контент едет вправо (совпадает с A)
            x_c = max(0, min(200, x))
            bgr = cv2.cvtColor(big[:, x_c : x_c + w], cv2.COLOR_GRAY2BGR)
            vw.write(bgr)
    finally:
        vw.release()

    xml_in = tmp_path / "slip.xml"
    xml_in.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="4">
  <sequence id="s1">
    <name>SlipTest</name>
    <duration>40</duration>
    <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
    <media>
      <video>
        <format><samplecharacteristics><width>160</width><height>90</height></samplecharacteristics></format>
        <track>
          <clipitem id="v1">
            <name>a</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>0</start><end>20</end><in>0</in><out>20</out>
            <file id="fa"><name>a.mp4</name><pathurl>{vid_a.resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>30</duration></file>
          </clipitem>
          <clipitem id="v2">
            <name>b</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>20</start><end>40</end><in>2</in><out>22</out>
            <file id="fb"><name>b.mp4</name><pathurl>{vid_b.resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>45</duration></file>
          </clipitem>
        </track>
      </video>
    </media>
  </sequence>
</xmeml>
""",
        encoding="utf-8",
    )
    rep = polish_fcp7_xml(xml_in, tmp_path / "slip_out.xml", mode="slip", max_slip_s=0.4)
    assert rep.cuts_checked == 1
    assert rep.slipped == 1 and rep.frozen == 0
    ch = rep.changes[0]
    assert ch.slip_frames >= 4
    assert ch.cost_after < ch.cost_before


def test_speech_spans_block_freeze_mid_sentence_and_attach_vo_text(tmp_path: Path):
    from aiedit.cut_polish import SpeechSpan

    vid_a = tmp_path / "a.mp4"
    vid_b = tmp_path / "b.mp4"
    _write_pan_video(vid_a, direction=1, brightness=-40, n_frames=35, fps=30)
    _write_pan_video(vid_b, direction=-1, brightness=50, n_frames=40, fps=30)

    xml_in = tmp_path / "vo_ctx.xml"
    xml_in.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="4">
  <sequence id="s1">
    <name>SpeechTest</name>
    <duration>60</duration>
    <rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
    <media>
      <video>
        <format><samplecharacteristics><width>160</width><height>90</height></samplecharacteristics></format>
        <track>
          <clipitem id="v1">
            <name>a</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>0</start><end>30</end><in>0</in><out>30</out>
            <file id="fa"><name>a.mp4</name><pathurl>{vid_a.resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>35</duration></file>
          </clipitem>
          <clipitem id="v2">
            <name>b</name><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate>
            <start>30</start><end>60</end><in>0</in><out>30</out>
            <file id="fb"><name>b.mp4</name><pathurl>{vid_b.resolve().as_uri()}</pathurl><rate><timebase>30</timebase><ntsc>FALSE</ntsc></rate><duration>40</duration></file>
          </clipitem>
        </track>
      </video>
    </media>
  </sequence>
</xmeml>
""",
        encoding="utf-8",
    )
    # Стык в t=1.0 с попадает ровно внутрь фразы (0.2..1.8) -> freeze запрещён в режиме auto
    spans = [SpeechSpan(0.2, 1.8, "продолжаем идти по коридору")]
    rep = polish_fcp7_xml(xml_in, tmp_path / "vo_out.xml", mode="auto", freeze_threshold=0.1, speech_spans=spans)
    assert rep.frozen == 0
    assert not rep.changes[0].speech_safe
    assert "коридору" in rep.changes[0].vo_before and "коридору" in rep.changes[0].vo_after


