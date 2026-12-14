"""Заглушки в числовой статистике (дефект п.2).

`CAST('По запросу' AS REAL)` — это 0.0, а не NULL. Из-за этого колонка цены,
где несколько строк помечены «по запросу» / «Н/Д» / «-», в профиле колонки
давала min = 0, стянутую вниз медиану и фальшивый ноль-бин в гистограмме,
а quality.completeness те же самые строки уже тогда считал пустыми.

Тесты фиксируют согласованность слоёв: статистика не знает собственного
списка заглушек, а переиспользует _EMPTY_MARKERS из completeness, и отдельно
считает, сколько значений пришлось выбросить.
"""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_stats import column_stats, histogram
from redcat.quality.completeness import _EMPTY_MARKERS


# реальные цены + заглушки в разных регистрах и с пробелами
ROWS = [
    (1, "12 000 000"),
    (2, "9 500 000"),
    (3, "По запросу"),
    (4, "  ПО ЗАПРОСУ "),
    (5, "Н/Д"),
    (6, "-"),
    (7, ""),
    (8, None),
    (9, "11 200 000"),
    (10, "0"),          # настоящий ноль: его выбрасывать нельзя
]
PLACEHOLDER_TEXTS = ["По запросу", "  ПО ЗАПРОСУ ", "Н/Д", "-", ""]


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "offers.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE offers (id INTEGER PRIMARY KEY, price TEXT)")
    conn.executemany("INSERT INTO offers (id, price) VALUES (?, ?)", ROWS)
    conn.commit()
    conn.close()
    return str(path)


def test_marker_texts_are_the_completeness_ones():
    """Список заглушек общий: «по запросу» уже есть в _EMPTY_MARKERS."""
    assert "по запросу" in _EMPTY_MARKERS
    assert "нет данных" in _EMPTY_MARKERS


def test_min_and_median_ignore_placeholders(db):
    st = column_stats(db, "offers", "price")
    assert st["min"] == 0.0            # единственный настоящий ноль
    assert st["max"] == 12000000.0
    # 4 числа (0, 9.5M, 11.2M, 12M): медиана — середина между 9.5M и 11.2M,
    # без пяти нулей от заглушек она не стягивается к нулю
    assert st["median"] == pytest.approx((9500000.0 + 11200000.0) / 2)
    assert st["p25"] is not None and st["p25"] > 0


def test_histogram_has_no_fake_zero_bin(db):
    h = histogram(db, "offers", "price", bins=6)
    assert h["min"] == 0.0
    assert h["total"] == 4                       # только реальные числа
    assert sum(b["count"] for b in h["bins"]) == 4


def test_numeric_note_counts_placeholders(db):
    st = column_stats(db, "offers", "price")
    note = st["numeric_note"]
    assert note["placeholders"] == len(PLACEHOLDER_TEXTS)
    assert note["numeric"] == 4
    # пропущено = всё, что не стало числом: заглушки плюс NULL
    assert note["missing"] == len(ROWS) - 4


def test_existing_json_keys_stay_intact(db):
    """Обратная совместимость: старые ключи профиля не исчезают."""
    st = column_stats(db, "offers", "price")
    for key in ("field", "total", "empty", "fill_rate", "unique", "numeric",
                "min", "max", "avg", "median", "p25", "p75"):
        assert key in st
    assert json.dumps(st, ensure_ascii=False)   # ответ уходит в web как есть


def test_all_placeholder_column_is_not_numeric(tmp_path):
    """Колонка только из заглушек честно остаётся «нечисловой»."""
    path = tmp_path / "junk.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE junk (val TEXT)")
    conn.executemany("INSERT INTO junk (val) VALUES (?)",
                     [("по запросу",), ("Н/Д",), ("-",), (None,)])
    conn.commit()
    conn.close()
    st = column_stats(str(path), "junk", "val")
    assert st["numeric"] is False
    assert st["min"] is None and st["median"] is None
    assert st["numeric_note"]["placeholders"] == 3
    assert histogram(str(path), "junk", "val")["bins"] == []


def test_typed_numeric_column_untouched(db):
    """Для объявленных REAL/INT колонок поведение прежнее (заглушек там нет)."""
    st = column_stats(db, "offers", "id")
    assert st["min"] == 1 and st["max"] == 10
