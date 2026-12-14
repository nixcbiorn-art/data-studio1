# -*- coding: utf-8 -*-
"""Лента источников: «таблицы ещё нет» — это «не собрано», а не «не читается».

Поймано живым запуском собранной студии на E:: `/api/health` выдавал
`ok: false` и 13 проблем вида

    лента: a101_apartments — число записей не проверено
           (OperationalError: no such table: a101_apartments)

При этом заметка рядом честно сообщала «база external_data.db не найдена —
данные ещё не собраны». Воркер различал два случая: отсутствующий ФАЙЛ базы
он относил в `not_collected` (см. test_fresh_install_is_not_broken), а
отсутствующую ТАБЛИЦУ в уже существующем файле — в сбои. Между тем это одна и
та же беда «ни одного сбора не было»: файл базы создается раньше, чем в нём
появляются таблицы источников. Свежая установка получала красный экран
«студия сломана» там, где всё просто ещё не запускалось.
"""
import sqlite3

from redcat.web import web_data, web_stream_feed


def _patch(monkeypatch, db, keys):
    monkeypatch.setattr(web_data, "load_specs", lambda: {k: {} for k in keys})
    monkeypatch.setattr(web_data, "db_for_table", lambda key: db)


def test_missing_table_is_not_collected(tmp_path, monkeypatch):
    db = tmp_path / "external_data.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("CREATE TABLE housing_complexes (x INTEGER)")
    _patch(monkeypatch, db, ["apartments"])

    snapshot, errors = web_stream_feed._snapshot()

    assert errors == {}, f"пустой источник записан сбоем: {errors}"
    assert snapshot == {}
    assert web_stream_feed.get_stats()["not_collected"] == ["apartments"]


def test_uncollected_table_does_not_become_a_problem(tmp_path, monkeypatch):
    """Здоровье не должно кричать на студию, где сбор ещё не запускался."""
    from redcat.web import web_health

    db = tmp_path / "external_data.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("CREATE TABLE housing_complexes (x INTEGER)")
    _patch(monkeypatch, db, ["apartments"])
    web_stream_feed._snapshot()

    problems, notes = [], []
    feed = web_stream_feed.get_stats()
    problems += web_health._feed_problems(feed)[0]
    notes += web_health._feed_problems(feed)[1]
    assert not [p for p in problems if "apartments" in p], problems
    assert any("не собрано" in n for n in notes), notes


def test_real_failure_is_still_a_failure(tmp_path, monkeypatch):
    """Настоящий сбой (файл — не база) обязан остаться в unreadable."""
    db = tmp_path / "external_data.db"
    db.write_text("это не база данных", encoding="utf-8")
    _patch(monkeypatch, db, ["apartments"])

    snapshot, errors = web_stream_feed._snapshot()

    assert snapshot == {}
    assert "apartments" in errors, errors
    assert web_stream_feed.get_stats()["not_collected"] == []


def test_first_snapshot_counts_as_a_poll(tmp_path, monkeypatch):
    """Старт воркера — это уже первый опрос, а не «опрос не отработал».

    Иначе сразу после запуска студии `/api/health` пол-интервала FEED_POLL
    держит проблему «источников 22, но опрос не отработал ни разу», хотя
    базис снят и посчитан. Проверка на чистом `_prime()` — ровно та ветка,
    которую живой запуск на E: показал единственной оставшейся ложной бедой.
    """
    from redcat.web import web_health

    db = tmp_path / "external_data.db"
    with sqlite3.connect(str(db)) as conn:
        conn.execute("CREATE TABLE housing_complexes (x INTEGER)")
    _patch(monkeypatch, db, ["apartments", "housing_complexes"])
    monkeypatch.setitem(web_stream_feed._stats, "last_poll", None)
    monkeypatch.setitem(web_stream_feed._stats, "sources", 0)

    prev, errors = web_stream_feed._prime()

    feed = web_stream_feed.get_stats()
    assert feed["last_poll"], "первый снимок обязан быть засчитан как опрос"
    assert feed["sources"] == 2
    problems = web_health._feed_problems(feed)[0]
    assert not any("опрос не отработал" in p for p in problems), problems
