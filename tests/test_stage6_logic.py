"""Этап 6 без моделей и видео: подбор моментов, привязка к ритму и паузам, проверка плана, экспорт FCP7 XML."""

import sqlite3
import xml.etree.ElementTree as ET

import numpy as np
import opentimelineio as otio
import pytest

from aiedit import db as dbm
from aiedit import scoring, snap
from aiedit.export_xml import export
from aiedit.plan import PlanError, layout, parse_plan, validate


def make_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    dbm.migrate(con)
    return con


def add_media(con, mid="m1", duration=40.0, fps=30.0, rational="30/1", size=(1920, 1080), audio=1, vfr=0, path="D:/v/клип 1.mp4"):
    con.execute("INSERT INTO media(id, path, hash, duration, fps, fps_rational, width, height, audio_tracks, is_vfr, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,0,0)",
                (mid, path, "h" + mid, duration, fps, rational, size[0], size[1], audio, vfr))


def stage(con, mid, *names):
    for n in names:
        con.execute("INSERT OR REPLACE INTO stage_cache VALUES (?,?,?,0)", (mid, n, "1"))


@pytest.fixture
def con():
    c = make_db()
    add_media(c)
    # шоты по 10 с; речь только в 0..9 и 12..18; громко и подвижно 20..25 со смехом на 22..23; чёрный кадр 30..35
    c.executemany("INSERT INTO shots VALUES ('m1', ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?)",
                  [(i, i * 10.0, i * 10.0 + 10.0, i * 300, i * 300 + 300, "start" if i == 0 else "cut", "start" if i == 0 else "both")
                   for i in range(4)])
    c.executemany("INSERT INTO loudness VALUES ('m1', ?, ?)",
                  [(0.25 * i, -10.0 if 20 <= 0.25 * i < 25 else -60.0 if 9 <= 0.25 * i < 12 else -30.0) for i in range(160)])
    c.executemany("INSERT INTO motion VALUES ('m1', ?, ?)", [(0.25 * i, 0.12 if 20 <= 0.25 * i < 25 else 0.01) for i in range(160)])
    c.executemany("INSERT INTO frame_quality VALUES ('m1', ?, ?, ?, ?)",
                  [(0.25 * i, 0.5, 5.0, 0.02 if 30 <= 0.25 * i < 35 else 0.8) for i in range(160)])
    c.execute("INSERT INTO audio_events VALUES ('m1', 22.0, 23.0, 'Laughter', 0.9)")
    c.execute("INSERT INTO shot_objects VALUES ('m1', 2, 'person', 1, 0.4, 5)")
    c.executemany("INSERT INTO speech_segments VALUES ('m1', ?, ?)", [(0.0, 9.0), (12.0, 18.0)])
    stage(c, "m1", "vad", "audio_events", "objects", "shots", "loudness")
    return c


def test_scoring_picks_the_loud_laughing_close_window_and_explains_it(con):
    cands, sig = scoring.score_highlights(con, "m1", 40.0, top_k=3, min_len=2, max_len=12)
    top = cands[0]
    assert (top.start, top.end) == (20.0, 30.0) and top.first_shot == 2
    assert {"sound", "loudness", "motion", "closeup"} <= set(top.parts) and top.parts["sound"] > 0.8
    assert "Laughter" in top.details["sound"] and "смех" not in top.explain() and "звук (Laughter 0.90)" in top.explain()
    assert abs(top.score - sum(top.parts.values())) < 0.05                       # мелкие слагаемые (<0.02) убраны из объяснения
    assert all(a.end <= b.start or b.end <= a.start or min(a.end, b.end) - max(a.start, b.start) < 3 for a, b in zip(cands, cands[1:]))
    dark = [c for c in scoring.score_highlights(con, "m1", 40.0, top_k=20)[0] if c.start >= 30]
    assert dark and all(c.parts.get("dark", 0) < -0.4 and c.score < 0 for c in dark)           # половина окна чёрная -> штраф ≈ −0.5
    assert sig.missing == [] or set(sig.missing) <= {"pause(речь не размечена)"}


