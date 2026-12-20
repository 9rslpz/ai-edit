"""Запросы к разметке речи: паузы и поиск по словам."""

import re
import sqlite3
from dataclasses import dataclass

from rapidfuzz import fuzz

_NON_WORD = re.compile(r"[^\w\s]+")
_SPACES = re.compile(r"\s+")


def norm(s: str) -> str:
    return _SPACES.sub(" ", _NON_WORD.sub(" ", s.lower().replace("ё", "е"))).strip()


def silences(con: sqlite3.Connection, media_id: str, duration: float) -> list[tuple[float, float]]:
    """Паузы между участками речи, включая начало и конец файла."""
    segs = con.execute("SELECT start, end FROM speech_segments WHERE media_id=? ORDER BY start",
                       (media_id,)).fetchall()
    out, prev = [], 0.0
    for s, e in segs:
        if s > prev:
            out.append((prev, s))
        prev = max(prev, e)
    if duration > prev:
        out.append((prev, duration))
    return out


@dataclass
class Hit:
    media_id: str
    start: float
    end: float
    score: float
    context: str


def search(con: sqlite3.Connection, query: str, media_id: str | None, top_k: int,
           min_score: float = 70, context_words: int = 4) -> list[Hit]:
    """Подстрока или нечёткое совпадение по окнам из слов. Возвращает лучшие непересекающиеся места."""
    q = norm(query)
    if not q:
        return []
    qn = len(q.split())
    sql = "SELECT media_id, start, end, text FROM words"
    rows = con.execute(sql + (" WHERE media_id=?" if media_id else "") + " ORDER BY media_id, start",
                       (media_id,) if media_id else ()).fetchall()
    by_media: dict[str, list] = {}
    for r in rows:
        by_media.setdefault(r["media_id"], []).append(r)

    cands: list[Hit] = []
    for mid, ws in by_media.items():
        normed = [norm(w["text"]) for w in ws]
        for n in {max(1, qn - 1), qn, qn + 1}:
            for i in range(len(ws) - n + 1):
                text = " ".join(normed[i:i + n])
                score = 100.0 if q in text else fuzz.ratio(text, q)
                if score >= min_score:
                    ctx = " ".join(w["text"] for w in ws[max(0, i - context_words):i + n + context_words])
                    cands.append(Hit(mid, ws[i]["start"], ws[i + n - 1]["end"], score, ctx))

    # лучшие сначала; при равном счёте короче окно; пересекающиеся по времени отбрасываем
    cands.sort(key=lambda h: (-h.score, h.end - h.start))
    picked: list[Hit] = []
    for h in cands:
        if all(p.media_id != h.media_id or h.end <= p.start or h.start >= p.end for p in picked):
            picked.append(h)
            if len(picked) >= top_k:
                break
    return picked
