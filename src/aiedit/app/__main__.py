"""Запуск VOLUMED: локальный сервер + окно (pywebview, WebView2).

Жизненный цикл строго привязан к окну:
- Повторный запуск ярлыка поднимает уже открытое окно, не плодя лишних процессов.
- Как только окно закрыто, ВСЕ процессы VOLUMED (HTTP-сервер, пайплайн, ffmpeg,
  llama-server.exe, WebView2) немедленно завершаются, порт 8731 освобождается.

    python -m aiedit.app                 обычный запуск
    python -m aiedit.app --no-window     только сервер (для проверок), адрес печатается в консоль
    python -m aiedit.app --port 8731     свой порт
"""

from .. import config  # noqa: F401  первым: переводит кеши и TEMP в проект

import argparse
import ctypes
from ctypes import wintypes
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from contextlib import closing

import uvicorn

from .. import db as dbm
from ..llm_client import llm_client
from ..pipeline import Pipeline
from ..vram import models
from .api import create_app

log = logging.getLogger("aiedit.app")
PREFERRED_PORT = 8731
TITLE = "VOLUMED"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _is_volumed(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            return b'"VOLUMED"' in r.read()
    except OSError:
        return False


def _focus_existing(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/window/focus", timeout=1.5) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("focused"))
    except Exception:  # noqa: BLE001
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _kill_descendants(root_pid: int | None = None) -> None:
    """На Windows завершает все дочерние процессы (ffmpeg, llama-server, msedgewebview2 и др.) без сторонних пакетов."""
    if sys.platform != "win32":
        return
    pid = root_pid or os.getpid()
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260),
            ]

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_TERMINATE = 0x0001
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == wintypes.HANDLE(-1).value:
            return
        children: dict[int, list[int]] = {}
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                children.setdefault(int(pe.th32ParentProcessID), []).append(int(pe.th32ProcessID))
                ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            kernel32.CloseHandle(snap)

        # Собираем дерево потомков снизу вверх (дети -> внуки)
        order: list[int] = []
        stack = list(children.get(pid, []))
        seen = {pid}
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            order.append(c)
            stack.extend(children.get(c, []))

        for target_pid in reversed(order):
            h = kernel32.OpenProcess(PROCESS_TERMINATE, False, target_pid)
            if h:
                try:
                    kernel32.TerminateProcess(h, 0)
                finally:
                    kernel32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass


class Bridge:
    """Методы, которые интерфейс вызывает из окна (window.pywebview.api).

    Окно хранится в атрибуте с подчёркиванием: pywebview обходит все публичные атрибуты js_api, и ссылка на окно
    из публичного атрибута вешает графический поток бесконечным обходом."""

    def __init__(self):
        self._window = None

    def focus(self) -> bool:
        w = self._window
        if w is None:
            return False
        try:
            w.restore()
        except Exception:  # noqa: BLE001
            pass
        try:
            w.show()
        except Exception:  # noqa: BLE001
            pass
        return True

    def pick_files(self) -> list[str]:
        import webview

        if self._window is None:
            raise ValueError("Выбор файла через окно доступен только в приложении. Вставьте путь к файлу вручную.")
        kind = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
        res = self._window.create_file_dialog(kind, allow_multiple=True, file_types=(
            "Видео и аудио (*.mp4;*.mov;*.m4v;*.mkv;*.avi;*.webm;*.mts;*.m2ts;*.mxf;*.wav;*.mp3;*.m4a;*.flac)", "Все файлы (*.*)"))
        return [str(p) for p in (res or [])]


def _serve(port: int) -> tuple[uvicorn.Server, threading.Thread, Bridge, Pipeline]:
    pipeline = Pipeline()
    pipeline.start()
    bridge = Bridge()
    app = create_app(pipeline, {f"127.0.0.1:{port}", f"localhost:{port}"}, bridge)
    # log_config=None: без консоли (pythonw) stdout=None, и штатная настройка логов uvicorn падает; логи идут в наш файл
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, name="volumed-http", daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            return server, thread, bridge, pipeline
        time.sleep(0.1)
    raise RuntimeError("локальный сервер не запустился за 10 секунд")


def _shutdown(server: uvicorn.Server, thread: threading.Thread, pipeline: Pipeline) -> None:
    """Полностью остановить сервер, пайплайн, LLM, модели и все дочерние процессы."""
    try:
        pipeline.pause()
    except Exception:  # noqa: BLE001
        pass
    server.should_exit = True
    server.force_exit = True
    thread.join(2.0)
    try:
        llm_client.stop_server()
    except Exception:  # noqa: BLE001
        pass
    try:
        models.release()
    except Exception:  # noqa: BLE001
        pass
    _kill_descendants()


def _open_window(url: str, bridge: Bridge | None, on_closed=None) -> bool:
    """True, если окно было открыто и закрыто пользователем."""
    try:
        import webview
    except ImportError:
        return False
    try:
        storage = config.ROOT / ".cache" / "webview"
        storage.mkdir(parents=True, exist_ok=True)
        window = webview.create_window(TITLE, url=url, width=1440, height=900, min_size=(1100, 700),
                                       background_color="#070a10", js_api=bridge)
        if bridge is not None:
            bridge._window = window
        if on_closed is not None:
            try:
                window.events.closed += on_closed
            except Exception:  # noqa: BLE001
                pass
        icon = config.ROOT / "scripts" / "volumed-v.ico"
        webview.start(gui="edgechromium", storage_path=str(storage), private_mode=False, icon=str(icon) if icon.is_file() else None)
        return True
    except Exception:  # noqa: BLE001  нет WebView2 или .NET: откроем в браузере
        log.exception("окно приложения не открылось")
        return False
    finally:
        if bridge is not None:
            bridge._window = None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aiedit.app")
    ap.add_argument("--no-window", action="store_true")
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.FileHandler(config.LOG_DIR / "volumed.log", encoding="utf-8")]
                        + ([logging.StreamHandler(sys.stderr)] if sys.stderr else []))
    with closing(dbm.connect()) as con:
        dbm.migrate(con)

    port = args.port or (PREFERRED_PORT if _port_free(PREFERRED_PORT) else 0)
    if not args.port and port == 0 and _is_volumed(PREFERRED_PORT):
        if not args.no_window and _focus_existing(PREFERRED_PORT):
            log.info("VOLUMED уже открыт: поднимаем существующее окно")
            return 0
        url = f"http://127.0.0.1:{PREFERRED_PORT}/"
        if not args.no_window and not _open_window(url, None):
            webbrowser.open(url)
        return 0
    port = port or _free_port()
    server, thread, bridge, pipeline = _serve(port)
    url = f"http://127.0.0.1:{port}/"
    log.info("VOLUMED запущен: %s", url)
    print(url, flush=True)
    gui_mode = not args.no_window
    window_opened = False
    try:
        if args.no_window:
            thread.join()
        else:
            window_opened = _open_window(url, bridge)
            if not window_opened:
                webbrowser.open(url)
                print("Интерфейс открыт в браузере; закройте это окно или нажмите Ctrl+C, чтобы остановить VOLUMED.", flush=True)
                thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("VOLUMED завершает работу (окно закрыто)")
        _shutdown(server, thread, pipeline)
        logging.shutdown()
    if gui_mode and window_opened:
        os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
