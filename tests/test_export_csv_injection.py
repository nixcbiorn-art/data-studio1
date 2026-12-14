"""CSV-выгрузка не должна становиться исполняемым кодом в Excel.

Источник внешний и недоверенный: в поле `title`/`developer` может лежать
`=HYPERLINK("http://чужой-сайт","цена")` или `=cmd|' /C calc'!A0`. Обычный
csv.DictWriter пишет такую строку как есть, и Excel при открытии файла её
**вычислит** — то есть аналитик, скачавший выгрузку, получит атаку из базы.
Правило: ячейка, начинающаяся с =, +, -, @, табуляции или CR, нейтрализуется
адресным префиксом; настоящие числа остаются числами.
"""
import csv
import io

from redcat.data.do_export import to_csv


def _cells(text):
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    return [c for row in rows for c in row]


def _rows(text):
    return list(csv.reader(io.StringIO(text), delimiter=";"))


def _col(text):
    """Первая колонка без заголовка: столько строк, сколько записей передали."""
    return [r[0] for r in _rows(text)[1:]]


def _row(text):
    return _rows(text)[1]


def test_formula_like_values_are_neutralised():
    rows = [{"t": '=HYPERLINK("http://evil.example","цена")'},
            {"t": "+12345678901"},
            {"t": "=cmd|' /C calc'!A0"},
            {"t": "@SUM(1+1)*1"},
            {"t": "\tтаб-префикс"},
            {"t": "\rcr-префикс"}]
    out = to_csv(rows, ["t"])
    cells = _col(out)
    assert len(cells) == 6
    assert all(c.startswith("'") for c in cells), cells
    assert "HYPERLINK" in cells[0] and not cells[0].startswith("=")
    assert "http://evil.example" in out          # данные не теряются
    assert "cmd|" in out                          # и текст ячейки читается


def test_ordinary_text_is_not_touched():
    rows = [{"t": "ЖК «Ридгер»"}, {"t": "Продам 2к"}, {"t": "12 500 000"}]
    assert _col(to_csv(rows, ["t"])) == ["ЖК «Ридгер»", "Продам 2к", "12 500 000"]


def test_real_numbers_stay_numbers():
    """Отрицательная цена — это число, а не формула: префикс портит агрегаты."""
    out = to_csv([{"p": -500000, "q": -1.5}], ["p", "q"])
    assert _row(out) == ["-500000", "-1.5"], _cells(out)


def test_none_and_empty_are_unchanged():
    assert _row(to_csv([{"a": None, "b": ""}], ["a", "b"])) == ["", ""]


def test_header_is_not_prefixed():
    out = to_csv([{"=странное_имя": "x"}], ["=странное_имя"])
    assert out.splitlines()[0] == "=странное_имя"