def test_scoring_weights_query_and_pauses(con):
    only_penalties = {"loudness": 0, "motion": 0, "sound": 0, "closeup": 0}
    cands, _ = scoring.score_highlights(con, "m1", 40.0, weights=only_penalties, top_k=50)
    assert min(cands, key=lambda c: c.score).start >= 30                        # чёрный кадр проигрывает всем
    with pytest.raises(ValueError, match="неизвестный вес «скорость»"):
        scoring.merge_weights({"скорость": 1})
    qs = {0: 0.0, 1: 1.0, 2: 0.2, 3: 0.0}                                       # запрос лучше всего подходит шоту 1
    cands, _ = scoring.score_highlights(con, "m1", 40.0, weights={"query": 5.0}, top_k=1, query_scores=qs)
    assert cands[0].parts["query"] > 4.0 and cands[0].start < 20
    # пауза: нет речи по VAD и тише -40 дБ (9..12 с), а в речи 0..9 и музыке/шуме вне VAD штрафа нет
    sig = scoring.load_signals(con, "m1", 40.0)
    pause = sig.pen["pause"]
    assert pause[int(9.5 / scoring.GRID):int(11.5 / scoring.GRID)].min() == 1.0
    assert pause[:int(8.5 / scoring.GRID)].max() == 0.0 and pause[int(20 / scoring.GRID):int(25 / scoring.GRID)].max() == 0.0
    assert 10.5 in set(sig.boundaries)                                              # середина паузы это безопасная граница реза


def test_snap_to_beat_and_to_speech_boundary(con):
    con.executemany("INSERT INTO beats VALUES ('m1', ?, ?)", [(0.5 * i, int(i % 4 == 0)) for i in range(40)])
    s = snap.snap_to_beat(con, "m1", 1.03, 120)
    assert s.beat == 1.0 and round(s.beat_delta_ms) == -30 and s.downbeat is None and s.nearest_beat == 1.0
    s = snap.snap_to_beat(con, "m1", 2.05, 120)
    assert s.downbeat == 2.0 and s.beat == 2.0
    s = snap.snap_to_beat(con, "m1", 2.3, 50)
    assert s.beat is None and s.nearest_beat == 2.5 and round(s.nearest_delta_ms) == 200
    assert snap.snap_to_beat(con, "m1", 90.0).nearest_beat is None               # битов рядом нет

    # речь 0..9 и 12..18: паузы (9,12) и (18,40)
    r = snap.snap_to_speech_boundary(con, "m1", 7.0, 40.0)
    assert r.inside_speech and abs(r.snapped - 9.05) < 1e-9 and r.gap == (9.0, 12.0)
    r = snap.snap_to_speech_boundary(con, "m1", 10.5, 40.0)
    assert not r.inside_speech and r.snapped == 10.5 and r.delta_ms == 0
    r = snap.snap_to_speech_boundary(con, "m1", 11.99, 40.0)
    assert abs(r.snapped - 11.95) < 1e-9                                          # отступ 50 мс от слов
    r = snap.snap_to_speech_boundary(make_db(), "нет", 5.0, 10.0)                  # речи нет совсем: весь файл одна пауза
    assert r.gap == (0.0, 10.0) and r.snapped == 5.0 and not r.inside_speech


def test_parse_plan_errors_name_the_field():
    with pytest.raises(PlanError, match=r"clips\[0\]: нет поля src_out"):
        parse_plan({"clips": [{"media_id": "m1", "src_in": 1}]})
    with pytest.raises(PlanError, match=r"markers\[0\]\.time: ожидалось число"):
        parse_plan({"markers": [{"time": "скоро"}]})
    with pytest.raises(PlanError, match="нет media_id"):
        parse_plan({"clips": [{"src_in": 0, "src_out": 1}]})
    p = parse_plan({"clips": [{"media_id": "m1", "src_in": 0, "src_out": 2}, {"media_id": "m1", "src_in": 5, "src_out": 6},
                              {"media_id": "m1", "src_in": 1, "src_out": 2, "track": "v2"}]})
    layout(p)
    assert [(c.track, c.record_start) for c in p.clips] == [("V1", 0.0), ("V1", 2.0), ("V2", 0.0)]


