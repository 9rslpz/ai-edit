"""Этап 3: шоты на настоящих клипах через MCP (нужны модели и GPU).

Контрольное видео собирается из клипов tests/media с известными границами (см. control_video.py),
поэтому «ручной подсчёт» склеек известен заранее.
"""

import asyncio
import os
import re
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

import control_video as cv
from test_stage1 import ROOT, _call, _wait_job

pytestmark = pytest.mark.skipif(not cv.available(), reason="нет тестовых клипов")


def _parse(cards: str):
    """[S003] 11.50–12.00 ... | переход: растворение 11.00–12.00 | ..."""
    out = []
    for line in cards.splitlines()[1:]:
        m = re.match(r"\[S(\d+)\] ([\d.]+)–([\d.]+) .*?переход: (\S+)", line)
        out.append((int(m[1]), float(m[2]), float(m[3]), m[4], line))
    return out


def test_stage3_control_video(tmp_path):
    video = cv.build(tmp_path / "папка с пробелами" / "контрольное видео.mp4")
    env = {**os.environ, "AIEDIT_DATA_DIR": str(tmp_path / "data")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))

    async def scenario():
        async with Client(params) as c:
            text, err = await _call(c, "ingest_media", {"path": str(video)})
            assert not err, text
            media_id = text.split()[0].split("=")[1]
            status = await _wait_job(c, int(text.split()[1].split("=")[1]), timeout=300)
            assert "shots: готово" in status and "ошибка" not in status, status

            cards, _ = await _call(c, "get_shot_cards", {"media_id": media_id})
            overview, _ = await _call(c, "get_overview", {"media_id": media_id})
            part, _ = await _call(c, "get_shot_cards", {"media_id": media_id, "start": 11, "end": 13})
            return cards, overview, part

    cards, overview, part = asyncio.run(scenario())
    print("\n" + cards + "\n" + overview)
    shots = _parse(cards)
    # 7 шотов: 6 границ (внутренняя склейка клипа A, три перехода, жёсткая склейка с проявлением, джамп-кат)
    assert len(shots) == 7, cards
    expected = [("склейка", 4.93), ("затемнение", 6.17), ("растворение", 11.5), ("затемнение", 16.5),
                ("шторка", 21.65), ("склейка", 27.3)]
    for (idx, start, end, kind, line), (want_kind, want_t) in zip(shots[1:], expected):
        assert kind == want_kind and abs(start - want_t) < 0.15, line
    assert abs(shots[-1][2] - 33.3) < 0.1
    assert all(abs(a[2] - b[1]) < 1e-6 for a, b in zip(shots, shots[1:]))     # без дыр

    # TransNetV2 подтвердил жёсткие склейки, а шторку и джамп-кат пропустил: это видно в карточках
    assert "TransNetV2 границу не подтвердил" in shots[5][4] and "TransNetV2 границу не подтвердил" in shots[6][4]
    assert "TransNetV2 границу не подтвердил" not in shots[1][4] + shots[3][4]
    assert "⚠" not in cards                                                   # лишних склеек TransNetV2 не видит
    assert "шоты: 7" in overview and "растворение 1" in overview
    assert part.startswith("шотов: 2") and "растворение" in part              # диапазон 11–13 с: шоты 3 и 4
