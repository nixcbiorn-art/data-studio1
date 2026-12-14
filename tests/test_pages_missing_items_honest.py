"""«В ответе нет списка записей» — это поломка спеки, а не честная пустота.

Если `data_path` в конфиге источника опечатка или API изменил форму ответа,
парсер получает словарь без списка. Обход тогда молча останавливается и
возвращает `([], incomplete=False)`: прогон зелёный, записей ноль. Ровно этот
класс брака проект уже лечит в сканере сайтов («честная пустота обязана назвать
причину»), но в постраничном сборе и в ветке дробления дыра оставалась.
"""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcat.collection import scrape_pages
from redcat.sources import registry as src_mod

ROOT = Path(__file__).resolve().parent.parent


def _spec():
    return SimpleNamespace(page_size_param="", page_number_param="",
                           id_field="id", data_path="items", total_path="",
                           preprocess=None, url="https://api.example/v1/objects")


@pytest.fixture()
def no_items_payload(monkeypatch):
    """Ответ HTTP 200, в котором нечего разбирать как список записей."""
    monkeypatch.setattr(src_mod, "fetch_raw",
                        lambda url, spec, session=None: {
                            "status": 200, "body": b'{"meta": {"total": 400}}'})
    monkeypatch.setattr(src_mod, "parse_payload",
                        lambda body, spec: {"items": None, "raw": {}})
    monkeypatch.setattr(src_mod, "mask_url_secrets", lambda u: str(u))


def test_missing_items_list_marks_run_incomplete(no_items_payload, capsys):
    rows, incomplete, total = scrape_pages.fetch_pages(
        "https://api.example/v1/objects", None, _spec(), label="тест")
    assert rows == []
    assert incomplete is True, (
        "нет списка записей = сломанная спека; запуск нельзя помечать полным")


def test_broken_items_path_names_the_reason(no_items_payload, capsys):
    scrape_pages.fetch_pages("https://api.example/v1/objects", None, _spec(),
                             label="тест")
    out = capsys.readouterr().out
    assert "нет списка записей" in out, out


def _block(text, header):
    """Тело if-блока: строки после `header` с бо́льшим отступом, до дедента."""
    lines = text.splitlines()
    at = next((i for i, l in enumerate(lines) if l.strip() == header), None)
    assert at is not None, f"нет блока {header!r} — код изменился, обновите тест"
    indent = len(lines[at]) - len(lines[at].lstrip())
    body = []
    for line in lines[at + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return "\n".join(body)


@pytest.mark.parametrize("rel", ["redcat/collection/scrape_pages.py",
                                  "redcat/collection/scrape_split.py"])
def test_no_silent_break_after_missing_items(rel):
    """Структурный гейт: ветка «нет списка записей» обязана помечать неполноту.

    Поведенческий тест выше закрывает постраничный сбор, а ветка дробления
    требует живого aiohttp-раннера, поэтому для неё проверяется сам выход из
    цикла: он не может быть тихим.
    """
    text = (ROOT / rel).read_text(encoding="utf-8")
    body = _block(text, "if not isinstance(items, list):")
    line_no = text[:text.find("if not isinstance(items, list):")].count("\n") + 1
    assert "break" in body, f"{rel}:{line_no} — ветка вообще не останавливается"
    assert "incomplete = True" in body, (
        f"{rel}:{line_no} — путь «нет списка записей» возвращает полный прогон "
        "(молчаливый ноль записей вместо сломанной спеки)")
