"""ffprobe, хеш файла, подготовка аудио и прокси.

Аргументы ffmpeg всегда передаются списком (пути с кириллицей и пробелами).
Производные файлы пишутся только в data/<media_id>/, оригиналы не трогаем.
"""

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import median

from . import config

_HASH_CHUNK = 4 * 1024 * 1024
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class MediaError(Exception):
    pass


def run_tool(args: list[str]) -> str:
    # stdin=DEVNULL обязателен: ffmpeg читает stdin, а в stdio-сервере это канал MCP
    try:
        r = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except FileNotFoundError as e:
        raise MediaError(f"не найден {args[0]}: положи ffmpeg в tools/ffmpeg/bin или в PATH") from e
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MediaError(f"{Path(args[0]).stem} завершился с кодом {r.returncode}: {' | '.join(err[-3:])}")
    return r.stdout.decode("utf-8", "replace")


def quick_hash(path: Path) -> str:
    """Размер + первые и последние 4 МБ. Не зависит от mtime, поэтому копия файла даёт тот же хеш."""
    size = path.stat().st_size
    h = hashlib.blake2b(digest_size=16)
    h.update(str(size).encode())
    with path.open("rb") as f:
        h.update(f.read(_HASH_CHUNK))
        if size > 2 * _HASH_CHUNK:
            f.seek(-_HASH_CHUNK, os.SEEK_END)
            h.update(f.read(_HASH_CHUNK))
    return h.hexdigest()


def media_id_for(file_hash: str) -> str:
    return "m" + file_hash[:10]


def media_dir(media_id: str) -> Path:
    d = config.DATA_DIR / media_id
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class Media:
    id: str
    path: Path
    duration: float
    fps: float
    width: int
    height: int
    audio_tracks: int
    language: str

    @property
    def dir(self) -> Path:
        return media_dir(self.id)

    @classmethod
    def from_row(cls, row) -> "Media":
        return cls(row["id"], Path(row["path"]), row["duration"], row["fps"], row["width"], row["height"],
                   row["audio_tracks"], row["language"])


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list", []):
        if "rotation" in sd:
            return int(sd["rotation"])
    return int(stream.get("tags", {}).get("rotate", 0))


