"""Общая фикстура: три настоящих клипа, проанализированные всеми стадиями один раз за сессию тестов.

Сервер video-index живёт в отдельном потоке, пока идёт сессия; тесты вызывают его инструменты через indexed.call().
Данные и экспорт XML пишутся во временные папки, не в data/ и не в F:\\GESSsourse.
"""

import asyncio
import concurrent.futures
import os
import sys
import threading
import time
from dataclasses import dataclass, field

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

import control_video as cv
from test_stage1 import ROOT


class McpSession:
    """Один MCP-клиент в своём потоке: anyio требует входить и выходить из контекста в одной задаче."""

    def __init__(self, params: StdioServerParameters):
        self._params = params
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True, name="mcp-session")

    async def _serve(self) -> None:
        self._loop, self._queue = asyncio.get_running_loop(), asyncio.Queue()
        try:
            async with Client(self._params) as client:
                self._ready.set()
                while (item := await self._queue.get()) is not None:
                    name, args, fut = item
                    try:
                        fut.set_result(await client.call_tool(name, args))
                    except BaseException as e:      # noqa: BLE001  ошибку отдаём вызвавшему
                        fut.set_exception(e)
        except BaseException as e:                  # noqa: BLE001
            self._error = e
            self._ready.set()

    def start(self) -> "McpSession":
        self._thread.start()
        self._ready.wait(60)
        if self._error:
            raise self._error
        return self

    def call(self, name: str, timeout: float = 600, **args):
        """-> (текст, ошибка?, число картинок)."""
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (name, args, fut))
        r = fut.result(timeout)
        text = "\n".join(c.text for c in r.content if getattr(c, "text", None))
        return text, bool(getattr(r, "is_error", getattr(r, "isError", False))), sum(1 for c in r.content if c.type == "image")

    def close(self) -> None:
        if self._loop and self._queue:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        self._thread.join(30)


@dataclass
class Indexed:
    session: McpSession
    ids: dict = field(default_factory=dict)       # путь клипа -> media_id
    data_dir: object = None
    export_dir: object = None

    def call(self, name: str, **args):
        return self.session.call(name, **args)

    def text(self, name: str, **args) -> str:
        text, err, _ = self.session.call(name, **args)
        assert not err, text
        return text

    @property
    def a(self) -> str:
        return self.ids[cv.A]

    @property
    def b(self) -> str:
        return self.ids[cv.B]

    @property
    def c(self) -> str:
        return self.ids[cv.C]


@pytest.fixture(scope="session")
def indexed(tmp_path_factory):
    if not cv.available():
        pytest.skip("нет тестовых клипов в tests/media")
    base = tmp_path_factory.mktemp("indexed")
    env = {**os.environ, "AIEDIT_DATA_DIR": str(base / "data"), "AIEDIT_EXPORT_DIR": str(base / "export")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))
    session = McpSession(params).start()
    idx = Indexed(session, data_dir=base / "data", export_dir=base / "export")
    jobs = []
    for clip, lang in ((cv.A, "auto"), (cv.B, "ru"), (cv.C, "auto")):
        text = idx.text("ingest_media", path=str(clip), language=lang)
        idx.ids[clip] = text.split()[0].split("=")[1]
        jobs.append(int(text.split()[1].split("=")[1]))
    for job in jobs:
        t0 = time.time()
        while time.time() - t0 < 1200:
            status = idx.text("get_job_status", job_id=job)
            head = status.splitlines()[0]
            if "в очереди" not in head and "идёт" not in head:
                break
            time.sleep(1)
        assert "ошибка" not in status and "готово" in head, status
    yield idx
    session.close()
