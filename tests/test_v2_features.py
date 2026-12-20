"""Тесты новых подсистем: SettingsStore, ModelRegistry, DB v10, Pipeline queue, LLMClient/Router и API."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aiedit import db as dbm
from aiedit import llm_router, models_registry, semantic, service
from aiedit import settings as settings_mod
from aiedit.app import api as app_api
from aiedit.pipeline import Pipeline
from aiedit.vram import ModelManager


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AIEDIT_DATA_DIR", str(data_dir))
    monkeypatch.delenv("VOLUMED_OFFLINE", raising=False)
    monkeypatch.delenv("VOLUMED_LLM_ENABLED", raising=False)
    settings_mod.get_settings(reload=True)
    yield data_dir
    settings_mod.get_settings(reload=True)


def test_settings_atomic_backup_and_c_drive_guard(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    s = settings_mod.get_settings(reload=True)
    assert s.general.offline_mode is True
    assert s.models.slots.asr_ru == "gigaam-v3-e2e-rnnt"
    assert s.models.slots.objects == "yolo26m"

    # Запрет диска C:
    with pytest.raises(ValueError, match="C:"):
        settings_mod.update_settings({"general": {"export_dir": r"C:\temp\exports"}})

    # Обновление с reload слота и restart флагом
    res = settings_mod.update_settings({
        "analysis": {"asr_batch": 2},
        "general": {"export_dir": r"F:\GESSsourse\test_out"},
    })
    assert "asr_ru" in res["reloaded_slots"]
    assert "general.export_dir" in res["requires_restart"]

    cfg_path = isolated_env / "settings.json"
    assert cfg_path.exists()

    # Делаем вторую запись, чтобы появился .bak
    settings_mod.update_settings({"analysis": {"object_conf": 0.45}})
    assert (isolated_env / "settings.json.bak").exists()

    # Ломаем settings.json -> должен откатиться на .bak с предупреждением
    cfg_path.write_text("{not valid json", encoding="utf-8")
    recovered = settings_mod.get_settings(reload=True)
    assert recovered.analysis.asr_batch == 2
    assert settings_mod.settings_payload()["warnings"]

    # Приоритет ENV над файлом
    monkeypatch.setenv("VOLUMED_OFFLINE", "false")
    monkeypatch.setenv("VOLUMED_LLM_ENABLED", "true")
    eff = settings_mod.get_settings(reload=True)
    assert eff.general.offline_mode is False
    assert eff.llm.enabled is True


def test_model_registry_and_presets(isolated_env: Path):
    view = models_registry.registry_view()
    slot_ids = {sl["slot"] for sl in view["slots"]}
    assert {"vad", "langid", "asr_ru", "asr_other", "shots_primary", "shots_secondary",
            "embed", "audio_events", "beats", "objects", "llm"} <= slot_ids

    # Реальные установленные модели присутствуют
    assert models_registry.get_spec("gigaam-v3-e2e-rnnt") is not None
    assert models_registry.get_spec("nemo-parakeet-tdt-0.6b-v3") is not None
    assert models_registry.get_spec("siglip2-so400m-384") is not None
    assert models_registry.get_spec("yolo26m") is not None
    assert models_registry.get_spec("ced-base") is not None

    for preset_name, mapping in models_registry.PRESETS.items():
        for sl, mid in mapping.items():
            sp = models_registry.get_spec(mid)
            assert sp is not None and sp.slot == sl, f"preset {preset_name}: bad {sl}={mid}"


def test_model_manager_hooks_and_acquire():
    mgr = ModelManager()
    called = []
    mgr.register_unload_hook("embed", lambda: called.append("slot_hook"), by_slot=True)
    obj = mgr.get("siglip2-test", lambda: object(), slot="embed", on_unload=lambda: called.append("cb"))
    assert obj is not None
    assert mgr.status()["loaded"] is True
    assert mgr.status()["active_slot"] == "embed"

    with mgr.acquire("embed", "siglip2-test", caller="search"):
        assert mgr.status()["busy_by"] == "search"

    # Чужой слот не выгружает
    assert mgr.release(only_slot="asr_ru") is False
    assert mgr.status()["loaded"] is True

    # Совпадающий слот выгружает и вызывает хуки
    assert mgr.release(only_slot="embed") is True
    assert mgr.status()["loaded"] is False
    assert "cb" in called and "slot_hook" in called


def test_db_v10_library_and_pipeline_queue(isolated_env: Path):
    db_path = isolated_env / "test.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        assert ver == 10

        now = time.time()
        with con:
            con.execute(
                "INSERT INTO media(id, path, hash, duration, width, height, language, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("m0000000001", str(isolated_env / "clip.mp4"), "h1", 12.5, 1920, 1080, "auto", now, now),
            )
        # Теги и коллекции
        t = service.tag_create(con, "b-roll")
        assert t["name"] == "b-roll"
        tags = service.media_tag_set(con, "m0000000001", "b-roll", attach=True)
        assert len(tags) == 1
        col = service.collection_create(con, "Ролик 1")
        service.collection_set_media(con, col["id"], "m0000000001", attach=True)
        items = service.library_list(con, tag="b-roll", collection_id=col["id"])
        assert len(items) == 1

        # Смена языка инвалидирует только asr
        with con:
            con.execute(
                "INSERT INTO stage_cache(media_id, stage, analyzer_version, finished_at) VALUES (?, 'asr', '2:auto', ?)",
                ("m0000000001", now),
            )
            con.execute(
                "INSERT INTO stage_cache(media_id, stage, analyzer_version, finished_at) VALUES (?, 'vad', '1', ?)",
                ("m0000000001", now),
            )
        upd = service.media_update(con, "m0000000001", language="ru", notes="важный дубль", status="archived")
        assert upd["invalidated_stages"] == ["asr"]
        assert upd["item"]["status"] == "archived"
        assert upd["item"]["notes"] == "важный дубль"
        have = {r[0] for r in con.execute("SELECT stage FROM stage_cache WHERE media_id='m0000000001'")}
        assert have == {"vad"}

        # Очередь: пауза, приоритет, отмена
        pipe = Pipeline(db_path=db_path)
        pipe.pause()
        assert pipe.is_paused() is True
        jid = pipe.submit(con, "m0000000001", force=False, only_stages={"vad"}, priority=5)
        snap = pipe.queue_snapshot(con)
        assert snap["paused"] is True
        assert any(x["job_id"] == jid for x in snap["items"])
        assert pipe.cancel(con, jid) is True
        assert con.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "cancelled"
        pipe.resume()
        assert pipe.is_paused() is False


def test_llm_router_fallback_when_disabled(isolated_env: Path):
    exp = llm_router.expand_frame_query("человек идёт по улице")
    assert exp["used_llm"] is False
    assert exp["expanded"] == "человек идёт по улице"
    route = llm_router.route_search("где он смеётся")
    assert route["used_llm"] is False
    assert route["calls"] == [{"kind": "frame", "query": "где он смеётся"}]


def test_api_new_endpoints_and_token_guard(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = isolated_env / "api.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
    monkeypatch.setattr(dbm.config, "DB_PATH", db_path)
    monkeypatch.setattr(dbm.config, "DATA_DIR", isolated_env)

    pipe = Pipeline(db_path=db_path)
    app = app_api.create_app(pipe, {"testserver"})
    client = TestClient(app)
    hdr = {"X-Volumed-Token": app_api.TOKEN}

    # Без токена изменяющий запрос отклонён (403)
    assert client.patch("/api/settings", json={"general": {"offline_mode": True}}).status_code == 403

    r_get = client.get("/api/settings")
    assert r_get.status_code == 200
    assert "settings" in r_get.json()

    r_patch = client.patch("/api/settings", headers=hdr, json={"library": {"default_sort": "name_asc"}})
    assert r_patch.status_code == 200
    assert r_patch.json()["settings"]["library"]["default_sort"] == "name_asc"

    assert client.get("/api/models").status_code == 200
    assert client.post("/api/models/unload", headers=hdr, json={}).status_code == 200
    assert client.get("/api/library").status_code == 200
    assert client.get("/api/queue").status_code == 200
    assert client.get("/api/llm/status").status_code == 200
    assert client.post("/api/tags", headers=hdr, json={"name": "interview"}).status_code == 200
    assert client.post("/api/collections", headers=hdr, json={"name": "Montage"}).status_code == 200
    assert client.post("/api/llm/search", headers=hdr, json={"query": "кот"}).status_code == 200
