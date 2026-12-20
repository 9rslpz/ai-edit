"""MCP-сервер video-index (stdio).

Ответы короткие и текстовые, времена в секундах. Ошибки с подсказкой, что делать дальше.
"""

from . import config  # noqa: F401  первым: переводит кеши и TEMP в проект

import logging
import sys
import time
from contextlib import closing
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import cards
from . import db as dbm
from . import export_xml, frames, labels, queries, scoring, semantic, snap, sound, speech
from . import plan as planlib
from .analyzers import STAGES, embed
from .ingest import IngestError
from .ingest import ingest as ingest_file
from .media import MediaError
from .pipeline import Pipeline, estimate_seconds
from .vram import models

log = logging.getLogger("aiedit.server")

INSTRUCTIONS = """\
Индекс видео: модели заранее разметили файлы, ты читаешь разметку текстом.
Порядок: ingest_media -> get_job_status, пока анализ не закончится -> get_overview -> точечные запросы.
Не запрашивай всё подряд. Все времена в секундах от начала файла."""

server = MCPServer("video-index", instructions=INSTRUCTIONS)
pipeline = Pipeline()

_STATUS_RU = {
    "pending": "ждёт", "running": "идёт", "done": "готово", "cached": "из кеша",
    "skipped": "пропущено", "error": "ошибка",
    "queued": "в очереди", "done_with_errors": "готово с ошибками", "interrupted": "прервано",
}


