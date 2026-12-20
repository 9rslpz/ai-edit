"""Запуск VOLUMED: локальный сервер + окно (pywebview, WebView2). Если окно не открылось, интерфейс откроется в браузере.

    python -m aiedit.app                 обычный запуск
    python -m aiedit.app --no-window     только сервер (для проверок), адрес печатается в лог
    python -m aiedit.app --port 8731     свой порт
"""

from .. import config  # noqa: F401  первым: переводит кеши и TEMP в проект

import argparse
import logging
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from contextlib import closing

import uvicorn

from .. import db as dbm
from ..pipeline import Pipeline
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Bridge:
    """Методы, которые интерфейс вызывает из окна (window.pywebview.api).

    Окно хранится в атрибуте с подчёркиванием: pywebview обходит все публичные атрибуты js_api, и ссылка на окно
    из публичного атрибута вешает графический поток бесконечным обходом."""

    def __init__(self):
        self._window = None

    def pick_files(self) -> list[str]:
        import webview

        if self._window is None:
            raise ValueError("Выбор файла через окно доступен только в приложении. Вставьте путь к файлу вручную.")
        kind = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
        res = self._window.create_file_dialog(kind, allow_multiple=True, file_types=(
            "Видео и аудио (*.mp4;*.mov;*.m4v;*.mkv;*.avi;*.webm;*.mts;*.m2ts;*.mxf;*.wav;*.mp3;*.m4a;*.flac)", "Все файлы (*.*)"))
        return [str(p) for p in (res or [])]


def _serve(port: int) -> tuple[uvicorn.Server, threading.Thread, Bridge]:
    pipeline = Pipeline()
    pipeline.start()
    bridge = Bridge()
    app = create_app(pipeline, {f"127.0.0.1:{port}", f"localhost:{port}"}, bridge)
    # log_config=None: без консоли (pythonw) stdout=None, и штатная настройка логов uvicorn падает; логи идут в наш файл
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False, log_config=None))
    thread = threading.Thread(target=server.run, name="volumed-http", daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            return server, thread, bridge
        time.sleep(0.1)
    raise RuntimeError("локальный сервер не запустился за 10 секунд")


def _open_window(url: str, bridge: Bridge | None) -> bool:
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
        icon = config.ROOT / "scripts" / "volumed-v.ico"
        webview.start(gui="edgechromium", storage_path=str(storage), private_mode=False, icon=str(icon) if icon.is_file() else None)
        return True
    except Exception:  # noqa: BLE001  нет WebView2 или .NET: откроем в браузере
        log.exception("окно приложения не открылось")
        return False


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
        # VOLUMED уже запущен: открываем ещё одно окно к нему, второй сервер и второй конвейер не нужны
        url = f"http://127.0.0.1:{PREFERRED_PORT}/"
        log.info("VOLUMED уже работает на %s", url)
        if not args.no_window and not _open_window(url, None):
            webbrowser.open(url)
        return 0
    port = port or _free_port()
    server, thread, bridge = _serve(port)
    url = f"http://127.0.0.1:{port}/"
    log.info("VOLUMED запущен: %s", url)
    print(url, flush=True)
    try:
        if args.no_window:
            thread.join()
        elif not _open_window(url, bridge):
            webbrowser.open(url)
            print("Интерфейс открыт в браузере; закройте это окно или нажмите Ctrl+C, чтобы остановить VOLUMED.", flush=True)
            thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        thread.join(5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
