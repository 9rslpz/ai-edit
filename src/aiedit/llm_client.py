"""Единый клиент к локальной LLM (OpenAI-compatible HTTP) + менеджер подпроцесса llama-server.exe.

Ноль новых зависимостей в .venv (используется urllib.request).
Режимы:
- managed_llama_server: запуск портативного llama-server.exe (tools/llama/) как дочернего процесса
  с флагом CREATE_NO_WINDOW (для pythonw.exe) и Windows Job Object (гарантированное завершение).
- openai_http: подключение к уже запущенному Ollama / LM Studio / vLLM.

Интеграция с ModelManager:
- перед стартом llama-server.exe на GPU выгружается любая тяжёлая модель анализатора;
- при выгрузке слота "llm" процесс останавливается и возвращает 100% VRAM.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import models_registry
from . import settings as settings_mod
from .vram import models as vram_models

log = logging.getLogger("aiedit.llm")

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _find_llama_server() -> Path | None:
    s = settings_mod.get_settings()
    if s.llm.llama_server_path:
        p = Path(s.llm.llama_server_path)
        return p if p.is_file() else None
    root = Path(os.environ.get("AIEDIT_ROOT") or Path(__file__).resolve().parents[2])
    candidates = [
        root / "tools" / "llama" / "llama-server.exe",
        root / "tools" / "llama.cpp" / "llama-server.exe",
        root / "tools" / "llama" / "llama-server",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _attach_kill_on_close(proc: subprocess.Popen) -> int | None:
    """Привязать подпроцесс к Windows Job Object, чтобы ОС убила его при падении pythonw.exe."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        info.BasicLimitInformation.LimitFlags = 0x2000
        # JobObjectExtendedLimitInformation = 9
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return None
        if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:  # noqa: BLE001
        return None


