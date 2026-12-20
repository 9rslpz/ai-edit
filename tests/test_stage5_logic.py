"""Ритм, громкость, движение, объекты без моделей."""

import sqlite3

import numpy as np

from aiedit import db as dbm
from aiedit import labels, queries
from aiedit.analyzers.motion import mask_transitions
from aiedit.analyzers.objects import summarize
from aiedit.analyzers.rhythm import beat_rows, rms_curve


def test_beat_rows_marks_downbeats_and_keeps_orphan_downbeats():
    rows = beat_rows(np.array([0.5, 1.0, 1.5, 2.0]), np.array([0.51, 2.0, 3.0]))
    assert rows == [(0.5, 1), (1.0, 0), (1.5, 0), (2.0, 1), (3.0, 1)]       # 0.51 -> бит 0.5; 3.0 без бита добавлен
    assert beat_rows(np.zeros(0), np.zeros(0)) == []


def test_rms_curve_levels_and_edges():
    sr = 16000
    t = np.arange(sr * 4) / sr
    loud = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    sig = np.concatenate([loud, np.zeros(sr * 2, np.float32)])                     # 4 с звука, 2 с тишины
    times, db = rms_curve(sig, sr, 0.5, 0.25)
    assert abs(db[times < 3.5].mean() - (-9.0)) < 0.1                                # синус 0.5: RMS 0.354 -> -9 дБ
    assert db[times > 4.5].max() == -100.0 and times[0] == 0.25 and abs(times[-1] - 5.75) < 1e-6
    t1, d1 = rms_curve(loud[:100], sr, 0.5, 0.25)                                    # короче окна: одно значение
    assert len(t1) == 1 and len(rms_curve(np.zeros(0, np.float32), sr, 0.5, 0.25)[0]) == 0


def test_mask_transitions_replaces_cut_frames_by_interpolation():
    times = np.arange(1, 13) * 0.25                                                  # 0.25 .. 3.0
    energy = np.full(12, 0.01)
    energy[5] = 0.9                                                                  # пик на склейке в t = 1.5
    out = mask_transitions(times, energy, [(1.5, 1.5)])
    assert out.max() < 0.02 and np.allclose(out[[0, 1, 2, 9, 10, 11]], 0.01)
    assert (mask_transitions(times, energy, []) == energy).all()                     # без границ ничего не трогаем
    out = mask_transitions(times, energy, [(0.0, 99.0)])                             # всё закрашено: медиана файла
    assert np.allclose(out, 0.01)


def _dets(*items):
    return [(l, a, c, t) for l, a, c, t in items]


def test_summarize_filters_noise_and_counts_simultaneous_objects():
    person = ("person", 0.3, 0.9)
    frames = [(0.0, _dets((*person, 1), ("person", 0.2, 0.8, 2), ("dog", 0.1, 0.4, 3))),
              (0.25, _dets((*person, 1), ("person", 0.2, 0.8, 2))),
              (0.5, _dets((*person, 1))),
              (0.75, _dets((*person, 1))),
              (1.0, _dets((*person, 1)))]
    tracks, summary, nxt = summarize(frames, shot_idx=3, next_track_id=10)
    by = {s[1]: s for s in summary}
    assert set(by) == {"person"}                                  # собака в 1 кадре из 5 с conf 0.4 это шум
    assert by["person"][2] == 2 and by["person"][4] == 5          # одновременно 2 человека, виден в 5 кадрах
    assert [(t[0], t[2], t[7]) for t in tracks] == [(10, "person", 5), (11, "person", 2)] and nxt == 12
    # короткий шот (≤3 кадров): достаточно одного кадра, но уверенность должна быть ≥ 0.5
    _, s, _ = summarize([(0.0, _dets(("cat", 0.3, 0.45, None), ("tie", 0.1, 0.7, None)))], 0, 1)
    assert [x[1] for x in s] == ["tie"]


def test_label_resolution_russian_and_english():
    assert labels.resolve_label("человек") == ["person"] and labels.resolve_label("Person") == ["person"]
    assert labels.resolve_label("собаку") == ["dog"] and labels.resolve_label("машины") == ["car"]
    assert labels.resolve_label("телефон") == ["cell phone"] and labels.resolve_label("tie") == ["tie"]
    assert labels.resolve_label("абракадабра") == [] and labels.resolve_label("  ") == []
    assert [labels.size_word(a) for a in (0.5, 0.1, 0.01)] == ["крупно", "средне", "мелко"]


def test_queries_tempo_motion_loudness_profile():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    dbm.migrate(con)
    con.execute("INSERT INTO media(id, path, hash, created_at, updated_at) VALUES ('m', 'x', 'h', 0, 0)")
    con.executemany("INSERT INTO beats VALUES ('m', ?, ?)", [(0.5 * i, int(i % 4 == 0)) for i in range(20)])
    con.executemany("INSERT INTO motion VALUES ('m', ?, ?)", [(0.25 * i, 0.01 if i < 20 else 0.1) for i in range(40)])
    con.executemany("INSERT INTO loudness VALUES ('m', ?, ?)", [(0.25 * i, -20.0) for i in range(40)])
    assert abs(queries.tempo_bpm(con, "m") - 120.0) < 1e-6                           # бит каждые 0.5 с
    assert queries.tempo_bpm(con, "нет") is None
    assert [r["time"] for r in queries.beats_in(con, "m", 1.0, 3.0, downbeats_only=True)] == [2.0]
    assert [queries.motion_word(x) for x in (None, 0.005, 0.03, 0.2)] == ["", "низкое", "среднее", "высокое"]
    p = queries.profile(con, "m", 0.0, 10.0, 2)
    assert queries.motion_word(p[0]["motion"]) == "низкое" and queries.motion_word(p[1]["motion"]) == "высокое"
    assert abs(p[0]["loudness"] + 20.0) < 1e-9 and p[0]["beats"] == 10
