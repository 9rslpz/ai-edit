"""Экспорт плана в FCP7 XML (xmeml) через OpenTimelineIO. Premiere импортирует его через File > Import.

Нативный импорт OTIO в Premiere нестабилен, поэтому опираемся на FCP7 XML. Клипы с audio=true получают парную
аудиодорожку (V1 -> A1): в xmeml связь видео и звука адаптером не пишется, в Premiere они лягут рядом, но не
связанными. Маркеры плана пишутся маркерами последовательности (имя, комментарий, позиция); цвета в xmeml
для маркеров не предусмотрены, поэтому цвет дописывается в комментарий.
"""

import sqlite3
from fractions import Fraction
from pathlib import Path

import opentimelineio as otio

from .plan import Plan, layout

IMPORT_HINT = "FCP7 XML в Premiere: File > Import, выбрать файл; клипы появятся в проекте вместе с последовательностью."


def _rate(media_row: sqlite3.Row | None, fallback: float) -> float:
    if media_row is not None and media_row["fps_rational"]:
        return float(Fraction(media_row["fps_rational"]))
    return fallback


def _frames(seconds: float, fps: float) -> int:
    return int(round(seconds * fps))


def build_timeline(con: sqlite3.Connection, plan: Plan) -> otio.schema.Timeline:
    layout(plan)
    fps = plan.fps
    tl = otio.schema.Timeline(name=plan.name)
    tl.global_start_time = otio.opentime.RationalTime(0, fps)
    tracks: dict[str, otio.schema.Track] = {}
    media: dict[str, sqlite3.Row] = {}

    def track(name: str) -> otio.schema.Track:
        if name not in tracks:
            kind = otio.schema.TrackKind.Video if name.startswith("V") else otio.schema.TrackKind.Audio
            tracks[name] = otio.schema.Track(name=name, kind=kind)
        return tracks[name]

    placed: dict[str, int] = {}                                      # дорожка -> кадр, до которого она заполнена
    for c in sorted(plan.clips, key=lambda c: (c.track, c.record_start or 0.0)):
        if c.media_id not in media:
            row = con.execute("SELECT * FROM media WHERE id=?", (c.media_id,)).fetchone()
            if row is None:
                raise ValueError(f"файла {c.media_id} нет в индексе")
            media[c.media_id] = row
        m = media[c.media_id]
        mrate = _rate(m, fps) if m["width"] else fps
        ref = otio.schema.ExternalReference(
            target_url=Path(m["path"]).resolve().as_uri(),
            available_range=otio.opentime.TimeRange(otio.opentime.RationalTime(0, mrate),
                                                    otio.opentime.RationalTime(_frames(m["duration"], mrate), mrate)))
        src = otio.opentime.TimeRange(otio.opentime.RationalTime(_frames(c.src_in, mrate), mrate),
                                      otio.opentime.RationalTime(max(1, _frames(c.length, mrate)), mrate))
        targets = [c.track]
        if c.track.startswith("V") and c.audio and m["audio_tracks"]:
            targets.append("A" + c.track[1:])
        start_frame = _frames(c.record_start or 0.0, fps)
        length_frames = max(1, _frames(c.length, fps))
        for tname in targets:
            tr = track(tname)
            gap = start_frame - placed.get(tname, 0)
            if gap > 0:
                tr.append(otio.schema.Gap(source_range=otio.opentime.TimeRange(
                    otio.opentime.RationalTime(0, fps), otio.opentime.RationalTime(gap, fps))))
            clip = otio.schema.Clip(name=(c.note or Path(m["path"]).stem)[:80], media_reference=ref.clone(), source_range=src)
            clip.metadata["volumed"] = {"media_id": c.media_id, "note": c.note}
            tr.append(clip)
            placed[tname] = start_frame + length_frames

    # видео сверху вниз: V1 нижняя, как в Premiere
    for name in sorted(tracks, key=lambda n: (n[0] != "V", int(n[1:]))):
        tl.tracks.append(tracks[name])
    for mk in plan.markers:
        comment = (mk.comment + " " if mk.comment else "") + f"[цвет: {mk.color}]"
        marker = otio.schema.Marker(name=mk.name or "marker",
                                    marked_range=otio.opentime.TimeRange(otio.opentime.RationalTime(_frames(mk.time, fps), fps),
                                                                         otio.opentime.RationalTime(0, fps)),
                                    color=mk.color.upper())
        marker.metadata["fcp_xml"] = {"comment": comment}
        tl.tracks.markers.append(marker)
    return tl


def export(con: sqlite3.Connection, plan: Plan, path: str | Path, fmt: str = "fcp7xml") -> Path:
    if fmt not in ("fcp7xml", "fcp_xml", "xml"):
        raise ValueError(f"формат «{fmt}» не поддерживается, доступен fcp7xml")
    out = Path(path)
    if out.suffix.lower() != ".xml":
        out = out.with_suffix(".xml")
    out.parent.mkdir(parents=True, exist_ok=True)
    tl = build_timeline(con, plan)
    xml = otio.adapters.write_to_string(tl, adapter_name="fcp_xml")
    tmp = out.with_name(out.stem + ".part.xml")
    tmp.write_text(xml, encoding="utf-8")
    tmp.replace(out)
    return out
