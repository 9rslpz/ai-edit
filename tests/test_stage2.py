"""Этап 2: речь на настоящих клипах через MCP (нужны скачанные модели и GPU)."""

import asyncio
import os
import sys
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from test_stage1 import ROOT, _call, _wait_job

MEDIA = ROOT / "tests" / "media"
RU = MEDIA / "video5424589616638373659.mp4"
EN = MEDIA / "video5424589616638373660.mp4"

pytestmark = pytest.mark.skipif(not (RU.exists() and EN.exists()), reason="нет тестовых клипов")


def test_stage2_speech(tmp_path):
    env = {**os.environ, "AIEDIT_DATA_DIR": str(tmp_path / "data")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "aiedit.server"], env=env, cwd=str(ROOT))

    async def scenario():
        async with Client(params) as c:
            ids = {}
            for clip, lang in ((RU, "ru"), (EN, "auto")):
                text, err = await _call(c, "ingest_media", {"path": str(clip), "language": lang})
                assert not err, text
                ids[clip] = text.split()[0].split("=")[1]
                status = await _wait_job(c, int(text.split()[1].split("=")[1]), timeout=600)
                assert "ошибка" not in status, status

            ru, en = ids[RU], ids[EN]
            overview, _ = await _call(c, "get_overview", {"media_id": ru})
            assert "языки: ru 100%" in overview, overview

            transcript, _ = await _call(c, "get_transcript", {"media_id": ru})
            assert "смерти" in transcript and "[0." in transcript

            words, _ = await _call(c, "get_transcript", {"media_id": ru, "start": 0, "end": 3, "words": True})
            lines = words.splitlines()[1:]
            assert lines and all("–" in l for l in lines)
            starts = [float(l.split("–")[0]) for l in lines]
            assert starts == sorted(starts) and starts[0] < 1.0

            hits, _ = await _call(c, "find_in_speech", {"query": "умерает близкий", "media_id": ru})
            assert hits.startswith(ru) and "умирает" in hits

            en_text, _ = await _call(c, "get_transcript", {"media_id": en})
            assert " en] " in en_text and "diversity" in en_text.lower()

            silences, _ = await _call(c, "get_silences", {"media_id": en, "min_ms": 1000})
            assert "пауз ≥1000 мс" in silences

            text, err = await _call(c, "get_transcript", {"media_id": "mнетtakogo"})
            assert err and "list_media" in text

    asyncio.run(scenario())
