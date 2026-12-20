"""Карточки шотов: компактный текст для LLM, строится кодом из таблиц индекса, без нейросетей."""

import sqlite3

from . import config, labels, queries, sound

TRANSITION_RU = {
    "start": "начало", "cut": "склейка", "jump": "джамп-кат", "dissolve": "растворение", "wipe": "шторка",
    "fade": "затемнение", "push": "выдавливание", "slide": "сдвиг", "zoom": "зум", "doorway": "дверь",
    "transition": "переход",
}
SPEECH_CHARS = 110


def shot_id(idx: int) -> str:
    return f"S{idx + 1:03d}"


def _speech(con: sqlite3.Connection, media_id: str, start: float, end: float) -> str:
    """Слова, начавшиеся внутри шота, с пунктуацией; язык по большинству слов."""
    rows = con.execute("SELECT text, lang FROM words WHERE media_id=? AND start >= ? AND start < ? ORDER BY start",
                       (media_id, start, end)).fetchall()
    if not rows:
        return ""
    text = " ".join(r["text"] for r in rows)
    if len(text) > SPEECH_CHARS:
        text = text[:SPEECH_CHARS - 1].rsplit(" ", 1)[0] + "…"
    langs = [r["lang"] for r in rows]
    return f'речь: "{text}" ({max(set(langs), key=langs.count)})'


def _sound(con: sqlite3.Connection, media_id: str, start: float, end: float) -> str:
    """Два самых уверенных события звука шота (кроме речи и «помещений»): «звук: смех 0.80, музыка 0.65»."""
    rows = con.execute("SELECT label, MAX(prob) AS p FROM audio_events WHERE media_id=? AND end > ? AND start < ? "
                       "AND prob >= ? GROUP BY label ORDER BY p DESC LIMIT 12",
                       (media_id, start, end, config.AUDIO_CARD_MIN_PROB)).fetchall()
    shown = [f"{sound.card_name(r['label'])} {r['p']:.2f}" for r in rows if r["label"] not in sound.CARD_IGNORE][:2]
    return "звук: " + ", ".join(shown) if shown else ""


def _objects(con: sqlite3.Connection, media_id: str, idx: int) -> str:
    """Три самых заметных класса шота: «объекты: человек x2 (крупно), галстук (мелко)»."""
    rows = con.execute("SELECT label, max_count, avg_area FROM shot_objects WHERE media_id=? AND shot_idx=? "
                       "ORDER BY max_count * avg_area DESC LIMIT 3", (media_id, idx)).fetchall()
    items = [f"{labels.COCO_RU.get(r['label'], r['label'])}{' x%d' % r['max_count'] if r['max_count'] > 1 else ''} "
             f"({labels.size_word(r['avg_area'])})" for r in rows]
    return "объекты: " + ", ".join(items) if items else ""


def _rhythm(con: sqlite3.Connection, media_id: str, start: float, end: float) -> str:
    """«биты: 3 (1 сильная доля)»: только если в шоте есть биты."""
    bs = queries.beats_in(con, media_id, start, end)
    if not bs:
        return ""
    down = sum(b["is_downbeat"] for b in bs)
    return f"биты: {len(bs)}" + (f" ({down} сильн. доля)" if down else "")


def card(con: sqlite3.Connection, s: sqlite3.Row, flags: list[sqlite3.Row]) -> str:
    mid, start, end = s["media_id"], s["start"], s["end"]
    parts = [f"[{shot_id(s['idx'])}] {start:.2f}–{end:.2f} ({end - start:.1f} с)"]
    tr = TRANSITION_RU.get(s["transition_in"], s["transition_in"])
    if s["trans_start"] is not None:
        tr += f" {s['trans_start']:.2f}–{s['trans_end']:.2f}"
    parts.append(f"переход: {tr}")
    motion = queries.motion_mean(con, mid, start, end)
    loud = queries.loudness_mean(con, mid, start, end)
    for part in (_speech(con, mid, start, end), _sound(con, mid, start, end), _objects(con, mid, s["idx"]),
                 f"движение: {queries.motion_word(motion)}" if motion is not None else "",
                 _rhythm(con, mid, start, end), f"громкость: {loud:.0f} дБ" if loud is not None else ""):
        if part:
            parts.append(part)
    if s["agreement"] == "omni_only":
        parts.append("TransNetV2 границу не подтвердил")
    for f in flags:
        if f["kind"] == "transnet_only" and s["start"] <= f["time"] < s["end"]:
            parts.append(f"⚠ TransNetV2 видит склейку на {f['time']:.2f}, OmniShotCut нет")
    return " | ".join(parts)


def one(con: sqlite3.Connection, media_id: str, idx: int, flags: list[sqlite3.Row] | None = None) -> str:
    s = con.execute("SELECT * FROM shots WHERE media_id=? AND idx=?", (media_id, idx)).fetchone()
    if flags is None:
        flags = con.execute("SELECT * FROM shot_flags WHERE media_id=?", (media_id,)).fetchall()
    return card(con, s, flags)


def shot_cards(con: sqlite3.Connection, media_id: str, start: float, end: float | None,
               limit: int, offset: int) -> tuple[int, list[str]]:
    """Карточки шотов, пересекающих [start, end). Возвращает (всего подходящих, строки страницы)."""
    cond = " AND end > ?" + (" AND start < ?" if end is not None else "")
    args = (media_id, start) + ((end,) if end is not None else ())
    total = con.execute(f"SELECT COUNT(*) FROM shots WHERE media_id=?{cond}", args).fetchone()[0]
    shots = con.execute(f"SELECT * FROM shots WHERE media_id=?{cond} ORDER BY idx LIMIT ? OFFSET ?",
                        (*args, limit, offset)).fetchall()
    flags = con.execute("SELECT * FROM shot_flags WHERE media_id=?", (media_id,)).fetchall()
    return total, [card(con, s, flags) for s in shots]