def video_pts(path: Path, stream_index: int) -> list[float]:
    """Время показа каждого кадра (pts пакетов по возрастанию), секунды по часам контейнера."""
    out = run_tool([config.FFPROBE, "-v", "error", "-select_streams", str(stream_index),
                    "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)])
    return sorted(float(x) for x in out.split() if x and x != "N/A")


def _frame_timing(path: Path, stream_index: int) -> tuple[bool, int]:
    """Переменный ли fps: доля интервалов между кадрами, отличных от медианного больше чем на 25%."""
    pts = video_pts(path, stream_index)
    d = [b - a for a, b in zip(pts, pts[1:]) if b > a]
    if not d:
        return False, 0
    m = median(d)
    irregular = sum(1 for x in d if abs(x - m) > m * 0.25)
    return irregular > len(d) * config.VFR_IRREGULAR_SHARE, irregular


def probe(path: Path) -> dict:
    """Метаданные файла в виде полей таблицы media (без id, language и дат)."""
    raw = run_tool([config.FFPROBE, "-v", "error", "-print_format", "json",
                    "-show_format", "-show_streams", str(path)])
    j = json.loads(raw)
    fmt = j.get("format", {})
    streams = j.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if video is None and not audio:
        raise MediaError("в файле нет ни видео, ни аудио")

    info = {"duration": float(fmt.get("duration") or 0), "audio_tracks": len(audio),
            "acodec": audio[0]["codec_name"] if audio else None,
            "sample_rate": int(audio[0]["sample_rate"]) if audio else None,
            "probe_json": raw}
    tc = fmt.get("tags", {}).get("timecode") or (video or {}).get("tags", {}).get("timecode")
    info["timecode"] = tc
    info["drop_frame"] = int(bool(tc and ";" in tc))

    if video is None:
        info.update(fps=None, fps_rational=None, avg_fps=None, is_vfr=0, irregular_frames=0,
                    width=None, height=None, rotation=0, vcodec=None, time_base=None)
        return info

    # номинальный fps из r_frame_rate; avg_frame_rate «плывёт» при пропущенных кадрах
    r = Fraction(video.get("r_frame_rate", "0/1"))
    avg = Fraction(video.get("avg_frame_rate", "0/1")) if video.get("avg_frame_rate", "0/0") != "0/0" else r
    rot = _rotation(video)
    w, h = int(video["width"]), int(video["height"])
    if rot % 180:
        w, h = h, w
    is_vfr, irregular = _frame_timing(path, video["index"])
    info.update(fps=float(r) if r else float(avg), fps_rational=f"{r.numerator}/{r.denominator}",
                avg_fps=float(avg), is_vfr=int(is_vfr), irregular_frames=irregular,
                width=w, height=h, rotation=rot, vcodec=video["codec_name"],
                time_base=video.get("time_base"))
    if not info["duration"]:
        info["duration"] = float(video.get("duration") or 0)
    return info


def _ffmpeg_to(out: Path, args: list[str]) -> None:
    """Пишем во временный файл и переименовываем, чтобы недописанный файл не попал в кеш."""
    tmp = out.with_name(out.stem + ".part" + out.suffix)
    run_tool([config.FFMPEG, "-nostdin", "-y", "-v", "error", *args, str(tmp)])
    tmp.replace(out)


def extract_audio(src: Path, out: Path, track: int = 0) -> None:
    _ffmpeg_to(out, ["-i", str(src), "-map", f"0:a:{track}", "-ac", "1", "-ar", str(config.AUDIO_SR),
                     "-c:a", "pcm_s16le"])


def read_audio16k(media_dir_: Path) -> "np.ndarray":
    """audio16k.wav (pcm_s16le, моно) -> float32 в [-1, 1]."""
    import wave

    import numpy as np

    with wave.open(str(media_dir_ / "audio16k.wav"), "rb") as w:
        assert w.getframerate() == config.AUDIO_SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def iter_video_frames(path: Path, size: tuple[int, int] | None = None, gray: bool = False):
    """Все кадры видеофайла подряд: (время в секундах, массив). gray: яркость [h, w] uint8, иначе RGB [h, w, 3].
    size = (ширина, высота) уменьшает кадр в декодере. Для прокси (4 кадра/с) и покадровых анализов."""
    import av

    fmt = "gray" if gray else "rgb24"
    with av.open(str(path)) as c:
        stream = c.streams.video[0]
        stream.thread_type = "AUTO"
        last = -0.25
        for fr in c.decode(stream):
            t = float(fr.time) if fr.time is not None else last + 0.25
            last = t
            if size is not None:
                fr = fr.reformat(width=size[0], height=size[1], format=fmt)
            yield t, fr.to_ndarray(format=fmt)


def frames_at(path: Path, times: list[float]):
    """Кадры видеофайла ближайшие к моментам times (секунды, по возрастанию). Отдаёт (номер в times, RGB-массив).
    Декодирует файл подряд, а в RGB переводит только нужные кадры, поэтому подходит для прокси (4 кадра/с).
    Моменты за концом файла получают последний кадр."""
    import av

    n = len(times)
    if any(b < a for a, b in zip(times, times[1:])):
        raise ValueError("times должны идти по возрастанию")
    i = 0
    with av.open(str(path)) as c:
        stream = c.streams.video[0]
        stream.thread_type = "AUTO"
        prev, prev_t = None, 0.0
        for fr in c.decode(stream):
            t = float(fr.time) if fr.time is not None else prev_t + 0.25
            while i < n and times[i] <= t:
                pick = prev if prev is not None and times[i] - prev_t < t - times[i] else fr
                yield i, pick.to_ndarray(format="rgb24")
                i += 1
            prev, prev_t = fr, t
            if i == n:
                return
        while i < n and prev is not None:
            yield i, prev.to_ndarray(format="rgb24")
            i += 1


def iter_frames(path: Path, width: int, height: int, chunk: int, overlap: int):
    """Кадры исходного файла в исходном темпе (каждый декодированный кадр, без дублей и пропусков),
    уменьшенные до width x height, RGB. Отдаёт (индекс_первого_кадра, массив [n, h, w, 3], последний_ли)
    кусками по chunk кадров; соседние куски перекрываются на overlap кадров. Памяти нужно на один кусок
    плюс шаг чтения.
    """
    import tempfile

    import numpy as np

    size = width * height * 3
    args = [config.FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-dn",
            "-fps_mode", "passthrough", "-s", f"{width}x{height}", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    # stderr в файл: ffmpeg с битым файлом может написать много, а пустой канал никто не читает
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL,
                                    creationflags=_NO_WINDOW)
        except FileNotFoundError as e:
            raise MediaError("не найден ffmpeg: положи его в tools/ffmpeg/bin или в PATH") from e
        def read(n_frames: int):
            raw = proc.stdout.read(n_frames * size)  # блокируется до нужного числа байт или конца потока
            n = len(raw) // size
            return np.frombuffer(raw, np.uint8, n * size).reshape(n, height, width, 3)

        try:
            step = chunk - overlap
            buf = read(chunk)
            first = 0                                # глобальный индекс buf[0]
            while len(buf):
                nxt = read(step)                     # заглядываем вперёд: так известно, что кусок последний
                last = len(nxt) == 0
                yield first, buf, last
                if last:
                    break
                buf = np.concatenate([buf[step:], nxt])
                first += step
            if proc.wait() != 0:
                err.seek(0)
                tail = err.read().decode("utf-8", "replace").strip().splitlines()
                raise MediaError(f"ffmpeg не смог декодировать видео: {tail[-1] if tail else proc.returncode}")
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def make_proxy(src: Path, out: Path) -> None:
    s = config.PROXY_SHORT_SIDE
    scale = f"scale='if(gt(iw,ih),-2,{s})':'if(gt(iw,ih),{s},-2)'"
    _ffmpeg_to(out, ["-i", str(src), "-map", "0:v:0", "-an", "-vf", f"fps={config.PROXY_FPS},{scale}",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p"])
