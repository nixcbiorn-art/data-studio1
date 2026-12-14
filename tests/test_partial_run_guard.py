"""Заслон незавершённого сбора (redcat_scraper.protect_incomplete).

20.10.2026 прогон ЖК с серией таймаутов записал в базу 541 строку вместо 1367:
`storage.write_sqlite` перезаписывает таблицу тем, что успело собраться, и
частичная выгрузка выглядит как «данных стало меньше». Заслон обязан держать
три вещи, и каждая по-своему тихая:

1. незавершённый источник с уже существующей таблицей — не пишется;
2. незавершённый источник, таблицы которого ещё нет, — пишется (частичные
   данные нового источника лучше пустоты, затирать нечего);
3. поведение включается и выключается переменной окружения, а не навсегда.
"""
from __future__ import annotations

import sqlite3

import pytest

from redcat.collection import redcat_scraper as rs


@pytest.fixture
def existing_db(tmp_path):
    path = tmp_path / "data.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE housing_complexes (id TEXT)")
    conn.executemany("INSERT INTO housing_complexes VALUES (?)",
                     [(str(i),) for i in range(1367)])
    conn.commit()
    conn.close()
    return path


def _tables():
    return {"housing_complexes": [{"id": "1"}] * 541,
            "brand_new": [{"id": "1"}],
            "apartments": [{"id": "1"}] * 249731}


def test_partial_run_keeps_the_previous_table(existing_db):
    tables = _tables()
    incomplete = {"housing_complexes": True, "apartments": False,
                  "brand_new": True}
    protected = rs.protect_incomplete(tables, incomplete, existing_db)
    assert protected == [("housing_complexes", 1367)], (
        "список должен содержать и число строк, оставшихся в базе — иначе "
        "прогон нечем объяснить пользователю")
    assert "housing_complexes" not in tables
    assert "apartments" in tables, "полный источник не трогаем"


def test_new_source_is_written_even_when_partial(existing_db):
    """Для нового источника partial лучше пустоты: таблицы в базе нет."""
    tables = _tables()
    assert rs.protect_incomplete(tables, {"apartments": True}, existing_db) == []
    assert "apartments" in tables


def test_guard_switches_off_by_env(existing_db, monkeypatch):
    monkeypatch.setenv("REDCAT_KEEP_ON_INCOMPLETE", "0")
    tables = _tables()
    assert rs.protect_incomplete(tables, {"housing_complexes": True},
                                 existing_db) == []
    assert "housing_complexes" in tables


def test_unreadable_db_does_not_break_the_run(tmp_path):
    """База может быть занята или отсутствовать — записывать всё равно надо."""
    tables = _tables()
    assert rs.protect_incomplete(tables, {"housing_complexes": True},
                                 tmp_path / "нет-такой.db") == []
    assert "housing_complexes" in tables
