"""Регрессии разбора чисел из строк с разделителями (дефект п.6a).

anomalies._num терял «1,234.56»: наивная замена запятой на точку
превращала её в «1.234.56» и возвращала None. Реализованы правила
разделителей тысяч; семантика зафиксирована тестами.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.quality.anomalies import _num


@pytest.mark.parametrize("raw, expected", [
    # обе категории разделителей: десятичный — правей всех
    ("1,234.56", 1234.56),
    ("1.234,56", 1234.56),
    ("1,234,567.89", 1234567.89),
    # только запятая: ≤3 цифры после неё — десятичная (русский стиль)
    ("1,5", 1.5),
    ("-1,25", -1.25),
    ("12 500,5", 12500.5),
    ("12\xa0500", 12500.0),
    # несколько запятых группами по 3 — тысячи
    ("1,234", 1.234),   # одна запятая и 3 цифры — трактуем как десятичную
    ("1,234,567", 1234567.0),
    # обычная запись
    ("1234.56", 1234.56),
    ("12 500 000", 12500000.0),
    ("42", 42.0),
    # мусор и «списки через запятую» — не числа
    ("1,2345", None),
    ("1,2,3", None),
    ("1,23.45,6", None),
    ("abc", None),
    ("", None),
    ("12,5 кг", None),
])
def test_parse_string_numbers(raw, expected):
    got = _num(raw)
    if expected is None:
        assert got is None, raw
    else:
        assert got == pytest.approx(expected), raw


def test_native_values():
    assert _num(None) is None
    assert _num(True) is None          # bool — не число для статистики
    assert _num(12.5) == 12.5
    assert _num(7) == 7.0
    assert _num(float("nan")) is None
    assert _num(float("inf")) is None
