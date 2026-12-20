"""Смысл кадров и звук без моделей: выбор кадров шота, окна и слияние событий CED, русские названия, ранжирование."""

import sqlite3
import subprocess

import numpy as np

from aiedit import config, semantic, sound
from aiedit import db as dbm
from aiedit.analyzers.audio_events import merge_events, window_starts
from aiedit.analyzers.embed import MAX_FRAMES_PER_SHOT, frame_times, query_text
from aiedit.media import frames_at


def test_frame_times_by_shot_length():
    assert frame_times(10.0, 10.5) == [10.25]                                   # короткий: середина
    t = frame_times(0.0, 2.0)                                                   # средний: 15/50/85%
    assert [round(x, 3) for x in t] == [0.3, 1.0, 1.7]
    t = frame_times(100.0, 110.0)                                               # длинный: по кадру на 2 с
    assert len(t) == 5 and abs(t[0] - 101.0) < 1e-9 and abs(t[-1] - 109.0) < 1e-9
    assert len(frame_times(0.0, 10_000.0)) == MAX_FRAMES_PER_SHOT


def test_window_starts_cover_the_tail():
    sr = 16000
    assert window_starts(sr, 2 * sr, sr // 2) == [0]                            # короче окна
    s = window_starts(10 * sr, 2 * sr, sr // 2)
    assert s[0] == 0 and s[-1] + 2 * sr == 10 * sr and s == sorted(set(s))
    s = window_starts(int(10.3 * sr), 2 * sr, sr // 2)                          # хвост не кратен шагу
    assert s[-1] == int(10.3 * sr) - 2 * sr and s[-2] + 2 * sr < int(10.3 * sr)


def test_merge_events_joins_adjacent_windows_and_splits_on_gaps():
    w = [(0.0, 2.0, {1: 0.6}), (0.5, 2.5, {1: 0.9, 2: 0.4}), (1.0, 3.0, {1: 0.7}),
         (1.5, 3.5, {}), (2.0, 4.0, {}), (2.5, 4.5, {1: 0.5}), (3.0, 5.0, {1: 0.55})]
    ev = merge_events(w, hop=0.5)
    assert ev == [(0.0, 3.0, 1, 0.9), (0.5, 2.5, 2, 0.4), (2.5, 5.0, 1, 0.55)]


def test_resolve_russian_and_english_sound_queries():
    labels = ["Speech", "Music", "Laughter", "Baby laughter", "Belly laugh", "Applause", "Clapping", "Dog", "Bark",
              "Gunshot", "Crying", "Siren", "Cat", "Cattle", "Caterwaul", "Inside", "Inside", "Pop music"]
    assert sound.resolve("смех", labels) == ["Laughter", "Baby laughter", "Belly laugh"]
    assert sound.resolve("Смеха", labels) == ["Laughter", "Baby laughter", "Belly laugh"]
    assert sound.resolve("собака", labels) == ["Dog", "Bark"]
    assert sound.resolve("аплодисменты", labels) == ["Applause", "Clapping"]
    assert sound.resolve("выстрелы", labels) == ["Gunshot"]
    assert sound.resolve("кошка", labels) == ["Cat"]                         # не «Cattle» и не «Caterwaul»
    assert sound.resolve("music", labels) == ["Music"] and sound.resolve("SIREN", labels) == ["Siren"]   # точное имя класса первым
    assert sound.resolve("музыка", labels) == ["Music", "Pop music"]                                  # русское слово: все музыкальные классы
    assert sound.resolve("inside", labels) == ["Inside"]                     # дубль класса отдаётся один раз
    assert sound.resolve("абракадабра", labels) == [] and sound.resolve("  ", labels) == []
    assert sound.card_name("Laughter") == "смех" and sound.card_name("Hammer") == "hammer"


def test_search_ranks_shots_by_best_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(semantic, "media_dir", lambda mid: tmp_path)
    semantic._cache.clear()
    e = np.eye(8, dtype=np.float32)
    # шот 0: кадры e0, e1; шот 1: e2; шот 2: e3, e4 (e4 ближе к запросу)
    m = e[[0, 1, 2, 3, 4]].astype(np.float16)
    np.save(tmp_path / "embeddings.npy", m)
    con = sqlite3.connect(":memory:")
    dbm.migrate(con)
    con.execute("INSERT INTO media(id, path, hash, created_at, updated_at) VALUES ('m1', 'x', 'h', 0, 0)")
    con.executemany("INSERT INTO shot_frames VALUES ('m1', ?, ?, ?)",
                    [(0, 1.0, 0), (0, 2.0, 1), (1, 5.0, 2), (2, 8.0, 3), (2, 9.0, 4)])
    q = (0.2 * e[3] + 0.9 * e[4]) / np.linalg.norm(0.2 * e[3] + 0.9 * e[4])
    hits = semantic.search(con, q.astype(np.float32), "m1", 3)
    assert len(hits) == 3 and sorted(h.shot_idx for h in hits) == [0, 1, 2]       # каждый шот один раз
    assert hits[0].shot_idx == 2 and hits[0].time == 9.0 and 0.9 < hits[0].cos < 1.0   # лучший кадр шота, не первый
    assert len(semantic.search(con, q.astype(np.float32), None, 2)) == 2          # по всем файлам
    assert semantic.search(con, q.astype(np.float32), "нет-такого", 5) == []
    # индекс и файл разошлись: пропускаем, а не отдаём чужие номера
    con.execute("DELETE FROM shot_frames WHERE row=4")
    assert semantic.search(con, q.astype(np.float32), "m1", 5) == []


def test_query_text_template_only_for_non_russian_queries():
    assert query_text("black screen") == "This is a photo of black screen."
    assert query_text("  a dog. ") == "This is a photo of a dog."
    assert query_text("чёрный экран") == "чёрный экран" and query_text("Человек in a suit") == "Человек in a suit"


def test_frames_at_picks_nearest_frame_and_clamps_to_the_end(tmp_path):
    clip = tmp_path / "клип с пробелами.mp4"
    # кадр k залит серым Y = 16 + 10k при 4 кадрах/с, 20 кадров
    subprocess.run([config.FFMPEG, "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=64x48:r=4:d=5,geq=lum='16+N*10':cb=128:cr=128", "-pix_fmt", "yuv420p",
                    "-c:v", "libx264", "-crf", "5", str(clip)], check=True, stdin=subprocess.DEVNULL)
    times = [0.0, 0.3, 0.4, 1.0, 99.0]
    got = {i: round(float(f.mean()) / 11.64) for i, f in frames_at(clip, times)}
    assert got == {0: 0, 1: 1, 2: 2, 3: 4, 4: 19}, got                         # 0.3 с -> кадр 1; 0.4 с -> кадр 2; хвост -> последний
