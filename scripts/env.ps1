# Окружение проекта. Подключать так:  . D:\ai-edit\scripts\env.ps1
# Все кеши, модели и временные файлы держим в проекте, диск C: не трогаем.

$root = Split-Path -Parent $PSScriptRoot
$env:AIEDIT_ROOT = $root

# uv и Python
$env:UV_CACHE_DIR = "$root\.cache\uv"
$env:UV_PYTHON_INSTALL_DIR = "$root\tools\python"
$env:UV_PYTHON_BIN_DIR = "$root\tools\python\bin"
$env:UV_TOOL_DIR = "$root\tools\uv-tools"
$env:UV_TOOL_BIN_DIR = "$root\tools\uv-tools\bin"
$env:UV_PYTHON_PREFERENCE = "only-managed"
$env:PIP_CACHE_DIR = "$root\.cache\pip"

# Модели и кеши библиотек
$env:HF_HOME = "$root\models\hf"
$env:TORCH_HOME = "$root\models\torch"
$env:XDG_CACHE_HOME = "$root\.cache"
$env:YOLO_CONFIG_DIR = "$root\.cache\ultralytics"
$env:NUMBA_CACHE_DIR = "$root\.cache\numba"
$env:MPLCONFIGDIR = "$root\.cache\matplotlib"
# JIT-кеш CUDA по умолчанию лежит в AppData и может разрастись до гигабайт
$env:CUDA_CACHE_PATH = "$root\.cache\nv"

# Временные файлы (распаковка пакетов и т.п.)
$env:TEMP = "$root\.tmp"
$env:TMP = "$root\.tmp"

foreach ($d in @($env:UV_CACHE_DIR, $env:PIP_CACHE_DIR, $env:HF_HOME, $env:TORCH_HOME, $env:TEMP, $env:CUDA_CACHE_PATH)) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Force $d | Out-Null }
}

$env:PATH = "$root\.venv\Scripts;$root\tools\uv;$root\tools\ffmpeg\bin;$env:PATH"
