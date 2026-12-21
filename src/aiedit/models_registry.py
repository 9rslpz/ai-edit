"""Единый реестр моделей VOLUMED: реальные установленные веса + альтернативы + пресеты.

Содержит описание всех слотов:
    vad, langid, asr_ru, asr_other, shots_primary, shots_secondary,
    embed, audio_events, beats, objects, llm

Пользователь может добавлять свои модели (например, скачанные GGUF) в data/custom_models.json.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from . import settings as settings_mod

log = logging.getLogger("aiedit.models_registry")

SlotName = Literal[
    "vad",
    "langid",
    "asr_ru",
    "asr_other",
    "shots_primary",
    "shots_secondary",
    "embed",
    "audio_events",
    "beats",
    "objects",
    "llm",
]


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    slot: SlotName
    label: str
    label_en: str = ""
    backend: Literal["silero", "onnx_asr", "faster_whisper", "omnishotcut", "transnetv2", "transformers", "onnx", "beat_this", "ultralytics", "llama_server", "openai_http"]
    kind: Literal["index", "online"] = "index"
    source: str                      # HF repo_id, имя модели onnx_asr или путь к весам
    storage_tier: Literal["nvme_d", "hdd_f", "builtin", "remote"] = "nvme_d"
    disk_gb: float = 0.0
    vram_gb: float = 0.0
    default_device: Literal["cuda", "cpu"] = "cuda"
    quant: str | None = None
    space_id: str | None = None      # только для embed (пространство векторов)
    presets: list[Literal["eco", "balanced", "quality"]] = Field(default_factory=list)
    cache_fingerprint: str
    notes: str = ""
    notes_en: str = ""
    stage: str | None = None         # стадия pipeline, связанная со слотом


# ---------- Реальный стек VOLUMED + безопасные альтернативы ----------

BUILTIN_MODELS: list[ModelSpec] = [
    # VAD
    ModelSpec(
        id="silero-vad",
        slot="vad",
        label="Silero VAD 6",
        backend="silero",
        kind="index",
        source="silero-vad",
        storage_tier="builtin",
        disk_gb=0.01,
        vram_gb=0.0,
        default_device="cpu",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="silero-vad:6",
        notes="Встроенный, очень быстрый, CPU.",
        stage="vad",
    ),
    # LangID
    ModelSpec(
        id="whisper-tiny-langid",
        slot="langid",
        label="Whisper tiny (определение языка)",
        backend="faster_whisper",
        kind="index",
        source="tiny",
        storage_tier="nvme_d",
        disk_gb=0.08,
        vram_gb=0.0,
        default_device="cpu",
        quant="int8",
        presets=["eco"],
        cache_fingerprint="whisper-langid:tiny",
        notes="Быстрее, но чуть слабее на коротких фразах.",
        stage="asr",
    ),
    ModelSpec(
        id="whisper-base-langid",
        slot="langid",
        label="Whisper base (определение языка)",
        backend="faster_whisper",
        kind="index",
        source="base",
        storage_tier="nvme_d",
        disk_gb=0.15,
        vram_gb=0.0,
        default_device="cpu",
        quant="int8",
        presets=["balanced", "quality"],
        cache_fingerprint="whisper-langid:base",
        notes="Установлен по умолчанию (CPU, int8).",
        stage="asr",
    ),
    # ASR RU
    ModelSpec(
        id="gigaam-v3-e2e-rnnt",
        slot="asr_ru",
        label="GigaAM-v3 E2E RNN-T (русский)",
        backend="onnx_asr",
        kind="index",
        source="gigaam-v3-e2e-rnnt",
        storage_tier="nvme_d",
        disk_gb=0.9,
        vram_gb=2.4,
        default_device="cuda",
        quant="fp32",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="gigaam-v3-e2e-rnnt:fp32",
        notes="Лучший локальный ASR для русского языка (установлен).",
        stage="asr",
    ),
    ModelSpec(
        id="gigaam-v3-e2e-rnnt-int8",
        slot="asr_ru",
        label="GigaAM-v3 E2E RNN-T (int8)",
        backend="onnx_asr",
        kind="index",
        source="gigaam-v3-e2e-rnnt",
        storage_tier="nvme_d",
        disk_gb=0.3,
        vram_gb=1.2,
        default_device="cuda",
        quant="int8",
        presets=[],
        cache_fingerprint="gigaam-v3-e2e-rnnt:int8",
        notes="Экономнее по памяти, но часть узлов ONNX может уходить на CPU.",
        stage="asr",
    ),
    # ASR Other
    ModelSpec(
        id="nemo-parakeet-tdt-0.6b-v3",
        slot="asr_other",
        label="Parakeet TDT 0.6B v3 (EN + EU)",
        backend="onnx_asr",
        kind="index",
        source="nemo-parakeet-tdt-0.6b-v3",
        storage_tier="nvme_d",
        disk_gb=2.4,
        vram_gb=2.8,
        default_device="cuda",
        quant="fp32",
        presets=["balanced", "quality"],
        cache_fingerprint="nemo-parakeet-tdt-0.6b-v3:fp32",
        notes="Установлен по умолчанию: английский и 25 европейских языков.",
        stage="asr",
    ),
    ModelSpec(
        id="nemo-parakeet-tdt-0.6b-v3-int8",
        slot="asr_other",
        label="Parakeet TDT 0.6B v3 (int8)",
        backend="onnx_asr",
        kind="index",
        source="nemo-parakeet-tdt-0.6b-v3",
        storage_tier="nvme_d",
        disk_gb=0.7,
        vram_gb=1.4,
        default_device="cuda",
        quant="int8",
        presets=["eco"],
        cache_fingerprint="nemo-parakeet-tdt-0.6b-v3:int8",
        notes="Меньше VRAM и диска.",
        stage="asr",
    ),
    # Shots
    ModelSpec(
        id="omnishotcut-v1.5",
        slot="shots_primary",
        label="OmniShotCut v1.5",
        backend="omnishotcut",
        kind="index",
        source="uva-cv-lab/OmniShotCut_v1.5",
        storage_tier="nvme_d",
        disk_gb=0.45,
        vram_gb=1.6,
        default_device="cuda",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="omnishotcut:v1.5",
        notes="Границы шотов, типы переходов и джамп-каты (установлен).",
        stage="shots",
    ),
    ModelSpec(
        id="transnetv2",
        slot="shots_secondary",
        label="TransNetV2 (второе мнение)",
        backend="transnetv2",
        kind="index",
        source="transnetv2-pytorch",
        storage_tier="builtin",
        disk_gb=0.05,
        vram_gb=0.6,
        default_device="cuda",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="transnetv2:1.0.5",
        notes="Встроен в пакет, подтверждает жёсткие склейки.",
        stage="shots",
    ),
    # Embed (SigLIP 2)
    ModelSpec(
        id="siglip2-so400m-384",
        slot="embed",
        label="SigLIP 2 SO400M (384, fp16)",
        backend="transformers",
        kind="index",
        source="google/siglip2-so400m-patch14-384",
        storage_tier="nvme_d",
        disk_gb=4.2,
        vram_gb=2.5,
        default_device="cuda",
        quant="fp16",
        space_id="siglip2-so400m-384",
        presets=["balanced", "quality"],
        cache_fingerprint="siglip2-so400m-384:fp16",
        notes="Многоязычный поиск кадров (установлен).",
        stage="embed",
    ),
    ModelSpec(
        id="siglip2-base-patch16-224",
        slot="embed",
        label="SigLIP 2 Base (224, лёгкий)",
        backend="transformers",
        kind="index",
        source="google/siglip2-base-patch16-224",
        storage_tier="nvme_d",
        disk_gb=1.5,
        vram_gb=1.1,
        default_device="cuda",
        quant="fp16",
        space_id="siglip2-base-224",
        presets=["eco"],
        cache_fingerprint="siglip2-base-224:fp16",
        notes="Быстрее и легче; другое пространство векторов (создаётся embeddings_siglip2-base-224.npy).",
        stage="embed",
    ),
    # Audio events
    ModelSpec(
        id="ced-base",
        slot="audio_events",
        label="CED-Base (AudioSet, ONNX)",
        backend="onnx",
        kind="index",
        source="mispeech/ced-base",
        storage_tier="nvme_d",
        disk_gb=0.35,
        vram_gb=0.0,
        default_device="cpu",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="ced-base:onnx",
        notes="527 классов звуковых событий (установлен, CPU).",
        stage="audio_events",
    ),
    # Beats
    ModelSpec(
        id="beat-this-final0",
        slot="beats",
        label="beat_this (final0)",
        backend="beat_this",
        kind="index",
        source="final0",
        storage_tier="nvme_d",
        disk_gb=0.08,
        vram_gb=0.5,
        default_device="cuda",
        quant="fp16",
        presets=["eco", "balanced", "quality"],
        cache_fingerprint="beat-this:final0",
        notes="Биты и сильные доли (установлен).",
        stage="beats",
    ),
    # Objects (YOLO26)
    ModelSpec(
        id="yolo26n",
        slot="objects",
        label="YOLO26n (самый быстрый)",
        backend="ultralytics",
        kind="index",
        source="yolo26n.pt",
        storage_tier="nvme_d",
        disk_gb=0.01,
        vram_gb=0.4,
        default_device="cuda",
        presets=["eco"],
        cache_fingerprint="yolo26n",
        notes="Быстрее, но слабее на мелких объектах.",
        stage="objects",
    ),
    ModelSpec(
        id="yolo26m",
        slot="objects",
        label="YOLO26m (средний, баланс)",
        backend="ultralytics",
        kind="index",
        source="yolo26m.pt",
        storage_tier="nvme_d",
        disk_gb=0.04,
        vram_gb=0.9,
        default_device="cuda",
        presets=["balanced", "quality"],
        cache_fingerprint="yolo26m",
        notes="Установлен по умолчанию (COCO + ByteTrack).",
        stage="objects",
    ),
    ModelSpec(
        id="yolo26l",
        slot="objects",
        label="YOLO26l (точный)",
        backend="ultralytics",
        kind="index",
        source="yolo26l.pt",
        storage_tier="nvme_d",
        disk_gb=0.09,
        vram_gb=1.4,
        default_device="cuda",
        presets=[],
        cache_fingerprint="yolo26l",
        notes="Точнее на мелких деталях, но тяжелее.",
        stage="objects",
    ),
    # LLM (онлайн, без инвалидации индекса)
    ModelSpec(
        id="qwen2.5-7b-instruct-q4km",
        slot="llm",
        label="Qwen 2.5 7B Instruct (Q4_K_M)",
        backend="llama_server",
        kind="online",
        source="Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        storage_tier="hdd_f",
        disk_gb=4.7,
        vram_gb=6.1,
        default_device="cuda",
        quant="Q4_K_M",
        presets=["balanced", "quality"],
        cache_fingerprint="llm:qwen2.5-7b-q4km",
        notes="Основная рекомендация под RTX 3070 Ti (эксклюзивный GPU-слот, хранить на F:).",
    ),
    ModelSpec(
        id="qwen2.5-3b-instruct-q4km",
        slot="llm",
        label="Qwen 2.5 3B Instruct (Q4_K_M)",
        backend="llama_server",
        kind="online",
        source="Qwen2.5-3B-Instruct-Q4_K_M.gguf",
        storage_tier="hdd_f",
        disk_gb=2.0,
        vram_gb=2.9,
        default_device="cuda",
        quant="Q4_K_M",
        presets=[],
        cache_fingerprint="llm:qwen2.5-3b-q4km",
        notes="Быстрый старт, мало VRAM, хорошо для RU↔EN и роутинга.",
    ),
    ModelSpec(
        id="qwen2.5-1.5b-instruct-q4km",
        slot="llm",
        label="Qwen 2.5 1.5B Instruct (Q4_K_M, CPU)",
        backend="llama_server",
        kind="online",
        source="Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
        storage_tier="hdd_f",
        disk_gb=1.1,
        vram_gb=0.0,
        default_device="cpu",
        quant="Q4_K_M",
        presets=["eco"],
        cache_fingerprint="llm:qwen2.5-1.5b-q4km",
        notes="Zero-VRAM: работает на CPU, не мешает Premiere Pro и индексации.",
    ),
    ModelSpec(
        id="external-openai-http",
        slot="llm",
        label="Внешний OpenAI-compatible (Ollama / LM Studio)",
        backend="openai_http",
        kind="online",
        source="http://127.0.0.1:11434/v1",
        storage_tier="remote",
        disk_gb=0.0,
        vram_gb=0.0,
        default_device="cpu",
        presets=[],
        cache_fingerprint="llm:openai-http",
        notes="Подключение к уже запущенному Ollama или LM Studio.",
    ),
]


PRESETS: dict[str, dict[str, str]] = {
    "eco": {
        "vad": "silero-vad",
        "langid": "whisper-tiny-langid",
        "asr_ru": "gigaam-v3-e2e-rnnt",
        "asr_other": "nemo-parakeet-tdt-0.6b-v3-int8",
        "shots_primary": "omnishotcut-v1.5",
        "shots_secondary": "transnetv2",
        "embed": "siglip2-base-patch16-224",
        "audio_events": "ced-base",
        "beats": "beat-this-final0",
        "objects": "yolo26n",
    },
    "balanced": {
        "vad": "silero-vad",
        "langid": "whisper-base-langid",
        "asr_ru": "gigaam-v3-e2e-rnnt",
        "asr_other": "nemo-parakeet-tdt-0.6b-v3",
        "shots_primary": "omnishotcut-v1.5",
        "shots_secondary": "transnetv2",
        "embed": "siglip2-so400m-384",
        "audio_events": "ced-base",
        "beats": "beat-this-final0",
        "objects": "yolo26m",
    },
    "quality": {
        "vad": "silero-vad",
        "langid": "whisper-base-langid",
        "asr_ru": "gigaam-v3-e2e-rnnt",
        "asr_other": "nemo-parakeet-tdt-0.6b-v3",
        "shots_primary": "omnishotcut-v1.5",
        "shots_secondary": "transnetv2",
        "embed": "siglip2-so400m-384",
        "audio_events": "ced-base",
        "beats": "beat-this-final0",
        "objects": "yolo26m",
    },
}

SLOTS_ORDER: list[tuple[SlotName, str, str]] = [
    ("vad", "Речь есть/нет (VAD)", "Voice activity (VAD)"),
    ("langid", "Определение языка", "Language detection"),
    ("asr_ru", "Расшифровка (RU)", "Speech recognition (RU)"),
    ("asr_other", "Расшифровка (EN/EU)", "Speech recognition (EN/EU)"),
    ("shots_primary", "Шоты (основной)", "Shot detector (primary)"),
    ("shots_secondary", "Шоты (второе мнение)", "Shot detector (secondary)"),
    ("embed", "Смысл кадров (Embed)", "Frame semantics (Embed)"),
    ("audio_events", "События звука", "Audio events"),
    ("beats", "Ритм (биты)", "Rhythm (beats)"),
    ("objects", "Объекты (YOLO)", "Objects (YOLO)"),
    ("llm", "Локальная LLM", "Local LLM"),
]


def _custom_models_path() -> Path:
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    data = Path(os.environ.get("AIEDIT_DATA_DIR") or root / "data")
    return data / "custom_models.json"


def all_models() -> list[ModelSpec]:
    specs = list(BUILTIN_MODELS)
    custom_path = _custom_models_path()
    if custom_path.exists():
        try:
            raw = json.loads(custom_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                by_id = {m.id: m for m in specs}
                for item in raw:
                    m = ModelSpec.model_validate(item)
                    by_id[m.id] = m
                specs = list(by_id.values())
        except Exception as e:  # noqa: BLE001
            log.warning("ошибка чтения custom_models.json: %s", e)
    return specs


def get_spec(model_id: str) -> ModelSpec | None:
    for m in all_models():
        if m.id == model_id:
            return m
    return None


def models_for_slot(slot: str) -> list[ModelSpec]:
    return [m for m in all_models() if m.slot == slot]


def _dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def _hf_hub_dir() -> Path:
    s = settings_mod.get_settings()
    return Path(s.general.models_dir_nvme) / "hf" / "hub"


def _repo_dir(repo_id: str) -> Path:
    return _hf_hub_dir() / ("models--" + repo_id.replace("/", "--"))


def _onnx_asr_dir(name: str) -> Path | None:
    mapping = {
        "gigaam-v3-e2e-rnnt": "istupakov/gigaam-v3-onnx",
        "nemo-parakeet-tdt-0.6b-v3": "istupakov/parakeet-tdt-0.6b-v3-onnx",
    }
    repo = mapping.get(name)
    return _repo_dir(repo) if repo else None


def resolve_local_path(spec: ModelSpec) -> Path | None:
    """Вернуть путь на диске, если для модели есть локальный файл/папка, иначе None."""
    s = settings_mod.get_settings()
    nvme = Path(s.general.models_dir_nvme)
    hdd = Path(s.general.models_dir_hdd)
    if spec.backend in ("silero", "transnetv2", "openai_http"):
        return None
    if spec.backend == "ultralytics":
        p = Path(spec.source)
        return p if p.is_absolute() else (nvme / "yolo" / spec.source)
    if spec.backend == "beat_this":
        return nvme / "torch" / "hub" / "checkpoints" / f"beat_this-{spec.source}.ckpt"
    if spec.backend == "faster_whisper":
        return _repo_dir(f"Systran/faster-whisper-{spec.source}")
    if spec.backend == "onnx_asr":
        return _onnx_asr_dir(spec.source)
    if spec.backend in ("omnishotcut", "transformers", "onnx"):
        return _repo_dir(spec.source)
    if spec.backend == "llama_server":
        if s.llm.gguf_path and spec.id == s.llm.model_id:
            return Path(s.llm.gguf_path)
        p = Path(spec.source)
        return p if p.is_absolute() else (hdd / spec.source)
    return None


def install_status(spec: ModelSpec) -> dict[str, Any]:
    """Проверить наличие модели на диске и её фактический размер."""
    if spec.backend in ("silero", "transnetv2", "openai_http"):
        return {"installed": True, "size_bytes": 0, "path": None}
    p = resolve_local_path(spec)
    if p is None:
        return {"installed": False, "size_bytes": 0, "path": None}
    if not p.exists():
        return {"installed": False, "size_bytes": 0, "path": str(p)}
    size = _dir_size(p) if p.is_dir() else p.stat().st_size
    # Пустая папка HF cache не считается установленной
    return {"installed": size > 0, "size_bytes": size, "path": str(p)}


def check_disk_space(spec: ModelSpec, buffer_gb: float = 2.0) -> tuple[bool, float, str]:
    """Проверить, хватит ли места на целевом диске (D: или F:) для скачивания модели."""
    s = settings_mod.get_settings()
    target = Path(s.general.models_dir_hdd if spec.storage_tier == "hdd_f" else s.general.models_dir_nvme)
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    free_gb = shutil.disk_usage(probe).free / (1024 ** 3)
    need = spec.disk_gb + buffer_gb
    return (free_gb >= need, round(free_gb, 1), str(target))


def active_model_id(slot: SlotName) -> str:
    s = settings_mod.get_settings()
    if slot == "llm":
        return s.llm.model_id
    return getattr(s.models.slots, slot)


def active_spec(slot: SlotName) -> ModelSpec | None:
    return get_spec(active_model_id(slot))


def registry_view() -> dict[str, Any]:
    """Полный срез реестра для GET /api/models."""
    s = settings_mod.get_settings()
    slots_out = []
    for slot_id, slot_title, slot_title_en in SLOTS_ORDER:
        cur = active_model_id(slot_id)
        options = []
        for spec in models_for_slot(slot_id):
            st = install_status(spec)
            options.append({
                **spec.model_dump(),
                "label_en": spec.label_en or spec.label,
                "notes_en": spec.notes_en or _auto_en_note(spec.id),
                "installed": st["installed"],
                "size_bytes": st["size_bytes"],
                "local_path": st["path"],
                "active": spec.id == cur,
            })
        slots_out.append({
            "slot": slot_id,
            "title": slot_title,
            "title_en": slot_title_en,
            "active_model_id": cur,
            "options": options,
        })
    return {
        "preset": s.models.preset,
        "presets": list(PRESETS.keys()),
        "idle_unload_sec": s.models.idle_unload_sec,
        "slots": slots_out,
    }


_NOTES_EN = {
    "silero-vad": "Built-in, very fast, CPU.",
    "whisper-tiny-langid": "Faster, slightly weaker on short segments.",
    "whisper-base-langid": "Default (CPU, int8).",
    "gigaam-v3-e2e-rnnt": "Best local ASR for Russian (installed).",
    "gigaam-v3-e2e-rnnt-int8": "Lower VRAM/disk, some ONNX ops may fall back to CPU.",
    "nemo-parakeet-tdt-0.6b-v3": "Default for English & 25 European languages (installed).",
    "nemo-parakeet-tdt-0.6b-v3-int8": "Lower VRAM and disk usage.",
    "omnishotcut-v1.5": "Shot boundaries, transition types and jump cuts (installed).",
    "transnetv2": "Built-in secondary detector confirming hard cuts.",
    "siglip2-so400m-384": "Multilingual frame search (installed).",
    "siglip2-base-patch16-224": "Lighter and faster; uses separate embeddings_siglip2-base-224.npy.",
    "ced-base": "527 AudioSet sound classes (installed).",
    "beat-this-final0": "Beats and downbeats (installed).",
    "yolo26n": "Fastest, weaker on small objects.",
    "yolo26m": "Default balanced detector (COCO + ByteTrack).",
    "yolo26l": "More accurate on small objects, heavier.",
    "qwen2.5-7b-instruct-q4km": "Recommended for RTX 3070 Ti (exclusive GPU slot, store on F:).",
    "qwen2.5-3b-instruct-q4km": "Fast startup, low VRAM, great for RU↔EN & routing.",
    "qwen2.5-1.5b-instruct-q4km": "Zero-VRAM CPU mode, never blocks Premiere or indexing.",
    "external-openai-http": "Connect to running Ollama or LM Studio.",
}


def _auto_en_note(model_id: str) -> str:
    return _NOTES_EN.get(model_id, "")


def active_embed_space() -> str:
    spec = active_spec("embed")
    return (spec.space_id if spec and spec.space_id else "siglip2-so400m-384")
