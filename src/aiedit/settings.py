"""Пользовательские настройки VOLUMED: data/settings.json + Pydantic v2 + атомарное сохранение.

Приоритет источников:
    ENV (VOLUMED_*) > data/settings.json > defaults

Защита:
- Валидация всех изменений через Pydantic до записи.
- Запрет записи путей на диск C: (по правилам проекта).
- Атомарная запись: settings.json -> settings.json.bak, запись в .tmp -> os.replace.
- При повреждённом JSON на старте: откат на .bak (или дефолты) с предупреждением в banner/warnings.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

log = logging.getLogger("aiedit.settings")

_LOCK = threading.RLock()
_BOOT_WARNINGS: list[str] = []


def _is_c_drive(raw: str) -> bool:
    s = raw.strip().replace("/", "\\")
    return len(s) >= 2 and s[0].upper() == "C" and s[1] == ":"


def _default_export_dir() -> str:
    env = os.environ.get("AIEDIT_EXPORT_DIR")
    if env:
        return env
    if Path(r"F:\GESSsourse").is_dir():
        return r"F:\GESSsourse"
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    data = Path(os.environ.get("AIEDIT_DATA_DIR") or root / "data")
    return str(data / "exports")


def _default_models_dir() -> str:
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    return str(root / "models")


def _default_models_llm_dir() -> str:
    if Path(r"F:\ai-edit").is_dir():
        return r"F:\ai-edit\models_llm"
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    data = Path(os.environ.get("AIEDIT_DATA_DIR") or root / "data")
    return str(data / "models_llm")


def _settings_path() -> Path:
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    data = Path(os.environ.get("AIEDIT_DATA_DIR") or root / "data")
    return data / "settings.json"


class GeneralSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    offline_mode: bool = True
    ui_lang: Literal["ru", "en"] = "ru"
    default_lang: Literal["auto", "ru", "en"] = "auto"
    models_dir_nvme: str = Field(default_factory=_default_models_dir)
    models_dir_hdd: str = Field(default_factory=_default_models_llm_dir)
    export_dir: str = Field(default_factory=_default_export_dir)

    @field_validator("models_dir_nvme", "models_dir_hdd", "export_dir")
    @classmethod
    def forbid_c_drive(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("путь не может быть пустым")
        if _is_c_drive(s):
            raise ValueError(f"запись на диск C: запрещена правилами проекта ({s})")
        return s


class AnalysisSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shot_threshold: float = Field(default=0.5, ge=0.05, le=0.95)
    shot_overlap: int = Field(default=20, ge=4, le=60)
    vad_threshold: float = Field(default=0.5, ge=0.1, le=0.95)
    vad_min_speech_ms: int = Field(default=250, ge=50, le=2000)
    vad_min_silence_ms: int = Field(default=100, ge=50, le=3000)
    object_conf: float = Field(default=0.35, ge=0.05, le=0.95)
    object_min_area: float = Field(default=0.005, ge=0.0005, le=0.25)
    yolo_imgsz: int = Field(default=640, ge=320, le=1280)
    audio_event_conf: float = Field(default=0.25, ge=0.05, le=0.95)
    audio_card_min_prob: float = Field(default=0.4, ge=0.1, le=0.95)
    semantic_weak_cos: float = Field(default=0.055, ge=0.01, le=0.5)
    asr_batch: int = Field(default=4, ge=1, le=16)
    embed_batch_size: int = Field(default=16, ge=1, le=64)
    onnx_providers: list[str] = Field(
        default_factory=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )

    @field_validator("onnx_providers")
    @classmethod
    def check_providers(cls, v: list[str]) -> list[str]:
        allowed = {"CUDAExecutionProvider", "CPUExecutionProvider", "DmlExecutionProvider"}
        cleaned = [p for p in v if p in allowed]
        return cleaned or ["CPUExecutionProvider"]


class ModelsSlots(BaseModel):
    model_config = ConfigDict(extra="ignore")

    vad: str = "silero-vad"
    langid: str = "whisper-base-langid"
    asr_ru: str = "gigaam-v3-e2e-rnnt"
    asr_other: str = "nemo-parakeet-tdt-0.6b-v3"
    shots_primary: str = "omnishotcut-v1.5"
    shots_secondary: str = "transnetv2"
    embed: str = "siglip2-so400m-384"
    audio_events: str = "ced-base"
    beats: str = "beat-this-final0"
    objects: str = "yolo26m"


class ModelsSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    preset: Literal["eco", "balanced", "quality", "custom"] = "balanced"
    idle_unload_sec: int = Field(default=300, ge=0, le=7200)
    slots: ModelsSlots = Field(default_factory=ModelsSlots)


class LibrarySettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    default_sort: Literal["updated_desc", "created_desc", "name_asc", "duration_desc", "size_desc"] = "updated_desc"
    auto_calc_disk_usage: bool = True
    keep_old_embeddings_on_swap: bool = True


class LLMFeatures(BaseModel):
    model_config = ConfigDict(extra="ignore")

    query_expand: bool = True
    search_router: bool = True
    shot_summaries: bool = False
    transcript_cleanup: bool = False


class LLMSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    mode: Literal["managed_llama_server", "openai_http"] = "managed_llama_server"
    base_url: str = "http://127.0.0.1:8089/v1"
    api_key: str = ""
    model_id: str = "qwen2.5-7b-instruct-q4km"
    llama_server_path: str = ""
    gguf_path: str = ""
    gpu_layers: int = Field(default=-1, ge=-1, le=200)
    ctx_size: int = Field(default=8192, ge=512, le=65536)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=512, ge=64, le=8192)
    timeout_sec: int = Field(default=30, ge=3, le=300)
    features: LLMFeatures = Field(default_factory=LLMFeatures)


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    general: GeneralSettings = Field(default_factory=GeneralSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    models: ModelsSettings = Field(default_factory=ModelsSettings)
    library: LibrarySettings = Field(default_factory=LibrarySettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)


# ---------- привязка ENV (имеет высший приоритет) ----------

_ENV_MAP: list[tuple[str, tuple[str, ...], type]] = [
    ("VOLUMED_OFFLINE", ("general", "offline_mode"), bool),
    ("VOLUMED_DEFAULT_LANG", ("general", "default_lang"), str),
    ("AIEDIT_EXPORT_DIR", ("general", "export_dir"), str),
    ("VOLUMED_MODELS_DIR", ("general", "models_dir_nvme"), str),
    ("VOLUMED_MODELS_LLM_DIR", ("general", "models_dir_hdd"), str),
    ("VOLUMED_LLM_ENABLED", ("llm", "enabled"), bool),
    ("VOLUMED_LLM_MODE", ("llm", "mode"), str),
    ("VOLUMED_LLM_BASE_URL", ("llm", "base_url"), str),
    ("VOLUMED_LLM_API_KEY", ("llm", "api_key"), str),
    ("VOLUMED_LLM_MODEL_ID", ("llm", "model_id"), str),
]


def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on", "да")


def _apply_env(data: dict[str, Any]) -> list[str]:
    overridden: list[str] = []
    for env_name, path, typ in _ENV_MAP:
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        cur = data
        for part in path[:-1]:
            cur = cur.setdefault(part, {})
        cur[path[-1]] = _parse_bool(raw) if typ is bool else raw
        overridden.append(".".join(path))
    return overridden


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# Какие поля требуют перезапуска сервера
_RESTART_FIELDS = {
    "general.models_dir_nvme",
    "general.models_dir_hdd",
    "general.export_dir",
}

# Какие поля требуют выгрузки конкретных слотов ModelManager
_SLOT_RELOAD_FIELDS: dict[str, list[str]] = {
    "analysis.asr_batch": ["asr_ru", "asr_other"],
    "analysis.onnx_providers": ["asr_ru", "asr_other", "audio_events"],
    "analysis.embed_batch_size": ["embed"],
    "analysis.yolo_imgsz": ["objects"],
    "analysis.shot_overlap": ["shots_primary"],
    "llm.mode": ["llm"],
    "llm.base_url": ["llm"],
    "llm.model_id": ["llm"],
    "llm.llama_server_path": ["llm"],
    "llm.gguf_path": ["llm"],
    "llm.gpu_layers": ["llm"],
    "llm.ctx_size": ["llm"],
    "llm.enabled": ["llm"],
}


def _flatten(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


_CACHED: Settings | None = None
_OVERRIDDEN: list[str] = []


def _load_raw_file(path: Path) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not path.exists():
        return {}, warnings
    for candidate in (path, path.with_suffix(".json.bak")):
        if not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("корень settings.json должен быть объектом")
            if candidate != path:
                warnings.append("settings.json был повреждён — настройки восстановлены из резервной копии (.bak).")
            return data, warnings
        except Exception as e:  # noqa: BLE001
            log.warning("ошибка чтения %s: %s", candidate, e)
            warnings.append(f"Не удалось прочитать {candidate.name}: {e}")
    warnings.append("settings.json и резервная копия недоступны — применены настройки по умолчанию.")
    return {}, warnings


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    bak = path.with_suffix(".json.bak")
    tmp = path.with_suffix(".json.tmp")
    if path.exists():
        try:
            shutil.copy2(path, bak)
        except OSError as e:
            log.warning("не удалось сделать резервную копию настроек: %s", e)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def get_settings(reload: bool = False) -> Settings:
    """Вернуть актуальные настройки (с кешированием в памяти и наложением ENV)."""
    global _CACHED, _OVERRIDDEN, _BOOT_WARNINGS
    with _LOCK:
        if _CACHED is not None and not reload:
            return _CACHED
        raw, warnings = _load_raw_file(_settings_path())
        overridden = _apply_env(raw)
        try:
            s = Settings.model_validate(raw)
        except ValidationError as e:
            warnings.append(f"Часть настроек не прошла проверку и сброшена к дефолтам: {e.errors()[0].get('msg', e)}")
            log.warning("валидация settings.json не прошла: %s", e)
            fallback_raw: dict[str, Any] = {}
            overridden = _apply_env(fallback_raw)
            s = Settings.model_validate(fallback_raw)
        _CACHED = s
        _OVERRIDDEN = overridden
        _BOOT_WARNINGS = warnings
        return s


def settings_payload() -> dict[str, Any]:
    """Словарь для GET /api/settings: текущие значения + метаданные."""
    s = get_settings()
    return {
        "settings": s.model_dump(),
        "path": str(_settings_path()),
        "env_overrides": list(_OVERRIDDEN),
        "warnings": list(_BOOT_WARNINGS),
        "restart_fields": sorted(_RESTART_FIELDS),
    }


def apply_runtime_env(s: Settings) -> None:
    """Применить instant-настройки к переменным окружения процесса (офлайн-режим)."""
    if s.general.offline_mode:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["YOLO_OFFLINE"] = "1"
    else:
        os.environ.pop("HF_HUB_OFFLINE", None)
        os.environ["YOLO_OFFLINE"] = "0"


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Проверить и атомарно сохранить частичное обновление настроек.

    Возвращает: {settings, applied, reloaded_slots, requires_restart, env_overrides, warnings}.
    """
    global _CACHED, _OVERRIDDEN, _BOOT_WARNINGS
    if not isinstance(patch, dict):
        raise ValueError("Обновление настроек должно быть объектом.")
    with _LOCK:
        old = get_settings()
        old_dict = old.model_dump()
        path = _settings_path()
        file_raw, _ = _load_raw_file(path)
        # Если файла ещё не было, стартуем с текущих дефолтов
        base_for_file = _deep_merge(old_dict, file_raw)
        merged_file = _deep_merge(base_for_file, patch)
        # Сначала валидируем чистые данные файла (чтобы пользовательские ошибки всплывали сразу)
        try:
            validated_file = Settings.model_validate(merged_file)
        except ValidationError as e:
            msg = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:4])
            raise ValueError(f"Некорректные настройки: {msg}") from e

        _atomic_write(path, validated_file.model_dump())

        # Снова накладываем ENV для эффективного состояния
        eff_raw = validated_file.model_dump()
        overridden = _apply_env(eff_raw)
        new = Settings.model_validate(eff_raw)

        old_flat = _flatten(old_dict)
        new_flat = _flatten(new.model_dump())
        changed = [k for k in sorted(set(old_flat) | set(new_flat)) if old_flat.get(k) != new_flat.get(k)]

        requires_restart = [k for k in changed if k in _RESTART_FIELDS]
        reloaded_slots: set[str] = set()
        for k in changed:
            if k.startswith("models.slots."):
                reloaded_slots.add(k.split(".", 2)[2])
            for slot in _SLOT_RELOAD_FIELDS.get(k, ()):
                reloaded_slots.add(slot)

        _CACHED = new
        _OVERRIDDEN = overridden
        _BOOT_WARNINGS = []
        apply_runtime_env(new)

        return {
            "settings": new.model_dump(),
            "applied": changed,
            "reloaded_slots": sorted(reloaded_slots),
            "requires_restart": requires_restart,
            "env_overrides": list(_OVERRIDDEN),
            "warnings": [],
        }


def reset_settings(section: str | None = None) -> dict[str, Any]:
    """Сбросить один раздел настроек или все настройки к значениям по умолчанию."""
    defaults = Settings().model_dump()
    if section:
        if section not in defaults or section == "schema_version":
            raise ValueError(f"Неизвестный раздел настроек: {section}")
        return update_settings({section: defaults[section]})
    return update_settings(defaults)
