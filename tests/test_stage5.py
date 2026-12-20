"""Этап 5: ритм, громкость, движение, объекты на настоящих клипах через MCP (нужны модели и GPU)."""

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


def test_stage5_rhythm_motion_objects(tmp_path):
    env = {**os.environ, "AIEDIT_DATA_DIR": str(tmp_path / "data")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))

    async def scenario():
        async with Client(params) as c:
            ids = {}
            for clip, lang in ((cv.A, "auto"), (cv.B, "ru"), (cv.C, "auto")):
                text, err = await _call(c, "ingest_media", {"path": str(clip), "language": lang})
                assert not err, text
                ids[clip] = text.split()[0].split("=")[1]
                status = await _wait_job(c, int(text.split()[1].split("=")[1]), timeout=900)
                assert "ошибка" not in status and all(f"{s}: готово" in status for s in ("beats", "loudness", "motion", "objects")), status
            a, b, cc = ids[cv.A], ids[cv.B], ids[cv.C]

            out = {}
            for name, args in {
                "ov_a": ("get_overview", {"media_id": a}), "ov_b": ("get_overview", {"media_id": b}),
                "ov_c": ("get_overview", {"media_id": cc}),
                "beats_c": ("get_beats", {"media_id": cc}), "down_c": ("get_beats", {"media_id": cc, "downbeats_only": True}),
                "beats_b": ("get_beats", {"media_id": b}),
                "obj_c": ("get_objects", {"media_id": cc}), "tie": ("get_objects", {"media_id": cc, "label": "галстук"}),
                "person_b": ("get_objects", {"media_id": b, "label": "person"}),
                "mot_b": ("get_motion_profile", {"media_id": b, "bins": 4}), "mot_c": ("get_motion_profile", {"media_id": cc, "bins": 6}),
                "cards_c": ("get_shot_cards", {"media_id": cc, "limit": 6}), "cards_b": ("get_shot_cards", {"media_id": b, "limit": 3}),
            }.items():
                out[name] = (await _call(c, args[0], args[1]))[0]
            text, err = await _call(c, "get_objects", {"media_id": b, "label": "единорог"})
            assert err and "Примеры" in text
            return out

    o = asyncio.run(scenario())
    print("\n" + o["ov_c"] + "\n" + o["cards_c"])

    bpm = lambda t: float(re.search(r"≈\s*(\d+) BPM", t)[1])
    assert 90 <= bpm(o["ov_a"]) <= 105 and 95 <= bpm(o["ov_c"]) <= 112              # клипы A и C ритмичные (~97 и ~103 BPM)
    assert "ритмичной музыки нет" in o["ov_b"] and "битов в этом диапазоне нет" in o["beats_b"]   # речь без музыки: битов нет
    assert re.search(r"битов: 7, сильных долей: 7", o["down_c"]) and o["beats_c"].count("▲") == 7

    assert "человек (person)" in o["obj_c"] and "галстук (tie)" in o["obj_c"]
    assert "галстук" in o["tie"] and "S001" in o["tie"]
    assert "человек" in o["person_b"] and "треков" in o["person_b"]

    levels = lambda t: re.findall(r"движение [\d.]+ (низкое|среднее|высокое)", t)
    assert set(levels(o["mot_b"])) == {"низкое"}                                      # говорящая голова почти неподвижна
    assert levels(o["mot_c"])[2:4] == ["высокое", "высокое"]                          # быстрый монтаж в середине клипа C

    assert "биты:" in o["cards_c"] and "громкость:" in o["cards_c"] and "объекты: человек" in o["cards_c"]
    assert "движение: высокое" in o["cards_c"] and "движение: низкое" in o["cards_b"]
    assert "чашка" not in o["cards_b"]                                                # шум (микро-детекции) отфильтрован
