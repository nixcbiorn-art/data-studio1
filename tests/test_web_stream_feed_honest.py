"""Лента изменений не должна молчать там, где она ничего не увидела.

web_stream_feed раз в FEED_POLL_SECONDS считает COUNT(*) по каждой
таблице-источнику. Три способа, которым воркер мог соврать «всё чисто»:

  1. `except Exception: continue` в _snapshot() — таблицу, которую не
     удалось прочитать (база пересобирается, таблицу удалили, БД
 залочена), просто выкидывали из снимка, и ни воркер, ни интерфейс про
     это не узнавали;
  2. prev перезаписывался новым снимком целиком — источник,
     пропущенный из-за сбоя, забывал своё прежнее число, и изменение,
     случившееся за время сбоя, не появлялось НИКОГДА;
  3. источник, которого больше нет в списке, исчезал молча — пользователь
     продолжал видеть прежние строки на вкладке без единого слова.

Проверяем это на чистой функции _diff() + честном _snapshot().
"""
from __future__ import annotations

import sqlite3

import pytest

from redcat.web import web_data, web_stream_feed


# ────────────────────────────────────────────────────────────────
#  _diff: что изменилось, что пропало, что НЕ удалось прочитать
# ────────────────────────────────────────────────────────────────
def test_diff_reports_changed_counts():
    prev = {"apartments": {"count": 100, "last_id": 100}}
    cur = {"apartments": {"count": 130, "last_id": 130}}
    changes, removed, new_prev = web_stream_feed._diff(prev, cur, {})
    assert changes == [{"source": "apartments", "before": 100,
                        "after": 130, "delta": 30}]
    assert removed == []
    assert new_prev == cur


def test_diff_new_source_has_no_baseline_is_not_an_event():
    """Впервые увидели источник — сравнивать не с чем, но запомнить надо."""
    prev = {}
    cur = {"fsk": {"count": 5, "last_id": 5}}
    changes, removed, new_prev = web_stream_feed._diff(prev, cur, {})
    assert changes == [] and removed == []
    assert new_prev == cur


def test_diff_names_source_that_disappeared():
    prev = {"old_source": {"count": 7, "last_id": 7}}
    changes, removed, new_prev = web_stream_feed._diff(prev, {}, {})
    assert removed == ["old_source"]
    assert changes == []
    assert "old_source" not in new_prev


def test_diff_unreadable_source_is_not_removed_and_keeps_baseline():
    """Не удалось прочитать ≠ источник исчез.

    Если бы такой источник попал в removed или выпал из prev, следующий
    удачный опрос не с чем было бы сравнивать.
    """
    prev = {"broken": {"count": 500, "last_id": 500}}
    errors = {"broken": "sqlite3.OperationalError: database is locked"}
    changes, removed, new_prev = web_stream_feed._diff(prev, {}, errors)
    assert removed == []
    assert changes == []
    assert new_prev == prev


def test_diff_change_during_an_outage_is_still_reported_later():
    """Главная проверка: сбой опроса не должен «съедать» прогон.

    Было 500 → опрос упал → стало 50 000 → опрос прошёл. Событие обязаны
    показать с честным before=500, а не 50 000 «из ниоткуда».
    """
    prev = {"apartments": {"count": 500, "last_id": 500}}
    _, _, after_outage = web_stream_feed._diff(prev, {}, {"apartments": "ERR"})
    changes, removed, _ = web_stream_feed._diff(
        after_outage, {"apartments": {"count": 50000, "last_id": 50000}}, {})
    assert removed == []
    assert changes == [{"source": "apartments", "before": 500,
                        "after": 50000, "delta": 49500}]


def test_diff_readable_snapshot_clears_a_previous_error():
    """Источник снова читается — он сравнивается с сохранённым базисом."""
    prev = {"t": {"count": 1, "last_id": 1}}
    _, _, kept = web_stream_feed._diff(prev, {}, {"t": "ERR"})
    changes, removed, _ = web_stream_feed._diff(
        kept, {"t": {"count": 1, "last_id": 9}}, {})
    assert changes == [] and removed == []   # count не менялся — ложняка нет


