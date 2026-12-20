"""План монтажа: схема, разбор, проверка.

Формат (ТЗ, раздел 9): name, fps, width, height, clips[{media_id, src_in, src_out, track, record_start, audio,
note}], markers[{time, color, name, comment}]. Все времена в секундах.
"""

import re
import sqlite3
from dataclasses import dataclass, field

TRACK_RE = re.compile(r"^[VA]\d{1,2}$")
MARKER_COLORS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta", "pink", "white", "black")
WORD_MARGIN = 0.03          # точка реза внутри слова глубже этого считается «рубит слово»
DEAD_AIR_DB = -40.0
DEAD_AIR_EDGE_S = 0.7       # тишина в начале или конце клипа длиннее этого: предупреждение
JUMP_NEAR_S = 0.4


class PlanError(ValueError):
    """Плана нет в нужной форме: сообщение называет поле и что с ним не так."""


@dataclass
class Clip:
    media_id: str
    src_in: float
    src_out: float
    track: str = "V1"
    record_start: float | None = None
    audio: bool = True
    note: str = ""

    @property
    def length(self) -> float:
        return self.src_out - self.src_in

    @property
    def record_end(self) -> float:
        return (self.record_start or 0.0) + self.length


@dataclass
class Marker:
    time: float
    color: str = "yellow"
    name: str = ""
    comment: str = ""


@dataclass
class Plan:
    name: str = "VOLUMED"
    fps: float = 30.0
    width: int = 1920
    height: int = 1080
    clips: list[Clip] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)


def _num(d: dict, key: str, where: str, default=None) -> float:
    v = d.get(key, default)
    if v is None:
        raise PlanError(f"{where}: нет поля {key}")
    try:
        return float(v)
    except (TypeError, ValueError):
        raise PlanError(f"{where}.{key}: ожидалось число, получено {v!r}") from None


def parse_plan(data: dict) -> Plan:
    if not isinstance(data, dict):
        raise PlanError("план должен быть объектом с полями name, fps, clips, markers")
    p = Plan(name=str(data.get("name") or "VOLUMED"), fps=_num(data, "fps", "plan", 30.0),
             width=int(_num(data, "width", "plan", 1920)), height=int(_num(data, "height", "plan", 1080)))
    clips, markers = data.get("clips", []), data.get("markers", [])
    if not isinstance(clips, list) or not isinstance(markers, list):
        raise PlanError("clips и markers должны быть списками")
    for i, c in enumerate(clips):
        where = f"clips[{i}]"
        if not isinstance(c, dict) or not c.get("media_id"):
            raise PlanError(f"{where}: нет media_id")
        rs = c.get("record_start")
        p.clips.append(Clip(str(c["media_id"]), _num(c, "src_in", where), _num(c, "src_out", where),
                            str(c.get("track") or "V1").upper(), None if rs is None else _num(c, "record_start", where),
                            bool(c.get("audio", True)), str(c.get("note") or "")))
    for i, m in enumerate(markers):
        where = f"markers[{i}]"
        if not isinstance(m, dict):
            raise PlanError(f"{where}: ожидался объект")
        p.markers.append(Marker(_num(m, "time", where), str(m.get("color") or "yellow").lower(),
                                str(m.get("name") or ""), str(m.get("comment") or "")))
    return p


def layout(plan: Plan) -> None:
    """Клипам без record_start ставит место сразу за предыдущим клипом той же дорожки."""
    ends: dict[str, float] = {}
    for c in plan.clips:
        if c.record_start is None:
            c.record_start = ends.get(c.track, 0.0)
        ends[c.track] = max(ends.get(c.track, 0.0), c.record_end)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    duration: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.errors

    def text(self) -> str:
        head = ("план корректен" if self.ok else f"ошибок: {len(self.errors)}") + \
               (f", предупреждений: {len(self.warnings)}" if self.warnings else "") + f"; длина таймлайна {self.duration:.2f} с"
        return "\n".join([head, *(f"ОШИБКА: {e}" for e in self.errors), *(f"предупреждение: {w}" for w in self.warnings)])


def _silent_edges(con: sqlite3.Connection, media_id: str, a: float, b: float) -> tuple[float, float, float]:
    """Тишина в начале и конце [a, b] и доля тихих окон. По громкости, а не по VAD: музыка не тишина."""
    rows = con.execute("SELECT time, rms_db FROM loudness WHERE media_id=? AND time >= ? AND time <= ? ORDER BY time",
                       (media_id, a, b)).fetchall()
    if not rows:
        return 0.0, 0.0, 0.0
    quiet = [r["rms_db"] < DEAD_AIR_DB for r in rows]
    lead = trail = 0.0
    if quiet[0]:
        k = next((i for i, q in enumerate(quiet) if not q), len(quiet))
        lead = (rows[k]["time"] if k < len(rows) else b) - a
    if quiet[-1]:
        k = next((i for i, q in enumerate(reversed(quiet)) if not q), len(quiet))
        trail = b - (rows[len(rows) - 1 - k]["time"] if k < len(rows) else a)
    return lead, trail, sum(quiet) / len(quiet)


