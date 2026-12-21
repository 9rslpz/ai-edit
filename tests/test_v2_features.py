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
        assert ver == 11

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
    assert client.get("/api/window/focus").json()["focused"] is False


def test_analyzers_respect_dynamic_settings(isolated_env: Path):
    from aiedit.analyzers import audio_events, objects, shots, vad
    from aiedit.media import Media

    dummy = Media(id="m0000000099", path=Path("x.mp4"), duration=10.0, fps=30.0,
                  width=640, height=360, audio_tracks=1, language="auto")
    v_shots_1 = shots.Shots().cache_version(dummy)
    v_vad_1 = vad.Vad().cache_version(dummy)
    v_obj_1 = objects.Objects().cache_version(dummy)
    v_aud_1 = audio_events.AudioEvents().cache_version(dummy)

    settings_mod.update_settings({
        "analysis": {
            "shot_threshold": 0.7,
            "vad_min_silence_ms": 500,
            "object_conf": 0.55,
            "audio_event_conf": 0.4,
        }
    })
    assert shots.Shots().cache_version(dummy) != v_shots_1
    assert vad.Vad().cache_version(dummy) != v_vad_1
    assert objects.Objects().cache_version(dummy) != v_obj_1
    assert audio_events.AudioEvents().cache_version(dummy) != v_aud_1

    # summarize() должен учитывать переданный min_area
    frames = [(0.0, [("person", 0.02, 0.9, 1)]), (0.25, [("person", 0.02, 0.9, 1)])]
    rows_lo, _, _ = objects.summarize(frames, 0, 1, min_area=0.005)
    rows_hi, _, _ = objects.summarize(frames, 0, 1, min_area=0.1)
    assert len(rows_lo) == 1 and len(rows_hi) == 0


def test_stale_detection_distinguishes_asr_ru_and_other(isolated_env: Path):
    db_path = isolated_env / "stale.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
        now = time.time()
        with con:
            con.execute(
                "INSERT INTO media(id, path, hash, duration, width, height, language, created_at, updated_at) "
                "VALUES ('m0000000002', 'a.mp4', 'h2', 10, 640, 360, 'en', ?, ?)",
                (now, now),
            )
            con.execute(
                "INSERT INTO media_stage_meta(media_id, stage, model_id, cache_fingerprint, updated_at) "
                "VALUES ('m0000000002', 'asr', 'nemo-parakeet-tdt-0.6b-v3', 'nemo-parakeet-tdt-0.6b-v3:fp32', ?)",
                (now,),
            )
        assert service.media_stale_stages(con, "m0000000002") == []
        # Меняем только asr_ru -> английское видео НЕ должно стать stale
        settings_mod.update_settings({"models": {"slots": {"asr_ru": "gigaam-v3-e2e-rnnt-int8"}}})
        assert service.media_stale_stages(con, "m0000000002") == []
        # Меняем asr_other -> английское видео ДОЛЖНО стать stale
        settings_mod.update_settings({"models": {"slots": {"asr_other": "nemo-parakeet-tdt-0.6b-v3-int8"}}})
        assert service.media_stale_stages(con, "m0000000002") == ["asr"]


