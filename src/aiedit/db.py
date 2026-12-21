"""SQLite-индекс и миграции (через PRAGMA user_version)."""

import sqlite3
from pathlib import Path

from . import config

MIGRATIONS = [
    # v1: медиа, задания, стадии, кеш стадий
    """
    CREATE TABLE media (
        id            TEXT PRIMARY KEY,
        path          TEXT NOT NULL,
        hash          TEXT NOT NULL UNIQUE,
        duration      REAL,
        fps           REAL,           -- номинальный, из r_frame_rate
        fps_rational  TEXT,           -- "30000/1001"
        avg_fps       REAL,
        is_vfr        INTEGER,
        irregular_frames INTEGER,
        width         INTEGER,        -- с учётом поворота
        height        INTEGER,
        rotation      INTEGER,
        vcodec        TEXT,
        time_base     TEXT,
        drop_frame    INTEGER,
        timecode      TEXT,
        audio_tracks  INTEGER,
        acodec        TEXT,
        sample_rate   INTEGER,
        language      TEXT NOT NULL DEFAULT 'auto',
        probe_json    TEXT,
        created_at    REAL NOT NULL,
        updated_at    REAL NOT NULL
    );
    CREATE TABLE jobs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        media_id    TEXT NOT NULL REFERENCES media(id),
        status      TEXT NOT NULL,    -- queued, running, done, done_with_errors, interrupted
        force       INTEGER NOT NULL DEFAULT 0,
        created_at  REAL NOT NULL,
        started_at  REAL,
        finished_at REAL
    );
    CREATE TABLE job_stages (
        job_id      INTEGER NOT NULL REFERENCES jobs(id),
        media_id    TEXT NOT NULL,
        stage       TEXT NOT NULL,
        ord         INTEGER NOT NULL,
        status      TEXT NOT NULL,    -- pending, running, done, cached, skipped, error
        analyzer_version TEXT,
        error       TEXT,
        started_at  REAL,
        finished_at REAL,
        seconds     REAL,
        PRIMARY KEY (job_id, stage)
    );
    CREATE TABLE stage_cache (
        media_id    TEXT NOT NULL REFERENCES media(id),
        stage       TEXT NOT NULL,
        analyzer_version TEXT NOT NULL,
        finished_at REAL NOT NULL,
        PRIMARY KEY (media_id, stage)
    );
    """,
    # v2: речь
    """
    CREATE TABLE speech_segments (
        media_id TEXT NOT NULL REFERENCES media(id),
        start    REAL NOT NULL,
        end      REAL NOT NULL
    );
    CREATE INDEX speech_segments_media ON speech_segments(media_id, start);
    -- куски речи до ~25 с, как их распознавала модель; text с пунктуацией
    CREATE TABLE asr_chunks (
        media_id  TEXT NOT NULL REFERENCES media(id),
        idx       INTEGER NOT NULL,
        start     REAL NOT NULL,
        end       REAL NOT NULL,
        lang      TEXT NOT NULL,
        lang_prob REAL,
        model     TEXT NOT NULL,
        text      TEXT NOT NULL,
        PRIMARY KEY (media_id, idx)
    );
    CREATE TABLE words (
        media_id   TEXT NOT NULL REFERENCES media(id),
        chunk_idx  INTEGER NOT NULL,
        start      REAL NOT NULL,
        end        REAL NOT NULL,
        text       TEXT NOT NULL,
        lang       TEXT NOT NULL,
        speaker    TEXT,
        confidence REAL
    );
    CREATE INDEX words_media ON words(media_id, start);
    """,
    # v3: шоты
    """
    -- границы между шотами лежат в центре перехода; сам переход перед шотом: trans_start..trans_end
    CREATE TABLE shots (
        media_id        TEXT NOT NULL REFERENCES media(id),
        idx             INTEGER NOT NULL,
        start           REAL NOT NULL,
        end             REAL NOT NULL,
        start_frame     INTEGER NOT NULL,
        end_frame       INTEGER NOT NULL,
        transition_in   TEXT NOT NULL,   -- start | cut | jump | dissolve | wipe | fade | push | slide | zoom | doorway
        trans_start     REAL,
        trans_end       REAL,
        has_jump        INTEGER NOT NULL DEFAULT 0,
        agreement       TEXT NOT NULL,   -- start | both (TransNetV2 подтвердил) | omni_only
        PRIMARY KEY (media_id, idx)
    );
    -- расхождения детекторов и предупреждения: transnet_only | timing
    CREATE TABLE shot_flags (
        media_id TEXT NOT NULL REFERENCES media(id),
        time     REAL NOT NULL,
        frame    INTEGER NOT NULL,
        kind     TEXT NOT NULL,
        detail   TEXT
    );
    CREATE INDEX shot_flags_media ON shot_flags(media_id, time);
    """,
    # v4: смысл кадров и события звука
    """
    -- кадры шотов, по которым посчитаны эмбеддинги SigLIP 2: строка row в data/<media_id>/embeddings.npy (float16)
    CREATE TABLE shot_frames (
        media_id TEXT NOT NULL REFERENCES media(id),
        shot_idx INTEGER NOT NULL,
        time     REAL NOT NULL,
        row      INTEGER NOT NULL,
        PRIMARY KEY (media_id, row)
    );
    CREATE INDEX shot_frames_shot ON shot_frames(media_id, shot_idx);
    -- события звука CED: подряд идущие окна с одним классом склеены, prob = максимум
    CREATE TABLE audio_events (
        media_id TEXT NOT NULL REFERENCES media(id),
        start    REAL NOT NULL,
        end      REAL NOT NULL,
        label    TEXT NOT NULL,
        prob     REAL NOT NULL
    );
    CREATE INDEX audio_events_media ON audio_events(media_id, start);
    """,
    # v5: ритм, громкость, движение, объекты
    """
    CREATE TABLE beats (
        media_id    TEXT NOT NULL REFERENCES media(id),
        time        REAL NOT NULL,
        is_downbeat INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX beats_media ON beats(media_id, time);
    CREATE TABLE loudness (
        media_id TEXT NOT NULL REFERENCES media(id),
        time     REAL NOT NULL,          -- центр окна
        rms_db   REAL NOT NULL           -- dBFS, пол -100
    );
    CREATE INDEX loudness_media ON loudness(media_id, time);
    CREATE TABLE motion (
        media_id TEXT NOT NULL REFERENCES media(id),
        time     REAL NOT NULL,
        energy   REAL NOT NULL           -- средняя разница соседних кадров прокси, 0..1; склейки не в счёт
    );
    CREATE INDEX motion_media ON motion(media_id, time);
    -- треки YOLO внутри шота (трекер сбрасывается на склейках), track_id уникален в пределах файла
    CREATE TABLE objects (
        media_id   TEXT NOT NULL REFERENCES media(id),
        track_id   INTEGER NOT NULL,
        shot_idx   INTEGER NOT NULL,
        label      TEXT NOT NULL,
        start      REAL NOT NULL,
        end        REAL NOT NULL,
        avg_area   REAL NOT NULL,        -- доля кадра, 0..1
        avg_conf   REAL NOT NULL,
        detections INTEGER NOT NULL,
        PRIMARY KEY (media_id, track_id)
    );
    CREATE INDEX objects_label ON objects(media_id, label, start);
    -- сводка по шоту: сколько объектов класса одновременно и какого размера
    CREATE TABLE shot_objects (
        media_id  TEXT NOT NULL REFERENCES media(id),
        shot_idx  INTEGER NOT NULL,
        label     TEXT NOT NULL,
        max_count INTEGER NOT NULL,
        avg_area  REAL NOT NULL,
        frames    INTEGER NOT NULL,
        PRIMARY KEY (media_id, shot_idx, label)
    );
    """,
    # v6: качество кадра для штрафов в подборе моментов
    """
    CREATE TABLE frame_quality (
        media_id TEXT NOT NULL REFERENCES media(id),
        time     REAL NOT NULL,
        luma     REAL NOT NULL,          -- средняя яркость 0..1
        sharp    REAL NOT NULL           -- ln(1 + дисперсия лапласиана): чем больше, тем резче
    );
    CREATE INDEX frame_quality_media ON frame_quality(media_id, time);
    """,
    # v7: «тёмный кадр» определяется по ярким пикселям (95-й перцентиль), а не по средней яркости: человек на чёрном фоне не тёмный
    """
    ALTER TABLE frame_quality ADD COLUMN peak REAL NOT NULL DEFAULT 1.0;
    """,
    # v8: монтажи приложения (план в JSON по схеме plan.py) и разговор (лента запросов)
    """
    CREATE TABLE plans (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        name       TEXT NOT NULL,
        data       TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    # v9: вектор оптического потока камеры по прокси (для матчинга стыков по направлению движения)
    """
    CREATE TABLE motion_flow (
        media_id TEXT NOT NULL REFERENCES media(id),
        time     REAL NOT NULL,
        vx       REAL NOT NULL,
        vy       REAL NOT NULL,
        zoom     REAL NOT NULL
    );
    CREATE INDEX motion_flow_media ON motion_flow(media_id, time);
    """,
    # v10: контроль библиотеки (статус, заметки, размер файла/производных, теги, коллекции, метаданные моделей по стадиям)
    """
    ALTER TABLE media ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
    ALTER TABLE media ADD COLUMN notes TEXT NOT NULL DEFAULT '';
    ALTER TABLE media ADD COLUMN file_size INTEGER;
    ALTER TABLE media ADD COLUMN derived_bytes INTEGER NOT NULL DEFAULT 0;

    CREATE TABLE tags (
        id    INTEGER PRIMARY KEY AUTOINCREMENT,
        name  TEXT NOT NULL UNIQUE COLLATE NOCASE,
        color TEXT NOT NULL DEFAULT '#4d7cff'
    );
    CREATE TABLE media_tags (
        media_id TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        tag_id   INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        PRIMARY KEY (media_id, tag_id)
    );
    CREATE TABLE collections (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
        description TEXT NOT NULL DEFAULT '',
        created_at  REAL NOT NULL
    );
    CREATE TABLE collection_media (
        collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
        media_id      TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        sort_order    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (collection_id, media_id)
    );
    CREATE TABLE media_stage_meta (
        media_id          TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        stage             TEXT NOT NULL,
        model_id          TEXT NOT NULL,
        cache_fingerprint TEXT NOT NULL,
        updated_at        REAL NOT NULL,
        PRIMARY KEY (media_id, stage)
    );
    CREATE INDEX idx_media_status ON media(status);
    """,
    # v11: исключение неверных моментов пользователем (учитывается при поиске и подборе в этом проекте)
    """
    CREATE TABLE excluded_moments (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        media_id   TEXT NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        kind       TEXT NOT NULL,
        start      REAL NOT NULL,
        end        REAL NOT NULL,
        frame_time REAL,
        query      TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    );
    CREATE INDEX idx_excluded_media ON excluded_moments(media_id, kind);
    """,
]


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Новое соединение. У каждого потока своё."""
    con = sqlite3.connect(path or config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def migrate(con: sqlite3.Connection) -> None:
    current = con.execute("PRAGMA user_version").fetchone()[0]
    for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
        # одна транзакция на миграцию: схема и номер версии меняются вместе
        con.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
