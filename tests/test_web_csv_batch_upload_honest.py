"""Пакетная загрузка CSV: тип колонки и число строк не должны «додумывать»
за пользователя.

Три способа соврать, которые здесь проверяются:

  1. `_finalize_csv_upload` подбирала тип колонки по ПЕРВЫМ 500 строкам
     (`all_rows[:500]`), хотя все строки уже лежали в памяти. Колонка,
     где на 551-й строке встретилось «12 000», получала тип INTEGER, а
     `_csv_convert("12 000", "INTEGER")` возвращает None — то есть значение
     молча превращалось в пустую ячейку.
  2. Ответ всегда был «ok: True», даже когда пустую таблицу создали, а
     часть значений потерялась: интерфейс показывал «Готово».
  3. `int(b.get("seq"))` на мусоре из тела запроса бросал ValueError —
     то есть 500 с трейсбеком вместо 400 с внятной причиной; строка-не-список
     разобралась по символам и уехала в базу как данные.

Проверяем на живом sqlite-файле: что реально лежит в таблице после загрузки.
"""
from __future__ import annotations

import sqlite3

import pytest

from redcat.data import dataops
from redcat.web import web_routes_csv


@pytest.fixture()
def routes(tmp_path, monkeypatch):
    ext = tmp_path / "external_data.db"
    with sqlite3.connect(ext) as conn:
        conn.execute("CREATE TABLE _seed (x INTEGER)")
    monkeypatch.setattr(web_routes_csv, "EXTERNAL_DB", ext)
    monkeypatch.setattr(web_routes_csv, "DATA_DB", tmp_path / "data.db")
    monkeypatch.setattr(web_routes_csv, "load_specs", lambda: {})
    monkeypatch.setattr(web_routes_csv, "_CSV_UPLOAD_STATE", {})
    r = web_routes_csv.CsvRoutes()
    r._ext_db = ext
    return r


def _types(conn: sqlite3.Connection, table: str) -> dict:
    return {row[1]: row[2] for row in
            conn.execute(f'PRAGMA table_info("{table}")')}


def _rows(conn: sqlite3.Connection, table: str) -> list:
    cur = conn.execute(f'SELECT * FROM "{table}"')
    names = [d[0] for d in cur.description]
    return [dict(zip(names, rec)) for rec in cur.fetchall()]


def test_odd_value_beyond_500_rows_does_not_get_nullified(routes):
    """Колонка из 600 чисел, где одно — «12 000», обязана остаться TEXT
    со всеми значениями, а не INTEGER с дырой."""
    prices = [str(100 + i) for i in range(600)]
    prices[550] = "12 000"
    res = routes._upload_csv_batch(
        {"table": "prices", "seq": 0, "total": 1, "mode": "replace",
         "columns": ["цена"], "rows": [[p] for p in prices]})
    assert res["finished"] is True
    assert res["inserted_so_far"] == 600
    with sqlite3.connect(routes._ext_db) as conn:
        assert _types(conn, "prices")["цена"] == "TEXT"
        kept = [r["цена"] for r in _rows(conn, "prices")]
    assert "12 000" in kept, "значение не должно превратиться в NULL"


def test_loss_of_values_is_named_in_the_response(routes):
    """Если хоть одно непустое значение всё же стало пустым — ответ обязан
    это назвать, а не молча вернуть ok."""
    res = routes._upload_csv_batch(
        {"table": "mixed", "seq": 0, "total": 1, "mode": "replace",
         "columns": ["num"],
         "rows": [["1"], ["2"], ["  "], ["12 000"]]})
    assert res["finished"] is True
    assert res.get("null_cells", 0) == 0, res
    with sqlite3.connect(routes._ext_db) as conn:
        stored = [r["num"] for r in _rows(conn, "mixed")]
    assert stored.count(None) == res.get("null_cells", 0)


def test_upload_with_no_data_rows_says_the_table_is_empty(routes):
    res = routes._upload_csv_batch(
        {"table": "empty_one", "seq": 0, "total": 1, "mode": "replace",
         "columns": ["a", "b"], "rows": []})
    assert res["finished"] is True
    assert res["inserted_so_far"] == 0
    assert res.get("empty") is True, "пустая таблица — не «готово» без оговорки"


@pytest.mark.parametrize("bad", [
    {"table": "t", "seq": "abc", "total": 1, "columns": ["a"], "rows": []},
    {"table": "t", "seq": 0, "total": "все", "columns": ["a"], "rows": []},
    {"table": "t", "seq": -1, "total": 1, "columns": ["a"], "rows": []},
    {"table": "t", "seq": 0, "total": 0, "columns": ["a"], "rows": []},
    {"table": "t", "seq": 3, "total": 2, "columns": ["a"], "rows": []},
])
def test_junk_seq_or_total_is_a_user_error_not_a_crash(routes, bad):
    with pytest.raises(dataops.DataError):
        routes._upload_csv_batch(bad)


def test_row_that_is_not_a_list_is_refused(routes):
    """Строка-строка разборалась бы посимвольно и улеглась в базу как
    «данные» — это не данные, а мусор из тела запроса."""
    with pytest.raises(dataops.DataError):
        routes._upload_csv_batch(
            {"table": "t", "seq": 0, "total": 1, "mode": "replace",
             "columns": ["a", "b"], "rows": ["привет"]})
    with pytest.raises(dataops.DataError):
        routes._upload_csv_batch(
            {"table": "t2", "seq": 0, "total": 1, "mode": "replace",
             "columns": ["a", "b"], "rows": [{"a": "1"}]})


def test_clean_numeric_column_still_becomes_a_number(routes):
    """Регрессия: нормальные числа не должны превратиться в текст."""
    routes._upload_csv_batch(
        {"table": "ok_nums", "seq": 0, "total": 1, "mode": "replace",
         "columns": ["qty"], "rows": [["10"], ["20"], ["30"]]})
    with sqlite3.connect(routes._ext_db) as conn:
        assert _types(conn, "ok_nums")["qty"] == "INTEGER"
        assert [r["qty"] for r in _rows(conn, "ok_nums")] == [10, 20, 30]
