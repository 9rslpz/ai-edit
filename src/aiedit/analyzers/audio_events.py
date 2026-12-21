"""События в звуке: CED (AudioSet, 527 классов) через ONNX, без trust_remote_code.

Окна AUDIO_WIN_S с шагом AUDIO_HOP_S; из каждого окна берём классы с вероятностью выше порога (не больше
AUDIO_TOP_K), подряд идущие окна одного класса склеиваем в событие, prob = максимум.
"""

import json
import sqlite3

import numpy as np

from .. import config, models_registry, settings as settings_mod
from ..media import Media, read_audio16k
from ..vram import models
from .base import Analyzer

SR = config.AUDIO_SR


def load_ced():
    import onnxruntime as ort
    import torch  # noqa: F401  onnxruntime берёт CUDA/cuDNN DLL из torch
    from huggingface_hub import hf_hub_download

    s = settings_mod.get_settings()
    providers = s.analysis.onnx_providers or ["CUDAExecutionProvider", "CPUExecutionProvider"]
    cfg = json.load(open(hf_hub_download(config.CED_REPO, "config.json"), encoding="utf-8"))
    labels = [cfg["id2label"][str(i)] for i in range(len(cfg["id2label"]))]
    onnx_path = hf_hub_download(config.CED_REPO, "model.onnx")
    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    try:
        sess = ort.InferenceSession(onnx_path, sess_options=opts, providers=providers)
    except Exception:
        # Автоматический fallback на CPU, если CUDA недоступен или не хватает VRAM
        sess = ort.InferenceSession(onnx_path, sess_options=opts, providers=["CPUExecutionProvider"])
    return sess, labels


def window_starts(n_samples: int, win: int, hop: int) -> list[int]:
    """Начала окон; хвост короче окна добирается окном, прижатым к концу файла."""
    if n_samples <= win:
        return [0]
    starts = list(range(0, n_samples - win + 1, hop))
    if starts[-1] + win < n_samples:
        starts.append(n_samples - win)
    return starts


def probs(sess, batch: np.ndarray) -> np.ndarray:
    """[b, samples] float32 -> вероятности классов [b, 527]."""
    out = sess.run(None, {sess.get_inputs()[0].name: batch})[0]
    return 1.0 / (1.0 + np.exp(-out)) if (out.min() < 0 or out.max() > 1) else out


def merge_events(window_hits: list[tuple[float, float, dict[int, float]]], hop: float) -> list[tuple[float, float, int, float]]:
    """[(начало окна, конец окна, {класс: вероятность})] -> [(начало, конец, класс, макс. вероятность)]."""
    open_: dict[int, list] = {}
    done = []
    for start, end, hits in window_hits:
        for cls in [c for c in open_ if c not in hits]:
            done.append(open_.pop(cls))
        for cls, p in hits.items():
            ev = open_.get(cls)
            if ev is not None and start <= ev[1] + hop * 0.5 + 1e-9:
                ev[1], ev[3] = end, max(ev[3], p)
            else:
                if ev is not None:
                    done.append(ev)
                open_[cls] = [start, end, cls, p]
    done += open_.values()
    return sorted((tuple(e) for e in done), key=lambda e: (e[0], e[2]))


class AudioEvents(Analyzer):
    name = "audio_events"
    version = "1"
    depends_on = ["audio16k"]

    def cache_version(self, media: Media) -> str:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("audio_events")
        fp = spec.cache_fingerprint if spec else "ced-base"
        return f"{self.version}:{fp}:{s.analysis.audio_event_conf}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("audio_events")
        audio = read_audio16k(media.dir)
        sess, labels = models.get(spec.id if spec else "ced", load_ced, slot="audio_events", caller="pipeline")
        win, hop = int(config.AUDIO_WIN_S * SR), int(config.AUDIO_HOP_S * SR)
        if len(audio) < win:                                    # короче окна: дополняем тишиной
            audio = np.pad(audio, (0, win - len(audio)))
        starts = window_starts(len(audio), win, hop)

        min_prob = s.analysis.audio_event_conf
        window_hits = []
        bs = 8 if low_memory else 32
        for i in range(0, len(starts), bs):
            part = starts[i:i + bs]
            p = probs(sess, np.stack([audio[st:st + win] for st in part]))
            for st, row in zip(part, p):
                top = np.argsort(row)[::-1][:config.AUDIO_TOP_K]
                hits = {int(c): float(row[c]) for c in top if row[c] >= min_prob}
                window_hits.append((st / SR, st / SR + config.AUDIO_WIN_S, hits))
        events = merge_events(window_hits, config.AUDIO_HOP_S)
        with db:
            db.execute("DELETE FROM audio_events WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO audio_events(media_id, start, end, label, prob) VALUES (?,?,?,?,?)",
                           [(media.id, round(a, 3), round(min(b, len(audio) / SR), 3), labels[c], round(p, 4))
                            for a, b, c, p in events])
