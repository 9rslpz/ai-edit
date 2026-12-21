"""Смысл кадров: эмбеддинги SigLIP 2 для 1-3 кадров каждого шота (в длинных шотах по кадру на 2 с).

Кадры берём из прокси (360p, 4 кадра/с): для поиска по смыслу этого хватает, а исходник второй раз
декодировать не нужно. Векторы лежат в data/<media_id>/embeddings.npy (float16, L2-нормированные),
какой строке какой шот и момент: таблица shot_frames.
"""

import math
import sqlite3

import numpy as np

from .. import config, models_registry, semantic, settings as settings_mod
from ..media import Media, frames_at
from ..vram import models
from .base import Analyzer

MAX_FRAMES_PER_SHOT = 3600


def frame_times(start: float, end: float) -> list[float]:
    """Моменты кадров шота: короткий (<1 с) один в середине, средний (<4 с) на 15/50/85%,
    длинный — по кадру каждые ~1,5 с (чтобы не терять короткие действия на длинных планах)."""
    d = end - start
    if d < 1.0:
        fr = [0.5]
    elif d < 4.0:
        fr = [0.15, 0.5, 0.85]
    else:
        n = min(math.ceil(d / 2.0), MAX_FRAMES_PER_SHOT)
        fr = [(i + 0.5) / n for i in range(n)]
    return [start + f * d for f in fr]


def load_siglip():
    import torch
    from transformers import AutoModel, AutoProcessor

    spec = models_registry.active_spec("embed")
    repo = spec.source if spec else config.SIGLIP_REPO
    model = AutoModel.from_pretrained(repo, dtype=torch.float16).to("cuda").eval()
    return model, AutoProcessor.from_pretrained(repo)


def _features(out):
    """get_*_features в разных версиях transformers отдаёт тензор или объект с pooler_output."""
    import torch

    return out if isinstance(out, torch.Tensor) else out.pooler_output


def encode_images(model, processor, images: list[np.ndarray]) -> np.ndarray:
    """RGB-кадры -> L2-нормированные векторы float16 [n, d]."""
    import torch

    inputs = processor(images=images, return_tensors="pt")
    with torch.inference_mode():
        f = _features(model.get_image_features(pixel_values=inputs["pixel_values"].to("cuda", torch.float16)))
        f = f / f.norm(dim=-1, keepdim=True)
    return f.cpu().numpy().astype(np.float16)


def query_text(query: str) -> str:
    """Запрос -> текст для модели. Для нерусских запросов шаблон из рекомендаций авторов SigLIP 2
    (на размеченных примерах: верный шот в топ-3 в 9 из 9 против 8 из 9 без шаблона); русские запросы
    шаблон не улучшает, их отдаём как есть."""
    q = query.strip()
    if any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in q):
        return q
    return f"This is a photo of {q.rstrip('.')}."


def encode_text(model, processor, texts: list[str]) -> np.ndarray:
    """Запросы -> L2-нормированные векторы float32 [n, d]. SigLIP 2 обучали на тексте в нижнем регистре,
    длина ровно 64 токена с паддингом."""
    import torch

    inputs = processor(text=[t.lower() for t in texts], padding="max_length", max_length=64, truncation=True,
                       return_tensors="pt")
    with torch.inference_mode():
        f = _features(model.get_text_features(input_ids=inputs["input_ids"].to("cuda")))
        f = f / f.norm(dim=-1, keepdim=True)
    return f.float().cpu().numpy()


class Embed(Analyzer):
    name = "embed"
    version = "2"
    needs_vram_mb = 2500
    depends_on = ["proxy", "shots"]

    def cache_version(self, media: Media) -> str:
        spec = models_registry.active_spec("embed")
        fp = spec.cache_fingerprint if spec else config.SIGLIP_REPO
        return f"{self.version}:{fp}"

    def skip_reason(self, media: Media) -> str | None:
        return None if media.width else "в файле нет видео"

    def run(self, media: Media, db: sqlite3.Connection, low_memory: bool = False) -> None:
        s = settings_mod.get_settings()
        spec = models_registry.active_spec("embed")
        space_id = spec.space_id if spec and spec.space_id else "siglip2-so400m-384"
        shots = db.execute("SELECT idx, start, end FROM shots WHERE media_id=? ORDER BY idx", (media.id,)).fetchall()
        plan = [(sh["idx"], t) for sh in shots for t in frame_times(sh["start"], sh["end"])]
        model, processor = models.get(spec.id if spec else "siglip2", load_siglip, slot="embed", caller="pipeline")
        batch = 2 if low_memory else s.analysis.embed_batch_size

        vecs: list[np.ndarray] = []
        pending: list[np.ndarray] = []
        for _, frame in frames_at(media.dir / "proxy.mp4", [t for _, t in plan]):
            pending.append(frame)
            if len(pending) == batch:
                vecs.append(encode_images(model, processor, pending))
                pending = []
        if pending:
            vecs.append(encode_images(model, processor, pending))
        matrix = np.concatenate(vecs)
        if len(matrix) != len(plan):
            raise RuntimeError(f"кадров прочитано {len(matrix)}, ожидалось {len(plan)}")

        out = semantic.embeddings_path(media.id, space_id=space_id, for_write=True)
        tmp = out.with_suffix(".part.npy")
        np.save(tmp, matrix)
        tmp.replace(out)
        # для обратной совместимости со старым кодом при базовой модели
        if space_id == "siglip2-so400m-384":
            legacy = media.dir / "embeddings.npy"
            if not legacy.exists():
                legacy_tmp = legacy.with_name("embeddings.part.npy")
                np.save(legacy_tmp, matrix)
                legacy_tmp.replace(legacy)
        semantic.clear_cache(media.id)
        with db:
            db.execute("DELETE FROM shot_frames WHERE media_id=?", (media.id,))
            db.executemany("INSERT INTO shot_frames(media_id, shot_idx, time, row) VALUES (?,?,?,?)",
                           [(media.id, idx, t, row) for row, (idx, t) in enumerate(plan)])
