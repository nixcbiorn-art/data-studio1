"""Регрессии стража вычисляемых формул (дефект п.2 из ревью).

Массовая правка из web передавала в eval_formula только charset-регексп,
а в нём разрешены ( . _ — этого хватало для «().__class__». Проверка
теперь обязательна внутри eval_formula, так что до eval в обход
validate_formula никто не дойдёт.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_core import DataError
from redcat.data.do_formula import eval_formula, validate_formula

ROW = {"price": "120 000", "total_area": "40"}


def test_normal_formula_passes():
    assert eval_formula("price / total_area", ROW) == 3000.0
    assert validate_formula("price / total_area", ["price", "total_area"]) == \
        ["price", "total_area"]


def test_dunder_tuple_class_rejected():
    # яд из ревью: цепочка dunder'ов через пустой кортеж
    with pytest.raises(DataError):
        eval_formula("().__class__", ROW)
    with pytest.raises(DataError):
        validate_formula("().__class__", list(ROW))


def test_dunder_attribute_rejected():
    with pytest.raises(DataError):
        eval_formula("price.__class__", ROW)
    with pytest.raises(DataError):
        eval_formula("price.__class__.__bases__", ROW)
    with pytest.raises(DataError):
        validate_formula("price.__class__", list(ROW))


def test_unknown_names_rejected_by_whitelist():
    # имя вне белого списка колонок не проходит даже без скобок
    with pytest.raises(DataError):
        eval_formula("evil + 1", ROW)


def test_double_star_still_rejected():
    with pytest.raises(DataError):
        eval_formula("price ** 2", ROW)


def test_parentheses_allowed_but_harmless():
    # скобки разрешены (не ломают сохранённые (a+b)/c), но дают ровно
    # ничего: вызовов нет — все имена проверяются белым списком колонок
    assert eval_formula("(price) / 2", ROW) == 60000.0
    assert eval_formula("(price + 80000) / total_area", ROW) == 5000.0
    # попытка «(1).__class__» отсекается запретом __, «(print)/2» — белым
    # списком имён (print не колонка)
    with pytest.raises(DataError):
        eval_formula("(1).__class__", ROW)
    with pytest.raises(DataError):
        eval_formula("(print) / 2", ROW)
    # кортеж/список через скобки не собрать: запятых и [] в алфавита нет
    with pytest.raises(DataError):
        eval_formula("(1,2)", ROW)


def test_scientific_notation_is_not_a_column_name():
    # «1e-3» — число, а не имя: прежний поиск имён валил такие формулы
    assert eval_formula("price * 1e-3", ROW) == pytest.approx(120.0)


def test_percent_and_compare_operators_pass():
    assert eval_formula("price % total_area", ROW) == 0.0
    assert eval_formula("price > total_area", ROW) is True
