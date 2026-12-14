"""Блок «Провалы в данных»: сколько в поле на самом деле значений.

Чем этот ответ отличается от «Словаря»
--------------------------------------
`dictionary_view` профилирует выборку в 600 строк и отвечает на «описано ли
поле». Здесь вопроса нет про описание: поле может быть описано и заполнено на
100 % по факту, а в базе у него одни «По запросу». Считается вся таблица, а
три числа (`empty` / `stub` / `real`) не сводятся к одному проценту — иначе
заполненный заглушками столбец выглядел бы полным.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from redcat.data import empty_fields as ef
from redcat.web import web_handler, web_routes_lab

ROWS = [
    (1, "A", 0, "по запросу", "ok", None, "—"),
    (2, "B", 250, "", "ok", None, "нет"),
    (3, "C", None, "   ", "ok", None, "Н/Д"),
    (4, None, 300, "уточняйте", "ok", None, "—"),
]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "holes.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE offers (id INTEGER, title TEXT, price INTEGER,"
                 " note TEXT, status TEXT, never_filled TEXT, stubs_only TEXT)")
    conn.executemany("INSERT INTO offers VALUES (?,?,?,?,?,?,?)", ROWS)
    conn.commit()
    conn.close()
    return path


def _by(got):
    return {f["field"]: f for f in got["fields"]}


def test_the_whole_table_is_counted_not_a_sample(db):
    got = ef.scan(db, "offers")
    assert got["ok"] is True
    assert got["rows"] == len(ROWS)
    assert _by(got)["title"]["real"] == 3
    assert any("не выборка" in n for n in got["notes"])


def test_nothing_and_whitespace_are_both_empty(db):
    got = _by(ef.scan(db, "offers"))["note"]
    assert got["empty"] == 2          # '' и '   '
    assert got["stub"] == 2           # «по запросу» и «уточняйте»
    assert got["real"] == 0


def test_a_placeholder_column_is_not_a_filled_one(db):
    got = _by(ef.scan(db, "offers"))["stubs_only"]
    assert got["stub"] == 4 and got["real"] == 0
    assert got["kind"] == "stub"


def test_a_never_filled_column_is_named_as_such(db):
    got = _by(ef.scan(db, "offers"))["never_filled"]
    assert got["empty"] == 4 and got["kind"] == "never"


def test_real_zero_is_a_value_not_a_gap(db):
    """Ноль в цене — это цена: в «пустые» его записывать нельзя."""
    got = _by(ef.scan(db, "offers"))["price"]
    assert got["real"] == 3 and got["empty"] == 1 and got["stub"] == 0


def test_fields_are_ordered_from_the_worst(db):
    got = ef.scan(db, "offers")
    percents = [f["percent"] for f in got["fields"]]
    assert percents == sorted(percents)
    assert got["fields"][0]["percent"] == 0
    assert _by(got)["status"]["percent"] == 100.0


def test_the_summary_counts_answer_how_many_columns_are_broken(db):
    got = ef.scan(db, "offers")
    c = got["counts"]
    # `full` = id, title, price, status: служебный id тоже полон, и это не ошибка
    assert c["never"] == 1 and c["stub"] == 2 and c["thin"] == 0
    assert c["full"] == 4


def test_a_missing_table_is_broken_not_empty(db):
    got = ef.scan(db, "nosuch")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "nosuch" in got["reason"]


def test_an_empty_table_is_told_apart_from_an_empty_column(db):
    db2 = db.parent / "fresh.db"
    sqlite3.connect(db2).execute("CREATE TABLE offers (title TEXT)")
    got = ef.scan(db2, "offers")
    assert got["ok"] is False and got["reason_kind"] == "empty"


def test_wide_tables_are_cut_and_say_so(db):
    cols = [f"c{i} TEXT" for i in range(40)]
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE wide (%s)" % ", ".join(cols))
    conn.execute("INSERT INTO wide VALUES (%s)"
                 % ", ".join(["'x'"] * 40))
    conn.commit()
    conn.close()
    got = ef.scan(db, "wide", max_fields=10)
    assert got["fields_n"] == 40 and len(got["fields"]) == 10
    assert got["shown"] == 10
    assert any("обрезан" in n or "обрезаны" in n for n in got["notes"])


def test_a_table_without_stubs_does_not_talk_about_stubs(tmp_path):
    """Оговорка про заглушки обязана соответствовать цифрам.

    Живой прогон показал текст «полей без настоящих значений: 4 — из них пустых
    4, а в остальных только заглушки», где «остальных» не было вовсе: человек
    стал бы искать заглушки там, где их нет.
    """
    path = tmp_path / "bare.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (title TEXT, note TEXT)")
        conn.execute("INSERT INTO offers VALUES (NULL, NULL)")
    got = ef.scan(path, "offers")
    assert got["counts"]["never"] == 2 and got["counts"]["stub"] == 0
    assert not any("заглушк" in n for n in got["notes"])
    assert any("пустых во всех строках: 2" in n for n in got["notes"])


def test_a_cell_of_nbsp_is_a_stub_not_data(tmp_path):
    """Ячейка из неразрывных пробелов — не данные.

    `TRIM()` в SQLite NBSP не знает, поэтому такая строка не попадает в `empty`.
    Пусть хотя бы окажется в `stub`: поле с ней всё равно без настоящих значений,
    и тест сторожит именно это, а не способ, которым оно туда попало.
    """
    path = tmp_path / "nbsp.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (title TEXT)")
        # не печатать NBSP в исходник: глаз не отличит его от пробела, и тест
        # начнёт проверять обычную пустую строку, думая, что проверяет NBSP
        conn.execute("INSERT INTO offers VALUES (?)", ("\u00a0\u00a0",))
    got = _by(ef.scan(path, "offers"))["title"]
    assert got["real"] == 0
    assert got["stub"] == 1 and got["empty"] == 0
    assert got["kind"] == "stub"


def test_the_sql_it_prints_is_the_sql_it_ran(db):
    """Человек должен уметь пересчитать то же самое тем же запросом.

    Запуск через `connect_ro`, а не через голый `sqlite3`: заглушки узнаёт
    функция, которую регистрирует программа, — вне неё запрос был бы врёт.
    """
    from redcat.data.do_core import connect_ro
    got = ef.scan(db, "offers")
    with connect_ro(db) as conn:
        row = conn.execute(got["sql"]).fetchone()
    assert row[0] == len(ROWS)


class _Route(web_handler.Handler):
    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def served(tmp_path, monkeypatch):
    from redcat.data import studio_store as store
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    with sqlite3.connect(data) as conn:
        conn.execute("CREATE TABLE offers (title TEXT, note TEXT)")
        conn.executemany("INSERT INTO offers VALUES (?,?)",
                         [("A", "по запросу"), (None, "x")])
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data),
                            ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return data


def test_the_route_answers_for_a_real_table(served):
    r = _Route()
    r._api_lab_get("empty_fields", lambda name, default="": {
        "table": "offers"}.get(name, default))
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert r.payload["rows"] == 2
    assert {f["field"] for f in r.payload["fields"]} == {"title", "note"}


def test_the_route_says_how_long_it_counted(served):
    """Экран обещает секунды на большой таблице — пусть показывает факт.

    Оговорка про время стоит не для красоты: заглушки узнаёт Python-функция, и
    на десятках тысяч строк проход заметен. Ответ без цифр нельзя отличить от
    зависшего запроса.
    """
    r = _Route()
    r._api_lab_get("empty_fields", lambda name, default="": {
        "table": "offers"}.get(name, default))
    assert isinstance(r.payload["took_ms"], int)
    assert r.payload["took_ms"] >= 0


def test_the_route_refuses_a_table_it_was_not_given(served):
    r = _Route()
    r._api_lab_get("empty_fields", lambda name, default="": default)
    assert r.error and "таблиц" in r.error.lower()
