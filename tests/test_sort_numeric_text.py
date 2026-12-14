"""Числовая сортировка текстовых колонок (дефект п.1).

API отдаёт цену строкой («12 500 000»), поэтому фильтр «больше» уже считает
через числовое выражение `_col_sql`. Сортировка же смотрела на ОБЪЯВЛЕННЫЙ тип
колонки и для TEXT ordering вела лексикографически: «9 000 000» оказывалось
выше «10 000 000». Экспорт (`iter_all`) вообще не приводил тип, то есть
наследовал тот же неверный порядок.

Инвариант, который фиксируют тесты: один и тот же столбец фильтруется,
сортируется в UI и выходит в CSV в ОДНОМ и том же числовом порядке;
незаполненные/заглушечные значения не перемешиваются с настоящими нулями, а
уходят в конец при обоих направлениях — так порядок остаётся детерминированным.
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_query import iter_all, query


# (цена, площадь): TEXT-колонка со смешанными значениями + пропуски
ROWS = [
    (1, "1 000 000", 10.0),
    (2, "9 000 000", 20.0),
    (3, "10 000 000", 30.0),
    (4, "5 000 000", None),
    (5, "По запросу", None),
]


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "offers.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE offers (id INTEGER PRIMARY KEY, "
                 "price TEXT, area REAL)")
    conn.executemany("INSERT INTO offers (id, price, area) VALUES (?, ?, ?)", ROWS)
    conn.commit()
    conn.close()
    return str(path)


def _prices(db, desc):
    return [r["price"] for r in query(db, "offers", sort="price", desc=desc,
                                      page_size=100)["rows"]]


def _exported(db, desc):
    # iter_all отдаёт первым элементом список колонок, затем строки
    return [r["price"] for r in list(iter_all(db, "offers", sort="price",
                                              desc=desc))[1:]]


def test_desc_sort_is_numeric_not_lexicographic(db):
    assert _prices(db, desc=True) == ["10 000 000", "9 000 000", "5 000 000",
                                      "1 000 000", "По запросу"]


def test_asc_sort_is_numeric_and_placeholder_last(db):
    # заглушка обязана быть в конце при обоих направлениях: иначе «По запросу»
    # встало бы между 1 000 000 и 5 000 000, сочтясь нулём
    assert _prices(db, desc=False) == ["1 000 000", "5 000 000", "9 000 000",
                                       "10 000 000", "По запросу"]


def test_iter_all_matches_page_order(db):
    # экспорт обязан отдать ровно тот же порядок, что и страница в UI
    assert _exported(db, desc=True) == _prices(db, desc=True)
    assert _exported(db, desc=False) == _prices(db, desc=False)


def test_sort_matches_filter_direction(db):
    """Фильтр «больше 9,5 млн» и сортировка по убыванию согласованы."""
    rows = query(db, "offers", filters=[{"field": "price", "op": "gt",
                                         "value": 9500000}], sort="price",
                 desc=True)["rows"]
    assert [r["price"] for r in rows] == ["10 000 000"]


def test_typed_numeric_column_keeps_plain_order(db):
    # для реально числовых колонок поведение не меняется
    areas = [r["area"] for r in query(db, "offers", sort="area",
                                      desc=True)["rows"]]
    numbers = [a for a in areas if a is not None]
    assert numbers == sorted(numbers, reverse=True)
