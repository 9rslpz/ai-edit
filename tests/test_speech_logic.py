"""Логика речи без моделей: нарезка, слова, языки, паузы, поиск."""

import sqlite3

from aiedit import db as dbm
from aiedit import speech
from aiedit.analyzers.asr import extend_word_ends, fill_languages, make_chunks, tokens_to_words


def test_make_chunks_respects_max_and_pads_to_gap_middle():
    segs = [(1.0, 5.0), (6.0, 20.0), (21.0, 30.0), (40.0, 41.0)]
    ch = make_chunks(segs, max_s=25, pad=0.15, duration=50)
    assert [(c.start, c.end) for c in ch] == [(1.0, 20.0), (21.0, 41.0)]
    assert ch[0].a == 0.85 and ch[0].b == 20.15
    assert ch[1].a == 20.85 and ch[1].b == 41.15


def test_make_chunks_pad_does_not_cross_neighbours():
    ch = make_chunks([(0.05, 10.0), (10.1, 30.0)], max_s=25, pad=0.15, duration=30.05)
    assert ch[0].a == 0.0 and ch[0].b == ch[1].a == 10.05
    assert ch[1].b == 30.05


def test_tokens_to_words_groups_subwords_and_punctuation():
    tokens = [" При", "вет", ",", " как", " дела", "?"]
    times = [0.0, 0.12, 0.2, 0.4, 0.6, 0.8]
    words = tokens_to_words(tokens, times, [0.0] * 6, offset=10.0, frame=0.04, limit=11.0)
    assert [w[2] for w in words] == ["Привет,", "как", "дела?"]
    assert words[0][:2] == (10.0, 10.24)          # конец = последний токен + кадр
    assert words[1][:2] == (10.4, 10.44)
    assert words[2][1] == 10.84
    assert words[0][3] == 1.0


def test_tokens_to_words_standalone_space_token_starts_word():
    words = tokens_to_words([" ж", "ить", " ", "е", "ю"], [0.0, 0.1, 0.2, 0.3, 0.4], None, 0, 0.04, 1)
    assert [w[2] for w in words] == ["жить", "ею"]
    assert words[1][0] == 0.3


def test_tokens_to_words_end_clamped_to_next_word_and_limit():
    words = tokens_to_words([" a", " b"], [0.0, 0.05], None, offset=0, frame=0.08, limit=0.1)
    assert words[0][1] == 0.05 and words[1][1] == 0.1 and words[0][3] is None


def test_extend_word_ends_to_next_word_vad_end_and_cap():
    rows = [["m", 0, 1.44, 1.48, "из"], ["m", 0, 1.60, 1.64, "нас"], ["m", 0, 2.28, 2.40, "боится"],
            ["m", 0, 5.00, 5.10, "дальше"]]
    extend_word_ends(rows, [(1.4, 2.6), (4.9, 9.0)])
    assert [r[3] for r in rows] == [1.60, 2.24, 2.6, 5.7]   # след. слово, cap 0.6, конец VAD, cap 0.6


def test_fill_languages_uses_nearest_confident_neighbour():
    det = [("ru", 0.9), None, ("en", 0.3), ("en", 0.95), None]
    assert [l for l, _ in fill_languages(det)] == ["ru", "ru", "en", "en", "en"]
    assert fill_languages([None, None])[0][0] == "ru"


def _db_with_words():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    dbm.migrate(con)
    con.execute("INSERT INTO media(id, path, hash, created_at, updated_at) VALUES ('m1', 'x', 'h', 0, 0)")
    con.executemany("INSERT INTO speech_segments VALUES ('m1', ?, ?)", [(1.0, 3.0), (3.2, 6.0), (8.0, 9.0)])
    words = [("Сегодня", 1.0, 1.4), ("мы", 1.5, 1.6), ("будем", 1.7, 2.0), ("монтировать", 2.1, 2.8),
             ("ёлку", 3.3, 3.7), ("быстро.", 3.8, 4.2)]
    con.executemany("INSERT INTO words(media_id, chunk_idx, start, end, text, lang) VALUES ('m1', 0, ?, ?, ?, 'ru')",
                    [(s, e, t) for t, s, e in words])
    return con


def test_silences_include_file_edges():
    con = _db_with_words()
    assert speech.silences(con, "m1", 10.0) == [(0.0, 1.0), (3.0, 3.2), (6.0, 8.0), (9.0, 10.0)]


def test_search_exact_fuzzy_and_yo():
    con = _db_with_words()
    hit = speech.search(con, "будем монтировать", None, 5)[0]
    assert (hit.start, hit.end, hit.score) == (1.7, 2.8, 100)
    assert speech.search(con, "елку", "m1", 5)[0].start == 3.3       # ё = е
    fuzzy = speech.search(con, "монтирувать", "m1", 5)[0]            # опечатка
    assert fuzzy.start == 2.1 and 70 <= fuzzy.score < 100
    assert speech.search(con, "кошка", "m1", 5) == []
