"""Приложение VOLUMED: HTTP API, защита и экспорт на настоящих клипах.

Сервер приложения запускается отдельным процессом (python -m aiedit.app --no-window) на тех же временных данных,
что проиндексировала фикстура indexed. Окно не открывается: проверяется всё, кроме самой отрисовки WebView2.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from test_stage1 import ROOT


class App:
    def __init__(self, base: str, token: str):
        self.base, self.token = base, token

    def call(self, method: str, path: str, body=None, *, token: bool = True, host: str | None = None, headers: dict | None = None):
        """-> (HTTP-код, тело: JSON или bytes, заголовки)."""
        h = {"Content-Type": "application/json", **(headers or {})}
        if token:
            h["X-Volumed-Token"] = self.token
        if host:
            h["Host"] = host
        req = urllib.request.Request(self.base + urllib.parse.quote(path, safe="/?=&%"), method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            r = urllib.request.urlopen(req, timeout=120)
            status, data, hdr = r.status, r.read(), {k.title(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            status, data, hdr = e.code, e.read(), {k.title(): v for k, v in e.headers.items()}
        ctype = hdr.get("Content-Type", "")
        return status, (json.loads(data) if "json" in ctype and data else data), hdr

    def ok(self, method: str, path: str, body=None):
        status, data, _ = self.call(method, path, body)
        assert status == 200, (status, data)
        return data


@pytest.fixture(scope="session")
def app(indexed):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "AIEDIT_DATA_DIR": str(indexed.data_dir), "AIEDIT_EXPORT_DIR": str(indexed.export_dir)}
    proc = subprocess.Popen([sys.executable, "-m", "aiedit.app", "--no-window", "--port", str(port)], env=env, cwd=str(ROOT),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                html = urllib.request.urlopen(base + "/", timeout=2).read().decode()
                break
            except OSError:
                assert proc.poll() is None, "приложение завершилось при запуске"
                time.sleep(0.5)
        else:
            pytest.fail("приложение не запустилось за 60 секунд")
        yield App(base, re.search(r'name="volumed-token" content="([^"]+)"', html)[1])
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_index_static_and_guards(app):
    status, html, hdr = app.call("GET", "/", token=False)
    text = html.decode()
    assert status == 200 and "VOLUMED" in text and "__TOKEN__" not in text and "__V__" not in text
    assert hdr.get("Cache-Control") == "no-store"
    for path, ctype in (("/static/css/volumed.css", "text/css"), ("/static/favicon.svg", "image/svg")):
        s, body, h = app.call("GET", path, token=False)
        assert s == 200 and ctype in h.get("Content-Type", "") and len(body) > 100, path
    fonts = sorted((ROOT / "src" / "aiedit" / "app" / "static" / "fonts").glob("*.ttf"))
    assert len(fonts) >= 2
    s, body, _ = app.call("GET", f"/static/fonts/{fonts[0].name}", token=False)
    assert s == 200 and body[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO")
    # чужой Host (DNS-rebinding) отклоняется, изменяющий запрос без токена или с чужим токеном тоже
    s, d, _ = app.call("GET", "/api/health", host="evil.example.com")
    assert s == 403 and "чужим адресом" in d["error"]
    s, d, _ = app.call("POST", "/api/plans", {}, token=False)
    assert s == 403 and "токена" in d["error"]
    s, d, _ = app.call("POST", "/api/plans", {}, headers={"X-Volumed-Token": "wrong-token"}, token=False)
    assert s == 403
    # выйти из папки статики нельзя
    assert app.call("GET", "/static/..%2f..%2fconfig.py", token=False)[0] in (400, 404)
    assert app.call("GET", "/static/../../../config.py", token=False)[0] in (400, 404)
    assert app.ok("GET", "/api/health") == {"app": "VOLUMED", "ok": True}


def test_library_detail_and_errors(app, indexed):
    items = app.ok("GET", "/api/media")["items"]
    assert {i["id"] for i in items} >= {indexed.a, indexed.b, indexed.c}
    by = {i["id"]: i for i in items}
    assert all(by[m]["ready"] and by[m]["exists"] and by[m]["duration"] > 5 and by[m]["shots"] for m in (indexed.a, indexed.b, indexed.c))
    assert by[indexed.b]["language"] == "ru" and by[indexed.a]["language"] == "auto"
    d = app.ok("GET", f"/api/media/{indexed.b}")
    assert d["speech"]["words"] > 20 and d["speech"]["languages"][0]["lang"] == "ru" and d["stages"]["asr"] is True
    assert d["shots"]["count"] >= 1 and d["job"]["status"] in ("done", "done_with_errors")
    s, e, _ = app.call("GET", "/api/media/mнет")
    assert s == 404 and "нет файла" in e["error"]
    s, e, _ = app.call("POST", "/api/media", {"path": r"D:\нет\такого.mp4"})
    assert s == 400 and "файл не найден" in e["error"]
    s, e, _ = app.call("POST", "/api/media", {"path": str(ROOT / "tests" / "media"), "language": "de"})
    assert s == 400 and "Язык речи" in e["error"]
    assert app.call("GET", "/api/jobs/999999")[0] == 404
    # повторное добавление того же файла находит готовый анализ и ничего не пересчитывает
    from control_video import C
    r = app.ok("POST", "/api/media", {"path": str(C)})
    assert r["media_id"] == indexed.c and r["existed"] is True
    assert app.ok("GET", f"/api/jobs/{r['job_id']}")["status"] in ("queued", "running", "done", "done_with_errors")


def test_search_and_highlights(app, indexed):
    r = app.ok("POST", "/api/search", {"kind": "speech", "query": "смерти боится", "media_id": indexed.b, "top_k": 2})["items"]
    assert r and r[0]["media_id"] == indexed.b and "смерт" in r[0]["text"].lower() and r[0]["end"] > r[0]["start"] >= 0
    fr = app.ok("POST", "/api/search", {"kind": "frame", "query": "two people walking on a street", "media_id": indexed.c, "top_k": 3})["items"]
    assert len(fr) == 3 and fr[0]["score"] >= fr[1]["score"] >= fr[2]["score"] and fr[0]["thumb"].startswith("/api/media/")
    snd = app.ok("POST", "/api/search", {"kind": "sound", "query": "речь", "media_id": indexed.b, "top_k": 2, "min_prob": 0.5})["items"]
    assert snd and snd[0]["end"] > snd[0]["start"]
    assert app.ok("POST", "/api/search", {"kind": "object", "query": "галстук", "media_id": indexed.c, "top_k": 3})["items"]
    s, e, _ = app.call("POST", "/api/search", {"kind": "object", "query": "единорог"})
    assert s == 400 and e["error"]
    assert app.call("POST", "/api/search", {"kind": "нечто", "query": "q"})[0] == 422
    h = app.ok("POST", "/api/highlights", {"media_id": indexed.c, "query": "two people walking on a street", "top_k": 3})["items"]
    assert len(h) == 3 and h[0]["score"] >= h[1]["score"] and h[0]["parts"] and 2.0 <= h[0]["end"] - h[0]["start"] <= 12.0
    s, e, _ = app.call("POST", "/api/highlights", {"media_id": indexed.c, "weights": {"скорость": 1}})
    assert s == 400 and "motion" in e["error"]
    assert app.call("POST", "/api/highlights", {"media_id": indexed.c, "top_k": 0})[0] == 400
    b = app.ok("POST", "/api/snap/beat", {"media_id": indexed.c, "time": 2.7})
    assert b["beat"] == pytest.approx(2.72, abs=0.01)
    assert app.ok("POST", "/api/snap/speech", {"media_id": indexed.b, "time": 2.0})["inside_speech"] is True
    assert app.ok("POST", "/api/snap/speech", {"media_id": indexed.a, "time": 3.0})["no_speech"] is True


def test_media_files_frames_and_signals(app, indexed):
    s, jpg, h = app.call("GET", f"/api/media/{indexed.c}/frame?t=9.37&w=240")
    assert s == 200 and h["Content-Type"] == "image/jpeg" and jpg[:3] == b"\xff\xd8\xff" and len(jpg) > 1500
    assert app.call("GET", "/api/media/mнет/frame?t=1")[0] == 404
    assert app.call("GET", f"/api/media/{indexed.c}/frame?t=1&w=5")[0] == 422
    pb = app.ok("GET", f"/api/media/{indexed.c}/playback")
    assert pb["status"] in ("ready", "running") and pb["url"].endswith("/video")
    for _ in range(60):
        if pb["status"] == "ready":
            break
        time.sleep(1)
        pb = app.ok("GET", f"/api/media/{indexed.c}/playback")
    assert pb["status"] == "ready"
    s, body, h = app.call("GET", f"/api/media/{indexed.c}/video", headers={"Range": "bytes=0-99"})
    assert s == 206 and len(body) == 100 and h["Content-Range"].startswith("bytes 0-99/") and h.get("Accept-Ranges") == "bytes"
    sig = app.ok("GET", f"/api/media/{indexed.c}/signals?bins=80")
    assert any(isinstance(v, list) and len(v) == 80 for v in sig.values())
    sh = app.ok("GET", f"/api/media/{indexed.c}/shots")["items"]
    assert len(sh) >= 2
    one = app.ok("GET", f"/api/media/{indexed.c}/shots/{len(sh) - 1}")
    assert one["end"] > one["start"]
    tr = app.ok("GET", f"/api/media/{indexed.b}/transcript?start=0&end=6&words=true")["items"]
    assert tr and tr[0]["start"] < 6


def test_plan_lifecycle_and_export(app, indexed):
    plan = app.ok("POST", "/api/plans", {"name": "Тестовый монтаж"})
    pid = plan["id"]
    try:
        assert plan["name"] == "Тестовый монтаж" and plan["plan"]["clips"] == [] and plan["clips"] == 0
        data = {"name": "Тестовый монтаж", "fps": 30, "width": 1920, "height": 1080,
                "clips": [{"media_id": indexed.c, "src_in": 8.0, "src_out": 11.0, "track": "V1"},
                          {"media_id": indexed.b, "src_in": 1.0, "src_out": 3.5, "track": "V1", "note": "речь"}],
                "markers": [{"time": 0.5, "color": "green", "name": "бит", "comment": "под музыку"}]}
        saved = app.ok("PUT", f"/api/plans/{pid}", data)
        assert saved["clips"] == 2 and saved["duration"] == pytest.approx(5.5)
        assert app.ok("GET", f"/api/plans/{pid}")["plan"]["markers"][0]["name"] == "бит"
        assert pid in [p["id"] for p in app.ok("GET", "/api/plans")["items"]]
        v = app.ok("POST", "/api/plans/validate", data)
        assert v["ok"] is True and v["duration"] == pytest.approx(5.5)
        bad = app.ok("POST", "/api/plans/validate", {"clips": [{"media_id": indexed.c, "src_in": 5, "src_out": 4000}]})
        assert bad["ok"] is False and bad["errors"]
        assert app.ok("POST", "/api/plans/validate", {"clips": []})["ok"] is False
        s, e, _ = app.call("PUT", f"/api/plans/{pid}", {"name": "x", "clips": "не список"})
        assert s == 400 and "списком" in e["error"]
        # экспорт: файл появляется только во временной папке тестов, имя очищается от запрещённых символов
        out = app.ok("POST", "/api/plans/export", {"plan": data, "name": 'a/b:"тест"'})
        path = Path(out["path"])
        assert path.is_file() and path.parent == Path(indexed.export_dir) and path.suffix == ".xml" and "/" not in path.name
        xml = path.read_text(encoding="utf-8")
        assert xml.startswith("<?xml") and "<xmeml" in xml and "<marker>" in xml and "бит" in xml
        s, e, _ = app.call("POST", "/api/plans/export", {"plan": {"clips": []}})
        assert s == 400 and "не прошёл проверку" in e["error"]
    finally:
        assert app.ok("DELETE", f"/api/plans/{pid}") == {"ok": True}
    assert app.call("GET", f"/api/plans/{pid}")[0] == 404
    assert app.call("DELETE", f"/api/plans/{pid}")[0] == 404


def test_system_and_cache(app, indexed):
    sysinfo = app.ok("GET", "/api/system")
    assert sysinfo["gpu"]["name"] and sysinfo["models"] and all(m["ok"] for m in sysinfo["models"])
    assert app.ok("POST", "/api/system/clear-cache", {"media_id": indexed.c})["freed"] >= 0
    s, e, _ = app.call("POST", "/api/pick-files", {})
    assert s == 400 and "только в приложении" in e["error"]


def test_add_reanalyze_and_remove_media(app, indexed, tmp_path):
    """Новый файл проходит весь путь: добавить -> анализ -> пересчитать -> убрать. Исходник при этом остаётся на месте."""
    from aiedit import config
    from control_video import C

    clip = tmp_path / "короткий клип.mp4"
    subprocess.run([config.FFMPEG, "-nostdin", "-y", "-v", "error", "-ss", "8", "-t", "3", "-i", str(C), "-c:v", "libx264", "-crf", "30",
                    "-preset", "ultrafast", "-c:a", "aac", str(clip)], check=True, stdin=subprocess.DEVNULL)
    r = app.ok("POST", "/api/media", {"path": str(clip)})
    mid = r["media_id"]
    assert r["existed"] is False and r["item"]["name"] == clip.name and mid not in (indexed.a, indexed.b, indexed.c)

    def wait_done(job_id):
        for _ in range(240):
            j = app.ok("GET", f"/api/jobs/{job_id}")
            if j["status"] not in ("queued", "running"):
                return j
            time.sleep(1)
        pytest.fail("анализ не закончился за 4 минуты")

    assert wait_done(r["job_id"])["status"] in ("done", "done_with_errors")
    assert app.ok("GET", f"/api/media/{mid}")["ready"] is True
    again = app.ok("POST", f"/api/media/{mid}/reanalyze")
    assert again["job_id"] != r["job_id"] and wait_done(again["job_id"])["status"] in ("done", "done_with_errors")
    assert app.call("GET", f"/api/media/{mid}/frame?t=1&w=160")[0] == 200
    assert (Path(indexed.data_dir) / mid).is_dir()

    freed = app.ok("DELETE", f"/api/media/{mid}")["freed"]
    assert freed > 0 and clip.is_file()                                     # индекс и производные файлы стёрты, видео нет
    assert not (Path(indexed.data_dir) / mid).exists()
    assert app.call("GET", f"/api/media/{mid}")[0] == 404
    assert mid not in [i["id"] for i in app.ok("GET", "/api/media")["items"]]
    assert app.call("DELETE", f"/api/media/{mid}")[0] == 404
    assert app.call("DELETE", "/api/media/..%2f..%2fx")[0] in (400, 404)    # id проверяется до любой работы с диском
    # остальные видео не задеты
    assert {indexed.a, indexed.b, indexed.c} <= {i["id"] for i in app.ok("GET", "/api/media")["items"]}
