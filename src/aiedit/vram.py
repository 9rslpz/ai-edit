"""Загрузка моделей по одной: держим в памяти не больше одной тяжёлой модели."""

import gc
import logging
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger("aiedit.vram")


def is_oom(e: BaseException) -> bool:
    msg = str(e).lower()
    return "out of memory" in msg or "failed to allocate memory" in msg or "cudnn_status_alloc_failed" in msg


class ModelManager:
    """Общий для конвейера (свой поток) и запросов инструментов (потоки MCP), поэтому под блокировкой.
    Выгрузка не ломает того, кто уже получил модель: у него остаётся ссылка, память освободится позже."""

    def __init__(self) -> None:
        self._name: str | None = None
        self._model: Any = None
        self._lock = threading.RLock()

    def get(self, name: str, loader: Callable[[], Any]) -> Any:
        """Вернуть модель name; если загружена другая, сначала выгрузить её."""
        with self._lock:
            if self._name != name:
                self.release()
                log.info("загрузка модели %s", name)
                self._model = loader()
                self._name = name
            return self._model

    def release(self) -> None:
        with self._lock:
            if self._model is None:
                return
            log.info("выгрузка модели %s", self._name)
            self._model = self._name = None
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass


models = ModelManager()
