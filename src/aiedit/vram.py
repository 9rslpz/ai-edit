"""Загрузка моделей по одной: держим в памяти не больше одной тяжёлой модели.

Поддерживает:
- статус активного слота и модели (для UI и телеметрии VRAM),
- хуки on_unload (например, сброс semantic._cache при смене embed или остановка llama-server.exe),
- контекстную аренду acquire(slot, model_id, caller, timeout) с RLock,
- ручную выгрузку и ленивый idle_unload_sec.
"""

from __future__ import annotations

import gc
import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

log = logging.getLogger("aiedit.vram")


def is_oom(e: BaseException) -> bool:
    msg = str(e).lower()
    return "out of memory" in msg or "failed to allocate memory" in msg or "cudnn_status_alloc_failed" in msg


class ModelManager:
    """Общий для конвейера (свой поток), поисковых запросов и локальной LLM."""

    def __init__(self) -> None:
        self._name: str | None = None
        self._slot: str | None = None
        self._model: Any = None
        self._loaded_at: float | None = None
        self._last_used_at: float | None = None
        self._busy_by: str = "idle"
        self._lock = threading.RLock()
        self._unload_hooks: dict[str, list[Callable[[], None]]] = {}
        self._slot_hooks: dict[str, list[Callable[[], None]]] = {}
        self._active_unload_cb: Callable[[], None] | None = None

    def register_unload_hook(self, key: str, fn: Callable[[], None], by_slot: bool = False) -> None:
        """Зарегистрировать колбэк при выгрузке конкретной модели (или слота)."""
        table = self._slot_hooks if by_slot else self._unload_hooks
        with self._lock:
            table.setdefault(key, []).append(fn)

    def get(
        self,
        name: str,
        loader: Callable[[], Any],
        *,
        slot: str | None = None,
        on_unload: Callable[[], None] | None = None,
        caller: str = "runtime",
    ) -> Any:
        """Вернуть модель name; если загружена другая, сначала выгрузить её."""
        with self._lock:
            if self._name != name:
                self.release()
                log.info("загрузка модели %s (слот %s)", name, slot or name)
                self._model = loader()
                self._name = name
                self._slot = slot or name
                self._loaded_at = time.time()
                self._active_unload_cb = on_unload
            self._last_used_at = time.time()
            self._busy_by = caller
            return self._model

    @contextmanager
    def acquire(self, slot: str, model_id: str, caller: str = "search", timeout: float = 15.0):
        """Контекстная аренда GPU-слота с таймаутом ожидания."""
        acquired = self._lock.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError(f"GPU занят ({self._busy_by}: {self._name}). Повторите запрос чуть позже.")
        prev_busy = self._busy_by
        self._busy_by = caller
        try:
            yield self
        finally:
            self._busy_by = prev_busy if self._model is not None else "idle"
            self._last_used_at = time.time()
            self._lock.release()

    def release(self, *, only_slot: str | None = None, only_name: str | None = None) -> bool:
        """Выгрузить текущую модель (или только если совпадает слот/имя). -> True, если что-то выгружено."""
        callbacks: list[Callable[[], None]] = []
        with self._lock:
            if self._model is None and self._active_unload_cb is None:
                return False
            if only_slot is not None and self._slot != only_slot:
                return False
            if only_name is not None and self._name != only_name:
                return False
            old_name, old_slot = self._name, self._slot
            log.info("выгрузка модели %s (слот %s)", old_name, old_slot)
            if self._active_unload_cb is not None:
                callbacks.append(self._active_unload_cb)
            if old_name and old_name in self._unload_hooks:
                callbacks.extend(self._unload_hooks[old_name])
            if old_slot and old_slot in self._slot_hooks:
                callbacks.extend(self._slot_hooks[old_slot])
            self._model = None
            self._name = None
            self._slot = None
            self._loaded_at = None
            self._active_unload_cb = None
            self._busy_by = "idle"
        for cb in callbacks:
            try:
                cb()
            except Exception:
                log.exception("ошибка в on_unload хуке")
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass
        return True

    def maybe_idle_unload(self, idle_unload_sec: int) -> bool:
        """Выгрузить модель, если она простаивает дольше idle_unload_sec (0 = отключено)."""
        if idle_unload_sec <= 0:
            return False
        with self._lock:
            if self._model is None or self._last_used_at is None:
                return False
            if self._busy_by not in ("idle", "runtime"):
                return False
            if (time.time() - self._last_used_at) < idle_unload_sec:
                return False
        return self.release()

    def status(self) -> dict[str, Any]:
        """Срез состояния для UI и /api/models."""
        with self._lock:
            out: dict[str, Any] = {
                "active_slot": self._slot,
                "active_model_id": self._name,
                "loaded": self._model is not None,
                "busy_by": self._busy_by,
                "loaded_at": self._loaded_at,
                "last_used_at": self._last_used_at,
                "vram_allocated_mb": 0,
                "vram_reserved_mb": 0,
                "vram_total_mb": 0,
                "vram_free_mb": 0,
            }
        try:
            import torch
            if torch.cuda.is_available():
                free, total = torch.cuda.mem_get_info()
                out["vram_allocated_mb"] = round(torch.cuda.memory_allocated() / (1024 ** 2))
                out["vram_reserved_mb"] = round(torch.cuda.memory_reserved() / (1024 ** 2))
                out["vram_total_mb"] = round(total / (1024 ** 2))
                out["vram_free_mb"] = round(free / (1024 ** 2))
        except Exception:  # noqa: BLE001
            pass
        return out


models = ModelManager()
