"""Пути, переменные окружения и пороги.

Импортировать раньше torch/transformers: здесь все кеши и TEMP переводятся в проект
(диск C: почти заполнен). MCP-сервер запускается из Claude без scripts/env.ps1,
поэтому значения задаются принудительно, а не через setdefault.
"""

import os
import shutil
from pathlib import Path

ROOT = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
DATA_DIR = Path(os.environ.get("AIEDIT_DATA_DIR") or ROOT / "data")
DB_PATH = DATA_DIR / "index.sqlite"
# Куда пишутся XML для Premiere (ТЗ, раздел 10: файлы из Premiere-проектов хранить в F:\GESSsourse)
EXPORT_DIR = Path(os.environ.get("AIEDIT_EXPORT_DIR") or (r"F:\GESSsourse" if Path(r"F:\GESSsourse").is_dir() else DATA_DIR / "exports"))
LOG_DIR = DATA_DIR / "logs"
MODELS_DIR = ROOT / "models"
TOOLS_DIR = ROOT / "tools"

_ENV_DIRS = {
    "HF_HOME": MODELS_DIR / "hf",
    "TORCH_HOME": MODELS_DIR / "torch",
    "XDG_CACHE_HOME": ROOT / ".cache",
    "YOLO_CONFIG_DIR": ROOT / ".cache" / "ultralytics",
    "NUMBA_CACHE_DIR": ROOT / ".cache" / "numba",
    "MPLCONFIGDIR": ROOT / ".cache" / "matplotlib",
    "CUDA_CACHE_PATH": ROOT / ".cache" / "nv",
    "TEMP": ROOT / ".tmp",
    "TMP": ROOT / ".tmp",
}
for _k, _v in _ENV_DIRS.items():
    _v.mkdir(parents=True, exist_ok=True)
    os.environ[_k] = str(_v)
for _d in (DATA_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# После скачивания моделей работаем офлайн; scripts/download_models.py ставит AIEDIT_ALLOW_DOWNLOAD=1
if os.environ.get("AIEDIT_ALLOW_DOWNLOAD") != "1":
    os.environ["HF_HUB_OFFLINE"] = "1"
# Ultralytics сам доустанавливает пакеты и ходит в сеть за проверками: в сервере этого быть не должно
os.environ["YOLO_AUTOINSTALL"] = "False"
os.environ["YOLO_OFFLINE"] = "1"

# Динамические пользовательские настройки (ENV > data/settings.json > defaults)
from . import settings as _settings_mod  # noqa: E402

if os.environ.get("AIEDIT_ALLOW_DOWNLOAD") != "1":
    _settings_mod.apply_runtime_env(_settings_mod.get_settings())

# ffmpeg из tools/ имеет приоритет; добавляем его в PATH и для сторонних библиотек
_ffmpeg_bin = TOOLS_DIR / "ffmpeg" / "bin"
if _ffmpeg_bin.is_dir():
    os.environ["PATH"] = f"{_ffmpeg_bin}{os.pathsep}{os.environ.get('PATH', '')}"
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

# Подготовка медиа
AUDIO_SR = 16000
PROXY_SHORT_SIDE = 360
PROXY_FPS = 4
# Доля кадров с интервалом, отличным от медианного, после которой считаем fps переменным
VFR_IRREGULAR_SHARE = 0.02

LANGUAGES = ("auto", "ru", "en")

# Речь: русский -> GigaAM, остальное -> Parakeet (25 европейских языков)
ASR_MODELS = {"ru": "gigaam-v3-e2e-rnnt", "other": "nemo-parakeet-tdt-0.6b-v3"}
ASR_QUANTIZATION = None          # fp32; "int8" экономит место, но на CUDA часть операций уйдёт на CPU
ONNX_PROVIDERS = ["CUDAExecutionProvider", "CPUExecutionProvider"]  # TensorRT не ставим
LANGID_MODEL = "base"            # faster-whisper, только для определения языка, на CPU
ASR_CHUNK_MAX_S = 25.0           # GigaAM принимает до ~25 с
ASR_BATCH = 4                    # кусков за один вызов модели; при нехватке VRAM -> 1
ASR_PAD_S = 0.15                 # поля вокруг куска речи
# шаг таймкода токена = 10 мс * subsampling энкодера
ASR_FRAME_S = {"gigaam-v3-e2e-rnnt": 0.04, "nemo-parakeet-tdt-0.6b-v3": 0.08}
ASR_DEFAULT_LANG = "ru"          # если язык не удалось определить
LANGID_CANDIDATES = ("ru", "en") # выбираем только из этих языков; None = из всех
LANGID_MIN_S = 1.5               # короче язык не определяем, берём у соседа
LANGID_MIN_PROB = 0.6

# Шоты: OmniShotCut (границы, типы переходов, джамп-каты) + TransNetV2 как второе мнение
SHOT_REPO = "uva-cv-lab/OmniShotCut_v1.5"
SHOT_CKPT = "OmniShotCut_ckpt.pth"
SHOT_OVERLAP = 20             # кадров перекрытия окон OmniShotCut (в README авторов 10, сторонние советуют 20)
SHOT_CHUNK_FRAMES = 12000     # кадров в памяти за раз (~450 МБ); длиннее файл обрабатывается кусками
SHOT_CHUNK_OVERLAP = 200      # перекрытие кусков, склейки в нём берутся из того куска, где они дальше от края
TRANSNET_THRESHOLD = 0.5
AGREE_TOL_FRAMES = 6          # границы двух детекторов ближе этого (0,2 с при 30 fps) считаются одной склейкой

# Смысл кадров (SigLIP 2, многоязычный) и события звука (CED, ONNX без trust_remote_code)
SIGLIP_REPO = "google/siglip2-so400m-patch14-384"
CED_REPO = "mispeech/ced-base"
CED_FILES = ("config.json", "model.onnx")
SEMANTIC_WEAK_COS = 0.055     # лучшее сходство запроса с кадром ниже этого: «такого, скорее всего, нет» (контроль «собака» 0.04–0.05)
AUDIO_WIN_S = 2.0             # окно CED; обучен на 10 с, но принимает любую длину
AUDIO_HOP_S = 0.5
AUDIO_MIN_PROB = 0.25         # ниже не храним
AUDIO_TOP_K = 5
AUDIO_CARD_MIN_PROB = 0.4     # в карточке шота показываем события не слабее

# Ритм и объекты
BEAT_CKPT = "final0"                                  # beat_this: модель, обученная без GTZAN
YOLO_WEIGHTS = MODELS_DIR / "yolo" / "yolo26m.pt"     # YOLO26 medium, ~42 МБ; s быстрее, но хуже на мелких объектах
YOLO_CONF = 0.35
OBJECT_MIN_AREA = 0.005                               # детекции меньше 0,5% кадра считаем шумом («чашка» на мем-вставке)
YOLO_IMGSZ = 640
YOLO_TRACKER = "bytetrack.yaml"
LOUDNESS_HOP_S = 0.25                                 # шаг кривой громкости
# Движение по прокси: средняя разница соседних кадров (0..1) на 4 кадрах/с. Пороги для карточек; уточняются по клипам
MOTION_LOW = 0.02
MOTION_HIGH = 0.06

VAD_THRESHOLD = 0.5
VAD_MIN_SPEECH_MS = 250
VAD_MIN_SILENCE_MS = 100
VAD_PAD_MS = 30
