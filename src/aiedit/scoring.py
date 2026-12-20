"""Подбор моментов: прозрачная формула из сигналов индекса, а не обучаемая «модель хайлайтов».

Время режется на ячейки по GRID секунд. Для каждой ячейки считаются сигналы 0..1 (поощрения) и штрафы 0..1.
Кандидат это окно между «безопасными» границами (склейки шотов и середины пауз в речи) длиной min_len..max_len.
Счёт окна = Σ вес·сигнал − Σ вес·штраф; звук и сходство с запросом берутся по максимуму в окне (одного смеха
достаточно), остальное по среднему. Вклад каждого слагаемого возвращается вместе со счётом, чтобы выбор можно
было объяснить и подкрутить весами.
"""

import sqlite3
from dataclasses import dataclass, field

import numpy as np

from . import semantic

GRID = 0.25
SILENCE_DB = -40.0
MIN_PAUSE_FOR_CUT = 0.3
FILLERS = {"э", "ээ", "эээ", "эм", "эмм", "ам", "м", "мм", "ммм", "uh", "um", "uhm", "hmm", "er", "erm"}
LOW_CONF = 0.30

# события звука, говорящие о реакции или «событии» в кадре; вес = насколько сильный это сигнал
INTERESTING = {
    "Laughter": 1.0, "Belly laugh": 1.0, "Baby laughter": 0.8, "Giggle": 0.7, "Chuckle": 0.6, "Snicker": 0.6,
    "Applause": 0.9, "Cheering": 0.9, "Clapping": 0.7, "Crowd": 0.4,
    "Shout": 0.7, "Yell": 0.7, "Screaming": 0.8, "Bellow": 0.5, "Crying": 0.5, "Gasp": 0.5,
    "Explosion": 0.8, "Gunshot": 0.7, "Machine gun": 0.7, "Boom": 0.6, "Fireworks": 0.7, "Siren": 0.4,
}

DEFAULT_WEIGHTS = {
    "query": 1.0, "sound": 1.0, "loudness": 0.5, "closeup": 0.4, "motion": 0.6,        # поощрения
    "dark": 1.0, "blur": 0.5, "pause": 0.7, "filler": 0.4,                              # штрафы
}
PENALTIES = {"dark", "blur", "pause", "filler"}
MAX_AGG = {"query", "sound"}                                                            # остальное: среднее по окну
TITLES = {"query": "сходство с запросом", "sound": "звук", "loudness": "громкость", "closeup": "крупный план",
          "motion": "движение", "dark": "тёмный кадр", "blur": "размытый кадр", "pause": "пауза", "filler": "оговорки"}


@dataclass
class Candidate:
    start: float
    end: float
    score: float
    parts: dict[str, float]                 # слагаемое -> вклад со знаком
    details: dict[str, str] = field(default_factory=dict)
    first_shot: int = 0
    last_shot: int = 0
    text: str = ""

    def explain(self) -> str:
        items = sorted(self.parts.items(), key=lambda kv: -abs(kv[1]))
        return ", ".join(f"{TITLES[k]}{' ' + self.details[k] if k in self.details else ''} {v:+.2f}" for k, v in items)


@dataclass
class Signals:
    n: int
    pos: dict[str, np.ndarray]
    pen: dict[str, np.ndarray]
    sound_label: list[str | None]
    missing: list[str]
    shots: list[tuple[int, float, float]]
    boundaries: np.ndarray


def merge_weights(weights: dict | None) -> dict[str, float]:
    w = dict(DEFAULT_WEIGHTS)
    for k, v in (weights or {}).items():
        if k not in DEFAULT_WEIGHTS:
            raise ValueError(f"неизвестный вес «{k}». Доступны: {', '.join(DEFAULT_WEIGHTS)}")
        w[k] = float(v)
    return w


def _interp(con_rows, centers: np.ndarray) -> np.ndarray | None:
    if not con_rows:
        return None
    t = np.array([r[0] for r in con_rows], dtype=np.float64)
    v = np.array([r[1] for r in con_rows], dtype=np.float64)
    return np.interp(centers, t, v)


def shot_query_scores(con: sqlite3.Connection, media_id: str, vec: np.ndarray) -> dict[int, float]:
    """Сходство запроса с каждым шотом файла, нормированное в 0..1 по распределению файла
    (медиана = 0, лучший шот = 1): абсолютных порогов у SigLIP нет, а порядок надёжен."""
    hits = semantic.search(con, vec, media_id, 100000)
    if not hits:
        return {}
    cos = np.array([h.cos for h in hits])
    med, top = float(np.median(cos)), float(cos.max())
    span = max(top - med, 1e-6)
    return {h.shot_idx: float(np.clip((h.cos - med) / span, 0.0, 1.0)) for h in hits}


