"""Ошибки формул обязаны оставаться DataError, а не уходить в HTTP 500 (дефект п.4).

Вычисляемая колонка считается `eval_formula` по каждой строке, а web-маршрут
оборачивает в понятный ответ только `DataError`. `eval_formula` ловил
ZeroDivision/NameError/TypeError/SyntaxError — всё остальное (AttributeError от
обращения к атрибуту у None, ValueError, OverflowError, хотя бы и из-за битого
значения в строке) пролетало наружу, и правка колонки роняла страницу с
трейсбеком вместо одной строки текста.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_core import DataError
from redcat.data.do_formula import eval_formula, validate_formula


class _Broken:
    """Значение ячейки, которое умеет только бросить исключение при str()."""

    def __str__(self):
        raise RuntimeError("битое значение из выгрузки")


@pytest.mark.parametrize("expr, row, raw", [
    ("price .real", {"price": None}, AttributeError),
    ("price .bit_length()", {"price": 5.0}, AttributeError),
    ("total_area .is_integer()", {"total_area": None}, AttributeError),
    ("price", {"price": _Broken()}, RuntimeError),
])
def test_raw_exception_becomes_dataerror(expr, row, raw):
    """Ни одна ошибка вычисления не уходит наружу «как есть»."""
    with pytest.raises(DataError) as excinfo:
        eval_formula(expr, row)
    assert not isinstance(excinfo.value, raw)


def test_original_message_is_preserved():
    """Пользователь должен понять, что именно не посчиталось."""
    with pytest.raises(DataError) as excinfo:
        eval_formula("price .bit_length()", {"price": 5.0})
    text = str(excinfo.value)
    assert "bit_length" in text, text
    assert "Формула" in text, text


def test_zero_division_still_returns_none():
    """Деление на ноль — штатный пропуск, а не ошибка (поведение прежнее)."""
    assert eval_formula("price / total_area", {"price": 100.0,
                                               "total_area": 0.0}) is None


def test_unknown_column_is_still_dataerror():
    """Белый список имён работает как раньше — до eval."""
    with pytest.raises(DataError):
        eval_formula("price / nope", {"price": 1.0})
    with pytest.raises(DataError):
        validate_formula("price / nope", ["price"])
    # «int("x")» сюда вообще не доходит: кавычки и запятые отсекает проверка
    # формы, и это тоже DataError, а не сырая SyntaxError/ValueError
    with pytest.raises(DataError):
        eval_formula('int("x")', {"x": 1})


def test_valid_formula_still_counts():
    assert eval_formula("price / total_area", {"price": "12 000 000",
                                              "total_area": "60"}) == 200000.0