def test_validate_errors_and_warnings(con):
    con.executemany("INSERT INTO words(media_id, chunk_idx, start, end, text, lang) VALUES ('m1', 0, ?, ?, ?, 'ru')",
                    [(4.0, 5.0, "привет"), (5.1, 5.6, "мир")])
    con.execute("UPDATE shots SET transition_in='jump' WHERE idx=2")
    add_media(con, "m2", duration=10.0, fps=25.0, rational="25/1", size=(640, 480), audio=0, vfr=1)
    bad = parse_plan({"fps": 30, "clips": [
        {"media_id": "m1", "src_in": 5.0, "src_out": 5.0}, {"media_id": "нет", "src_in": 0, "src_out": 1},
        {"media_id": "m1", "src_in": 30, "src_out": 45}, {"media_id": "m1", "src_in": 1, "src_out": 2, "track": "X1"},
        {"media_id": "m1", "src_in": 0, "src_out": 3, "record_start": 0.0, "track": "V3"},
        {"media_id": "m1", "src_in": 0, "src_out": 3, "record_start": 2.0, "track": "V3"},
        {"media_id": "m1", "src_in": 1, "src_out": 1.01}], "markers": [{"time": -1}]})
    r = validate(con, bad)
    text = r.text()
    for needle in ("src_out должен быть больше src_in", "нет в индексе", "за концом файла", "дорожка «X1»",
                   "дорожка V3: клипы накладываются", "короче одного кадра", "маркер 1: время меньше нуля"):
        assert needle in text, needle
    assert not r.ok

    ok = parse_plan({"fps": 30, "width": 1920, "height": 1080, "clips": [
        {"media_id": "m1", "src_in": 4.5, "src_out": 9.0},        # начало режет «привет»
        {"media_id": "m1", "src_in": 19.0, "src_out": 26.0},      # джамп-кат на 20 с внутри клипа
        {"media_id": "m1", "src_in": 18.5, "src_out": 21.0, "track": "V2"},   # джамп-кат на 20 с
        {"media_id": "m1", "src_in": 9.3, "src_out": 11.7, "track": "V4"},    # целиком в тишине (−60 дБ)
        {"media_id": "m2", "src_in": 0, "src_out": 3, "track": "V1", "record_start": 12.0}],
        "markers": [{"time": 1, "color": "лиловый"}]})
    r = validate(con, ok)
    text = r.text()
    assert r.ok and abs(r.duration - 15.0) < 1e-9, text
    for needle in ("режет слово «привет»", "джамп-кат на 20.00", "fps файла 25.000 не равен fps плана 30",
                   "кадр 640x480 не равен 1920x1080", "переменный fps", "цвет «лиловый» неизвестен",
                   "начинается с паузы", "заканчивается паузой", "почти тишина"):
        assert needle in text, (needle, text)
    assert ok.markers[0].color == "yellow"
    assert validate(con, parse_plan({"clips": [{"media_id": "m1", "src_in": 0, "src_out": 3}]})).ok       # чистый клип без предупреждений о словах


def test_export_fcp7_xml_roundtrip_markers_gap_audio_and_ntsc(tmp_path, con):
    add_media(con, "ntsc", duration=20.0, fps=29.97, rational="30000/1001", size=(1920, 1080), path="D:/папка с пробелами/ролик ntsc.mp4")
    plan = parse_plan({"name": "Проба VOLUMED", "fps": 29.97002997, "width": 1920, "height": 1080, "clips": [
        {"media_id": "ntsc", "src_in": 1.0, "src_out": 4.0, "note": "первый"},
        {"media_id": "ntsc", "src_in": 10.0, "src_out": 12.0, "record_start": 6.0, "audio": False, "note": "второй"}],
        "markers": [{"time": 2.0, "name": "проверить склейку", "comment": "детекторы разошлись", "color": "red"}]})
    out = export(con, plan, tmp_path / "выход" / "план")
    assert out.suffix == ".xml" and out.exists()
    xml = out.read_text(encoding="utf-8")
    root = ET.fromstring(xml)                                                    # XML корректный
    assert root.find(".//sequence/rate/ntsc").text == "TRUE" and root.find(".//sequence/rate/timebase").text == "30"
    assert "file:///D:/%D0%BF" in xml and "ntsc.mp4" in xml                      # кириллица и пробелы в путях закодированы
    marker = root.find(".//sequence/marker")
    assert marker.find("name").text == "проверить склейку" and "детекторы разошлись" in marker.find("comment").text and "red" in marker.find("comment").text

    tl = otio.adapters.read_from_file(str(out), adapter_name="fcp_xml")
    video = [t for t in tl.tracks if t.kind == otio.schema.TrackKind.Video][0]
    audio = [t for t in tl.tracks if t.kind == otio.schema.TrackKind.Audio]
    clips = [c for c in video if isinstance(c, otio.schema.Clip)]
    frame = 1001 / 30000
    assert all(abs(c.source_range.start_time.to_seconds() - t) <= frame for c, t in zip(clips, (1.0, 10.0))) and len(clips) == 2   # точность до кадра 29.97
    assert sum(isinstance(c, otio.schema.Gap) for c in video) == 1                 # зазор между клипами
    assert len(audio) == 1 and len([c for c in audio[0] if isinstance(c, otio.schema.Clip)]) == 1   # звук только у первого клипа
    assert abs(tl.duration().to_seconds() - 8.0) < 0.05                            # 6 с + 2 с
    assert [round(m.marked_range.start_time.to_seconds(), 2) for m in tl.tracks.markers] == [2.0]

    with pytest.raises(ValueError, match="не поддерживается"):
        export(con, plan, tmp_path / "x.xml", "aaf")
    with pytest.raises(ValueError, match="нет в индексе"):
        export(con, parse_plan({"clips": [{"media_id": "нет", "src_in": 0, "src_out": 1}]}), tmp_path / "y.xml")
