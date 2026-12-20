"""Распознавание речи.

Речь по VAD собирается в куски до ~25 с (границы на паузах). У каждого куска язык
определяет Whisper base на CPU; русские куски распознаёт GigaAM, остальные Parakeet.
Таймкоды токенов из модели собираются в слова и сдвигаются к началу файла.
"""

import math
import re
import sqlite3
from dataclasses import dataclass

import numpy as np

from .. import config, models_registry, settings as settings_mod
from ..media import Media, read_audio16k
from ..vram import models
from .base import Analyzer

SR = config.AUDIO_SR
_PUNCT_ONLY = re.compile(r"^\W+$")


@dataclass
class Chunk:
    start: float      # границы речи по VAD
    end: float
    a: float = 0.0    # границы вырезанного аудио (с полями)
    b: float = 0.0


def make_chunks(segs: list[tuple[float, float]], max_s: float, pad: float, duration: float) -> list[Chunk]:
    chunks: list[Chunk] = []
    for s, e in segs:
        if chunks and e - chunks[-1].start <= max_s:
            chunks[-1].end = e
        else:
            chunks.append(Chunk(s, e))
    # поля вокруг речи, но не дальше середины паузы до соседа
    for i, c in enumerate(chunks):
        left = (chunks[i - 1].end + c.start) / 2 if i else 0.0
        right = (c.end + chunks[i + 1].start) / 2 if i + 1 < len(chunks) else duration
        c.a, c.b = max(c.start - pad, left), min(c.end + pad, right)
    return chunks


def tokens_to_words(tokens: list[str], times: list[float], logprobs: list[float] | None,
                    offset: float, frame: float, limit: float) -> list[tuple[float, float, str, float | None]]:
    """Токены (слово начинается с пробела, пунктуация липнет к предыдущему) -> (start, end, text, conf)."""
    groups: list[list[int]] = []
    space_before = False  # модель иногда выдаёт пробел отдельным токеном
    for i, t in enumerate(tokens):
        if not t.strip():
            space_before = True
            continue
        starts_word = (t.startswith(" ") or space_before) and not _PUNCT_ONLY.match(t.strip())
        space_before = False
        if starts_word or not groups:
            groups.append([i])
        else:
            groups[-1].append(i)
    words = []
    for n, g in enumerate(groups):
        start = offset + times[g[0]]
        end = offset + times[g[-1]] + frame
        if n + 1 < len(groups):
            end = min(end, offset + times[groups[n + 1][0]])
        end = max(min(end, limit), start + 0.01)
        conf = math.exp(sum(logprobs[i] for i in g) / len(g)) if logprobs else None
        words.append((round(start, 3), round(end, 3), "".join(tokens[i] for i in g).strip(), conf))
    return words


def extend_word_ends(rows: list[list], segs: list[tuple[float, float]], max_tail: float = 0.6) -> None:
    """Метка токена ставится в момент его выдачи моделью, а не в конце звучания, поэтому концы слов
    получаются ранними. Продлеваем конец до начала следующего слова, но не дальше конца речи по VAD
    и не больше чем на max_tail. rows: [media_id, chunk_idx, start, end, text, ...], по возрастанию start.
    """
    j = 0
    for k, w in enumerate(rows):
        start, end = w[2], w[3]
        while j + 1 < len(segs) and segs[j + 1][0] <= start:
            j += 1
        seg_end = segs[j][1] if segs and segs[j][0] <= start else end
        next_start = rows[k + 1][2] if k + 1 < len(rows) else float("inf")
        w[3] = round(max(end, min(next_start, seg_end, end + max_tail)), 3)


def fill_languages(detected: list[tuple[str, float] | None]) -> list[tuple[str, float | None]]:
    """Неуверенным и коротким кускам язык ближайшего уверенного соседа, иначе язык по умолчанию."""
    sure = [(i, d) for i, d in enumerate(detected) if d and d[1] >= config.LANGID_MIN_PROB]
    out = []
    for i, d in enumerate(detected):
        if d and d[1] >= config.LANGID_MIN_PROB:
            out.append(d)
        elif sure:
            out.append((min(sure, key=lambda x: abs(x[0] - i))[1][0], d[1] if d else None))
        else:
            out.append((config.ASR_DEFAULT_LANG, d[1] if d else None))
    return out


