"""Распад периода во временном ряду при смешанных форматах даты (дефект п.3).

`timeseries` крошил период голым `substr`: колонка, где вместе с ISO
(«2026-01-02») лежит «02.01.2026», давала два разных периода для ОДНОГО ДНЯ,
и динамика читалась как выдумка. Тесты фиксируют: бакет считается по реальной
дате, формат колонки определяется один раз (не на глаз), а то, что датой не
является, остаётся видимым в отдельном бакете «не дата», а не молча пропадает.
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_analytics import timeseries


# один и тот же день в двух форматах + то, что датой не является
ROWS = [
    ("2026-01-02", "12 000 000"),
    ("2026-01-02T14:03:00", "9 000 000"),
    ("02.01.2026", "11 000 000"),
    ("3.1.2026", "8 000 000"),
    ("2026-02-10", "10 000 000"),
    ("10.02.2026", "7 000 000"),
    ("нет данных", "по запросу"),
    (None, "4 000 000"),
]


def _make_db(tmp_path, name, rows, column="dt"):
    path = tmp_path / name
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE offers ({column} TEXT, price TEXT)")
    conn.executemany("INSERT INTO offers (dt, price) VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


@pytest.fixture()
def db(tmp_path):
    return _make_db(tmp_path, "mixed.db", ROWS)


def _periods(db, granularity, **kw):
    res = timeseries(db, "offers", "dt", granularity=granularity, **kw)
    return {d["period"]: d["value"] for d in res["data"]}


def test_same_day_in_two_formats_lands_in_one_day_bucket(db):
    days = _periods(db, "day")
    # 02.01.2026, 2026-01-02 и 2026-01-02T14:03 — один день
    assert days["2026-01-02"] == 3
    assert "02.01.2026" not in days
    # 10.02.2026 и 2026-02-10 — тоже один
    assert days["2026-02-10"] == 2
    assert "10.02.2026" not in days
    # одиночные цифры дня/месяца не теряются
    assert days["2026-01-03"] == 1


def test_month_and_year_buckets(db):
    assert _periods(db, "month") == {
        "2026-01": 4, "2026-02": 2, "не дата": 2}
    assert _periods(db, "year") == {"2026": 6, "не дата": 2}


def test_undated_rows_stay_visible(db):
    """Пусто и «нет данных» — отдельный бакет, а не исчезнувшие строки."""
    months = _periods(db, "month")
    assert months["не дата"] == 2
    assert sum(months.values()) == len(ROWS)


def test_bucket_keys_are_canonical(db):
    days = _periods(db, "day")
    assert all(p == "не дата" or len(p) == 10 for p in days)
    months = _periods(db, "month")
    assert all(p == "не дата" or len(p) == 7 for p in months)


def test_metric_ignores_placeholder_prices(db):
    """Агрегат по цене считает только числа: заглушка — пропуск."""
    by_period = {d["period"]: d["value"] for d in
                 timeseries(db, "offers", "dt", granularity="month",
                            metric="price", agg="avg")["data"]}
    # 12M, 9M, 11M, 8M — среднее по январю
    assert by_period["2026-01"] == pytest.approx(10000000.0)
    assert by_period["не дата"] == pytest.approx(4000000.0)


def test_pure_iso_column_buckets_unchanged(tmp_path):
    """Колонка только с ISO работает как раньше — по подстроке, без сюрпризов."""
    path = _make_db(tmp_path, "iso.db",
                    [("2026-01-02", "1"), ("2026-01-31", "2"), ("2026-02-01", "3")])
    months = {d["period"]: d["value"] for d in
              timeseries(path, "offers", "dt", granularity="month")["data"]}
    assert months == {"2026-01": 2, "2026-02": 1}


def test_response_keys_are_backward_compatible(db):
    res = timeseries(db, "offers", "dt", granularity="month")
    for key in ("date_field", "granularity", "granularity_label", "agg",
                "agg_label", "metric", "data"):
        assert key in res
    assert res["granularity_label"] == "по месяцам"
    # новый ключ ничего не ломает и объясняет, какой формат выбрал движок
    assert res["date_format"]


def test_week_buckets_come_from_the_real_date(db):
    weeks = _periods(db, "week")
    assert weeks.get("не дата") == 2
    # два формата одной недели не распадаются на два бакета
    assert sum(v for k, v in weeks.items() if k != "не дата") == 6
