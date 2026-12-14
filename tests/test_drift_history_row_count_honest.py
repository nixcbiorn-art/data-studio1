# -*- coding: utf-8 -*-
"""`history_row_count` не имеет права падать на базе, где таблицы ещё нет.

Поймано живым запуском собранного приложения на чистом диске: вкладка
«Заполненность» дёргает `/api/completeness_history?table=apartments`, ряд
пустой, и маршрут уходит в ветку «отличить „истории нет“ от „такого
источника нет в ряду“» — там `drift.history_row_count(STATS_DB)` делал
`int(rows[0][0])`. А `_read` по домашнему правилу возвращает `[]` и для
«нет такой таблицы» (пустая, но живая база: таблицу создаст первый прогон).
Индексация `[0]` на пустом списке — IndexError, и пользователь получал HTTP
500 вместо честной заметки «в истории заполненности пока нет ни одной точки».
"""
from __future__ import annotations

import sqlite3

from redcat.quality import drift


def _db_with(path, tables):
    with sqlite3.connect(path) as conn:
        for t in tables:
            conn.execute(f'CREATE TABLE "{t}" (x INTEGER)')
    return str(path)


def test_missing_table_is_zero_not_crash(tmp_path):
    """Файл базы есть, таблицы истории нет — это ноль точек, а не поломка."""
    db = _db_with(tmp_path / "run_stats.db", ["runs"])
    before = dict(drift.read_errors())
    assert drift.history_row_count(db) == 0
    assert drift.read_errors() == before, "честная пустота записана как сбой"


def test_missing_file_is_zero(tmp_path):
    assert drift.history_row_count(str(tmp_path / "нет-такого-файла.db")) == 0


def test_counts_real_rows(tmp_path):
    db = str(tmp_path / "run_stats.db")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE completeness_history (run_id INTEGER, "
                     "ts TEXT, source TEXT, overall_pct REAL)")
        conn.executemany("INSERT INTO completeness_history VALUES (?,?,?,?)",
                         [(1, "2026-10-17T10:00:00", "apartments", 82.1),
                          (2, "2026-10-17T11:00:00", "apartments", 83.4),
                          (2, "2026-10-17T11:00:00", "housing_complexes", 71.0)])
    assert drift.history_row_count(db) == 3


def test_corrupt_file_is_none_with_a_reason(tmp_path):
    """Настоящий сбой обязан остаться сбоем: None и подпись в read_errors()."""
    db = tmp_path / "run_stats.db"
    db.write_text("это не база данных", encoding="utf-8")
    assert drift.history_row_count(str(db)) is None
    assert "history_size" in drift.read_errors()
