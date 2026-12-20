"""Этап 1: сервер поднимается по stdio, видит файл и отдаёт его метаданные.

Работает на настоящих клипах из tests/media и на отдельной БД во временной папке.
"""

import asyncio
import os
import shutil
import sys
import time
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
CLIPS = sorted((ROOT / "tests" / "media").glob("*.mp4"))

pytestmark = pytest.mark.skipif(not CLIPS, reason="положи клипы в tests/media")


def _text(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "text", None))


async def _call(client, name, args):
    r = await client.call_tool(name, args)
    return _text(r), bool(getattr(r, "is_error", getattr(r, "isError", False)))


async def _wait_job(client, job_id, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        status, _ = await _call(client, "get_job_status", {"job_id": job_id})
        head = status.splitlines()[0]
        if "в очереди" not in head and "идёт" not in head:
            return status
        await asyncio.sleep(0.5)
    raise TimeoutError(status)


def test_stage1_over_stdio(tmp_path):
    # клип в папке с кириллицей и пробелами
    clip_dir = tmp_path / "папка с пробелами"
    clip_dir.mkdir()
    clip = clip_dir / "мой клип (1).mp4"
    shutil.copy(CLIPS[0], clip)

    data_dir = tmp_path / "data"
    env = {**os.environ, "AIEDIT_DATA_DIR": str(data_dir)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))

    async def scenario():
        async with Client(params) as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            assert {"ingest_media", "get_job_status", "list_media", "get_overview"} <= tools

            text, err = await _call(c, "ingest_media", {"path": str(tmp_path / "нет такого.mp4")})
            assert err and "файл не найден" in text

            text, err = await _call(c, "ingest_media", {"path": str(clip), "language": "ru"})
            assert not err, text
            media_id = text.split()[0].split("=")[1]
            job_id = int(text.split()[1].split("=")[1])

            status = await _wait_job(c, job_id)
            assert "готово" in status.splitlines()[0] and "ошибка" not in status, status
            media_dir = data_dir / media_id
            assert (media_dir / "audio16k.wav").stat().st_size > 0
            assert (media_dir / "proxy.mp4").stat().st_size > 0

            overview, _ = await _call(c, "get_overview", {"media_id": media_id})
            assert "мой клип (1).mp4" in overview and "fps" in overview

            listing, _ = await _call(c, "list_media", {})
            assert media_id in listing

            # повторный ingest с тем же языком берёт стадии из кеша
            text, _ = await _call(c, "ingest_media", {"path": str(clip), "language": "ru"})
            status = await _wait_job(c, int(text.split()[1].split("=")[1]))
            assert status.count("из кеша") == status.count("\n  "), status
            return overview, status

    overview, status = asyncio.run(scenario())
    print("\n" + overview + "\n" + status)
