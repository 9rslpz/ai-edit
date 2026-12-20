"""Шоты без моделей: сборка из сырых меток OmniShotCut, сверка с TransNetV2, часы кадров, нарезка потока кадров."""

import subprocess

import numpy as np

from aiedit import config
from aiedit.analyzers.shots import FrameClock, assemble
from aiedit.media import iter_frames

# Сырой ответ OmniShotCut на контрольное видео (tests/control_video.py), как его вернула модель
RANGES = [[0, 148], [148, 180], [180, 191], [191, 331], [331, 360], [360, 481], [481, 510], [510, 641],
          [641, 658], [658, 819], [819, 999]]
INTRA = [0, 0, 6, 0, 1, 0, 6, 0, 2, 0, 0]
INTER = [0, 1, 2, 3, 2, 3, 2, 3, 2, 3, 1]


def tn_probs(extra=()):
    p = np.zeros(999, np.float32)
    for i, v in {147: .93, 179: .96, 344: .7, 345: .7, 482: .55, 498: .63, 499: .63, **dict(extra)}.items():
        p[i] = v
    return p


def run(probs, ranges=RANGES, intra=INTRA, inter=INTER, n=999):
    return assemble(ranges, intra, inter, probs, n, thr=0.5, tol=3)


def test_transitions_become_boundaries_at_their_centre():
    shots, flags = run(tn_probs())
    assert [(s.start, s.end) for s in shots] == [(0, 148), (148, 185), (185, 345), (345, 495), (495, 649),
                                                  (649, 819), (819, 999)]
    assert [s.transition_in for s in shots] == ["start", "cut", "fade", "dissolve", "fade", "wipe", "cut"]
    assert shots[3].trans == (331, 360) and shots[1].trans is None
    assert flags == []
    # шоты покрывают файл без дыр и наложений
    assert all(a.end == b.start for a, b in zip(shots, shots[1:])) and shots[-1].end == 999


def test_agreement_marks_what_transnet_missed():
    shots, _ = run(tn_probs())
    assert [s.agreement for s in shots] == ["start", "both", "both", "both", "both", "omni_only", "omni_only"]


def test_transnet_only_event_is_flagged_not_added():
    shots, flags = run(tn_probs({600: 0.8}))
    assert len(shots) == 7                      # шоты не меняем, только помечаем
    assert flags == [(601, "transnet_only", "TransNetV2 0.80, OmniShotCut склейки не видит")]


def test_sudden_jump_and_leading_transition_and_single_shot():
    shots, _ = assemble([[0, 50], [50, 100]], [0, 0], [0, 4], np.zeros(100, np.float32), 100, .5, 3)
    assert shots[1].transition_in == "jump" and shots[1].has_jump and not shots[0].has_jump
    # файл начинается с проявления: переход приписан первому шоту, граница не сдвигается
    shots, _ = assemble([[0, 10], [10, 100]], [6, 0], [0, 3], np.zeros(100, np.float32), 100, .5, 3)
    assert len(shots) == 1 and shots[0].transition_in == "fade" and shots[0].trans == (0, 10) and shots[0].start == 0
    # ни одной границы
    shots, flags = assemble([[0, 100]], [0], [0], np.zeros(100, np.float32), 100, .5, 3)
    assert len(shots) == 1 and shots[0].transition_in == "start" and flags == []


def test_frame_clock_uses_pts_and_falls_back_to_fps():
    pts = [0.0, 0.0333, 0.0667, 0.2, 0.2333]            # переменный fps: после третьего кадра пропуск
    c = FrameClock(pts, 5, 30, t0=0.0)
    assert c.exact and c.at(3) == 0.2 and abs(c.at(5) - (0.2333 + c.dt)) < 1e-9
    assert abs(FrameClock([x + 1.0 for x in pts], 5, 30, t0=1.0).at(3) - 0.2) < 1e-9   # смещение контейнера вычтено
    c = FrameClock(pts, 6, 30, t0=0.0)                  # кадров больше, чем pts: время по fps
    assert not c.exact and abs(c.at(3) - 0.1) < 1e-9


def test_iter_frames_chunks_overlap_and_match_a_single_pass(tmp_path):
    clip = tmp_path / "папка с пробелами" / "тест.mp4"
    clip.parent.mkdir()
    subprocess.run([config.FFMPEG, "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x120:rate=30:duration=11", "-pix_fmt", "yuv420p", str(clip)],
                   check=True, stdin=subprocess.DEVNULL)                                  # 330 кадров
    (first, full, last), = list(iter_frames(clip, 64, 48, 1000, 20))
    assert first == 0 and len(full) == 330 and last

    got = list(iter_frames(clip, 64, 48, 100, 20))                                        # шаг 80
    assert [g[0] for g in got] == [0, 80, 160, 240] and [g[2] for g in got] == [False, False, False, True]
    assert len(got[-1][1]) == 90                                                          # хвост: 240..329
    for f, frames, _ in got:
        assert np.array_equal(frames, full[f:f + len(frames)])

    # число кадров кратно шагу: последний кусок всё равно помечен последним, пустого куска нет
    got = list(iter_frames(clip, 64, 48, 170, 10))                                        # шаг 160: 0, 160(170 кадров), 320
    assert [g[2] for g in got].count(True) == 1 and got[-1][2] and got[-1][0] + len(got[-1][1]) == 330
