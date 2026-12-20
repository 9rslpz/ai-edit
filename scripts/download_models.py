"""Скачать веса моделей в models/ (после этого сервер работает офлайн).

Запуск:  . D:\\ai-edit\\scripts\\env.ps1; python scripts\\download_models.py [stage ...]
Без аргументов качает всё, что нужно на текущих этапах.
"""

import os
import sys
import time

os.environ["AIEDIT_ALLOW_DOWNLOAD"] = "1"
from aiedit import config  # noqa: E402  кеши в проект до импорта библиотек

os.environ["YOLO_OFFLINE"] = "0"   # веса YOLO качаем сейчас; автоустановку пакетов не разрешаем даже тут


def speech() -> None:
    import onnx_asr
    from faster_whisper import WhisperModel
    from silero_vad import load_silero_vad

    load_silero_vad()  # веса внутри пакета, проверяем что грузится
    for name in config.ASR_MODELS.values():
        t = time.time()
        onnx_asr.load_model(name, quantization=config.ASR_QUANTIZATION, providers=["CPUExecutionProvider"])
        print(f"{name}: {time.time() - t:.0f} с", flush=True)
    t = time.time()
    WhisperModel(config.LANGID_MODEL, device="cpu", compute_type="int8")
    print(f"whisper {config.LANGID_MODEL}: {time.time() - t:.0f} с", flush=True)


def shots() -> None:
    from huggingface_hub import hf_hub_download

    hf_hub_download(repo_id=config.SHOT_REPO, filename="config.json")
    # создание модели заодно скачивает веса ResNet18 для её backbone (torch hub, ~45 МБ в models/torch);
    # веса TransNetV2 лежат внутри пакета
    from aiedit.analyzers.shots import _load

    _load()
    print("OmniShotCut + TransNetV2 загружаются", flush=True)


def semantic() -> None:
    from huggingface_hub import snapshot_download

    for repo, patterns in ((config.SIGLIP_REPO, None), (config.CED_REPO, list(config.CED_FILES))):
        t = time.time()
        path = snapshot_download(repo_id=repo, allow_patterns=patterns)
        print(f"{repo}: {path} ({time.time() - t:.0f} с)", flush=True)


def rhythm() -> None:
    from beat_this.inference import load_checkpoint
    from ultralytics import YOLO

    load_checkpoint(config.BEAT_CKPT)               # torch hub -> models/torch/hub/checkpoints
    print("beat_this:", config.BEAT_CKPT, flush=True)
    config.YOLO_WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
    YOLO(str(config.YOLO_WEIGHTS))                  # скачивает веса по указанному пути, если их нет
    print("yolo:", config.YOLO_WEIGHTS, f"{config.YOLO_WEIGHTS.stat().st_size / 2**20:.0f} МБ", flush=True)


STAGES = {"speech": speech, "shots": shots, "semantic": semantic, "rhythm": rhythm}

if __name__ == "__main__":
    for stage in sys.argv[1:] or STAGES:
        STAGES[stage]()
    print("готово")
