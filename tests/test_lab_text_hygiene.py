"""Гигиена текста: чем испорчено написание, если само значение приличное.

Чем это не «🅵 Формы» и не «🕳 Провалы»
--------------------------------------
Провалы считают пустоту, формы — как значение записано. Здесь третий вопрос,
и он про мусор вокруг букв: «Самолёт  » с двумя пробелами на конце, «ЖК\\n
«Гринвуд»» с переносом строки из выгрузки, `&nbsp;` вместо пробела, `<br>`
внутри названия, неразрывный пробел, из-за которого `TRIM` не помогает, и
латинская «c» внутри кириллического слова — её не видно глазом, но поиск по
такой строке не находит ничего. Всё это не меняет формы значения и не делает
поле пустым, но ломает группировку, поиск и сравнение двух выборок.

Что блок обещает и держит
-------------------------
* считается вся таблица, не выборка: редкий мусор на 600 строках «📖 Словаря»
  не виден;
* грязью считаются только настоящие значения (`_real`): пустота и заглушки
  «По запросу» — не мусор написания, у них свой экран;
* у каждой проверки свой счёт и один пример: «что найдено» видно, а не только
  «сколько»;
* строка с двумя замечаниями попала в оба счётчика и один раз в общий счёт
  строк поля — счётчики не складываются в выдуманные проценты;
* смешение алфавитов — подсказка, а не приговор: блок различает слитное
  написание («caмолёт»), бренд «Eurodom» остаётся чистым;
* числовые колонки не проверяются: приводить цену к тексту, чтобы искать в ней
  тег, — значит искать то, чего там нет;
* время — измеренное, обрезка полей признана в заметке.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import text_hygiene as th

ROWS = [
    (1, "Самолёт", "обычное"),
    (2, "Самолёт  ", "два пробела на конце"),
    (3, "Северный  флот", "два пробела внутри"),
    (4, "ЖК\n«Гринвуд»", "перенос строки из выгрузки"),
    (5, "ЖК\t«Гринвуд»", "табуляция"),
    (6, "\u00a0Тула", "неразрывный пробел по краям"),
    (7, "caмолёт", "латинская c в кириллическом слове"),
    (8, "Eurodom", "латиница целиком — это бренд"),
    (9, "ЖК <br> Самолёт", "тег"),
    (10, "Самолёт&nbsp;1", "сущность"),
    (11, "Самолет​", "невидимый символ"),
    (12, "Готово!!", "повтор знака"),
    (13, None, "пустое значение — не мусор"),
    (14, "", "пустая строка — не мусор"),
    (15, "По запросу", "заглушка — не мусор"),
]


def _make(path, rows):
    # колонка price числовая: её проверка касаться не должна
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER, name TEXT, note TEXT,"
                     " price REAL)")
        conn.executemany("INSERT INTO t VALUES (?,?,?,?)",
                         [(n, name, note, n * 1.5)
                          for n, name, note in rows])
    return str(path)


@pytest.fixture
def db(tmp_path):
    return _make(tmp_path / "hyg.db", ROWS)


def _by(got):
    return {f["field"]: f for f in got["fields"]}


def _def(f):
    return {d["defect"]: d for d in f["defects"]}


def test_the_whole_table_is_counted(db):
    got = th.scan(db, "t")
    assert got["ok"] is True
    assert got["rows"] == 15
    assert set(_by(got)) == {"name", "note"}


def test_each_defect_is_counted_with_its_own_example(db):
    d = _def(_by(th.scan(db, "t"))["name"])
    assert d["edge_spaces"]["rows"] == 2          # «Самолёт  » и « Тула»
    assert d["double_space"]["rows"] == 1
    assert d["newline"]["rows"] == 1
    assert d["tab"]["rows"] == 1
    assert d["nbsp"]["rows"] == 1
    assert d["html_tag"]["rows"] == 1
    assert d["entity"]["rows"] == 1
    assert d["zero_width"]["rows"] == 1
    assert d["repeat_punct"]["rows"] == 1
    assert d["mixed_script"]["rows"] == 1
    assert "<br>" in d["html_tag"]["example"]
    assert d["mixed_script"]["example"] == "caмолёт"


def test_blank_and_placeholder_are_not_dirt(tmp_path):
    """Пустота и заглушка — не мусор написания: у них свой экран, и сюда они
    не должны попадать ни в один счётчик."""
    rows = [(i, "По запросу", "x") for i in range(1, 6)]
    rows += [(6, "", "x"), (7, None, "x")]
    got = th.scan(_make(tmp_path / "bl.db", rows), "t")
    name = _by(got)["name"]
    assert name["real"] == 0
    assert name["dirty_rows"] == 0
    assert name["verdict"] == "empty"


def test_a_row_with_two_defects_is_counted_once_in_the_field_total(db):
    """Общий счёт строк поля — это строки, а не суммы счётчиков: иначе 15
    замечаний в 12 строках выглядели бы как 15 грязных строк."""
    name = _by(th.scan(db, "t"))["name"]
    assert name["real"] == 12
    assert name["dirty_rows"] == 10
    assert sum(d["rows"] for d in name["defects"]) > name["dirty_rows"]


def test_numbers_are_left_alone(db):
    got = th.scan(db, "t")
    assert "price" not in _by(got)
    assert "id" not in _by(got)
    assert any("текстов" in n for n in got["notes"])


def test_clean_fields_come_last(db):
    got = th.scan(db, "t")
    assert _by(got)["name"]["verdict"] == "dirty"
    assert _by(got)["note"]["verdict"] == "clean"
    assert [f["field"] for f in got["fields"]][0] == "name"


def test_named_fields_are_respected(db):
    assert set(_by(th.scan(db, "t", fields=["note"]))) == {"note"}


def test_truncation_is_confessed(tmp_path):
    path = tmp_path / "wide.db"
    cols = ", ".join(f'"c{i}" TEXT' for i in range(th.MAX_FIELDS + 20))
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE t (id INTEGER, {cols})")
        conn.execute(f"INSERT INTO t VALUES (1, {', '.join(['?'] * 60)})",
                     ["x  "] * 60)
    got = th.scan(str(path), "t")
    assert got["fields_n"] == th.MAX_FIELDS
    assert got["skipped_fields"] == 20
    assert any("обрезан" in n or "осталь" in n for n in got["notes"])


def test_empty_table_holds_its_own_reason(tmp_path):
    path = tmp_path / "empty.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (name TEXT)")
    got = th.scan(str(path), "t")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"
    assert "нет ни одной строки" in got["reason"]


def test_unknown_table_is_named(tmp_path):
    path = tmp_path / "none.db"
    sqlite3.connect(path).close()
    got = th.scan(str(path), "t")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "t" in got["reason"]


def test_a_table_of_only_numbers_says_so(tmp_path):
    path = tmp_path / "nums.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a INTEGER, b REAL)")
        conn.execute("INSERT INTO t VALUES (1, 2.5)")
    got = th.scan(str(path), "t")
    assert got["ok"] is False
    assert got["reason_kind"] == "no_text"
    assert "текстов" in got["reason"]


def test_a_text_column_without_declared_type_is_still_scanned(tmp_path):
    path = tmp_path / "raw.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (name)")
        conn.execute("INSERT INTO t VALUES ('Самолёт  ')")
    got = th.scan(str(path), "t")
    assert _by(got)["name"]["verdict"] == "dirty"


def test_the_printed_sql_is_the_one_that_ran(db):
    """Запрос на экране — тот, что отработал, и его можно повторить."""
    from redcat.data.do_core import connect_ro
    got = th.scan(db, "t")
    with connect_ro(db) as conn:
        rows = conn.execute(got["sql"]).fetchall()
    assert len(rows) == 1
    assert len(rows[0]) == sum(len(f["defects"]) * 2 + 2
                               for f in got["fields"])


def test_every_field_is_read_once_not_twenty_two_times(db):
    """Признак считается на строку один раз: за повторные проходы платит человек.

    Плоский вариант писал каждое условие и в счётчике, и в примере, а `_real`
    повторял двадцать два раза на поле. На живых двенадцати полях таблицы в
    71 806 строк это 43 с против 6,3 с у теперешнего запроса — при тех же
    строках ответа (сверено напрямую). Проверка держит ровно это: число
    вызовов функций на поле не должно снова вырасти.
    """
    got = th.scan(db, "t")
    n = got["fields_n"]
    assert n > 1, "полей меньше двух — проверка ничего не держит"
    assert got["sql"].count("IS_PLACEHOLDER(") == n
    assert got["sql"].count("REGEXP(") == n
    assert "LIMIT -1" in got["sql"], \
        "без него планировщик разворачивает внутренний запрос и флаги" \
        " считаются заново в каждом столбце"


# ── маршрут ─────────────────────────────────────────────────────────────────

from redcat.web import web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
    def __init__(self):
        self.payload = None
        self.error = None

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
        conn.execute("CREATE TABLE offers (id INTEGER, title TEXT)")
        conn.executemany("INSERT INTO offers VALUES (?,?)",
                         [(1, "Самолёт"), (2, "Самолёт  "),
                          (3, "<br>чистое"), (4, None)])
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data), ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return data


def _get(route, params):
    r = _Route()
    r._api_lab_get(route, lambda name, default="": params.get(name, default))
    return r


def test_the_route_answers_for_a_table(served):
    r = _get("text_hygiene", {"table": "offers"})
    assert r.error is None, r.error
    got = r.payload
    assert got["ok"] is True
    assert got["rows"] == 4
    assert got["table"] == "offers"
    assert got["took_ms"] >= 0
    assert _by(got)["title"]["dirty_rows"] == 2


def test_the_route_needs_a_table(served):
    r = _get("text_hygiene", {})
    assert r.payload is None
    assert "таблиц" in r.error


def test_the_route_hands_the_reason_over(served):
    r = _get("text_hygiene", {"table": "nope"})
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "broken"


def test_the_route_refuses_a_broken_limit(served):
    r = _get("text_hygiene", {"table": "offers", "limit": "abc"})
    assert "limit" in r.error