def load_signals(con: sqlite3.Connection, media_id: str, duration: float,
                 query_scores: dict[int, float] | None = None) -> Signals:
    n = max(1, int(np.ceil(duration / GRID)))
    centers = (np.arange(n) + 0.5) * GRID
    missing: list[str] = []
    zeros = np.zeros(n)
    shots = [(r["idx"], r["start"], r["end"]) for r in
             con.execute("SELECT idx, start, end FROM shots WHERE media_id=? ORDER BY idx", (media_id,))]

    def per_shot(values: dict[int, float]) -> np.ndarray:
        out = np.zeros(n)
        for idx, a, b in shots:
            if idx in values:
                out[int(a / GRID):max(int(a / GRID) + 1, int(np.ceil(b / GRID)))] = values[idx]
        return out

    # громкость: относительно самого файла (p10..p90 по слышимым окнам)
    lrows = con.execute("SELECT time, rms_db FROM loudness WHERE media_id=? ORDER BY time", (media_id,)).fetchall()
    db_curve = _interp(lrows, centers)
    if db_curve is None:
        loud, db_curve = zeros, None
        missing.append("loudness")
    else:
        audible = db_curve[db_curve > -60.0]
        lo, hi = (np.percentile(audible, [10, 90]) if len(audible) else (-60.0, -10.0))
        loud = np.clip((db_curve - lo) / max(hi - lo, 1e-6), 0.0, 1.0)

    mrows = con.execute("SELECT time, energy FROM motion WHERE media_id=? ORDER BY time", (media_id,)).fetchall()
    mot = _interp(mrows, centers)
    if mot is None:
        mot = zeros
        missing.append("motion")
    else:
        mot = np.clip(mot / 0.12, 0.0, 1.0)

    areas = {r["shot_idx"]: r["avg_area"] for r in con.execute(
        "SELECT shot_idx, avg_area FROM shot_objects WHERE media_id=? AND label='person'", (media_id,))}
    close = per_shot({i: min(a / 0.35, 1.0) for i, a in areas.items()})
    if not con.execute("SELECT 1 FROM stage_cache WHERE media_id=? AND stage='objects'", (media_id,)).fetchone():
        missing.append("closeup")

    sound, label = zeros.copy(), [None] * n
    srows = con.execute("SELECT start, end, label, prob FROM audio_events WHERE media_id=? AND prob >= 0.3", (media_id,)).fetchall()
    if not con.execute("SELECT 1 FROM stage_cache WHERE media_id=? AND stage='audio_events'", (media_id,)).fetchone():
        missing.append("sound")
    for r in srows:
        w = INTERESTING.get(r["label"])
        if w is None:
            continue
        v = w * r["prob"]
        a, b = int(r["start"] / GRID), max(int(r["start"] / GRID) + 1, int(np.ceil(r["end"] / GRID)))
        for i in range(a, min(b, n)):
            if v > sound[i]:
                sound[i], label[i] = v, r["label"]

    qrows = con.execute("SELECT time, peak, sharp FROM frame_quality WHERE media_id=? ORDER BY time", (media_id,)).fetchall()
    if qrows:
        # peak: 95-й перцентиль яркости. Человек на чёрном фоне не тёмный кадр, а чёрный экран без ярких пикселей да
        peak = _interp([(r[0], r[1]) for r in qrows], centers)
        sharp = _interp([(r[0], r[2]) for r in qrows], centers)
        dark = np.clip((0.25 - peak) / 0.15, 0.0, 1.0)                   # <0.10 чёрный кадр, >0.25 нет штрафа
        ref = float(np.median(sharp[peak > 0.25])) if (peak > 0.25).any() else float(np.median(sharp))
        blur = np.clip((0.6 * ref - sharp) / max(0.6 * ref, 1e-6), 0.0, 1.0) * (peak > 0.25)
    else:
        dark = blur = zeros
        missing += ["dark", "blur"]

    # пауза: нет речи по VAD и тихо (в файле без VAD: только цифровая тишина)
    pause = zeros
    if db_curve is not None:
        has_vad = con.execute("SELECT 1 FROM stage_cache WHERE media_id=? AND stage='vad'", (media_id,)).fetchone()
        if has_vad:
            speaking = np.zeros(n, dtype=bool)
            for r in con.execute("SELECT start, end FROM speech_segments WHERE media_id=?", (media_id,)):
                speaking[int(r["start"] / GRID):int(np.ceil(r["end"] / GRID))] = True
            pause = ((~speaking) & (db_curve < SILENCE_DB)).astype(float)
        else:
            pause = (db_curve < -50.0).astype(float)
            missing.append("pause(речь не размечена)")
    else:
        missing.append("pause")

    filler = zeros.copy()
    for r in con.execute("SELECT start, end, text, confidence FROM words WHERE media_id=?", (media_id,)):
        word = r["text"].lower().strip(".,!?…-—«»\"'")
        if word in FILLERS or (r["confidence"] is not None and r["confidence"] < LOW_CONF):
            filler[int(r["start"] / GRID):max(int(r["start"] / GRID) + 1, int(np.ceil(r["end"] / GRID)))] = 1.0

    qarr = per_shot(query_scores) if query_scores is not None else zeros

    # безопасные границы: начало и конец, склейки, середины пауз в речи
    bounds = {0.0, float(duration)} | {float(a) for _, a, _ in shots}
    segs = [(r["start"], r["end"]) for r in con.execute("SELECT start, end FROM speech_segments WHERE media_id=? ORDER BY start", (media_id,))]
    for (_, e0), (s1, _) in zip(segs, segs[1:]):
        if s1 - e0 >= MIN_PAUSE_FOR_CUT:
            bounds.add(round((e0 + s1) / 2, 3))
    return Signals(n, {"query": qarr, "sound": sound, "loudness": loud, "closeup": close, "motion": mot},
                   {"dark": dark, "blur": blur, "pause": pause, "filler": filler},
                   label, missing, shots, np.array(sorted(b for b in bounds if 0.0 <= b <= duration)))


