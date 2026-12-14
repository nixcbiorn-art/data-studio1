# -*- coding: utf-8 -*-
"""Правила оповещений: измерить, сравнить, честно сказать состояние.

Студия умела показывать проблемы, только когда человек сам открывал
нужный раздел. Правила превращают это в «сообщите, если X»: считать
заполненность поля, число строк, агрегат, давность файла базы или
число из сохранённого запроса — и сравнить с порогом.

Что проверяем здесь:
* сравнение по каждому оператору;
* честные состояния: `empty` (считать нечего) ≠ `broken` (сломалось);
* `sql`-правило проходит той же guard-проверкой, что и выполнение;
* журнал и счётчик срабатываний растут только при реальном срабатывании.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from redcat.data import studio_store as store
from redcat.quality import alerts

STUDIO = "studio.db"


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / STUDIO
    store.init(path)
    return path


@pytest.fixture()
def data(tmp_path):
    """Мини-база источников: 10 квартир, часть полей пустая."""
    path = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE Apart (id INTEGER PRIMARY KEY, price REAL,"
                 " title TEXT, updated TEXT)")
    conn.execute("DELETE FROM Apart")
    for i in range(10):
        conn.execute("INSERT INTO Apart (id, price, title) VALUES (?,?,?)",
                     (i + 1, 1000 + i * 100 if i % 2 == 0 else None,
                      f"кв {i}" if i < 7 else None))
    conn.commit()
    conn.close()
    return path


def _rule(**kw):
    base = {"name": "правило", "kind": "rows", "source": "Apart",
            "op": "lt", "value": 5, "enabled": 1}
    base.update(kw)
    return base


# ── CRUD ────────────────────────────────────────────────────────────────────
def test_save_is_upsert_by_name(db):
    first = alerts.save_rule(db, _rule())
    again = alerts.save_rule(db, _rule(value=9))
    assert first["id"] == again["id"]
    assert len(alerts.list_rules(db)) == 1
    assert alerts.get_rule(db, first["id"])["value"] == 9


def test_bad_rule_names_the_problem(db):
    with pytest.raises(ValueError):
        alerts.save_rule(db, _rule(name="  "))
    with pytest.raises(ValueError):
        alerts.save_rule(db, _rule(kind="магия"))
    with pytest.raises(ValueError):
        alerts.save_rule(db, _rule(op="?"))
    with pytest.raises(ValueError):
        alerts.save_rule(db, _rule(kind="sql", sql="DELETE FROM Apart"))


def test_sql_rule_guarded_like_execution(db):
    """Сохранить можно только то, что можно выполнить."""
    saved = alerts.save_rule(db, _rule(kind="sql",
                                       sql="SELECT COUNT(*) FROM Apart"))
    assert saved["id"] > 0
    assert alerts.get_rule(db, saved["id"])["kind"] == "sql"


def test_delete_removes_rule(db):
    saved = alerts.save_rule(db, _rule())
    assert alerts.delete_rule(db, saved["id"]) == 1
    assert alerts.list_rules(db) == []


# ── сравнение ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("op,threshold,value,fired", [
    ("lt", 5, 4, True), ("lt", 5, 5, False),
    ("lte", 5, 5, True), ("gt", 5, 6, True), ("gt", 5, 5, False),
    ("gte", 5, 5, True), ("eq", 5, 5, True), ("ne", 5, 4, True),
    ("ne", 5, 5, False),
])
def test_compare_operators(op, threshold, value, fired):
    assert alerts.compare(value, op, threshold) is fired


# ── измерение по видам правила ──────────────────────────────────────────────
def test_rows_measure_counts_table(db, data):
    m = alerts.measure(_rule(kind="rows", source="Apart"), data)
    assert m["state"] == "measured"
    assert m["value"] == 10


def test_missing_table_is_empty_not_broken(db, data):
    m = alerts.measure(_rule(source="НетТакой"), data)
    assert m["state"] == "empty"
    assert "нет таблицы" in m["reason"]


def test_missing_database_file_is_empty_not_broken(db, tmp_path):
    """Нет файла базы = «ещё не собрано», а не «сбой» — та же шкала честности,
    что и в остальной студии."""
    m = alerts.measure(_rule(source="Apart"), tmp_path / "нет-файла.db")
    assert m["state"] == "empty"
    assert "не найден" in m["reason"]


def test_unreadable_database_is_broken(db, tmp_path):
    m = alerts.measure(_rule(source="Apart"), tmp_path)   # каталог вместо базы
    assert m["state"] == "broken"
    assert m["reason"]


def test_filled_measure_is_percent_of_non_empty(db, data):
    m = alerts.measure(_rule(kind="filled", field="price", source="Apart"),
                       data)
    assert m["unit"] == "%"
    assert m["value"] == pytest.approx(50.0)
    m2 = alerts.measure(_rule(kind="filled", field="title", source="Apart"),
                        data)
    assert m2["value"] == pytest.approx(70.0)


def test_filled_without_field_is_broken(db, data):
    m = alerts.measure(_rule(kind="filled"), data)
    assert m["state"] == "broken"


def test_value_measure_aggregates(db, data):
    # price заполнен у чётных i: 1000, 1200, 1400, 1600, 1800
    m = alerts.measure(_rule(kind="value", field="price", agg="sum",
                             source="Apart"), data)
    assert m["value"] == pytest.approx(7000.0)
    m = alerts.measure(_rule(kind="value", field="price", agg="max",
                             source="Apart"), data)
    assert m["value"] == pytest.approx(1800.0)
    m = alerts.measure(_rule(kind="value", field="price", agg="avg",
                             source="Apart"), data)
    assert m["value"] == pytest.approx(1400.0)
    m = alerts.measure(_rule(kind="value", field="price", agg="min",
                             source="Apart"), data)
    assert m["value"] == pytest.approx(1000.0)
    m = alerts.measure(_rule(kind="value", field="title", agg="distinct",
                             source="Apart"), data)
    assert m["value"] == 7


def test_unknown_agg_is_broken(db, data):
    m = alerts.measure(_rule(kind="value", field="price", agg="мода"), data)
    assert m["state"] == "broken"


def test_stale_measure_uses_file_age(db, data, monkeypatch):
    os.utime(data, (0, 0))                       # файл «из далёкого прошлого»
    m = alerts.measure(_rule(kind="stale", source="Apart"), data)
    assert m["unit"] == "суток"
    assert m["value"] > 1


def test_sql_measure_reads_first_cell(db, data):
    m = alerts.measure(_rule(kind="sql",
                             sql="SELECT COUNT(*) FROM Apart"), data)
    assert m["state"] == "measured" and m["value"] == 10
    bad = alerts.measure(_rule(kind="sql", sql="SELECT 1 FROM Нет"), data)
    assert bad["state"] == "broken"


def test_sql_measure_needs_a_scalar(db, data):
    m = alerts.measure(_rule(kind="sql",
                             sql="SELECT id, price FROM Apart"), data)
    assert m["state"] == "broken"


# ── оценка правила целиком ──────────────────────────────────────────────────
def test_evaluate_fires_with_readable_text(db, data):
    res = alerts.evaluate(_rule(kind="filled", field="price", op="lt",
                                value=80, name="Цены пустые"), data)
    assert res["state"] == "fired"
    assert "Цены пустые" in res["text"]
    assert "50" in res["text"]


def test_evaluate_ok_when_above_threshold(db, data):
    res = alerts.evaluate(_rule(kind="filled", field="price", op="lt",
                                value=40), data)
    assert res["state"] == "ok"


def test_evaluate_empty_is_not_a_fire(db, data):
    res = alerts.evaluate(_rule(source="НетТакой", op="lt", value=5), data)
    assert res["state"] == "empty"


def test_evaluate_broken_is_not_an_ok(db, tmp_path):
    res = alerts.evaluate(_rule(), tmp_path)
    assert res["state"] == "broken"


# ── журнал ──────────────────────────────────────────────────────────────────
def test_set_run_writes_event_and_counts_fires(db):
    saved = alerts.save_rule(db, _rule())
    alerts.set_run(db, saved["id"], {"state": "fired", "value": 3,
                                     "text": "мало"})
    alerts.set_run(db, saved["id"], {"state": "ok", "value": 9, "text": "норм"})
    rule = alerts.get_rule(db, saved["id"])
    assert rule["fires"] == 1
    assert rule["last_state"] == "ok"
    events = alerts.list_events(db, rule_id=saved["id"])
    assert len(events) == 2
    assert events[0]["state"] == "ok"          # свежие сверху


def test_list_events_only_fired(db):
    saved = alerts.save_rule(db, _rule())
    alerts.set_run(db, saved["id"], {"state": "ok"})
    alerts.set_run(db, saved["id"], {"state": "fired", "text": "а"})
    fired = alerts.list_events(db, only_fired=True)
    assert [e["state"] for e in fired] == ["fired"]


def test_counts_for_overview_tile(db):
    alerts.save_rule(db, _rule())
    alerts.save_rule(db, _rule(name="выключено", enabled=0))
    assert alerts.counts(db) == {"rules": 2, "enabled": 1}


def test_delivered_field_is_stored(db):
    saved = alerts.save_rule(db, _rule())
    alerts.set_run(db, saved["id"], {"state": "fired", "text": "а"},
                   delivered="telegram")
    assert alerts.list_events(db)[0]["delivered"] == "telegram"


def test_rule_without_the_flag_is_live(db):
    """Правило сохраняют, чтобы оно работало.

    Отсутствие флага — «включить», а не «выключить»: иначе список
    наполнялся бы молчаливыми нерабочими правилами, а hub-задача их бы
    не видела (`list_rules(only_enabled=True)`).
    """
    body = _rule(name="без флага")
    body.pop("enabled")
    alerts.save_rule(db, body)
    assert alerts.counts(db) == {"rules": 1, "enabled": 1}

    alerts.save_rule(db, dict(body, name="явно спит", enabled=False))
    alerts.save_rule(db, dict(body, name="строкой выкл", enabled="false"))
    assert alerts.counts(db) == {"rules": 3, "enabled": 1}
