"""Числовое выражение `_col_sql` считает строки числами только если они числа.

Почему отдельный тест: из-за опечатки в классе GLOB (`[!…]` вместо `[^…]`)
условие «текст не похож на число» давало ответ НАПОРОТ — «1 000 000» считалось
не-числом (NULL), а «По запросу» — нулём. Сортировка и статистика по цене
переставали что-либо смыслить, и выглядит это как «данных нет», хотя данные есть.

Соединение берём через `connect_ro`, как это делает приложение: числовое
выражение опирается на SQL-функцию IS_PLACEHOLDER, зарегистрированную именно
там, — голый sqlite3 её не знает.
"""
import sqlite3

import pytest

from redcat.data.do_core import _col_sql, connect_ro

CASES = [
    ("1 000 000", 1000000.0),
    ("12 500,75", 12500.75),
    ("1000000", 1000000.0),
    ("-5", -5.0),
    ("0", 0.0),
    ("12 м²", None),
    ("По запросу", None),
    ("договорная", None),
    ("н/д", None),
    ("", None),
    (None, None),
]


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "num.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE offers (id INTEGER PRIMARY KEY, price TEXT)")
    conn.executemany("INSERT INTO offers (price) VALUES (?)",
                    [(v,) for v, _ in CASES])
    conn.commit()
    conn.close()
    return str(path)


def test_numeric_text_expr_parses_only_numbers(db_path):
    with connect_ro(db_path) as conn:
        _col, num = _col_sql(conn, "offers", "price")
        got = {r[0]: r[1] for r in conn.execute(f"SELECT rowid, {num} FROM offers")}
    assert len(got) == len(CASES)
    for i, (value, expected) in enumerate(CASES, start=1):
        assert got[i] == expected, (
            f"{value!r}: ждали {expected!r}, получили {got[i]!r}")
