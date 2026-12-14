"""Тип колонок при загрузке CSV не должен «додумывать» значения.

`_csv_sniff_type` выбирает INTEGER/REAL/TEXT по образцу, а `_csv_convert`
приводит значение тем же `int()`/`float()`. Python разрешает подчёркивание
внутри числовой строки: `int("12_345") == 12345`. Значит колонка с идентификатором
вида `12_345` или ценой `1_000_000` получала тип INTEGER и при записи В НЕЁ
теряла подчёркивание — в базу ложилось число, которого в файле не было.
Аналогично `float()` ест `inf`/`nan`: строка «nan» становилась REAL-колонкой, а
SQLite хранит NaN как NULL — значение исчезало.

Заодно: строки CSV разной длины должны оставаться одного размера (падинг), и
заголовки-дубликаты не должны давать две колонки с одним именем.
"""
import pytest

from redcat.web.web_csv import _csv_convert, _csv_dedupe_idents, _csv_pad_row, _csv_sniff_type


@pytest.mark.parametrize("sample", [["12_345", "1_000"], ["nan", "1"],
                                   ["inf", "2"], ["-inf", "3"]])
def test_tricky_numeric_strings_stay_text(sample):
    """Подчёркивание и inf/nan — текст, а не число: иначе значение изменится."""
    assert _csv_sniff_type(sample) == "TEXT", sample


def test_plain_numbers_still_typed_as_numbers():
    assert _csv_sniff_type(["1", "2", " 3 "]) == "INTEGER"
    assert _csv_sniff_type(["1", "2,5"]) == "REAL"
    assert _csv_sniff_type(["1", "квартира"]) == "TEXT"
    assert _csv_sniff_type([]) == "TEXT"


def test_convert_does_not_invent_values():
    assert _csv_convert("12_345", "INTEGER") is None, "подчёркивание — не число"
    assert _csv_convert("12345", "INTEGER") == 12345
    assert _csv_convert("nan", "REAL") is None
    assert _csv_convert("12,5", "REAL") == 12.5
    assert _csv_convert("", "INTEGER") is None


def test_padding_and_duplicate_headers():
    assert _csv_pad_row(["а", "б"], 4) == ("а", "б", None, None)
    assert _csv_pad_row(["а", "б", "в", "г", "д"], 3) == ("а", "б", "в")
    assert _csv_dedupe_idents(["Цена", "Цена", ""]) == ["Цена", "Цена_2", "col_3"]
