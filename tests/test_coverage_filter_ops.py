"""Фильтры cross_check в покрытии обязаны работать так же, как в SQL.

`redcat.quality.coverage` считает, какую долю записей видит сверка «витрина ↔
фид», и повторяет фильтры из `cross_check.filter_left/filter_right` функцией
`_pass_filters`. Повторял её оператор `build_where` лишь частично: были
разобраны eq/contains/in/not_empty, а `notin` — самый частый оператор в
реальных спеках (`config/sources_external/*.json`: «отбросить Паркинги»,
«отбросить кладовки») — молча проходил мимо. Ветка `if v is None or v == "":
return False` до разбора оператора ломала и `empty`: строка с пустым
значением должна была ПРОХОДИТЬ под этим фильтром, а не отбрасываться.

Итог дефекта — не ошибка, а неверное число: покрытие считалось по большему
набору строк, чем реально сравнивает матчер, и CLI печатал его как факт.
Неподдерживаемый оператор теперь тоже виден в результате, а не потерян.
"""
import pytest

from redcat.quality.coverage import _pass_filters, coverage_pair, format_rows


def _filter(op, value=None, values=None, field="category"):
    f = {"field": field, "op": op}
    if value is not None:
        f["value"] = value
    if values is not None:
        f["values"] = values
    return f


@pytest.mark.parametrize("row, filters, expected", [
    # notin: значение из списка — строку отбрасываем
    ({"category": "Паркинг"}, [_filter("notin", values=["Паркинг", "Кладовка"])], False),
    ({"category": "Квартира"}, [_filter("notin", values=["Паркинг"])], True),
    # ne / notcontains / starts / ends
    ({"category": "Паркинг"}, [_filter("ne", value="Паркинг")], False),
    ({"category": "Паркинг крытое"}, [_filter("notcontains", value="крытое")], False),
    ({"category": "Паркинг"}, [_filter("starts", value="Пар")], True),
    ({"category": "Кладовка"}, [_filter("starts", value="Пар")], False),
    ({"category": "Кладовка"}, [_filter("ends", value="овка")], True),
    # empty: ПУСТАЯ строка под этот фильтр проходит, непустая — нет
    ({"category": ""}, [_filter("empty")], True),
    ({"category": None}, [_filter("empty")], True),
    ({"category": "Квартира"}, [_filter("empty")], False),
    ({"category": ""}, [_filter("notempty")], False),
    ({"category": "Квартира"}, [_filter("notempty")], True),
    # прежние операторы не должны разъехаться
    ({"category": "Квартира"}, [_filter("eq", value="квартира")], True),
    ({"category": "Квартира"}, [_filter("contains", value="вар")], True),
    ({"category": "Квартира"}, [_filter("in", values=["Квартира", "Таунхаус"])], True),
    ({"category": "Апартаменты"}, [_filter("in", values=["Квартира"])], False),
])
def test_operators_match_sql_semantics(row, filters, expected):
    assert _pass_filters(row, filters) is expected, (row, filters)


def test_unknown_operator_is_named_not_dropped():
    """Оператор, который здесь не считается, обязан быть виден."""
    skipped = []
    ok = _pass_filters({"price": "100"}, [_filter("gt", value=50)],
                       skipped=skipped)
    assert ok is True, "неизвестный оператор не должен отбрасывать строку молча"
    assert skipped and "gt" in skipped[0], skipped


def test_coverage_pair_applies_notin():
    """Число строк покрытия считается с учётом notin, как у матчера."""
    cc = {"on_left": "name", "on_right": "complex", "normalize_key": False,
          "filter_left": [{"field": "category", "op": "notin",
                           "values": ["Паркинг"]}]}
    left = [{"name": "А101", "category": "Квартира"},
            {"name": "P1", "category": "Паркинг"}]
    right = [{"complex": "а101"}]
    res = coverage_pair(left, right, cc)
    assert res["rows_left_total"] == 1, res
    assert res["coverage_left_pct"] == 100.0, res


def test_coverage_pair_reports_ignored_filters():
    cc = {"on_left": "name", "on_right": "complex", "normalize_key": False,
          "filter_right": [{"field": "price", "op": "between",
                            "value": [1, 2]}]}
    res = coverage_pair([{"name": "А"}], [{"complex": "а", "price": 5}], cc)
    assert res["filters_ignored"], "между фильтром и цифрой не должно быть тишины"
    assert "between" in " ".join(res["filters_ignored"]), res


def test_cli_does_not_print_none_as_a_percentage():
    """«None%» в таблице читается как ноль или как ошибка — оба неверно."""
    rows = [{"source": "etalon", "coverage_right_pct": None,
             "coverage_left_pct": 32.5, "matched_keys": None,
             "total_keys": None, "filters_ignored": ["gt по полю price"]}]
    text = "\n".join(format_rows(rows))
    assert "None" not in text, text
    assert "—" in text, text
    assert "фильтры не применены" in text, text
