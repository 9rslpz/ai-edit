"""Этап 6 на настоящих клипах через MCP: подбор моментов, привязки, кадры, проверка плана, экспорт XML."""

import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import opentimelineio as otio


def test_score_highlights_explains_and_follows_query_and_weights(indexed):
    c = indexed.c
    text = indexed.text("score_highlights", media_id=c, top_k=5)
    lines = [l for l in text.splitlines() if l.startswith("#")]
    assert len(lines) == 5 and all("счёт" in l and "=" in l for l in lines)
    scores = [float(re.search(r"счёт ([+-][\d.]+)", l)[1]) for l in lines]
    assert scores == sorted(scores, reverse=True)
    spans = [tuple(map(float, re.search(r"#\d+ ([\d.]+)–([\d.]+)", l).groups())) for l in lines]
    assert all(min(a[1], b[1]) - max(a[0], b[0]) < 0.3 * min(a[1] - a[0], b[1] - b[0]) for i, a in enumerate(spans) for b in spans[i + 1:])
    assert all(2.0 <= e - s <= 12.0 + 1e-6 for s, e in spans)
    # быстрый монтаж с музыкой: лучшие моменты там, где движение и громкость высокие, а не вступление с речью
    assert "движение" in lines[0] and "громкость" in lines[0]

    q = indexed.text("score_highlights", media_id=c, query="two people walking on a street", top_k=3)
    assert "сходство с запросом" in q and "по запросу «two people walking on a street»" in q
    w = indexed.text("score_highlights", media_id=c, top_k=2, weights={"motion": 0, "loudness": 3})
    assert "движение" not in w.splitlines()[1] and "громкость +" in w.splitlines()[1]
    err_text, err, _ = indexed.call("score_highlights", media_id=c, weights={"скорость": 1})
    assert err and "неизвестный вес" in err_text and "motion" in err_text
    assert indexed.call("score_highlights", media_id=c, top_k=0)[1]
    assert indexed.call("score_highlights", media_id="mнетtakogo")[1]


def test_snap_tools(indexed):
    c, b = indexed.c, indexed.b
    near = indexed.text("snap_to_beat", media_id=c, time=2.7)
    assert "бит 2.720" in near and "+20 мс" in near
    far = indexed.text("snap_to_beat", media_id=c, time=3.0, tolerance_ms=50)
    assert "бита нет; ближайший 2.720" in far
    assert "ритмичной музыки" in indexed.text("snap_to_beat", media_id=b, time=5.0)

    inside = indexed.text("snap_to_speech_boundary", media_id=b, time=2.0)
    assert "падает на речь" in inside and "безопасная точка" in inside
    pause = indexed.text("snap_to_speech_boundary", media_id=b, time=27.0)
    assert "уже в паузе" in pause
    assert "нет речи" in indexed.text("snap_to_speech_boundary", media_id=indexed.a, time=3.0)


def test_extract_frames_returns_images_and_caches(indexed):
    c = indexed.c
    text, err, images = indexed.call("extract_frames", media_id=c, times=[1.0, 9.37, 16.9], max_side=256)
    assert not err and images == 3
    paths = [Path(m) for m in re.findall(r"с: (.+\.jpg)", text)]
    assert len(paths) == 3 and all(p.exists() and p.stat().st_size > 100 for p in paths)
    assert paths[1].stat().st_size > 3000 > paths[2].stat().st_size                        # живой кадр больше чёрного (16.9 с)
    assert all(p.is_relative_to(indexed.data_dir) for p in paths)                       # кадры лежат в data/<id>/frames
    mtimes = [p.stat().st_mtime_ns for p in paths]
    t0 = time.time()
    again, _, _ = indexed.call("extract_frames", media_id=c, times=[1.0, 9.37, 16.9], max_side=256)
    assert again == text and [p.stat().st_mtime_ns for p in paths] == mtimes and time.time() - t0 < 5   # из кеша
    assert indexed.call("extract_frames", media_id=c, times=[])[1]
    assert indexed.call("extract_frames", media_id=c, times=[1.0] * 13)[1]
    assert "16 до 1600" in indexed.call("extract_frames", media_id=c, times=[1.0], max_side=8)[0]
    # время за концом файла берётся с запасом до последнего кадра, а не падает
    assert indexed.call("extract_frames", media_id=c, times=[999.0], max_side=64)[2] == 1


def test_validate_and_export_plan(indexed):
    c, b = indexed.c, indexed.b
    plan = {"name": "демо плана", "fps": 30, "width": 1920, "height": 1080,
            "clips": [{"media_id": c, "src_in": 6.17, "src_out": 8.5, "note": "быстрый монтаж"},
                      {"media_id": b, "src_in": 26.9, "src_out": 27.4, "audio": False}],
            "markers": [{"time": 2.0, "name": "проверить склейку", "comment": "детекторы разошлись", "color": "red"}]}
    report = indexed.text("validate_plan", plan=plan)
    assert report.startswith("план корректен") and "внутри клипа джамп-кат на 7.90" in report and "режет слово" in report

    broken = indexed.text("validate_plan", plan={"clips": [{"media_id": c, "src_in": 5, "src_out": 5},
                                                           {"media_id": c, "src_in": 0, "src_out": 40}]})
    assert broken.startswith("ошибок: 2") and "src_out за концом файла (17.37 с)" in broken
    text, err, _ = indexed.call("validate_plan", plan={"clips": [{"media_id": c, "src_in": 1}]})
    assert err and "clips[0]: нет поля src_out" in text

    done = indexed.text("export_timeline", plan=plan, path="демо.xml")
    out = Path(re.search(r"записано: (.+\.xml)", done)[1])
    assert out.parent == indexed.export_dir and out.name == "демо.xml" and "File > Import" in done   # без папки: в папку экспорта
    root = ET.parse(out).getroot()
    assert root.find(".//sequence/marker/name").text == "проверить склейку"
    tl = otio.adapters.read_from_file(str(out), adapter_name="fcp_xml")
    clips = [x for t in tl.tracks if t.kind == otio.schema.TrackKind.Video for x in t if isinstance(x, otio.schema.Clip)]
    assert [round(x.source_range.start_time.to_seconds(), 1) for x in clips] == [6.2, 26.9]       # ±кадр от 6.17
    assert len([t for t in tl.tracks if t.kind == otio.schema.TrackKind.Audio][0]) == 1             # звук только у первого клипа

    bad_text, bad, _ = indexed.call("export_timeline", plan={"clips": [{"media_id": c, "src_in": 5, "src_out": 5}]})
    assert bad and "XML не записан" in bad_text and not (indexed.export_dir / "VOLUMED.xml").exists()
    assert indexed.call("export_timeline", plan=plan, format="aaf")[1]