def _dur(s: float | None) -> str:
    if s is None:
        return "?"
    if s < 60:
        return f"{s:.1f} с"
    m, sec = divmod(int(round(s)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _media_row(con, media_id: str):
    row = con.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if row is None:
        raise ToolError(f"нет файла с media_id={media_id}. Список: list_media()")
    return row


def _video_line(r) -> str:
    if not r["width"]:
        return "без видео"
    fps = f"{r['fps']:.3f}".rstrip("0").rstrip(".")
    return f"{r['width']}x{r['height']} | {fps} fps ({r['fps_rational']}), {'VFR' if r['is_vfr'] else 'CFR'} | {r['vcodec']}"


def _audio_line(r) -> str:
    if not r["audio_tracks"]:
        return "без аудио"
    return f"аудио {r['acodec']} {r['sample_rate'] / 1000:g} кГц, дорожек {r['audio_tracks']}"


@server.tool()
def ingest_media(path: str, language: str = "auto", force: bool = False) -> str:
    """Добавить видео- или аудиофайл в индекс и запустить анализ в фоне.

    path: полный путь к файлу на этом компьютере.
    language: язык речи: "auto", "ru" или "en".
    force: пересчитать все стадии, даже если результат уже есть в кеше.
    Возвращает media_id и job_id; прогресс смотри через get_job_status(job_id).
    """
    with closing(dbm.connect()) as con:
        try:
            res = ingest_file(con, pipeline, path, language, force)
        except IngestError as e:
            raise ToolError(str(e)) from e
    r = res["row"]
    return (f"media_id={res['media_id']} job_id={res['job_id']}{' (уже был в индексе)' if res['existed'] else ''}\n"
            f"{Path(r['path']).name} | {_dur(r['duration'])} | {_video_line(r)} | {_audio_line(r)} | язык {language}\n"
            f"стадии: {', '.join(a.name for a in STAGES)}. Прогресс: get_job_status({res['job_id']})")


@server.tool()
def get_job_status(job_id: int) -> str:
    """Состояние задания анализа: какие стадии готовы, какая идёт, ошибки и оценка оставшегося времени."""
    with closing(dbm.connect()) as con:
        job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:
            raise ToolError(f"нет задания {job_id}. Задание создаёт ingest_media")
        media = _media_row(con, job["media_id"])
        stages = con.execute("SELECT * FROM job_stages WHERE job_id=? ORDER BY ord", (job_id,)).fetchall()

        now = time.time()
        elapsed = (job["finished_at"] or now) - job["started_at"] if job["started_at"] else 0
        lines = [f"job {job_id} | {media['id']} {Path(media['path']).name} | {_STATUS_RU[job['status']]}, {_dur(elapsed)}"]
        remaining, unknown = 0.0, False
        for s in stages:
            status = _STATUS_RU[s["status"]]
            if s["status"] == "done":
                extra = _dur(s["seconds"])
            elif s["status"] in ("pending", "running"):
                est = estimate_seconds(con, s["stage"], media["duration"])
                if est is None:
                    unknown = True
                    extra = "оценки нет"
                else:
                    left = max(est - (now - s["started_at"]), 0) if s["status"] == "running" else est
                    remaining += left
                    extra = f"≈ {_dur(left)}"
            else:
                extra = s["error"] or ""
            lines.append(f"  {s['stage']}: {status}{' | ' + extra if extra else ''}")
        if job["status"] in ("queued", "running"):
            lines.append(f"осталось ≈ {_dur(remaining)}{' + стадии без оценки' if unknown else ''}")
        elif job["status"] == "interrupted":
            lines.append("сервер перезапускался. Запусти ingest_media ещё раз: готовые стадии возьмутся из кеша")
        elif job["status"] == "done_with_errors":
            lines.append("подробности ошибок в data/logs/aiedit.log; повтор: ingest_media(path, force=True)")
    return "\n".join(lines)


@server.tool()
def list_media(limit: int = 50, offset: int = 0) -> str:
    """Список файлов в индексе (новые сверху) с короткими метаданными и состоянием последнего анализа."""
    with closing(dbm.connect()) as con:
        total = con.execute("SELECT COUNT(*) FROM media").fetchone()[0]
        rows = con.execute(
            "SELECT m.*, (SELECT id FROM jobs WHERE media_id=m.id ORDER BY id DESC LIMIT 1) AS job_id, "
            "(SELECT status FROM jobs WHERE media_id=m.id ORDER BY id DESC LIMIT 1) AS job_status "
            "FROM media m ORDER BY m.updated_at DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    if not rows:
        return "индекс пуст. Добавь файл: ingest_media(path)" if total == 0 else f"файлов {total}, offset {offset} за пределами"
    lines = [f"файлов: {total} (показаны {offset + 1}–{offset + len(rows)})"]
    for r in rows:
        lines.append(f"{r['id']} | {Path(r['path']).name} | {_dur(r['duration'])} | {_video_line(r)} | "
                     f"язык {r['language']} | анализ: {_STATUS_RU.get(r['job_status'], 'нет')} (job {r['job_id']})")
    return "\n".join(lines)


@server.tool()
def get_overview(media_id: str) -> str:
    """Сводка по файлу: длительность, fps, звук, язык, готовность стадий и предупреждения. Начинай работу с файлом с неё."""
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
        job = con.execute("SELECT * FROM jobs WHERE media_id=? ORDER BY id DESC LIMIT 1", (media_id,)).fetchone()
        stages = con.execute("SELECT stage, status, error FROM job_stages WHERE job_id=? ORDER BY ord",
                             (job["id"],)).fetchall() if job else []
        speech_line = _speech_summary(con, r)
        shots_line, shot_warn = _shots_summary(con, r)
        semantic_line = _semantic_summary(con, r)
        rhythm_line = _rhythm_summary(con, r)

    lines = [f"{r['id']} | {r['path']}",
             f"{_dur(r['duration'])} | {_video_line(r)} | {_audio_line(r)} | язык {r['language']}"]
    if stages:
        lines.append(f"стадии (job {job['id']}, {_STATUS_RU[job['status']]}): "
                     + ", ".join(f"{s['stage']} {_STATUS_RU[s['status']]}" for s in stages))
    lines.append(speech_line)
    lines.append(shots_line)
    lines.append(semantic_line)
    lines.append(rhythm_line)

    warn = list(shot_warn)
    if r["is_vfr"]:
        warn.append(f"переменный fps ({r['irregular_frames']} нерегулярных интервалов): время кадров брать по pts")
    elif r["irregular_frames"]:
        warn.append(f"{r['irregular_frames']} пропущенных кадров, средний fps {r['avg_fps']:.2f} вместо {r['fps']:g}")
    if r["audio_tracks"] > 1:
        warn.append(f"аудиодорожек {r['audio_tracks']}, анализируется первая")
    if r["rotation"]:
        warn.append(f"поворот {r['rotation']}°, размеры указаны с учётом поворота")
    if r["drop_frame"]:
        warn.append(f"drop-frame таймкод {r['timecode']}")
    warn += [f"{s['stage']}: {s['error']}" for s in stages if s["status"] == "error"]
    if warn:
        lines.append("предупреждения: " + "; ".join(warn))
    return "\n".join(lines)


def _has_stage(con, media_id: str, stage: str) -> bool:
    return con.execute("SELECT 1 FROM stage_cache WHERE media_id=? AND stage=?", (media_id, stage)).fetchone() is not None


def _require_stage(con, media_id: str, stage: str, what: str) -> None:
    if not _has_stage(con, media_id, stage):
        raise ToolError(f"{what} для {media_id} ещё нет (стадия {stage} не выполнена). Проверь get_overview({media_id})")


def _speech_summary(con, r) -> str:
    if not _has_stage(con, r["id"], "vad"):
        return "речь: ещё не размечена"
    n, total = con.execute("SELECT COUNT(*), COALESCE(SUM(end - start), 0) FROM speech_segments WHERE media_id=?",
                           (r["id"],)).fetchone()
    share = total / r["duration"] * 100 if r["duration"] else 0
    line = f"речь: {share:.0f}% файла ({_dur(total)}, участков {n})"
    if _has_stage(con, r["id"], "asr"):
        langs = con.execute("SELECT lang, SUM(end - start) FROM asr_chunks WHERE media_id=? GROUP BY lang "
                            "ORDER BY 2 DESC", (r["id"],)).fetchall()
        nwords = con.execute("SELECT COUNT(*) FROM words WHERE media_id=?", (r["id"],)).fetchone()[0]
        lt = sum(x[1] for x in langs) or 1
        line += f" | языки: {', '.join(f'{l} {s / lt * 100:.0f}%' for l, s in langs) or 'нет'} | слов {nwords}"
    return line


def _shots_summary(con, r) -> tuple[str, list[str]]:
    if not _has_stage(con, r["id"], "shots"):
        return "шоты: ещё не размечены", []
    shots = con.execute("SELECT start, end, transition_in, has_jump FROM shots WHERE media_id=?", (r["id"],)).fetchall()
    kinds: dict[str, int] = {}
    for s in shots[1:]:
        kinds[s["transition_in"]] = kinds.get(s["transition_in"], 0) + 1
    lens = sorted(s["end"] - s["start"] for s in shots)
    line = f"шоты: {len(shots)}, медиана {lens[len(lens) // 2]:.1f} с"
    if kinds:
        line += " | переходы: " + ", ".join(f"{cards.TRANSITION_RU.get(k, k)} {n}" for k, n in
                                            sorted(kinds.items(), key=lambda x: -x[1]))
    warn = []
    miss = con.execute("SELECT COUNT(*) FROM shot_flags WHERE media_id=? AND kind='transnet_only'",
                       (r["id"],)).fetchone()[0]
    if miss:
        warn.append(f"детекторы шотов разошлись в {miss} местах: TransNetV2 видит склейку, OmniShotCut нет (см. get_shot_cards)")
    if con.execute("SELECT 1 FROM shot_flags WHERE media_id=? AND kind='timing'", (r["id"],)).fetchone():
        warn.append("время шотов посчитано по fps: число кадров не совпало с pts")
    return line, warn


@server.tool()
def get_shot_cards(media_id: str, start: float = 0, end: float | None = None, limit: int = 50, offset: int = 0) -> str:
    """Карточки шотов: границы в секундах, переход перед шотом (склейка, джамп-кат, растворение, шторка, затемнение...),
    начало речи в шоте и пометки, если детекторы разошлись. Показывает шоты, пересекающие [start, end).
    Граница между шотами с переходом стоит в центре перехода; сам переход указан в карточке следующего шота.
    """
    with closing(dbm.connect()) as con:
        _media_row(con, media_id)
        _require_stage(con, media_id, "shots", "Разметки шотов")
        total, lines = cards.shot_cards(con, media_id, start, end, limit, offset)
    if not lines:
        return "в этом диапазоне шотов нет" if total == 0 else f"шотов {total}, offset {offset} за пределами"
    head = f"шотов: {total}" + (f" (показаны {offset + 1}–{offset + len(lines)}, дальше offset={offset + len(lines)})"
                                if offset + len(lines) < total or offset else "")
    return "\n".join([head, *lines])


@server.tool()
def find_by_text(query: str, media_id: str | None = None, top_k: int = 10) -> str:
    """Найти шоты по смыслу кадра: «человек», «собака», «улица ночью», «крупный план лица», «text on screen».

    Запрос по-русски или по-английски (SigLIP 2); по-английски чуть точнее, лучше описывать кадр фразой:
    «a man in a white t-shirt», «black screen», «two people walking on a street». Без media_id ищет по всем файлам.
    Для каждого шота берётся лучший из его кадров: показано время кадра и сходство (косинус). Смотри на порядок, а не
    на число: у верных совпадений сходство обычно 0.06–0.18, у лучших неверных 0.04–0.13, порога «уверенно» нет;
    ниже 0.055 совпадение слабое, возможно, такого в кадрах нет. Ищет по картинке одного кадра (что в кадре),
    а не по действию во времени. Сомнительное лучше посмотреть кадром (на этапе 6 появится extract_frames).
    """
    q = query.strip()
    if not q:
        raise ToolError("пустой запрос. Пример: find_by_text('человек в пиджаке')")
    with closing(dbm.connect()) as con:
        if media_id:
            _media_row(con, media_id)
            _require_stage(con, media_id, "embed", "Эмбеддингов кадров")
        elif not con.execute("SELECT 1 FROM shot_frames LIMIT 1").fetchone():
            raise ToolError("ни у одного файла нет разметки смысла кадров. Запусти ingest_media(path) и дождись стадии embed")
        model, processor = models.get("siglip2", embed.load_siglip)
        vec = embed.encode_text(model, processor, [embed.query_text(q)])[0]
        hits = semantic.search(con, vec, media_id, max(1, min(top_k, 50)))
        flags = {m: con.execute("SELECT * FROM shot_flags WHERE media_id=?", (m,)).fetchall() for m in {h.media_id for h in hits}}
        lines = [f"{h.media_id} {cards.one(con, h.media_id, h.shot_idx, flags[h.media_id])} "
                 f"| ▶ кадр {h.time:.2f} с, сходство {h.cos:.3f}" for h in hits]
    if not lines:
        return "нечего искать: нет шотов с эмбеддингами"
    weak = hits[0].cos < config.SEMANTIC_WEAK_COS
    head = f"«{q}»: лучшие шоты" + (f"; совпадения слабые (лучшее сходство {hits[0].cos:.3f}), возможно, такого в кадрах нет" if weak else "")
    return "\n".join([head, *lines])


@server.tool()
def find_audio_events(label: str, media_id: str | None = None, min_prob: float = 0.5, top_k: int = 20) -> str:
    """Найти события в звуке: смех, аплодисменты, музыка, крик, собака, выстрел, сирена, дождь и т.д.

    label по-русски («смех») или по-английски («laughter»), либо точное название класса AudioSet. Возвращает время события,
    шот, вероятность (CED). Речь ищи через find_in_speech, а не здесь.
    """
    with closing(dbm.connect()) as con:
        if media_id:
            _media_row(con, media_id)
            _require_stage(con, media_id, "audio_events", "Событий звука")
        found = sound.resolve(label, sound.load_labels())
        if not found:
            raise ToolError(f"не знаю такого звука: «{label}». Примеры: смех, аплодисменты, музыка, крик, собака, выстрел, "
                            f"сирена, дождь, барабаны, гитара, пение. Или название класса AudioSet по-английски")
        marks = ",".join("?" * len(found))
        cond = f"label IN ({marks})" + (" AND media_id=?" if media_id else "")
        args = (*found, *((media_id,) if media_id else ()))
        rows = con.execute(f"SELECT * FROM audio_events WHERE {cond} AND prob >= ? ORDER BY prob DESC LIMIT ?",
                           (*args, min_prob, max(1, min(top_k, 100)))).fetchall()
        if not rows:
            best = con.execute(f"SELECT MAX(prob) FROM audio_events WHERE {cond}", args).fetchone()[0]
            return (f"«{label}» ({', '.join(found[:3])}) с вероятностью ≥{min_prob} не найдено"
                    + (f"; максимум {best:.2f}, можно снизить min_prob" if best else ""))
        lines = []
        for r in rows:
            shot = con.execute("SELECT idx FROM shots WHERE media_id=? AND start <= ? AND end > ? LIMIT 1",
                               (r["media_id"], r["start"], r["start"])).fetchone()
            where = f" {cards.shot_id(shot['idx'])}" if shot else ""
            lines.append(f"{r['media_id']}{where} {r['start']:.2f}–{r['end']:.2f} {sound.card_name(r['label'])} "
                         f"({r['label']}) {r['prob']:.2f}")
    return "\n".join([f"«{label}» → {', '.join(found[:4])}{'…' if len(found) > 4 else ''}; событий: {len(lines)}", *lines])


def _semantic_summary(con, r) -> str:
    parts = []
    if _has_stage(con, r["id"], "embed"):
        n = con.execute("SELECT COUNT(*) FROM shot_frames WHERE media_id=?", (r["id"],)).fetchone()[0]
        parts.append(f"смысл кадров: {n} кадров в поиске (find_by_text)")
    if _has_stage(con, r["id"], "audio_events"):
        rows = con.execute("SELECT label, SUM(end - start) AS d, MAX(prob) AS p FROM audio_events WHERE media_id=? "
                           "GROUP BY label ORDER BY d DESC LIMIT 12", (r["id"],)).fetchall()
        top = [f"{sound.card_name(x['label'])} {x['d']:.0f} с" for x in rows if x["label"] not in sound.CARD_IGNORE][:5]
        parts.append("звук: " + (", ".join(top) if top else "ничего заметного кроме речи"))
    return "\n".join(parts) if parts else "смысл кадров и звук: ещё не размечены"


def _rhythm_summary(con, r) -> str:
    parts = []
    if _has_stage(con, r["id"], "beats"):
        bpm = queries.tempo_bpm(con, r["id"])
        n, d = con.execute("SELECT COUNT(*), COALESCE(SUM(is_downbeat), 0) FROM beats WHERE media_id=?", (r["id"],)).fetchone()
        parts.append(f"ритм: ≈{bpm:.0f} BPM, битов {n}, сильных долей {d}" if bpm else "ритм: ритмичной музыки нет")
    if _has_stage(con, r["id"], "loudness"):
        row = con.execute("SELECT MIN(rms_db), AVG(rms_db), MAX(rms_db) FROM loudness WHERE media_id=?", (r["id"],)).fetchone()
        if row[0] is not None:
            parts.append(f"громкость: в среднем {row[1]:.0f} дБ (от {row[0]:.0f} до {row[2]:.0f})")
    if _has_stage(con, r["id"], "motion"):
        v = [x[0] for x in con.execute("SELECT energy FROM motion WHERE media_id=?", (r["id"],))]
        if v:
            parts.append(f"движение: в среднем {queries.motion_word(sum(v) / len(v))}")
    if _has_stage(con, r["id"], "objects"):
        top = queries.objects_overview(con, r["id"], 4)
        parts.append("объекты: " + (", ".join(f"{labels.COCO_RU.get(x['label'], x['label'])} (шотов {x['shots']})" for x in top)
                                    if top else "ничего не найдено"))
    return "\n".join(parts) if parts else "ритм, громкость, движение, объекты: ещё не размечены"


def _range_sql(start: float, end: float | None) -> tuple[str, tuple]:
    """Условие пересечения [start, end) с интервалом строки."""
    return (" AND end > ?" + (" AND start < ?" if end is not None else ""),
            (start,) + ((end,) if end is not None else ()))


@server.tool()
def get_transcript(media_id: str, start: float = 0, end: float | None = None, words: bool = False,
                   limit: int = 100, offset: int = 0) -> str:
    """Расшифровка речи за диапазон [start, end) секунд.

    words=False: куски речи (до ~25 с) с пунктуацией: "[начало–конец язык] текст".
    words=True: по слову в строке с таймкодами: "начало–конец слово (уверенность)".
    """
    with closing(dbm.connect()) as con:
        _media_row(con, media_id)
        _require_stage(con, media_id, "asr", "Расшифровки")
        cond, args = _range_sql(start, end)
        if words:
            total = con.execute(f"SELECT COUNT(*) FROM words WHERE media_id=?{cond}", (media_id, *args)).fetchone()[0]
            rows = con.execute(f"SELECT start, end, text, confidence FROM words WHERE media_id=?{cond} "
                               "ORDER BY start LIMIT ? OFFSET ?", (media_id, *args, limit, offset)).fetchall()
            body = [f"{w['start']:.2f}–{w['end']:.2f} {w['text']}"
                    + (f" ({w['confidence']:.2f})" if w["confidence"] is not None and w["confidence"] < 0.6 else "")
                    for w in rows]
            unit = "слов"
        else:
            total = con.execute(f"SELECT COUNT(*) FROM asr_chunks WHERE media_id=?{cond}", (media_id, *args)).fetchone()[0]
            rows = con.execute(f"SELECT start, end, lang, text FROM asr_chunks WHERE media_id=?{cond} "
                               "ORDER BY start LIMIT ? OFFSET ?", (media_id, *args, limit, offset)).fetchall()
            body = [f"[{c['start']:.2f}–{c['end']:.2f} {c['lang']}] {c['text'] or '(не распознано)'}" for c in rows]
            unit = "кусков"
    if not rows:
        return "в этом диапазоне речи нет"
    head = f"{unit}: {total}" + (f" (показаны {offset + 1}–{offset + len(rows)}, дальше offset={offset + len(rows)})"
                                 if offset + len(rows) < total or offset else "")
    if words:
        head += "; в скобках уверенность, если ниже 0.6"
    return "\n".join([head, *body])


@server.tool()
def get_silences(media_id: str, min_ms: int = 400, start: float = 0, end: float | None = None,
                 limit: int = 100, offset: int = 0) -> str:
    """Паузы без речи длиннее min_ms в диапазоне [start, end): места, где можно резать, не задевая слова."""
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
        _require_stage(con, media_id, "vad", "Разметки речи")
        gaps = [(a, b) for a, b in speech.silences(con, media_id, r["duration"])
                if (b - a) * 1000 >= min_ms and b > start and (end is None or a < end)]
    page = gaps[offset:offset + limit]
    if not page:
        return f"пауз длиннее {min_ms} мс нет" if not gaps else f"пауз {len(gaps)}, offset {offset} за пределами"
    head = f"пауз ≥{min_ms} мс: {len(gaps)}" + (f" (показаны {offset + 1}–{offset + len(page)})" if len(page) < len(gaps) else "")
    return "\n".join([head, *(f"{a:.2f}–{b:.2f} ({b - a:.2f} с)" for a, b in page)])


@server.tool()
def find_in_speech(query: str, media_id: str | None = None, top_k: int = 10) -> str:
    """Найти фразу в речи: точная подстрока или похожее написание (опечатки, формы слова).

    Без media_id ищет по всем файлам. Возвращает таймкоды места, оценку 0–100 и контекст.
    """
    with closing(dbm.connect()) as con:
        if media_id:
            _media_row(con, media_id)
        hits = speech.search(con, query, media_id, top_k)
    if not hits:
        return f"«{query}» в речи не найдено" + ("" if media_id else " (поиск по всем файлам)")
    return "\n".join(f"{h.media_id} {h.start:.2f}–{h.end:.2f} ({h.score:.0f}) «{h.context}»" for h in hits)


@server.tool()
def get_beats(media_id: str, start: float = 0, end: float | None = None, downbeats_only: bool = False,
              limit: int = 300, offset: int = 0) -> str:
    """Биты музыки (beat_this) в диапазоне [start, end) в секундах; сильные доли помечены ▲.

    downbeats_only=True оставляет только сильные доли (первая доля такта). В начале ответа темп в BPM.
    Если музыки нет (речь, тишина), битов тоже нет: это не ошибка.
    """
    with closing(dbm.connect()) as con:
        _media_row(con, media_id)
        _require_stage(con, media_id, "beats", "Разметки ритма")
        rows = queries.beats_in(con, media_id, start, end, downbeats_only)
        bpm = queries.tempo_bpm(con, media_id)
    if not rows:
        return "битов в этом диапазоне нет" + ("" if bpm else " (в файле нет ритмичной музыки)")
    page = rows[offset:offset + limit]
    down = sum(r["is_downbeat"] for r in rows)
    head = f"битов: {len(rows)}, сильных долей: {down}" + (f", темп файла ≈ {bpm:.0f} BPM" if bpm else "")
    if offset + len(page) < len(rows) or offset:
        head += f" (показаны {offset + 1}–{offset + len(page)}, дальше offset={offset + len(page)})"
    cells = [f"{r['time']:.2f}{'▲' if r['is_downbeat'] else ''}" for r in page]
    return "\n".join([head, *(" ".join(cells[i:i + 12]) for i in range(0, len(cells), 12))])


@server.tool()
def get_objects(media_id: str, label: str | None = None, start: float = 0, end: float | None = None,
                limit: int = 40) -> str:
    """Объекты в кадре (YOLO26, 80 классов COCO: человек, машина, собака, телефон, галстук...).

    Без label: сводка по классам (в скольких шотах и сколько секунд). С label (по-русски или по-английски):
    треки этого класса со временем, шотом и размером в кадре. Трекер сбрасывается на склейках, трек живёт внутри шота.
    """
    with closing(dbm.connect()) as con:
        _media_row(con, media_id)
        _require_stage(con, media_id, "objects", "Разметки объектов")
        if label is None:
            rows = queries.objects_overview(con, media_id, 20)
            if not rows:
                return "объектов не найдено"
            return "\n".join(["классы в файле (шотов, секунд по трекам):", *(
                f"{labels.COCO_RU.get(r['label'], r['label'])} ({r['label']}): шотов {r['shots']}, ≈{r['seconds']:.1f} с"
                for r in rows)])
        found = labels.resolve_label(label)
        if not found:
            raise ToolError(f"не знаю класса «{label}». Примеры: человек, машина, собака, кошка, телефон, галстук, "
                            f"бутылка. Без label покажу, что есть в файле")
        marks = ",".join("?" * len(found))
        cond = f"label IN ({marks}) AND end > ?" + (" AND start < ?" if end is not None else "")
        args = (media_id, *found, start) + ((end,) if end is not None else ())
        rows = con.execute(f"SELECT * FROM objects WHERE media_id=? AND {cond} ORDER BY start LIMIT ?",
                           (*args, max(1, min(limit, 200)))).fetchall()
    if not rows:
        return f"«{label}» ({', '.join(found)}) в этом диапазоне не найдено"
    return "\n".join([f"«{label}» → {', '.join(found)}; треков: {len(rows)}", *(
        f"{labels.COCO_RU.get(r['label'], r['label'])} {cards.shot_id(r['shot_idx'])} {r['start']:.2f}–{r['end']:.2f} "
        f"({labels.size_word(r['avg_area'])}, {r['avg_area'] * 100:.0f}% кадра, уверенность {r['avg_conf']:.2f})" for r in rows)])


@server.tool()
def get_motion_profile(media_id: str, start: float = 0, end: float | None = None, bins: int = 20) -> str:
    """Кривая движения и громкости на [start, end), разбитая на bins равных частей.

    Движение: средняя разница соседних кадров прокси без склеек (низкое/среднее/высокое по порогам).
    Громкость: RMS в дБ (0 дБ это максимум, речь обычно около -25, громкая музыка около -10). Биты: сколько в части.
    Так находят «динамичные» участки и затишья, не запрашивая карточки.
    """
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
        _require_stage(con, media_id, "motion", "Разметки движения")
        end = r["duration"] if end is None else min(end, r["duration"])
        if end <= start:
            raise ToolError(f"пустой диапазон: start={start}, end={end}, длительность файла {r['duration']:.2f} с")
        part = queries.profile(con, media_id, start, end, max(1, min(bins, 200)))
    lines = []
    for p in part:
        span, m = f"{p['start']:.1f}–{p['end']:.1f}", p["motion"]
        if m is None:
            lines.append(f"{span} нет данных")
            continue
        line = f"{span} движение {m:.3f} {queries.motion_word(m)} {'█' * int(min(m, 0.2) / 0.2 * 10)}".rstrip()
        if p["loudness"] is not None:
            line += f" | громкость {p['loudness']:.0f} дБ"
        if p["beats"]:
            line += f" | биты {p['beats']}"
        lines.append(line)
    return "\n".join(lines)


@server.tool()
def score_highlights(media_id: str, query: str | None = None, weights: dict[str, float] | None = None, top_k: int = 15,
                     min_len: float = 2.0, max_len: float = 12.0) -> str:
    """Кандидаты на лучшие моменты по прозрачной формуле, с вкладом каждого слагаемого.

    Поощрения: query (сходство кадров с запросом, если он задан), sound (смех, аплодисменты, крик, взрыв...),
    loudness, closeup (человек крупно), motion. Штрафы: dark (тёмный кадр), blur, pause (тишина без речи),
    filler (э-э-э и слова с низкой уверенностью распознавания). weights перекрывает веса по умолчанию, например
    {"motion": 1.2, "pause": 1.5}. Границы кандидатов безопасны для резки (склейки и середины пауз). Это сигналы, а не
    оценка «смешно/красиво»: что брать, решает человек. Дальше: snap_to_beat для ритма, extract_frames для проверки.
    """
    if top_k < 1 or min_len <= 0 or max_len < min_len:
        raise ToolError("нужно top_k ≥ 1 и 0 < min_len ≤ max_len")
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
        for stage in ("shots", "loudness"):
            _require_stage(con, media_id, stage, "Разметки для подбора")
        qs = None
        if query and query.strip():
            _require_stage(con, media_id, "embed", "Эмбеддингов кадров")
            model, processor = models.get("siglip2", embed.load_siglip)
            qs = scoring.shot_query_scores(con, media_id, embed.encode_text(model, processor, [embed.query_text(query)])[0])
        try:
            cands, sig = scoring.score_highlights(con, media_id, r["duration"], weights, top_k, min_len, max_len, qs)
        except ValueError as e:
            raise ToolError(str(e)) from e
    if not cands:
        return "кандидатов нет: файл короче min_len"
    lines = [f"лучшие моменты {media_id}" + (f" по запросу «{query}»" if qs else "") + f" (формула: сумма слагаемых, больше лучше):"]
    for i, c in enumerate(cands, 1):
        shots = cards.shot_id(c.first_shot) + (f"–{cards.shot_id(c.last_shot)}" if c.last_shot != c.first_shot else "")
        lines.append(f"#{i} {c.start:.2f}–{c.end:.2f} ({c.end - c.start:.1f} с, {shots}) счёт {c.score:+.2f} = {c.explain()}"
                     + (f' | речь: "{c.text}"' if c.text else ""))
    if sig.missing:
        lines.append(f"нет сигналов: {', '.join(sig.missing)} (их слагаемые равны нулю)")
    return "\n".join(lines)


@server.tool()
def snap_to_beat(media_id: str, time: float, tolerance_ms: float = 120) -> str:
    """Ближайший бит и ближайшая сильная доля к моменту time (секунды). Если в пределах tolerance_ms
    битов нет, скажет, насколько далёк ближайший: решать, двигать ли точку реза, нужно самому."""
    with closing(dbm.connect()) as con:
        _media_row(con, media_id)
        _require_stage(con, media_id, "beats", "Разметки ритма")
        s = snap.snap_to_beat(con, media_id, time, tolerance_ms)
    if s.nearest_beat is None:
        return f"рядом с {time:.2f} с битов нет (±5 с): в этом месте нет ритмичной музыки"
    parts = []
    if s.beat is not None:
        parts.append(f"бит {s.beat:.3f} ({s.beat_delta_ms:+.0f} мс)")
    else:
        parts.append(f"в пределах {tolerance_ms:.0f} мс бита нет; ближайший {s.nearest_beat:.3f} ({s.nearest_delta_ms:+.0f} мс)")
    parts.append(f"сильная доля {s.downbeat:.3f} ({s.downbeat_delta_ms:+.0f} мс)" if s.downbeat is not None
                 else "сильной доли в пределах допуска нет")
    return f"{time:.3f} с: " + "; ".join(parts)


@server.tool()
def snap_to_speech_boundary(media_id: str, time: float) -> str:
    """Ближайшая к моменту time безопасная точка реза внутри паузы между участками речи, чтобы не рубить слова.
    Если time уже в паузе, вернётся он же."""
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
        _require_stage(con, media_id, "vad", "Разметки речи")
        s = snap.snap_to_speech_boundary(con, media_id, time, r["duration"])
    if s.gap is None or s.gap == (0.0, r["duration"]):       # речи нет совсем: весь файл одна пауза
        return f"{time:.3f} с: в файле нет речи, резать можно где угодно"
    if not s.inside_speech and abs(s.delta_ms) < 1:
        return f"{time:.3f} с уже в паузе {s.gap[0]:.2f}–{s.gap[1]:.2f}: резать безопасно"
    return (f"{time:.3f} с {'падает на речь' if s.inside_speech else 'в паузе'}; безопасная точка {s.snapped:.3f} "
            f"({s.delta_ms:+.0f} мс), пауза {s.gap[0]:.2f}–{s.gap[1]:.2f}")


@server.tool()
def extract_frames(media_id: str, times: list[float], max_side: int = 512) -> list:
    """Сохранить кадры из исходного файла в моменты times (секунды) как JPEG и показать их (до 12 за вызов).
    max_side: длинная сторона в пикселях (16–1600). Нужен, чтобы посмотреть спорные места глазами."""
    if not times:
        raise ToolError("times пуст: нужен хотя бы один момент в секундах")
    if len(times) > 12:
        raise ToolError(f"за вызов не больше 12 кадров, запрошено {len(times)}")
    with closing(dbm.connect()) as con:
        r = _media_row(con, media_id)
    if not r["width"]:
        raise ToolError("в файле нет видео")
    out, images = [], []
    for t in times:
        try:
            p = frames.extract_frame(media_id, Path(r["path"]), float(t), r["duration"], max_side)
        except (ValueError, MediaError) as e:
            raise ToolError(str(e)) from e
        out.append(f"{t:.2f} с: {p}")
        images.append(Image(path=str(p)))
    return ["\n".join(out), *images]


@server.tool()
def validate_plan(plan: dict) -> str:
    """Проверить план монтажа (формат: name, fps, width, height, clips[{media_id, src_in, src_out, track, record_start,
    audio, note}], markers[{time, color, name, comment}], времена в секундах). Ошибки: время вне файла, нулевая длина,
    наложение на дорожке. Предупреждения: рубит слово, пауза в начале или конце, джамп-кат в клипе, fps и кадр не как у плана."""
    with closing(dbm.connect()) as con:
        try:
            report = planlib.validate(con, planlib.parse_plan(plan))
        except planlib.PlanError as e:
            raise ToolError(str(e)) from e
    return report.text()


@server.tool()
def export_timeline(plan: dict, path: str = "", format: str = "fcp7xml") -> str:
    """Записать план в FCP7 XML (с маркерами) для Premiere: File > Import. path: имя файла или полный путь;
    без пути или с одним именем файл ляжет в папку экспорта (F:\\GESSsourse). Ошибки плана возвращаются как у validate_plan."""
    with closing(dbm.connect()) as con:
        try:
            p = planlib.parse_plan(plan)
            report = planlib.validate(con, p)
        except planlib.PlanError as e:
            raise ToolError(str(e)) from e
        if not report.ok:
            raise ToolError("план не прошёл проверку, XML не записан:\n" + report.text())
        target = Path(path) if path.strip() else Path(f"{p.name}.xml")
        if not target.is_absolute() and target.parent == Path("."):
            target = config.EXPORT_DIR / target
        try:
            out = export_xml.export(con, p, target, format)
        except ValueError as e:
            raise ToolError(str(e)) from e
    return f"записано: {out}\n{report.text()}\n{export_xml.IMPORT_HINT}"


@server.tool()
def polish_timeline_cuts(
    xml_path: str,
    output_xml: str = "",
    mode: str = "auto",
    max_slip_s: float = 0.8,
    freeze_frames: int = 8,
    freeze_threshold: float = 0.65,
    video_tracks: list[int] | None = None,
    vo_media_id: str | None = None,
    audio_track_index: int = 0,
) -> str:
    """Отполировать видео-стыки в FCP7 XML из Premiere Pro по движению камеры (vx, vy, zoom), экспозиции и озвучке.

    Озвучка, фоновая музыка и слоты [start, end] на таймлайне не сдвигаются ни на кадр.
    vo_media_id: если указан, берёт расшифровку речи и паузы из индекса, чтобы не ставить стоп-кадры посреди слов.
    """
    from . import cut_polish

    try:
        with closing(dbm.connect()) as con:
            spans = cut_polish.extract_vo_speech_spans(con, xml_path, vo_media_id=vo_media_id, audio_track_index=audio_track_index)
        rep = cut_polish.polish_fcp7_xml(
            xml_path,
            output_xml.strip() or None,
            mode=mode,
            max_slip_s=max_slip_s,
            freeze_frames=freeze_frames,
            freeze_threshold=freeze_threshold,
            video_tracks=video_tracks,
            speech_spans=spans or None,
        )
    except (ValueError, FileNotFoundError) as e:
        raise ToolError(str(e)) from e
    return rep.summary()


@server.tool()
def get_vo_slots(
    xml_path: str,
    vo_media_id: str | None = None,
    audio_track_index: int = 0,
    min_slot_s: float = 2.0,
    max_slot_s: float = 7.0,
) -> str:
    """Разбить дорожку озвучки из FCP7 XML на сюжетные слоты [start–end] с текстом речи (для assemble_story_cut)."""
    from . import service

    with closing(dbm.connect()) as con:
        slots = service.vo_slots(con, xml_path, vo_media_id=vo_media_id, audio_track_index=audio_track_index,
                                 min_slot_s=min_slot_s, max_slot_s=max_slot_s)
    if not slots:
        return "слоты озвучки не найдены"
    return "\n".join(f"#{s['slot']} [{s['start']:.2f}–{s['end']:.2f}]: {s['text'] or '(без текста)'}" for s in slots)


@server.tool()
def assemble_story_cut(
    xml_path: str,
    output_xml: str = "",
    slots: list[dict] | None = None,
    media_ids: list[str] | None = None,
    vo_media_id: str | None = None,
    polish_cuts: bool = True,
    mode: str = "auto",
) -> str:
    """Глобально собрать видеодорожку V1 по ВСЕМ проиндексированным видео поверх готовой озвучки из xml_path.

    Ищет лучшие моменты по сюжету (SigLIP 2) и глобально оптимизирует цепочку стыков по движению и яркости (Viterbi DP),
    затем при желании полирует границы до кадра и расставляет стоп-кадры на паузах речи. Аудио не сдвигается.
    """
    from . import service

    in_p = Path(xml_path)
    out_p = Path(output_xml) if output_xml.strip() else in_p.with_name(f"{in_p.stem}_assembled.xml")
    with closing(dbm.connect()) as con:
        try:
            res = service.assemble_story(con, in_p, out_p, slots_data=slots, media_ids=media_ids,
                                         vo_media_id=vo_media_id, polish_cuts=polish_cuts, mode=mode)
        except (ValueError, FileNotFoundError) as e:
            raise ToolError(str(e)) from e
    lines = [f"Собрано: {res['output_xml']} (слотов: {res['slots']})"]
    for c in res["clips"][:20]:
        lines.append(f"  #{c['slot']} [{c['record_start']:.2f}–{c['record_end']:.2f}] {c['media_id']} {c['src_in']:.2f}–{c['src_out']:.2f} (сюжет {c['story_score']:.2f})")
    if res["polish_summary"]:
        lines.append(res["polish_summary"])
    return "\n".join(lines)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(config.LOG_DIR / "aiedit.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stderr)])
    with closing(dbm.connect()) as con:
        dbm.migrate(con)
    pipeline.start()
    log.info("video-index запущен, БД %s", config.DB_PATH)
    server.run("stdio")


if __name__ == "__main__":
    main()