class Asr(Analyzer):
    name = "asr"
    version = "2"
    needs_vram_mb = 3000
    depends_on = ["vad"]

    def cache_version(self, media: Media) -> str:
        ru = models_registry.active_spec("asr_ru")
        other = models_registry.active_spec("asr_other")
        lid = models_registry.active_spec("langid")
        return f"{self.version}:{media.language}:{ru.cache_fingerprint if ru else 'ru'}:{other.cache_fingerprint if other else 'other'}:{lid.cache_fingerprint if lid else 'lid'}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.audio_tracks else "в файле нет аудио"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        audio = read_audio16k(media.dir)
        segs = db.execute("SELECT start, end FROM speech_segments WHERE media_id=? ORDER BY start",
                          (media.id,)).fetchall()
        chunks = make_chunks([tuple(s) for s in segs], config.ASR_CHUNK_MAX_S, config.ASR_PAD_S,
                             len(audio) / SR)
        waves = [audio[int(c.a * SR):int(c.b * SR)] for c in chunks]
        langs = self._languages(media.language, waves)

        s = settings_mod.get_settings()
        results = {}
        batch = 1 if low_memory else s.analysis.asr_batch
        for key, slot_name in (("ru", "asr_ru"), ("other", "asr_other")):
            spec = models_registry.active_spec(slot_name)
            name = spec.source if spec else config.ASR_MODELS[key]
            quant = spec.quant if (spec and spec.quant and spec.quant != "fp32") else config.ASR_QUANTIZATION
            idx = [i for i, (lang, _) in enumerate(langs) if (lang == "ru") == (key == "ru")]
            if not idx:
                continue
            model_key = spec.id if spec else name
            model = models.get(
                model_key,
                lambda name=name, quant=quant, prov=s.analysis.onnx_providers: self._load(name, quant, prov),
                slot=slot_name,
                caller="pipeline",
            )
            for k in range(0, len(idx), batch):
                part = idx[k:k + batch]
                for i, r in zip(part, model.recognize([waves[i] for i in part], sample_rate=SR)):
                    results[i] = (name, r)

        rows_chunks, rows_words = [], []
        for i, c in enumerate(chunks):
            name, r = results[i]
            lang, prob = langs[i]
            rows_chunks.append((media.id, i, c.start, c.end, lang, prob, name, r.text.strip()))
            frame = config.ASR_FRAME_S[name]
            for w in tokens_to_words(r.tokens or [], r.timestamps or [], r.logprobs, c.a, frame, c.b):
                rows_words.append([media.id, i, *w[:3], lang, w[3]])
        extend_word_ends(rows_words, [tuple(s) for s in segs])
        with db:
            db.execute("DELETE FROM asr_chunks WHERE media_id=?", (media.id,))
            db.execute("DELETE FROM words WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO asr_chunks(media_id, idx, start, end, lang, lang_prob, model, text) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows_chunks)
            db.executemany("INSERT INTO words(media_id, chunk_idx, start, end, text, lang, confidence) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?)", rows_words)

    @staticmethod
    def _load(name: str, quantization: str | None = None, providers: list[str] | None = None):
        import onnx_asr
        import onnxruntime as ort
        import torch  # noqa: F401  onnxruntime берёт CUDA/cuDNN DLL из torch

        ort.set_default_logger_severity(3)  # без предупреждений про Memcpy-узлы, они безвредны
        return onnx_asr.load_model(
            name,
            quantization=quantization if quantization is not None else config.ASR_QUANTIZATION,
            providers=providers or config.ONNX_PROVIDERS,
        ).with_timestamps()

    @staticmethod
    def _languages(setting: str, waves: list[np.ndarray]) -> list[tuple[str, float | None]]:
        if setting != "auto":
            return [(setting, None)] * len(waves)
        from faster_whisper import WhisperModel

        lid_spec = models_registry.active_spec("langid")
        lid_model = lid_spec.source if lid_spec else config.LANGID_MODEL
        wm = models.get(
            lid_spec.id if lid_spec else "whisper-langid",
            lambda: WhisperModel(lid_model, device="cpu", compute_type="int8"),
            slot="langid",
            caller="pipeline",
        )
        detected: list[tuple[str, float] | None] = []
        for w in waves:
            if len(w) < config.LANGID_MIN_S * SR:
                detected.append(None)
                continue
            _, _, probs = wm.detect_language(audio=w)
            if config.LANGID_CANDIDATES:
                probs = [(l, p) for l, p in probs if l in config.LANGID_CANDIDATES]
            total = sum(p for _, p in probs) or 1.0
            lang, p = max(probs, key=lambda x: x[1])
            detected.append((lang, p / total))
        return fill_languages(detected)