def test_api_archive_restore_and_delete_media(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = isolated_env / "lib.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
        now = time.time()
        with con:
            con.execute(
                "INSERT INTO media(id, path, hash, duration, width, height, language, created_at, updated_at) "
                "VALUES ('m0000000003', 'v.mp4', 'h3', 5, 640, 360, 'ru', ?, ?)",
                (now, now),
            )
    monkeypatch.setattr(dbm.config, "DB_PATH", db_path)
    monkeypatch.setattr(dbm.config, "DATA_DIR", isolated_env)
    app = app_api.create_app(Pipeline(db_path=db_path), {"testserver"})
    client = TestClient(app)
    hdr = {"X-Volumed-Token": app_api.TOKEN}

    # Исключить в архив
    r = client.patch("/api/media/m0000000003", headers=hdr, json={"status": "archived"})
    assert r.status_code == 200 and r.json()["item"]["status"] == "archived"
    assert len(client.get("/api/library?status=archived").json()["items"]) == 1
    assert len(client.get("/api/library?status=active").json()["items"]) == 0

    # Вернуть в активную библиотеку
    r = client.patch("/api/media/m0000000003", headers=hdr, json={"status": "active"})
    assert r.status_code == 200 and r.json()["item"]["status"] == "active"

    # Полностью убрать из библиотеки
    r = client.delete("/api/media/m0000000003", headers=hdr)
    assert r.status_code == 200
    assert len(client.get("/api/library").json()["items"]) == 0


def test_app_server_clean_shutdown(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    from aiedit.app import __main__ as app_main

    db_path = isolated_env / "srv.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
    monkeypatch.setattr(dbm.config, "DB_PATH", db_path)
    monkeypatch.setattr(dbm.config, "DATA_DIR", isolated_env)

    port = app_main._free_port()
    server, thread, _bridge, pipe = app_main._serve(port)
    assert server.started is True
    assert app_main._is_volumed(port) is True
    app_main._shutdown(server, thread, pipe)
    assert not thread.is_alive()
    assert app_main._port_free(port) is True


def test_long_shot_multi_peak_search_and_query_clean(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    import numpy as np

    assert service._clean_visual_query("all moments when someone take a sip") == "someone take a sip"
    assert service._clean_visual_query("покажи все моменты где человек пьёт") == "человек пьёт"

    db_path = isolated_env / "peaks.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
        now = time.time()
        with con:
            con.execute(
                "INSERT INTO media(id, path, hash, duration, width, height, language, created_at, updated_at) "
                "VALUES ('m0000000010', 'long.mp4', 'h10', 120.0, 640, 360, 'en', ?, ?)",
                (now, now),
            )
            con.execute(
                "INSERT INTO shots(media_id, idx, start, end, start_frame, end_frame, transition_in, agreement) "
                "VALUES ('m0000000010', 0, 0.0, 120.0, 0, 3600, 'start', 'start')"
            )
            rows = [("m0000000010", 0, float(i * 2), i) for i in range(60)]
            con.executemany("INSERT INTO shot_frames(media_id, shot_idx, time, row) VALUES (?,?,?,?)", rows)

        monkeypatch.setattr(dbm.config, "DATA_DIR", isolated_env)
        monkeypatch.setattr(semantic, "media_dir", lambda mid: isolated_env / mid)
        (isolated_env / "m0000000010").mkdir(parents=True, exist_ok=True)

        # 60 кадров размерностью 4: пики на t=20 (row 10) и t=90 (row 45)
        emb = np.zeros((60, 4), dtype=np.float16)
        emb[:, 1] = 1.0
        emb[10] = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float16)
        emb[45] = np.array([0.9, 0.1, 0.0, 0.0], dtype=np.float16)
        np.save(isolated_env / "m0000000010" / "embeddings_siglip2-so400m-384.npy", emb)
        semantic.clear_cache()

        q = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        hits = semantic.search(con, q, "m0000000010", top_k=5, min_gap_s=10.0)
        assert len(hits) >= 2
        assert abs(hits[0].time - 20.0) < 0.1
        assert abs(hits[1].time - 90.0) < 0.1


def test_exclusions_and_shot_merge_api(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    # Проверяем английские метаданные в ModelRegistry
    reg = models_registry.registry_view()
    assert all(sl.get("title_en") for sl in reg["slots"])
    assert all(opt.get("notes_en") for sl in reg["slots"] for opt in sl["options"])

    db_path = isolated_env / "excl.sqlite"
    with closing(dbm.connect(db_path)) as con:
        dbm.migrate(con)
        now = time.time()
        with con:
            con.execute(
                "INSERT INTO media(id, path, hash, duration, width, height, language, created_at, updated_at) "
                "VALUES ('m0000000020', 'cut.mp4', 'h20', 20.0, 640, 360, 'en', ?, ?)",
                (now, now),
            )
            con.executemany(
                "INSERT INTO shots(media_id, idx, start, end, start_frame, end_frame, transition_in, agreement) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("m0000000020", 0, 0.0, 8.0, 0, 240, "start", "start"),
                    ("m0000000020", 1, 8.0, 14.0, 240, 420, "cut", "omni_only"),
                    ("m0000000020", 2, 14.0, 20.0, 420, 600, "cut", "both"),
                ],
            )
            con.execute(
                "INSERT INTO words(media_id, chunk_idx, start, end, text, lang) "
                "VALUES ('m0000000020', 0, 9.0, 9.5, 'coffee', 'en')"
            )
            con.execute(
                "INSERT INTO words(media_id, chunk_idx, start, end, text, lang) "
                "VALUES ('m0000000020', 1, 15.0, 15.5, 'coffee', 'en')"
            )

    monkeypatch.setattr(dbm.config, "DB_PATH", db_path)
    monkeypatch.setattr(dbm.config, "DATA_DIR", isolated_env)
    app = app_api.create_app(Pipeline(db_path=db_path), {"testserver"})
    client = TestClient(app)
    hdr = {"X-Volumed-Token": app_api.TOKEN}

    # Исключаем первый момент 'coffee' (8.5..10.0)
    r = client.post("/api/media/m0000000020/exclusions", headers=hdr, json={
        "kind": "speech", "start": 8.5, "end": 10.0, "query": "coffee",
    })
    assert r.status_code == 200
    hits = client.post("/api/search", headers=hdr, json={
        "kind": "speech", "query": "coffee", "media_id": "m0000000020",
    }).json()["items"]
    assert len(hits) == 1 and hits[0]["start"] == 15.0

    # Сливаем ложную склейку на шоте idx=1 -> остаётся 2 шота (0..14 и 14..20)
    rm = client.post("/api/media/m0000000020/shots/1/merge", headers=hdr, json={})
    assert rm.status_code == 200
    shots = rm.json()["items"]
    assert len(shots) == 2
    assert shots[0]["start"] == 0.0 and shots[0]["end"] == 14.0
    assert shots[1]["idx"] == 1 and shots[1]["start"] == 14.0 and shots[1]["end"] == 20.0

    # Сброс исключений возвращает оба совпадения
    assert client.delete("/api/media/m0000000020/exclusions", headers=hdr).json()["removed"] == 1
    hits2 = client.post("/api/search", headers=hdr, json={
        "kind": "speech", "query": "coffee", "media_id": "m0000000020",
    }).json()["items"]
    assert len(hits2) == 2

    # Лёгкий signals/mini
    mini = client.get("/api/media/m0000000020/signals/mini?bins=128")
    assert mini.status_code == 200
    assert mini.json()["bins"] == 128 and mini.json()["duration"] == 20.0