# ────────────────────────────────────────────────────────────────
#  _snapshot: ошибка чтения должна быть названа
# ────────────────────────────────────────────────────────────────
@pytest.fixture()
def feed_env(tmp_path, monkeypatch):
    """Один читаемый источник + один, которого в базе нет."""
    db = tmp_path / "feed.db"
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE "apartments" (id INTEGER, price INTEGER)')
        conn.executemany('INSERT INTO "apartments" VALUES (?, ?)',
                         [(1, 100), (2, 200), (3, 300)])
    specs = {"apartments": {}, "buildings": {}}

    monkeypatch.setattr(web_data, "load_specs", lambda: dict(specs))
    monkeypatch.setattr(web_data, "db_for_table", lambda key: db)
    return db, specs


def test_snapshot_returns_counts_and_names_uncollected(feed_env):
    """Один читаемый источник + один несобранный: второй назван, но не сбоем.

    Правка осознанная: раньше тест требовал `buildings in errors`. Живой
    запуск собранной студии показал, что «нет такой таблицы» — это обычный
    вид свежей базы (таблицу создаст первый сбор), и в `/api/health` это
    давало полтора десятка ложных «проблем». Требование «не проглоти молча»
    сохранено: источник по-прежнему назван, только в `not_collected`.
    """
    snapshot, errors = web_stream_feed._snapshot()
    assert snapshot == {"apartments": {"count": 3, "last_id": 3}}
    assert errors == {}, f"несобранный источник записан сбоем: {errors}"
    assert web_stream_feed.get_stats()["not_collected"] == ["buildings"]


def test_snapshot_records_uncollected_in_stats(feed_env):
    """Не прочитанное и не собранное расходятся по разным полям статистики."""
    web_stream_feed._snapshot()
    stats = web_stream_feed.get_stats()
    assert "buildings" in str(stats.get("not_collected"))
    assert "buildings" not in str(stats.get("unreadable"))


def test_snapshot_missing_db_file_is_named_not_swallowed(tmp_path, monkeypatch):
    """Отсутствующая база обязана быть НАЗВАНА — но названа честно.

    Раньше этот тест требовал `apartments in errors`: не прочитали → сбой.
    Практика показала обратное: сборка на чистом диске, где сбор ещё не
    запускался, получала 22 «сбоя» из-за файлов, которых попросту нет. Теперь
    такой источник уходит в `not_collected` и виден в сводке отдельной
    заметкой; молчаливого выбрасывания не стало — см.
    tests/test_fresh_install_is_not_broken.py.
    """
    monkeypatch.setattr(web_data, "load_specs", lambda: {"apartments": {}})
    monkeypatch.setattr(web_data, "db_for_table",
                        lambda key: tmp_path / "нет-такой-базы.db")
    snapshot, errors = web_stream_feed._snapshot()
    assert snapshot == {}
    assert errors == {}
    assert web_stream_feed.get_stats()["not_collected"] == ["apartments"]


def test_loop_publishes_removed_and_unreadable_instead_of_silence(
        feed_env, monkeypatch):
    """Пустой changes при пропавшем источнике — это не «тишина», а событие."""
    events = []
    monkeypatch.setattr(web_stream_feed, "publish",
                        lambda t, d: events.append((t, d)))
    # первый снимок: оба источника читаются
    with sqlite3.connect(feed_env[0]) as conn:
        conn.execute('CREATE TABLE "buildings" (id INTEGER)')
        conn.execute('INSERT INTO "buildings" VALUES (1)')
    prev, errors = web_stream_feed._snapshot()
    assert sorted(prev) == ["apartments", "buildings"] and errors == {}
    # buildings убирают из списка источников: apartments остаётся читаться
    feed_env[1].pop("buildings")
    cur, errors = web_stream_feed._snapshot()
    changes, removed, new_prev = web_stream_feed._diff(prev, cur, errors)
    assert removed == ["buildings"]
    assert "buildings" not in new_prev and "apartments" in new_prev
    web_stream_feed._publish_state(changes, removed, errors)
    assert events, "о пропавшем источнике надо сообщить в шину"
    payload = events[-1][1]
    assert payload["removed"] == ["buildings"]
    assert payload["changes"] == []


def test_publish_state_names_unreadable_source(monkeypatch):
    events = []
    monkeypatch.setattr(web_stream_feed, "publish",
                        lambda t, d: events.append((t, d)))
    web_stream_feed._publish_state(
        [], [], {"buildings": "нет таблицы"})
    payload = events[-1][1]
    assert "buildings" in str(payload["unreadable"])
