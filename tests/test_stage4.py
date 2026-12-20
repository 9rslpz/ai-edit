"""Этап 4: смысл кадров (SigLIP 2) и события звука (CED) на настоящих клипах через MCP.

Верные шоты размечены вручную по кадрам (см. docs/DEVIATIONS.md). Проверяем порядок выдачи (верный шот в топ-3),
а не абсолютные числа: у SigLIP нет порога «уверенно», сходство верных и неверных совпадений перекрывается.
Нужны модели и GPU.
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

A_CLIP, B_CLIP, C_CLIP = cv.A, cv.B, cv.C      # A мультяшный без речи, B русская речь, C быстрый монтаж с английской речью


def _hits(text: str) -> list[tuple[str, str]]:
    """Строки выдачи find_by_text -> [(media_id, S###)]."""
    return [(m[1], m[2]) for line in text.splitlines()[1:] if (m := re.match(r"(m\w+) \[(S\d+)\]", line))]


def test_stage4_semantic_search_and_sound_events(tmp_path):
    env = {**os.environ, "AIEDIT_DATA_DIR": str(tmp_path / "data")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))

    async def scenario():
        async with Client(params) as c:
            ids = {}
            for clip, lang in ((A_CLIP, "auto"), (B_CLIP, "ru"), (C_CLIP, "auto")):
                text, err = await _call(c, "ingest_media", {"path": str(clip), "language": lang})
                assert not err, text
                ids[clip] = text.split()[0].split("=")[1]
                status = await _wait_job(c, int(text.split()[1].split("=")[1]), timeout=900)
                assert "ошибка" not in status and "embed: готово" in status and "audio_events: готово" in status, status
            a, b, cc = ids[A_CLIP], ids[B_CLIP], ids[C_CLIP]

            async def find(q, **kw):
                text, err = await _call(c, "find_by_text", {"query": q, "top_k": 3, **kw})
                assert not err, text
                return text, _hits(text)

            # кадры, размеченные вручную: (запрос, [допустимые верные шоты в топ-3])
            checks = [
                ("extreme close-up of a man's face", {(cc, "S008"), (cc, "S002"), (cc, "S003")}),
                ("two people walking on a boardwalk by the sea", {(cc, "S006")}),
                ("a colorful cartoon illustration", {(a, "S001"), (a, "S002")}),
                ("black screen", {(cc, "S020"), (b, "S001")}),
                ("a man in a dark suit sitting in front of a blue curtain", {(cc, "S015"), (cc, "S016")}),
                ("крупный план лица мужчины", {(cc, "S008"), (cc, "S002"), (cc, "S003")}),      # по-русски
                ("люди идут по улице", {(cc, "S006"), (cc, "S011")}),
            ]
            for q, good in checks:
                text, hits = await find(q)
                assert good & set(hits), f"«{q}»: нужного шота нет в топ-3\n{text}"

            text, hits = await find("человек")                     # настоящие люди: клипы B и C, не мультфильм A
            assert hits and all(m in (b, cc) for m, _ in hits), text

            text, hits = await find("a dog", media_id=cc)          # собак в клипе нет: сходство слабое, и это сказано
            assert "совпадения слабые" in text.splitlines()[0], text
            assert "▶ кадр" in text and "сходство" in text

            text, err = await _call(c, "find_by_text", {"query": "кошка", "media_id": "mнетtakogo"})
            assert err and "list_media" in text

            # звук
            music, _ = await _call(c, "find_audio_events", {"label": "музыка", "min_prob": 0.4, "top_k": 10})
            assert all(m in music for m in (a, b, cc)), music            # музыка есть во всех трёх клипах
            speech, _ = await _call(c, "find_audio_events", {"label": "speech", "media_id": b})
            assert re.search(rf"{b} S\d+ 0\.00–[\d.]+ речь \(Speech\) 0\.9", speech), speech
            text, err = await _call(c, "find_audio_events", {"label": "абракадабра"})
            assert err and "Примеры" in text

            cards, _ = await _call(c, "get_shot_cards", {"media_id": a})
            overview, _ = await _call(c, "get_overview", {"media_id": cc})
            return cards, overview

    cards, overview = asyncio.run(scenario())
    print("\n" + cards + "\n" + overview)
    assert "звук: музыка 0.9" in cards                                  # звук в карточке шота
    assert "смысл кадров: 23 кадров в поиске" in overview and "звук: музыка 17 с" in overview