def _window(sig: Signals, w: dict[str, float], a: float, b: float) -> tuple[float, dict[str, float], dict[str, str]]:
    i0, i1 = int(a / GRID), max(int(a / GRID) + 1, int(np.ceil(b / GRID)))
    parts: dict[str, float] = {}
    details: dict[str, str] = {}
    for name, arr in sig.pos.items():
        if w[name]:
            seg = arr[i0:i1]
            v = float(seg.max() if name in MAX_AGG else seg.mean()) if len(seg) else 0.0
            parts[name] = w[name] * v
            if name == "sound" and len(seg):
                lab = sig.sound_label[i0 + int(np.argmax(seg))]
                if lab:
                    details[name] = f"({lab} {float(seg.max()) / INTERESTING[lab]:.2f})"
    for name, arr in sig.pen.items():
        if w[name]:
            seg = arr[i0:i1]
            parts[name] = -w[name] * (float(seg.mean()) if len(seg) else 0.0)
    return sum(parts.values()), parts, details


def score_highlights(con: sqlite3.Connection, media_id: str, duration: float, weights: dict | None = None,
                     top_k: int = 15, min_len: float = 2.0, max_len: float = 12.0,
                     query_scores: dict[int, float] | None = None, max_overlap: float = 0.3) -> tuple[list[Candidate], Signals]:
    w = merge_weights(weights)
    if query_scores is not None and not w["query"]:
        w["query"] = 1.0
    sig = load_signals(con, media_id, duration, query_scores)
    b = sig.boundaries
    cands: list[Candidate] = []
    lo_len, hi_len = min(min_len, duration), min(max_len, duration)
    for i, s in enumerate(b):
        j = np.searchsorted(b, s + lo_len - 1e-9, side="left")
        while j < len(b) and b[j] - s <= hi_len + 1e-9:
            score, parts, details = _window(sig, w, float(s), float(b[j]))
            cands.append(Candidate(float(s), float(b[j]), score, parts, details))
            j += 1
    if not cands and duration > 0:
        score, parts, details = _window(sig, w, 0.0, duration)
        cands.append(Candidate(0.0, duration, score, parts, details))
    cands.sort(key=lambda c: -c.score)
    chosen: list[Candidate] = []
    for c in cands:
        if all(min(c.end, o.end) - max(c.start, o.start) < max_overlap * min(c.end - c.start, o.end - o.start) for o in chosen):
            chosen.append(c)
            if len(chosen) >= top_k:
                break
    for c in chosen:
        inside = [idx for idx, a, e in sig.shots if e > c.start and a < c.end]
        c.first_shot, c.last_shot = (inside[0], inside[-1]) if inside else (0, 0)
        words = con.execute("SELECT text FROM words WHERE media_id=? AND start >= ? AND start < ? ORDER BY start",
                            (media_id, c.start, c.end)).fetchall()
        text = " ".join(r["text"] for r in words)
        c.text = text if len(text) <= 90 else text[:89].rsplit(" ", 1)[0] + "…"
        c.parts = {k: v for k, v in c.parts.items() if abs(v) >= 0.02}
    return chosen, sig
