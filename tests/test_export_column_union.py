"""Экспорт сверки: столбцы обязаны покрывать ВСЕ строки, а не первую.

Ветка `what == "cross_check"` собирает строки с плавающим набором колонок: у
пары источников есть метрики («цена слева», «Δ%»), у другой — нет. Колонки же
брались как `list(rows[0].keys())`, а `to_csv` пишет только их
(extrasaction="ignore"). Результат: значения из строк 2..N молча исчезали из
файла, который пользователь отдаёт коллеге «на сверку». Потеря выглядит как
«метрики не заполнены», то есть как правдивые данные.
"""
import csv
import io

from redcat.data.do_export import to_csv
from redcat.web.web_routes_export import union_columns


def _rows():
    return [
        {"класс": "сходится", "название": "А101", "строк слева": 10,
         "строк справа": 10, "объекты слева": 9, "объекты справа": 9},
        {"класс": "внимание", "название": "ЖК Северный", "строк слева": 5,
         "строк справа": 4, "средняя цена слева": 12.5},
        {"класс": "мало данных", "название": "Парк"},
    ]


def test_union_columns_covers_every_row():
    rows = _rows()
    cols = union_columns(rows)
    for r in rows:
        assert set(r).issubset(set(cols)), f"колонки строки потеряны: {set(r) - set(cols)}"


def test_union_columns_keeps_first_seen_order():
    assert union_columns(_rows())[:3] == ["класс", "название", "строк слева"]


def test_union_columns_base_cols_come_first():
    cols = union_columns(_rows(), base=("класс", "название"))
    assert cols[:2] == ["класс", "название"]
    assert "средняя цена слева" in cols


def test_csv_export_of_mixed_rows_keeps_all_values():
    """Главная проверка: значение из второй строки есть в файле."""
    cols = union_columns(_rows())
    buf = to_csv(_rows(), cols)
    parsed = list(csv.DictReader(io.StringIO(buf), delimiter=";"))
    assert parsed[1]["средняя цена слева"] == "12.5"
    assert parsed[0]["объекты справа"] == "9"