def validate(con: sqlite3.Connection, plan: Plan) -> Report:
    r = Report()
    layout(plan)
    frame = 1.0 / plan.fps if plan.fps > 0 else 0.0
    if plan.fps <= 0:
        r.errors.append(f"fps должен быть больше нуля, получено {plan.fps}")
    if plan.width <= 0 or plan.height <= 0:
        r.errors.append(f"размер кадра {plan.width}x{plan.height} некорректен")
    if not plan.clips:
        r.errors.append("в плане нет клипов")
    media: dict[str, sqlite3.Row | None] = {}
    for i, c in enumerate(plan.clips):
        who = f"клип {i + 1} ({c.media_id} {c.src_in:.2f}–{c.src_out:.2f})"
        if c.media_id not in media:
            media[c.media_id] = con.execute("SELECT * FROM media WHERE id=?", (c.media_id,)).fetchone()
        m = media[c.media_id]
        if not TRACK_RE.match(c.track):
            r.errors.append(f"{who}: дорожка «{c.track}» не годится, нужны V1..V99 или A1..A99")
        if m is None:
            r.errors.append(f"{who}: файла {c.media_id} нет в индексе (list_media)")
            continue
        if c.src_in < 0:
            r.errors.append(f"{who}: src_in меньше нуля")
        if c.length <= 0:
            r.errors.append(f"{who}: src_out должен быть больше src_in")
            continue
        if frame and c.length < frame * 0.999:
            r.errors.append(f"{who}: длина {c.length * 1000:.0f} мс короче одного кадра ({frame * 1000:.0f} мс)")
        if m["duration"] and c.src_out > m["duration"] + 0.001:
            r.errors.append(f"{who}: src_out за концом файла ({m['duration']:.2f} с)")
        if c.record_start is not None and c.record_start < 0:
            r.errors.append(f"{who}: record_start меньше нуля")
        if c.track.startswith("V") and not m["width"]:
            r.errors.append(f"{who}: в файле нет видео, его нельзя положить на дорожку {c.track}")
        if c.audio and not m["audio_tracks"]:
            r.warnings.append(f"{who}: в файле нет звука, audio=true ничего не даст")
        if m["fps"] and plan.fps and abs(m["fps"] - plan.fps) > 0.01 and c.track.startswith("V"):
            r.warnings.append(f"{who}: fps файла {m['fps']:.3f} не равен fps плана {plan.fps:g}, Premiere пересчитает кадры")
        if m["width"] and (m["width"], m["height"]) != (plan.width, plan.height) and c.track.startswith("V"):
            r.warnings.append(f"{who}: кадр {m['width']}x{m['height']} не равен {plan.width}x{plan.height}, будет масштабирование")
        if m["is_vfr"]:
            r.warnings.append(f"{who}: у файла переменный fps, возможен сдвиг синхронизации; лучше сначала сконвертировать в постоянный")

        # режем ли слово
        for label, t in (("начало", c.src_in), ("конец", c.src_out)):
            w = con.execute("SELECT text FROM words WHERE media_id=? AND start < ? AND end > ? LIMIT 1",
                            (c.media_id, t - WORD_MARGIN, t + WORD_MARGIN)).fetchone()
            if w:
                r.warnings.append(f"{who}: {label} режет слово «{w['text']}» (snap_to_speech_boundary найдёт ближайшую паузу)")
        # мёртвая тишина и джамп-каты
        lead, trail, share = _silent_edges(con, c.media_id, c.src_in, c.src_out)
        if lead > DEAD_AIR_EDGE_S:
            r.warnings.append(f"{who}: клип начинается с паузы {lead:.1f} с")
        if trail > DEAD_AIR_EDGE_S:
            r.warnings.append(f"{who}: клип заканчивается паузой {trail:.1f} с")
        if share > 0.6 and c.length > 1.0:
            r.warnings.append(f"{who}: {share * 100:.0f}% клипа почти тишина")
        for s in con.execute("SELECT idx, start FROM shots WHERE media_id=? AND transition_in='jump' "
                             "AND start > ? AND start < ?", (c.media_id, c.src_in - JUMP_NEAR_S, c.src_out)).fetchall():
            where = "начало клипа сразу после" if s["start"] <= c.src_in + JUMP_NEAR_S else "внутри клипа"
            r.warnings.append(f"{who}: {where} джамп-кат на {s['start']:.2f} с")

    # наложения клипов на одной дорожке
    by_track: dict[str, list[Clip]] = {}
    for c in plan.clips:
        by_track.setdefault(c.track, []).append(c)
    for track, items in by_track.items():
        items.sort(key=lambda c: c.record_start or 0.0)
        for a, b in zip(items, items[1:]):
            if (b.record_start or 0.0) < a.record_end - 1e-6:
                r.errors.append(f"дорожка {track}: клипы накладываются, {a.record_start:.2f}–{a.record_end:.2f} и {b.record_start:.2f}–{b.record_end:.2f}")
    for i, mk in enumerate(plan.markers):
        if mk.time < 0:
            r.errors.append(f"маркер {i + 1}: время меньше нуля")
        if mk.color not in MARKER_COLORS:
            r.warnings.append(f"маркер {i + 1}: цвет «{mk.color}» неизвестен, будет жёлтый")
            mk.color = "yellow"
    r.duration = max((c.record_end for c in plan.clips), default=0.0)
    return r


def plan_to_dict(plan: Plan) -> dict:
    return {"name": plan.name, "fps": plan.fps, "width": plan.width, "height": plan.height,
            "clips": [{"media_id": c.media_id, "src_in": c.src_in, "src_out": c.src_out, "track": c.track,
                       "record_start": c.record_start, "audio": c.audio, "note": c.note} for c in plan.clips],
            "markers": [{"time": m.time, "color": m.color, "name": m.name, "comment": m.comment} for m in plan.markers]}
