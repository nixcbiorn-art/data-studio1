# -*- coding: utf-8 -*-
"""Свежая установка не имеет права выглядеть сломанной.

Практический случай: сборка, развёрнутая на другом диске из чистого архива,
встретила оператора надписью `ok: false` и списком из 22 «проблем» вида
«лента: a101_apartments — число записей не проверено (FileNotFoundError: нет
файла базы reports\\redcat_data.db)». Ничего не сломано: данные ещё не
собраны, баз нет. Воркер фида ставил в `unreadable` и настоящую ошибку
чтения, и отсутствие файла, а `/api/health` переводил каждую такую запись в
`problems`.

Домашнее правило проекта уже сформулировано в `web_data`: «нет файла базы /
нет таблицы» — честная пустота, сбой — только то, что помечено причиной.
Здесь то же правило доведено до ленты и до сводки.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from redcat.web import web_health, web_stream_feed

# «Свежий» опрос: иначе сводка честно добавит «лента молчит» — и тест будет
# про время, а не про то, чем отличается несобранное от сломанного.
NOW = datetime.now().isoformat(timespec="seconds")


def _fresh_db(tmp_path):
    return tmp_path / "nope.db"


def test_missing_database_is_not_unreadable(tmp_path, monkeypatch):
    """Базы ещё нет → источник в «не собрано», а не в «не читается»."""
    from redcat.web import web_data

    monkeypatch.setattr(web_data, "load_specs",
                        lambda: {"a101_apartments": SimpleNamespace(
                            key="a101_apartments", external=True)})
    monkeypatch.setattr(web_data, "db_for_table", lambda key: _fresh_db(tmp_path))

    snap, errors = web_stream_feed._snapshot()
    stats = web_stream_feed.get_stats()
    assert errors == {}, f"отсутствие файла записано как сбой: {errors}"
    assert snap == {}
    assert stats.get("not_collected") == ["a101_apartments"], stats


def test_corrupt_database_is_still_a_problem(tmp_path, monkeypatch):
    """Фикс не должен лечить и настоящие сбои: файл есть, но это не база."""
    from redcat.web import web_data

    bad = tmp_path / "not_a_db.db"
    bad.write_text("это не sqlite", encoding="utf-8")
    monkeypatch.setattr(web_data, "load_specs",
                        lambda: {"apartments": SimpleNamespace(
                            key="apartments", external=True)})
    monkeypatch.setattr(web_data, "db_for_table", lambda key: bad)

    snap, errors = web_stream_feed._snapshot()
    stats = web_stream_feed.get_stats()
    assert "apartments" in errors, "реальный сбой проглочен"
    assert stats.get("not_collected") == []


def test_failed_read_does_not_leave_the_file_locked(tmp_path, monkeypatch):
    """После сбоя чтения файл обязан освобождаться: на Windows висящая ручка
    блокирует пересборку базы (`web_data._read_stats` документирует это).

    `with sqlite3.connect(...)` транзакцию завершает, но соединение НЕ закрывает,
    поэтому проба таблицы в битой базе оставляла открытую ручку — и тест это
    ловит удалением файла.
    """
    import gc
    import os

    from redcat.web import web_data

    bad = tmp_path / "external_data.db"
    bad.write_bytes(b"not sqlite at all")
    monkeypatch.setattr(web_data, "load_specs",
                        lambda: {"apartments": SimpleNamespace(
                            key="apartments", external=True)})
    monkeypatch.setattr(web_data, "db_for_table", lambda key: bad)

    _snap, errors = web_stream_feed._snapshot()
    assert errors, "сбой должен быть назван"
    gc.collect()
    os.remove(bad)                          # PermissionError = ручка не закрыта
    assert not bad.exists()


def _feed(**kw):
    base = {"sources": 3, "last_poll": None, "last_error": None,
            "removed": [], "unreadable": {}, "not_collected": [],
            "last_new": 0, "total_new": 0}
    base.update(kw)
    return base


def test_not_collected_becomes_one_note():
    problems, notes = web_health._feed_problems(
        _feed(not_collected=["a", "b", "c"], last_poll=NOW))
    assert problems == [], f"несобранные данные названы сбоями: {problems}"
    assert any("не собран" in n and "3" in n for n in notes), notes


def test_never_polled_because_nothing_is_collected():
    """«Опроса не было» при полностью несобранной базе — заметка, не поломка."""
    problems, notes = web_health._feed_problems(
        _feed(sources=3, not_collected=["a", "b", "c"], last_poll=None))
    assert problems == [], problems
    assert any("опроса не было" in n for n in notes), notes


def test_unreadable_still_makes_a_problem():
    problems, _ = web_health._feed_problems(
        _feed(unreadable={"apartments": "DatabaseError: залочена"}))
    assert any("не проверено" in p for p in problems), problems


def test_both_buckets_are_reported_separately():
    problems, notes = web_health._feed_problems(
        _feed(unreadable={"apartments": "DatabaseError: залочена"},
              not_collected=["rbi_apartments"],
              last_poll=NOW))
    assert len(problems) == 1 and "apartments" in problems[0], problems
    assert any("rbi_apartments" in n for n in notes), notes

