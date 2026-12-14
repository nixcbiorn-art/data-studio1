"""Формы значений поля: в каких написаниях приходит одно и то же.

Чем это не «🔑 Уникальность» и не «👯 Похожие написания»
--------------------------------------------------------
Уникальность считает, сколько разных написаний и повторяются ли они. Похожие
написания ищут, где «Самолёт» и «Самолёт М» — одно и то же название. Здесь
вопрос другой: «в какой форме в это поле записывают значение». Дата в пяти
форматах, цена то числом то строкой с «₽», «да» то «Да» то «+» — это не разные
значения, а разные написания одного, и именно они ломают разбор.

Что блок обещает и держит
-------------------------
* форма определяется по написанию, а не по типу колонки: «12» в TEXT — число по
  форме, и блок так и говорит;
* считается перепись разных написаний по всей таблице (пустота и заглушки
  вынуты теми же функциями, что у «🕳 Провалов»), поэтому форма «12» один раз
  засчитана, а не 70 000;
* ответ — список форм с числом строк и долей, плюс примеры написаний;
* если дат в поле больше одной формы, это названо отдельно: «смешанные даты»
  ломают сортировку, и человек должен увидеть это до разбора;
* «формы не распознаны» — это форма «текст», а не ошибка: программа не
  выдумывает тип, которого не видно.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import value_formats as vf


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "forms.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT, k TEXT)")
        forms = ["12", "1 200", "12,5", "150 000 ₽", "2026-03-01",
                 "01.03.2026", "2026-03-01 07:15", "1 марта 2026", "Q1 2026",
                 "да", "https://a.ru", "+7 916 123-45-67", "a@b.ru",
                 "Самолёт"]
        for i, value in enumerate(forms):
            conn.execute("INSERT INTO t VALUES (?,?)", (value, str(i)))
        # пустота и заглушка в перепись форм не входят
        conn.execute("INSERT INTO t VALUES (?,?)", ("", "z1"))
        conn.execute("INSERT INTO t VALUES (?,?)", ("По запросу", "z2"))
        # «12» ещё дважды: форма должна посчитать строки, а не написания
        conn.execute("INSERT INTO t VALUES (?,?)", ("12", "z3"))
        conn.execute("INSERT INTO t VALUES (?,?)", ("12", "z4"))
    return str(path)


def _by(got):
    return {f["format"]: f for f in got["formats"]}


def test_every_writing_family_is_named(db):
    got = vf.scan(db, "t", "v")
    assert got["ok"] is True
    want = {"int", "num_grouped", "decimal", "money", "date_iso", "date_dmy",
            "datetime", "date_text", "period", "bool", "url", "phone",
            "email", "text"}
    assert want <= set(_by(got))


def test_rows_are_counted_not_writings(db):
    got = vf.scan(db, "t", "v")
    i = _by(got)["int"]
    assert i["values"] == 1 and i["rows"] == 3
    assert got["values_n"] == 14 and got["rows_in"] == 16


def test_shares_add_up_to_the_whole_field(db):
    got = vf.scan(db, "t", "v")
    assert abs(sum(f["share"] for f in got["formats"]) - 1.0) < 1e-6


def test_the_dominant_format_is_named(db):
    got = vf.scan(db, "t", "v")
    assert got["dominant"] == "int"
    assert got["formats"][0]["format"] == "int"


def test_mixed_date_writings_are_called_out(db):
    """Три формы даты в одном поле — это поломанная сортировка, и блок обязан
    сказать это, а не молча показать три строчки."""
    got = vf.scan(db, "t", "v")
    assert got["mixed_dates"] is True
    assert any("дату" in n or "даты" in n for n in got["notes"])


def test_the_mixed_notes_name_the_colliding_forms(db):
    """«Несколько форм» без имён бесполезно: чинят конкретные написания, и
    заметка обязана перечислить именно те формы, что столкнулись в поле."""
    got = vf.scan(db, "t", "v")
    dates = [n for n in got["notes"] if "форм даты" in n]
    nums = [n for n in got["notes"] if "форм числа" in n]
    assert len(dates) == 1 and len(nums) == 1
    by = _by(got)
    for key, note in (("date_iso", dates[0]), ("date_dmy", dates[0]),
                      ("datetime", dates[0]), ("date_text", dates[0]),
                      ("int", nums[0]), ("num_grouped", nums[0]),
                      ("decimal", nums[0]), ("money", nums[0])):
        assert by[key]["label"] in note


def test_a_single_date_format_is_not_mixed(tmp_path):
    path = tmp_path / "one.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('2026-03-01')")
        conn.execute("INSERT INTO t VALUES ('2026-04-01')")
    got = vf.scan(str(path), "t", "v")
    assert got["mixed_dates"] is False
    assert _by(got)["date_iso"]["values"] == 2


def test_examples_are_real_writings_and_are_cut(tmp_path):
    path = tmp_path / "many.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        for i in range(9):
            conn.execute("INSERT INTO t VALUES (?)", (f"1{i}00",))
    got = vf.scan(str(path), "t", "v")
    num = _by(got)["int"]
    assert len(num["examples"]) <= vf.EXAMPLES_MAX
    assert num["examples_more"] == num["values"] - len(num["examples"])
    assert "1000" in num["examples"]


def test_text_is_a_form_not_a_failure(tmp_path):
    path = tmp_path / "txt.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('Самолёт')")
    got = vf.scan(str(path), "t", "v")
    assert got["ok"] is True
    assert list(_by(got)) == ["text"]
    assert any("текст" in n or "форм" in n for n in got["notes"])


def test_a_field_of_only_stubs_says_there_is_nothing_to_name(tmp_path):
    path = tmp_path / "stub.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('По запросу')")
        conn.execute("INSERT INTO t VALUES ('')")
    got = vf.scan(str(path), "t", "v")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"
    assert "значени" in (got["reason"] or "")


def test_a_missing_field_is_broken_with_the_engine_text(db):
    got = vf.scan(db, "t", "nope")
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert "nope" in (got["reason"] or "")


def test_a_missing_table_is_broken_too(db):
    got = vf.scan(db, "nope", "v")
    assert got["ok"] is False and got["reason_kind"] == "broken"


def test_a_spaced_price_is_not_a_phone(tmp_path):
    """Находка с живых данных: «10 666 190.00» попадало в телефон, потому что
    проверка видела только «много цифр и пробелов». Цена — число, телефон —
    номер, и путать их нельзя ни в одну сторону."""
    path = tmp_path / "price.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        for value in ("10 666 190.00", "1 450 000.00", "+7 916 123-45-67",
                      "(495) 123-45-67"):
            conn.execute("INSERT INTO t VALUES (?)", (value,))
    got = vf.scan(str(path), "t", "v")
    f = _by(got)
    assert f["num_grouped"]["values"] == 2
    assert f["phone"]["values"] == 2


def test_a_zero_price_is_a_number_not_a_date(tmp_path):
    path = tmp_path / "zero.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('0.00')")
    got = vf.scan(str(path), "t", "v")
    assert list(_by(got)) == ["decimal"]


def test_a_dotted_date_stays_a_date(tmp_path):
    path = tmp_path / "dmy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('30.12.2026')")
    got = vf.scan(str(path), "t", "v")
    assert list(_by(got)) == ["date_dmy"]


def test_the_sql_it_prints_is_the_sql_it_ran(db):
    from redcat.data.do_core import connect_ro
    got = vf.scan(db, "t", "v")
    with connect_ro(db) as conn:
        n = len(conn.execute(got["sql"]).fetchall())
    assert n == got["values_n"]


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
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)",
                         [("12",), ("2026-03-01",), ("01.03.2026",), ("",)])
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


def test_the_route_names_the_forms(served):
    r = _get("value_formats", {"table": "t", "field": "v"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert {f["format"] for f in r.payload["formats"]} == {"int", "date_iso",
                                                          "date_dmy"}
    assert r.payload["mixed_dates"] is True
    assert isinstance(r.payload["took_ms"], int)
    assert r.payload["db"] == "redcat"


def test_the_route_refuses_a_field_it_was_not_given(served):
    r = _get("value_formats", {"table": "t"})
    assert r.error and "поле" in r.error.lower()