class LLMClient:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._job_handle: int | None = None
        self._proc_model_id: str | None = None
        self._proc_base_url: str | None = None
        self._latencies: list[float] = []
        self._last_error: str | None = None
        atexit.register(self.stop_server)

    def _effective_api_key(self) -> str:
        env = os.environ.get("VOLUMED_LLM_API_KEY", "").strip()
        if env:
            return env
        return settings_mod.get_settings().llm.api_key.strip()

    def _base_url(self) -> str:
        return settings_mod.get_settings().llm.base_url.rstrip("/")

    def _model_name(self) -> str:
        s = settings_mod.get_settings()
        return s.llm.model_id or "local"

    def _http_get_json(self, url: str, timeout: float = 3.0) -> dict[str, Any]:
        req = urllib.request.Request(url, method="GET")
        key = self._effective_api_key()
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _http_post_json(self, url: str, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        key = self._effective_api_key()
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def stop_server(self) -> None:
        with self._lock:
            proc = self._proc
            job = self._job_handle
            self._proc = None
            self._job_handle = None
            self._proc_model_id = None
            self._proc_base_url = None
        if proc is not None and proc.poll() is None:
            log.info("остановка llama-server.exe (pid=%s)", proc.pid)
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if job and sys.platform == "win32":
            try:
                import ctypes
                ctypes.WinDLL("kernel32").CloseHandle(job)
            except Exception:  # noqa: BLE001
                pass

    def _wait_ready(self, base_url: str, timeout_s: float = 60.0) -> bool:
        root = base_url[:-3] if base_url.endswith("/v1") else base_url
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            with self._lock:
                if self._proc is not None and self._proc.poll() is not None:
                    self._last_error = f"llama-server завершился с кодом {self._proc.returncode}"
                    return False
            for url in (f"{root}/health", f"{base_url}/models"):
                try:
                    self._http_get_json(url, timeout=1.5)
                    return True
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.4)
        return False

    def ensure_ready(self) -> bool:
        """Убедиться, что LLM-сервер доступен; при необходимости запустить llama-server.exe."""
        s = settings_mod.get_settings()
        if not s.llm.enabled:
            self._last_error = "Локальная LLM выключена в настройках."
            return False
        if s.llm.mode == "openai_http":
            self._last_error = None
            return True

        # Режим managed_llama_server
        with self._lock:
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._proc_model_id == s.llm.model_id
                and self._proc_base_url == s.llm.base_url
            ):
                return True

        self.stop_server()
        exe = _find_llama_server()
        if exe is None:
            self._last_error = (
                "Не найден llama-server.exe. Положите бинарь в D:\\ai-edit\\tools\\llama\\ "
                "или укажите путь в настройках LLM (либо переключитесь на Ollama / LM Studio)."
            )
            return False

        spec = models_registry.get_spec(s.llm.model_id)
        gguf = Path(s.llm.gguf_path) if s.llm.gguf_path else (models_registry.resolve_local_path(spec) if spec else None)
        if gguf is None or not gguf.is_file():
            self._last_error = f"Файл модели GGUF не найден: {gguf or s.llm.model_id}"
            return False

        # Если LLM использует GPU — сначала освобождаем VRAM через ModelManager
        use_gpu = (s.llm.gpu_layers != 0) and (spec is None or spec.default_device == "cuda" or s.llm.gpu_layers > 0)
        if use_gpu:
            vram_models.release()

        parsed = urlparse(s.llm.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8089
        cmd = [
            str(exe),
            "-m", str(gguf),
            "--host", host,
            "--port", str(port),
            "-c", str(s.llm.ctx_size),
            "-ngl", str(s.llm.gpu_layers),
            "--cache-type-k", "q8_0",
            "--cache-type-v", "q8_0",
        ]
        log.info("запуск llama-server: %s", " ".join(cmd))
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as e:
            self._last_error = f"Не удалось запустить llama-server: {e}"
            return False

        job = _attach_kill_on_close(proc)
        with self._lock:
            self._proc = proc
            self._job_handle = job
            self._proc_model_id = s.llm.model_id
            self._proc_base_url = s.llm.base_url

        if not self._wait_ready(s.llm.base_url, timeout_s=max(30.0, float(s.llm.timeout_sec) * 2)):
            self.stop_server()
            if not self._last_error:
                self._last_error = "llama-server не ответил вовремя."
            return False

        # Регистрируем виртуальную запись в ModelManager, чтобы пайплайн мог выгрузить LLM перед GPU-анализом
        vram_models.get(
            s.llm.model_id,
            lambda: True,
            slot="llm",
            on_unload=self.stop_server,
            caller="llm",
        )
        self._last_error = None
        return True

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str | None:
        """Отправить запрос к LLM. При любой ошибке возвращает None (безопасный fallback)."""
        s = settings_mod.get_settings()
        if not s.llm.enabled:
            return None
        if not self.ensure_ready():
            return None
        payload: dict[str, Any] = {
            "model": self._model_name(),
            "messages": messages,
            "temperature": s.llm.temperature if temperature is None else temperature,
            "max_tokens": s.llm.max_tokens if max_tokens is None else max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        t0 = time.time()
        try:
            data = self._http_post_json(
                f"{self._base_url()}/chat/completions",
                payload,
                timeout=s.llm.timeout_sec if timeout is None else timeout,
            )
            dt = (time.time() - t0) * 1000.0
            with self._lock:
                self._latencies = (self._latencies + [dt])[-30:]
                self._last_error = None
            choices = data.get("choices") or []
            if not choices:
                return None
            return str(choices[0].get("message", {}).get("content", "")).strip() or None
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, OSError) as e:
            with self._lock:
                self._last_error = f"{type(e).__name__}: {e}"
            log.warning("ошибка запроса к LLM: %s", e)
            return None

    def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any] | None:
        """Запросить структурированный JSON; возвращает dict или None при ошибке/невалидном JSON."""
        raw = self.chat(messages, json_mode=True, temperature=temperature, max_tokens=max_tokens)
        if not raw:
            return None
        text = raw.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3:
                text = "\n".join(lines[1:-1]).strip()
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            # Попытка вытащить первый {...} блок
            a, b = text.find("{"), text.rfind("}")
            if a >= 0 and b > a:
                try:
                    obj = json.loads(text[a:b + 1])
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    pass
            return None

    def status(self) -> dict[str, Any]:
        s = settings_mod.get_settings()
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            avg_ms = round(sum(self._latencies) / len(self._latencies)) if self._latencies else None
            err = self._last_error
        exe = _find_llama_server()
        spec = models_registry.get_spec(s.llm.model_id)
        inst = models_registry.install_status(spec) if spec else {"installed": False, "size_bytes": 0, "path": None}
        reachable = False
        if s.llm.enabled and (running or s.llm.mode == "openai_http"):
            try:
                self._http_get_json(f"{self._base_url()}/models", timeout=1.5)
                reachable = True
            except Exception:  # noqa: BLE001
                reachable = False
        return {
            "enabled": s.llm.enabled,
            "mode": s.llm.mode,
            "base_url": s.llm.base_url,
            "model_id": s.llm.model_id,
            "llama_server_found": exe is not None,
            "llama_server_path": str(exe) if exe else None,
            "gguf_installed": inst["installed"],
            "running": running,
            "reachable": reachable,
            "avg_latency_ms": avg_ms,
            "last_error": err,
            "features": s.llm.features.model_dump(),
        }


llm_client = LLMClient()
vram_models.register_unload_hook("llm", llm_client.stop_server, by_slot=True)
