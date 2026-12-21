"""Кадры из исходного файла: JPEG для просмотра (LLM и миниатюры в приложении). Кеш в data/<media_id>/frames/."""

import subprocess
import sys
from pathlib import Path

from . import config
from .media import MediaError, media_dir

MAX_SIDE_LIMIT = 1600
_FRAME_FLAGS = (getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)) if sys.platform == "win32" else 0


def frame_path(media_id: str, t: float, max_side: int) -> Path:
    return media_dir(media_id) / "frames" / f"t{int(round(t * 1000)):09d}_{max_side}.jpg"


def extract_frame(media_id: str, src: Path, t: float, duration: float, max_side: int = 512) -> Path:
    """Кадр в момент t (секунды от начала файла) с длинной стороной не больше max_side. Уже готовый берётся из кеша."""
    if not 16 <= max_side <= MAX_SIDE_LIMIT:
        raise ValueError(f"max_side должен быть от 16 до {MAX_SIDE_LIMIT}, получено {max_side}")
    t = min(max(t, 0.0), max(duration - 0.05, 0.0))
    out = frame_path(media_id, t, max_side)
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    m = max_side
    scale = f"scale='if(gt(iw,ih),min({m},iw),-2)':'if(gt(iw,ih),-2,min({m},ih))'"
    tmp = out.with_name(out.stem + ".part.jpg")
    # Низкий приоритет процесса: извлечение миниатюр не должно душить декодер WebView2
    r = subprocess.run(
        [config.FFMPEG, "-nostdin", "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1",
         "-vf", scale, "-q:v", "3", str(tmp)],
        capture_output=True, stdin=subprocess.DEVNULL, creationflags=_FRAME_FLAGS,
    )
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise MediaError(f"не удалось достать кадр на {t:.2f} с" + (f": {err[-1]}" if err else ""))
    tmp.replace(out)
    return out
