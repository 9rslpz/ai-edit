"""Шоты: OmniShotCut (границы, типы переходов, джамп-каты) и TransNetV2 как второе мнение.

Кадры декодируем сами (ffmpeg, исходный темп, каждый кадр), потому что встроенный декодер
OmniShotCut не закрывает stdin, а в stdio-сервере это канал MCP. Длинные файлы идут кусками
по SHOT_CHUNK_FRAMES кадров с перекрытием: в памяти один кусок.

Как OmniShotCut описывает переход (проверено на контрольном видео с известными склейками):
сам переход это отдельный сегмент с типом в intra (Dissolve, Wipes, Fade, ...) и inter=Transition_Source,
а шот после него получает inter=Transition. Жёсткая склейка: inter=Hard_Cut, джамп-кат: Sudden_Jump.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass

import numpy as np

from .. import config, models_registry, settings as settings_mod
from ..media import Media, MediaError, iter_frames, video_pts
from ..vram import models
from .base import Analyzer

log = logging.getLogger("aiedit.shots")

GENERAL, PADDING, SUDDEN_JUMP = 0, 8, 4
# intra-метки OmniShotCut (см. omnishotcut.label_correspondence) -> тип перехода в БД
TRANSITION_NAMES = {1: "dissolve", 2: "wipe", 3: "push", 4: "slide", 5: "zoom", 6: "fade", 7: "doorway"}


@dataclass
class Detection:
    n_frames: int
    ranges: list[list[int]]      # [начало, конец) сегментов OmniShotCut, в кадрах
    intra: list[int]
    inter: list[int]
    transnet: np.ndarray         # вероятность перехода после кадра i, по кадрам


@dataclass
class Shot:
    start: int                   # кадры; граница между шотами в центре перехода
    end: int
    transition_in: str           # start | cut | jump | dissolve | wipe | fade | ...
    trans: tuple[int, int] | None   # кадры перехода перед шотом [от, до)
    has_jump: bool
    edge: tuple[int, int]        # где OmniShotCut видит границу (для сверки с TransNetV2)
    agreement: str = "start"     # start | both | omni_only


def assemble(ranges, intra, inter, probs: np.ndarray, n_frames: int, thr: float, tol: int):
    """Сегменты OmniShotCut -> шоты; сверка с TransNetV2. Возвращает (шоты, расхождения).

    Расхождение: (кадр, вид, подробности), сейчас один вид transnet_only: TransNetV2 видит склейку,
    OmniShotCut нет. Обратное (omni_only) пишется в agreement шота: TransNetV2 известно слепит
    на джамп-каты и часть переходов, поэтому это не тревога.
    """
    shots: list[Shot] = []
    pending = None   # [тип, от, до] переход, ждущий следующего шота
    for (a, b), i, j in zip(ranges, intra, inter):
        if i not in (GENERAL, PADDING):
            if pending:
                pending[2] = b
            else:
                pending = [TRANSITION_NAMES.get(i, "transition"), a, b]
            continue
        jump = j == SUDDEN_JUMP
        if pending:
            kind, trans, edge = pending[0], (pending[1], pending[2]), (pending[1], pending[2])
        elif not shots:
            kind, trans, edge = "start", None, (0, 1)
        else:
            kind, trans, edge = ("jump" if jump else "cut"), None, (a, a + 1)
        shots.append(Shot(a, b, kind, trans, jump, edge))
        pending = None
    if not shots:   # всё файл оказался одним переходом или пуст
        shots.append(Shot(0, n_frames, "start", None, False, (0, 1)))
    shots[0].start = 0      # у первого шота transition_in остаётся типом перехода, если файл начинается с него
    shots[-1].end = n_frames

    # граница в центре перехода (так её режет монтажёр), без перехода: первый кадр нового шота
    for k in range(1, len(shots)):
        s = shots[k]
        c = (s.trans[0] + s.trans[1]) // 2 if s.trans else s.start
        c = min(max(c, shots[k - 1].start + 1), s.end - 1)
        shots[k - 1].end = s.start = c

    # TransNetV2: серии кадров выше порога = события, span с запасом
    above = probs[:n_frames] > thr
    events, i = [], 0
    while i < len(above):
        if above[i]:
            j = i
            while j + 1 < len(above) and above[j + 1]:
                j += 1
            events.append((i, j + 2, float(probs[i:j + 1].max())))
            i = j + 1
        else:
            i += 1

    def near(e0, e1, s0, s1):
        return e0 - tol < s1 and s0 - tol < e1

    matched = set()
    for s in shots[1:]:
        hits = [n for n, (e0, e1, _) in enumerate(events) if near(e0, e1, *s.edge)]
        s.agreement = "both" if hits else "omni_only"
        matched.update(hits)
    flags = []
    for n, (e0, e1, peak) in enumerate(events):
        if n not in matched:
            flags.append((min(e0 + 1, n_frames - 1), "transnet_only", f"TransNetV2 {peak:.2f}, OmniShotCut склейки не видит"))
    return shots, flags


class FrameClock:
    """Номер кадра -> секунды от начала файла (по pts кадров, не по fps: fps бывает переменным)."""

    def __init__(self, pts: list[float], n_frames: int, fps: float, t0: float):
        self.exact = len(pts) == n_frames
        t = np.asarray(pts, dtype=np.float64) - t0 if self.exact else np.arange(n_frames) / fps
        self.t = np.maximum(t, 0.0)
        d = np.diff(self.t)
        self.dt = float(np.median(d)) if len(d) else 1.0 / fps

    def at(self, i: int) -> float:
        return float(self.t[i]) if i < len(self.t) else float(self.t[-1] + self.dt)


def _load():
    import torch  # noqa: F401
    import omnishotcut
    from huggingface_hub import hf_hub_download
    from transnetv2_pytorch import TransNetV2

    omni = omnishotcut.load(hf_hub_download(repo_id=config.SHOT_REPO, filename=config.SHOT_CKPT))
    tn = TransNetV2(device="cuda")
    tn.eval()
    return omni._model, omni._model_args, tn


def detect(path, low_memory: bool = False) -> Detection:
    import cv2
    import torch
    from omnishotcut.engine import _run_on_numpy, assemble_ranges

    # TransNetV2 при создании включает детерминизм torch и cuDNN на весь процесс: возвращаем как было
    prev = (torch.are_deterministic_algorithms_enabled(), torch.backends.cudnn.deterministic,
            torch.backends.cudnn.benchmark)
    try:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("shots_primary")
        model, args, tn = models.get(spec.id if spec else "shots", _load, slot="shots_primary", caller="pipeline")
        w, h = args.process_width, args.process_height
        chunk = config.SHOT_CHUNK_FRAMES // (4 if low_memory else 1)
        ov = config.SHOT_CHUNK_OVERLAP
        half = ov // 2

        cuts: list[dict] = []
        probs: list[np.ndarray] = []
        total = 0
        shot_overlap = s.analysis.shot_overlap
        for first, frames, last in iter_frames(path, w, h, chunk, ov):
            n = len(frames)
            lo = first if first == 0 else first + half                  # «свои» кадры куска: [lo, hi)
            hi = first + n if last else first + n - (ov - half)
            total = first + n

            ranges, intra, inter = _run_on_numpy(frames, model, args, shot_overlap)
            for (a, _), i1, i2 in zip(ranges[1:], intra[1:], inter[1:]):   # первый сегмент куска искусственный
                if lo < first + a <= hi:
                    cuts.append({"pos": first + a, "intra_label": i1, "inter_label": i2})

            small = np.stack([cv2.resize(f, (48, 27), interpolation=cv2.INTER_AREA) for f in frames])
            single, _ = tn.predict_frames(torch.from_numpy(small).to(tn.device), quiet=True)
            probs.append(single.numpy()[lo - first:hi - first])
        if total == 0:
            raise MediaError("не удалось прочитать ни одного кадра видео")
        ranges, intra, inter = assemble_ranges(cuts, total)
        return Detection(total, ranges, intra, inter, np.concatenate(probs))
    finally:
        torch.use_deterministic_algorithms(prev[0])
        torch.backends.cudnn.deterministic, torch.backends.cudnn.benchmark = prev[1], prev[2]


class Shots(Analyzer):
    name = "shots"
    version = "1"
    needs_vram_mb = 800

    def cache_version(self, media: Media) -> str:
        s = settings_mod.get_settings()
        p = models_registry.active_spec("shots_primary")
        sec = models_registry.active_spec("shots_secondary")
        return f"{self.version}:{p.cache_fingerprint if p else 'omni'}:{sec.cache_fingerprint if sec else 'tn'}:{s.analysis.shot_threshold}:{config.AGREE_TOL_FRAMES}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        s = settings_mod.get_settings()
        probe = json.loads(db.execute("SELECT probe_json FROM media WHERE id=?", (media.id,)).fetchone()[0])
        video = next(st for st in probe["streams"] if st["codec_type"] == "video"
                     and not st.get("disposition", {}).get("attached_pic"))
        t0 = float(probe["format"].get("start_time") or 0.0)

        det = detect(media.path, low_memory)
        clock = FrameClock(video_pts(media.path, video["index"]), det.n_frames, media.fps, t0)
        if not clock.exact:
            log.warning("%s: кадров декодировано %d, pts %s: время по fps", media.id, det.n_frames, "не совпали")
        shots, flags = assemble(det.ranges, det.intra, det.inter, det.transnet, det.n_frames,
                                s.analysis.shot_threshold, config.AGREE_TOL_FRAMES)

        rows = []
        for idx, s in enumerate(shots):
            tr = (clock.at(s.trans[0]), clock.at(s.trans[1])) if s.trans else (None, None)
            rows.append((media.id, idx, clock.at(s.start), clock.at(s.end), s.start, s.end, s.transition_in,
                         tr[0], tr[1], int(s.has_jump), s.agreement))
        flag_rows = [(media.id, clock.at(f), f, kind, detail) for f, kind, detail in flags]
        if not clock.exact:
            flag_rows.append((media.id, 0.0, 0, "timing", "число кадров не совпало с pts, время шотов по fps"))
        with db:
            db.execute("DELETE FROM shots WHERE media_id=?", (media.id,))
            db.execute("DELETE FROM shot_flags WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO shots(media_id, idx, start, end, start_frame, end_frame, transition_in, "
                           "trans_start, trans_end, has_jump, agreement) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.executemany("INSERT INTO shot_flags(media_id, time, frame, kind, detail) VALUES (?,?,?,?,?)", flag_rows)
